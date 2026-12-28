"""Pure decoding logic for the Rain Director RS485 bus.

This is a direct port of the reverse-engineering work in the original
`traffic_decoder.py` sniffer script -- same checksum, same frame types,
same JSON messages, same change-filtering and poll/reply pairing rules.
The difference is that this module does no I/O and no printing: it just
turns bus lines into an immutable `RainDirectorData` snapshot, so it can
be unit tested on its own (see tests/test_protocol.py) and driven by
either a live socket (coordinator.py) or a recorded log file.

    <PPAADDDD...CC

    <      start-of-frame marker, folded into the checksum as a seed
           (0x3C) but not itself part of the checksummed payload.
    PP     2-char frame "type": 10, 20, 30 or 40.
    AA     2-char device address on the bus.
    DDDD.. payload, hex-encoded bytes, length depends on frame type.
    CC     2-char checksum: seed 0x3C, XOR every character from PP
           onward, rendered as lowercase hex.

Frame types:
    1053   LED controller status -- pushed unsolicited.
    2053   Attic tank level sensor -- reply to the "20123d" poll.
    30xx   A device that's permanently absent on this installation;
           polled regularly ("30123c") but never replies.
    4033   Button controller status -- reply to the "40123b" poll.

Besides '<...>' frames, the controller's own debug log shares the same
serial line. Some of it is chatter with no state in it (TEXT_CHATTER),
some is plain-text display/action messages (DISPLAY_MESSAGES,
ACTION_MESSAGES) and anything else is flagged as unknown. The JSON
line updates the tank-level/mode state, e.g.:

    {"tanklevels":{"top":"0","bottom":"0","state":"1","r":"58","m":"21"}}

"state" is the operating mode (STATE_NAMES below); "r"/"m" count how many
times a rainwater/mains refill was triggered (see developers.md for what is
still open). A second message shows up once, at the end of commissioning:

    {"commisiondata":{"drain":"0","mains":"43","rainwater":"90"}}
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable, Optional


# ==========================================================================
# Checksum
# ==========================================================================

def checksum_ok(packet: str) -> bool:
    """Validate the trailing 2-char XOR checksum of a frame.

    `packet` is the frame with its leading '<' already stripped, e.g.
    "20531c8062". The checksum seed (0x3C) stands in for that stripped
    '<', then every remaining character except the checksum itself is
    XORed in by its ASCII value.
    """
    if len(packet) < 4:
        return False

    payload, received = packet[:-2], packet[-2:].lower()

    checksum = 0x3C
    for ch in payload:
        checksum ^= ord(ch)

    return f"{checksum:02x}" == received


# ==========================================================================
# Flag decoding
# ==========================================================================

def decode_flags(value: int, flags: dict[int, str]) -> frozenset[str]:
    """Keys of every bit set in `value`."""
    return frozenset(name for bit, name in flags.items() if value & bit)


BUTTON_FLAGS: dict[int, str] = {
    0b0001: "drop",
    0b0010: "tap",
    0b0100: "holiday",
    0b1000: "recycle",
}

# The LED byte occupies bits 16-20 of a combined (led_byte << 16 | misc_byte)
# value; the Engineering-mode bit lives separately, in the low (misc) byte.
LED_FLAGS: dict[int, str] = {
    0b00001 << 16: "drop",
    0b00010 << 16: "no_rainwater",
    0b00100 << 16: "tap",
    0b01000 << 16: "holiday",
    0b10000 << 16: "recycle",
    0b00000100: "engineering_mode",
    # The "rain filling" / "mains filling" panel lights. First spotted in a
    # full commissioning run (0x01 set for the whole rainwater phase while
    # the level rose 49% -> 69%, 0x02 for the whole mains phase 69% -> 79%),
    # then confirmed on the unit during real refills. 0x40/0x80 in the high
    # byte have no name ON PURPOSE: their individual meaning is not known (see
    # developers.md). The exact frames they come in during commissioning are
    # listed in COMMISSIONING_LED_PAYLOADS; any other use of them is flagged.
    0b00000001: "rain_filling",
    0b00000010: "mains_filling",
}

# 1053 payloads with unnamed bits that show up in every commissioning run, so
# they are not worth flagging. Exact values only, like KNOWN_COMMAND_FRAMES.
COMMISSIONING_LED_PAYLOADS: frozenset[str] = frozenset(
    {
        "c000",  # drain
        "4001",  # rainwater fill
        "4002",  # mains fill
    }
)

# Every bit LED_FLAGS names.
KNOWN_LED_MASK: int = 0
for _bit in LED_FLAGS:
    KNOWN_LED_MASK |= _bit


def unmapped_led_bits(payload: str) -> int:
    """Bits set in a 1053 payload that LED_FLAGS has no name for (0 if none)."""
    if len(payload) < 4:
        return 0
    combined = (int(payload[0:2], 16) << 16) | int(payload[2:4], 16)
    return combined & ~KNOWN_LED_MASK

# Rain Director operating-state codes, decoded from "state" in the
# {"tanklevels": {...}} debug JSON. Add a new code here as one line
# once it's confirmed; an unmapped code still surfaces as mode_code
# with mode_name=None rather than silently vanishing.
STATE_NAMES: dict[int, str] = {
    0: "mains_mode_idle",  # or mains mode filling?
    1: "rainwater_mode_idle",
    3: "holiday_drain",
    4: "holiday_fill",
    5: "recycling_drain",
    9: "commissioning",
    # Start of a full commissioning run (tank drained 86% -> 49%, r=0, m=0), then state 9.
    15: "commissioning_drain",
    13: "engineering_mode",
}

# Plain-text debug lines, matched verbatim, with the key they decode to.
# "(display)" lines repeat continuously while that screen is showing.
DISPLAY_MESSAGES: dict[str, str] = {
    "Mains only (display)": "mains_only",
    "Normal (display)": "normal",
    "Holiday (display)": "holiday",
    "Refresh (display)": "refresh",
    "Engineering mode (display)": "engineering_mode",
    "Exit engineering mode (display)": "exit_engineering_mode",
}

# One-shot lines announcing the action the controller just started.
ACTION_MESSAGES: dict[str, str] = {
    "Fill from mains": "fill_from_mains",
    "Fill from rainwater": "fill_from_rainwater",
    "Holiday mode drain tank": "holiday_drain_tank",
    "Refresh tank": "refresh_tank",
    "Engineering mode solenoid test": "engineering_solenoid_test",
    # Announced in order during a full auto-commissioning run.
    "Level sensor auto commission": "commission_level_sensor",
    "Auto commission - rainwater fill": "commission_rainwater_fill",
    "Auto commission - mains fill": "commission_mains_fill",
    "Auto commission complete": "commission_complete",
    # Seen twice, unprompted, while the house was empty -- once about 32 h after
    # the last refill, so not the documented 72 h auto-refresh, and the Recycle
    # ("Flush through") light stayed off. The rain-filling light came on. What
    # it physically does is still unknown; only the unit's own wording is
    # recorded here. The frame <30153b followed it both times (see
    # KNOWN_COMMAND_FRAMES).
    "Flush inlet": "flush_inlet",
    # Seen once, on an otherwise idle bus (level steady, Drop LED only) and
    # WITHOUT <30153b, so it is a different routine from "Flush inlet" -- most
    # likely the documented automatic refresh after about 72 h (3 days) of
    # inactivity. What it then does to the tank (drain / refill, and in which
    # state code) is not confirmed; see DRAIN_MODES in water.py.
    "Auto refresh": "auto_refresh",
}

# Actions that can recur and are worth knowing the time of. Each one is
# stamped when announced, and a repeat of the same line is always recorded:
# the usual "same line twice means no change" filter would otherwise hide a
# second flush from the "last ..." sensor.
EVENT_TIMESTAMP_FIELDS: dict[str, str] = {
    "flush_inlet": "last_flush_inlet",
    "auto_refresh": "last_auto_refresh",
}

# Valid frames the CONTROLLER sends as commands, not replies. They are
# recognised, but deliberately by exact value only: any other frame of the
# same type still gets flagged as unknown.
#   30153b  type 30, code 15, no payload -- follows "Flush inlet" directly,
#           after a completed poll/reply cycle, so it is not the reply to the
#           (never answered) <30123c poll. Because it is not a reply it must
#           not consume a pending poll either.
KNOWN_COMMAND_FRAMES: dict[str, str] = {
    "30153b": "flush_inlet",
}

# How many raw bus lines to remember so that an unknown message can be
# reported together with what came just before it. One line on its own
# (e.g. a frame to the never-installed type-30 device) can't show whether it
# is a command or a reply; its neighbours can. The bus is busy (~100
# lines/s), so this covers a fraction of a second -- enough to see the
# surrounding poll/reply cycle.
CONTEXT_LINES = 12
CONTEXT_LINE_MAX = 100  # characters kept per line, to bound the log/attribute size

# Known plain-text lines with no state in them; ignored.
TEXT_CHATTER: frozenset[str] = frozenset(
    {
        "Write tank levels data to RAM",
        "Sent to RAM",
        # Brackets the one-off {"commisiondata": ...} JSON.
        "Write commission data to RAM",
    }
)

# Poll frames sent by the bus master -> the frame "type" (first 2 chars)
# of the reply each one expects.
POLL_FRAMES: dict[str, str] = {
    "20123d": "20",
    "30123c": "30",
    "40123b": "40",
}

# type+address prefixes this module knows how to decode. Anything else
# that shows up with a valid checksum is new territory -- see
# BusFrameDecoder._process_frame's unknown-prefix handling below.
KNOWN_PREFIXES: frozenset[str] = frozenset({"1053", "2053", "4033"})

# Every real frame is hex digits only. The checksum is a single XOR byte, so
# about 1 in 256 corrupted frames still passes it; this catches most of those.
_HEX_RE = re.compile(r"[0-9a-fA-F]+")

# The level sensor reports a percentage; anything above is a corrupted frame.
MAX_TANK_LEVEL = 100

# Change-filter keys of the messages that carry live state. They are forgotten
# on a reconnect so that the first one of each is decoded afresh.
_LIVE_KEYS: frozenset[str] = KNOWN_PREFIXES | {"json:tanklevels"}


# ==========================================================================
# Public snapshot handed to Home Assistant
# ==========================================================================

@dataclass(frozen=True)
class RainDirectorData:
    """Latest known state of the bus, as seen by entities.

    Immutable: every update produces a new instance via `replace()`
    rather than mutating fields in place, so a coordinator can safely
    hand old snapshots to entities that are still rendering them.
    """

    connected: bool = False
    last_update: Optional[datetime] = None

    tank_level: Optional[int] = None
    tank_level_unknown_byte: Optional[str] = None

    # None until the first status frame arrives, which is not the same as "all off".
    led_flags: Optional[frozenset[str]] = None
    button_flags: Optional[frozenset[str]] = None

    mode_code: Optional[int] = None
    mode_name: Optional[str] = None
    r_value: Optional[str] = None
    m_value: Optional[str] = None

    commission_drain: Optional[str] = None
    commission_mains: Optional[str] = None
    commission_rainwater: Optional[str] = None

    display_mode: Optional[str] = None
    last_action: Optional[str] = None
    # When "Flush inlet" / "Auto refresh" were last announced: ISO-8601 UTC
    # strings (stored as text so they latch like the other fields).
    last_flush_inlet: Optional[str] = None
    last_auto_refresh: Optional[str] = None

    # Running count + most recent example of a frame or debug JSON line
    # that didn't match any known decoder -- the reverse-engineering is
    # incomplete, so this is the signal that something new showed up on
    # the bus worth looking into (see BusFrameDecoder below).
    unknown_message_count: int = 0
    last_unknown_message: Optional[str] = None
    # The raw lines (oldest first) that came just before that message.
    last_unknown_context: tuple[str, ...] = ()


# Fields the unit sends only rarely: commissioning data once, at power-up;
# display / action lines only when something happens. It never repeats
# them, so after a Home Assistant restart they would sit at "unknown" for
# good. The coordinator saves these and puts them back at startup, so each
# one keeps showing its last known value ("latched") until the unit sends a
# new one. A value of None therefore really does mean "never seen yet".
#
# Deliberately NOT included: anything the unit re-sends every few seconds
# (level, mode, r, m) -- those refresh themselves within moments of
# connecting, and a stale value there would be misleading rather than useful.
LATCHED_FIELDS: tuple[str, ...] = (
    "commission_drain",
    "commission_mains",
    "commission_rainwater",
    "display_mode",
    "last_action",
    "last_flush_inlet",
    "last_auto_refresh",
)


def latched_values(data: RainDirectorData) -> dict[str, Optional[str]]:
    """The latched fields of `data`, ready to be stored."""
    return {name: getattr(data, name) for name in LATCHED_FIELDS}


def clear_live(data: RainDirectorData) -> RainDirectorData:
    """Return `data` with everything read live off the bus set to unknown.

    Used when the connection drops: whatever happened meanwhile is not known,
    so nothing from before may be shown, or counted as water, afterwards.
    """
    return replace(
        data,
        tank_level=None,
        tank_level_unknown_byte=None,
        led_flags=None,
        button_flags=None,
        mode_code=None,
        mode_name=None,
        r_value=None,
        m_value=None,
    )


def restore_latched(data: RainDirectorData, stored: object) -> RainDirectorData:
    """Return `data` with any valid stored latched values put back.

    Anything that isn't a dict, isn't one of LATCHED_FIELDS, or isn't a
    string is ignored, so a corrupt or foreign store can never inject
    live fields or crash startup.
    """
    if not isinstance(stored, dict):
        return data
    restored = {
        name: stored[name] for name in LATCHED_FIELDS if isinstance(stored.get(name), str)
    }
    return replace(data, **restored) if restored else data


# ==========================================================================
# Stateful decoder: pairs polls with replies, suppresses unchanged frames
# ==========================================================================

class BusFrameDecoder:
    """Line-by-line decoder with the same change-filtering and poll/reply
    pairing rules as the original sniffer's `BusFilter`.

    Call `process_line()` once per line of bus traffic (or debug JSON).
    It returns `(None, notices)` when nothing entity-relevant changed,
    or `(new_snapshot, notices)` when it did. `notices` are plain-text
    diagnostics (bad checksum, unexpected responder) for the caller to
    log -- this class never logs or prints anything itself.
    """

    def __init__(self) -> None:
        self._last_seen: dict[str, str] = {}
        self._pending_poll: Optional[str] = None
        # Replaceable so tests can pin the time of an event.
        self._now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
        # Every raw line, including the ones filtered out as unchanged.
        self._recent: deque[str] = deque(maxlen=CONTEXT_LINES)

    def reset_connection(self) -> None:
        """Forget per-connection state, including the last live messages.

        Without that, a live message identical to the last one before the
        drop would be filtered out as "unchanged" and its value stay unknown.
        The filter for the other (text, commissioning, unknown) messages is kept.
        """
        self._pending_poll = None
        for key in _LIVE_KEYS:
            self._last_seen.pop(key, None)
        # Lines from before a reconnect say nothing about what follows it.
        self._recent.clear()

    def process_line(
        self, line: str, data: RainDirectorData
    ) -> tuple[Optional[RainDirectorData], list[str]]:
        try:
            if line.startswith("<"):
                return self._process_frame(line[1:], data)
            if line.startswith("{"):
                return self._process_json(line, data)
            return self._process_text(line, data)
        finally:
            # Appended AFTER handling, so while a line is being decoded
            # `_recent` holds only the lines that preceded it.
            self._recent.append(line[:CONTEXT_LINE_MAX])

    # -- plain-text debug lines ---------------------------------------------

    def _process_text(
        self, line: str, data: RainDirectorData
    ) -> tuple[Optional[RainDirectorData], list[str]]:
        if line in TEXT_CHATTER:
            return None, []

        if line in DISPLAY_MESSAGES:
            key, updates = "text:display", {"display_mode": DISPLAY_MESSAGES[line]}
        elif line in ACTION_MESSAGES:
            action = ACTION_MESSAGES[line]
            key, updates = "text:action", {"last_action": action}
            stamp_field = EVENT_TIMESTAMP_FIELDS.get(action)
            if stamp_field:
                # An event, not a state: every announcement counts.
                updates[stamp_field] = self._now().isoformat()
                self._last_seen[key] = line
                return replace(data, last_update=datetime.now(), **updates), []
        else:
            key = "text:unknown"
            if self._last_seen.get(key) == line:
                return None, []
            self._last_seen[key] = line
            return self._mark_unknown(data, f"Unknown text message: {line}", line)

        if self._last_seen.get(key) == line:
            return None, []
        self._last_seen[key] = line
        return replace(data, last_update=datetime.now(), **updates), []

    # -- '<...>' frames ---------------------------------------------------

    def _process_frame(
        self, packet: str, data: RainDirectorData
    ) -> tuple[Optional[RainDirectorData], list[str]]:
        if not checksum_ok(packet):
            return None, [f"Bad checksum, dropping frame: <{packet}"]
        if not _HEX_RE.fullmatch(packet):
            return None, [f"Non-hex characters, dropping frame: <{packet}"]

        if packet in POLL_FRAMES:
            self._pending_poll = packet
            return None, []

        if packet in KNOWN_COMMAND_FRAMES:
            return None, []

        frame_type = packet[:2]
        prefix = packet[:4]

        # 10-series frames are unsolicited pushes: they don't consume a
        # pending poll, and need no pairing.
        if frame_type != "10" and self._pending_poll is not None:
            poll, self._pending_poll = self._pending_poll, None
            expected_type = POLL_FRAMES[poll]
            if frame_type != expected_type:
                return None, [
                    self._with_context(
                        f"Unexpected response to poll <{poll}: got type "
                        f"{frame_type} (<{packet})"
                    )
                ]

        if self._last_seen.get(prefix) == packet:
            return None, []
        self._last_seen[prefix] = packet

        updates = self._decode_payload(prefix, packet[4:-2])
        if updates.get("tank_level", 0) > MAX_TANK_LEVEL:
            return None, [f"Tank level above {MAX_TANK_LEVEL}%, dropping frame: <{packet}"]
        if not updates:
            if prefix not in KNOWN_PREFIXES:
                return self._mark_unknown(
                    data, f"Unknown frame type, prefix {prefix}: <{packet}", f"<{packet}"
                )
            return None, []

        new_data = replace(data, last_update=datetime.now(), **updates)

        if prefix == "1053":
            payload = packet[4:-2]
            unmapped = unmapped_led_bits(payload)
            if unmapped and payload.lower() not in COMMISSIONING_LED_PAYLOADS:
                return self._mark_unknown(
                    new_data,
                    f"LED frame has unmapped bits 0x{unmapped:06X}: <{packet}",
                    f"<{packet}",
                )

        return new_data, []

    def _with_context(self, notice: str) -> str:
        """`notice` followed by the raw lines that preceded the current one."""
        if not self._recent:
            return notice
        return f"{notice} (preceded by: {' | '.join(self._recent)})"

    def _mark_unknown(
        self, data: RainDirectorData, notice: str, raw_text: str
    ) -> tuple[RainDirectorData, list[str]]:
        """Record an unrecognized-but-well-formed frame, JSON or text line.

        Still returns a real snapshot update (not just a log notice) so
        it shows up as an entity too -- a log line is easy to miss, a
        sensor that increments is not. The raw lines that came just before
        it are attached to both, because what surrounds an unknown message
        is usually what explains it.
        """
        context = tuple(self._recent)
        notice = self._with_context(notice)
        return (
            replace(
                data,
                last_update=datetime.now(),
                unknown_message_count=data.unknown_message_count + 1,
                last_unknown_message=raw_text,
                last_unknown_context=context,
            ),
            [notice],
        )

    @staticmethod
    def _decode_payload(prefix: str, payload: str) -> dict:
        if prefix == "1053":
            return BusFrameDecoder._decode_led(payload)
        if prefix == "2053":
            return BusFrameDecoder._decode_tank_level(payload)
        if prefix == "4033":
            return BusFrameDecoder._decode_buttons(payload)
        return {}

    @staticmethod
    def _decode_led(data: str) -> dict:
        if len(data) < 4:
            return {}
        combined = (int(data[0:2], 16) << 16) | int(data[2:4], 16)
        return {"led_flags": decode_flags(combined, LED_FLAGS)}

    @staticmethod
    def _decode_tank_level(data: str) -> dict:
        if len(data) < 4:
            return {}
        return {
            "tank_level": int(data[0:2], 16),
            "tank_level_unknown_byte": data[2:4],
        }

    @staticmethod
    def _decode_buttons(data: str) -> dict:
        if len(data) < 2:
            return {}
        value = int(data[0:2], 16)
        return {"button_flags": decode_flags(value, BUTTON_FLAGS)}

    # -- debug JSON ---------------------------------------------------------

    def _process_json(
        self, line: str, data: RainDirectorData
    ) -> tuple[Optional[RainDirectorData], list[str]]:
        try:
            obj = json.loads(line)
        except ValueError:
            return None, []

        # Key by the JSON's own top-level shape, so an unrelated future
        # debug message (different keys) doesn't get compared against
        # tank-level state and wrongly suppressed as "unchanged".
        key = "json:" + ",".join(sorted(obj.keys()))
        if self._last_seen.get(key) == line:
            return None, []
        self._last_seen[key] = line

        updates: dict = {}
        tanklevels = obj.get("tanklevels")
        if isinstance(tanklevels, dict):
            updates.update(self._decode_tanklevels(tanklevels))

        # "commisiondata" (single 's') is the device's own spelling, kept
        # verbatim to match what's actually on the wire.
        commisiondata = obj.get("commisiondata")
        if isinstance(commisiondata, dict):
            updates.update(self._decode_commisiondata(commisiondata))

        if not updates:
            shape = ", ".join(sorted(obj.keys())) or "no keys"
            return self._mark_unknown(
                data, f"Unknown JSON message shape ({shape}): {line}", line
            )

        return replace(data, last_update=datetime.now(), **updates), []

    @staticmethod
    def _decode_tanklevels(tanklevels: dict) -> dict:
        updates: dict = {}
        if "state" in tanklevels:
            try:
                code = int(tanklevels["state"])
            except (TypeError, ValueError):
                code = None
            updates["mode_code"] = code
            updates["mode_name"] = STATE_NAMES.get(code) if code is not None else None
        if "r" in tanklevels:
            updates["r_value"] = tanklevels["r"]
        if "m" in tanklevels:
            updates["m_value"] = tanklevels["m"]
        return updates

    @staticmethod
    def _decode_commisiondata(commisiondata: dict) -> dict:
        updates: dict = {}
        if "drain" in commisiondata:
            updates["commission_drain"] = commisiondata["drain"]
        if "mains" in commisiondata:
            updates["commission_mains"] = commisiondata["mains"]
        if "rainwater" in commisiondata:
            updates["commission_rainwater"] = commisiondata["rainwater"]
        return updates
