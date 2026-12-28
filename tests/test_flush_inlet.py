#!/usr/bin/env python3
"""Tests for the "Flush inlet" and "Auto refresh" events and the <30153b frame.

What was seen on the bus:

* "Flush inlet" -- twice, each time followed straight away by a frame
  <30153b (type 30, code 15, no payload), with a completed poll/reply cycle
  just before it. So the frame is a command from the controller, not a reply
  from the never-installed type-30 device. Only that exact frame is
  recognised; any other type-30 frame is still flagged.
* "Auto refresh" -- on an otherwise idle bus (level steady, Drop LED only),
  with no <30153b. So it is a different routine from "Flush inlet".

Both are one-off events that can happen again, so each one is stamped with
the time it was announced. A repeat of the same line must still be recorded
(the usual "same line twice = no change" de-duplication would hide it), and
the stamp is latched so it survives a restart.

Loads the REAL protocol.py / coordinator.py / sensor.py against the minimal
Home Assistant stand-ins in ha_stubs.py.
"""

import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from ha_stubs import load  # noqa: E402

protocol = load("protocol")
sensor = load("sensor")
coordinator_module = load("coordinator")
Decoder = protocol.BusFrameDecoder
Data = protocol.RainDirectorData

COMMAND = "<30153b"
POLL_30 = "<30123c"
UTC = dt.timezone.utc

# The user's second "Flush inlet" capture, verbatim (oldest first).
REAL_FLUSH_CONTEXT = [
    "<20123d",
    "<2053418035",
    POLL_30,
    "<40123b",
    "<40330038",
    "<105301003a",
    "<20123d",
    "<2053418035",
    "Write tank levels data to RAM",
    '{"tanklevels":{"top":"65","bottom":"0","state":"1","r":"11","m":"2"}}',
    "Sent to RAM",
]

# The "Auto refresh" capture: an idle bus, level 77 %, no command frame.
REAL_AUTO_REFRESH_CONTEXT = [
    "<20123d", "<20534d8060", POLL_30, "<40123b", "<40330038", "<105301003a",
] * 2


class Clock:
    """Injectable clock for the decoder: returns an aware datetime."""

    def __init__(self, *moments):
        self.moments = list(moments)

    def __call__(self):
        return self.moments.pop(0)


def at(hour, minute=0, second=0):
    return dt.datetime(2026, 12, 28, hour, minute, second, tzinfo=UTC)


def feed(decoder, data, *lines):
    notices = []
    for line in lines:
        new, got = decoder.process_line(line, data)
        notices += got
        data = new if new is not None else data
    return data, notices


# -- the <30153b command frame ---------------------------------------------------------

def test_the_command_frame_is_not_unknown():
    data, notices = feed(Decoder(), Data(), COMMAND)
    assert notices == []
    assert data.unknown_message_count == 0
    assert data.last_unknown_message is None


def test_the_real_capture_raises_nothing():
    data, notices = feed(Decoder(), Data(), *REAL_FLUSH_CONTEXT, "Flush inlet", COMMAND)
    assert notices == []
    assert data.unknown_message_count == 0
    assert data.last_action == "flush_inlet"


def frame(payload):
    return "<" + payload + f"{_xor(payload):02x}"


def _xor(payload):
    value = 0x3C
    for ch in payload:
        value ^= ord(ch)
    return value


def test_only_the_exact_command_frame_is_recognised():
    assert frame("3015") == COMMAND  # the helper agrees with the real capture
    for payload in ("3016", "3014", "301500", "3015aa", "3017", "3035"):
        data, notices = feed(Decoder(), Data(), frame(payload))
        assert data.unknown_message_count == 1, payload
        assert notices and notices[0].startswith("Unknown frame type"), payload


def test_the_command_does_not_consume_a_pending_poll():
    """It is not a reply, so the reply the poll is still waiting for must be
    judged as before -- neither swallowed nor flagged as 'unexpected'."""
    d = Decoder()
    data, notices = feed(d, Data(), "<20123d", COMMAND, "<2053418035")
    assert notices == []
    assert data.tank_level is not None


def test_the_command_does_not_disturb_a_poll_to_the_wrong_responder():
    """A genuinely wrong reply after a poll is still reported."""
    d = Decoder()
    _, notices = feed(d, Data(), "<20123d", COMMAND, "<40330038")
    assert len(notices) == 1 and notices[0].startswith("Unexpected response to poll <20123d")


# -- the events are recorded and timestamped ----------------------------------------------

def test_flush_inlet_is_stamped_with_a_utc_time():
    d = Decoder()
    d._now = Clock(at(9, 30, 5))
    data, _ = feed(d, Data(), "Flush inlet")
    assert data.last_action == "flush_inlet"
    assert data.last_flush_inlet == "2026-12-28T09:30:05+00:00"
    assert data.last_auto_refresh is None


def test_auto_refresh_is_a_known_action_and_stamped():
    d = Decoder()
    d._now = Clock(at(11, 0, 0))
    data, notices = feed(d, Data(), *REAL_AUTO_REFRESH_CONTEXT, "Auto refresh")
    assert notices == []
    assert data.unknown_message_count == 0
    assert data.last_action == "auto_refresh"
    assert data.last_auto_refresh == "2026-12-28T11:00:00+00:00"
    assert data.last_flush_inlet is None


def test_each_event_keeps_its_own_stamp():
    d = Decoder()
    d._now = Clock(at(1), at(2))
    data, _ = feed(d, Data(), "Flush inlet", "Auto refresh")
    assert data.last_flush_inlet == "2026-12-28T01:00:00+00:00"
    assert data.last_auto_refresh == "2026-12-28T02:00:00+00:00"
    assert data.last_action == "auto_refresh"  # the most recent of the two


def test_a_repeat_of_the_same_event_is_still_recorded():
    """Two flushes in a row are two events. De-duplicating the line would
    leave the stamp (and the 'last' sensor) at the first one."""
    for line, field in (("Flush inlet", "last_flush_inlet"), ("Auto refresh", "last_auto_refresh")):
        d = Decoder()
        d._now = Clock(at(1), at(5))
        data, _ = feed(d, Data(), line)
        first = getattr(data, field)
        new, notices = d.process_line(line, data)
        assert new is not None and notices == [], line
        assert getattr(new, field) != first, line
        assert getattr(new, field) == "2026-12-28T05:00:00+00:00", line


def test_other_actions_are_still_deduplicated():
    d = Decoder()
    data, _ = feed(d, Data(), "Fill from mains")
    new, notices = d.process_line("Fill from mains", data)
    assert new is None and notices == []


def test_a_stamped_event_does_not_break_dedup_of_the_next_action():
    d = Decoder()
    data, _ = feed(d, Data(), "Fill from mains", "Flush inlet")
    new, _ = d.process_line("Fill from mains", data)
    assert new is not None and new.last_action == "fill_from_mains"
    again, _ = d.process_line("Fill from mains", new)
    assert again is None


def test_default_clock_is_timezone_aware_utc():
    data, _ = feed(Decoder(), Data(), "Flush inlet")
    stamp = dt.datetime.fromisoformat(data.last_flush_inlet)
    assert stamp.tzinfo is not None and stamp.utcoffset() == dt.timedelta(0)


# -- latching ----------------------------------------------------------------------------------

def test_the_stamps_are_latched_fields():
    assert "last_flush_inlet" in protocol.LATCHED_FIELDS
    assert "last_auto_refresh" in protocol.LATCHED_FIELDS


def test_the_stamps_survive_a_round_trip_through_the_store():
    d = Decoder()
    d._now = Clock(at(3), at(4))
    data, _ = feed(d, Data(), "Flush inlet", "Auto refresh")
    stored = json.loads(json.dumps(protocol.latched_values(data)))
    restored = protocol.restore_latched(Data(), stored)
    assert restored.last_flush_inlet == data.last_flush_inlet
    assert restored.last_auto_refresh == data.last_auto_refresh


def test_a_store_written_before_these_fields_existed_still_loads():
    old = {"last_action": "refresh_tank", "display_mode": "normal"}
    restored = protocol.restore_latched(Data(), old)
    assert restored.last_action == "refresh_tank"
    assert restored.last_flush_inlet is None and restored.last_auto_refresh is None


# -- coordinator -------------------------------------------------------------------------------

def _coordinator():
    return coordinator_module.RainDirectorCoordinator(object(), "10.0.0.1", 8899, "entry1", 100)


def test_the_coordinator_saves_the_stamp_and_logs_no_warning():
    import logging

    class Capture(logging.Handler):
        def __init__(self):
            super().__init__()
            self.messages = []

        def emit(self, record):
            self.messages.append(record.levelname + ": " + record.getMessage())

    capture = Capture()
    logger = logging.getLogger(coordinator_module.__name__)
    logger.addHandler(capture)
    try:
        c = _coordinator()
        for line in (*REAL_FLUSH_CONTEXT, "Flush inlet", COMMAND, "Auto refresh"):
            c._handle_line(line)
    finally:
        logger.removeHandler(capture)
    assert [m for m in capture.messages if m.startswith("WARNING")] == []
    saved = c._latched_store.delayed
    assert saved, "latched values should be scheduled for saving"
    last, _delay = saved[-1]
    assert last["last_flush_inlet"] and last["last_auto_refresh"]


def test_a_repeat_flush_schedules_another_save():
    c = _coordinator()
    c._handle_line("Flush inlet")
    before = len(c._latched_store.calls)
    c._handle_line("Flush inlet")
    assert len(c._latched_store.calls) == before + 1


# -- sensors ---------------------------------------------------------------------------------------

SENSORS = (
    ("LastInletFlushSensor", "last_inlet_flush", "last_flush_inlet"),
    ("LastAutoRefreshSensor", "last_auto_refresh", "last_auto_refresh"),
)


def _with(field, value):
    c = _coordinator()
    c.data = __import__("dataclasses").replace(c.data, **{field: value})
    return c


def test_the_sensors_report_an_aware_datetime():
    for cls, _key, field in SENSORS:
        entity = getattr(sensor, cls)(_with(field, "2026-12-28T09:30:05+00:00"), "entry1")
        assert entity.native_value == dt.datetime(2026, 12, 28, 9, 30, 5, tzinfo=UTC), cls


def test_a_naive_stored_time_is_taken_as_utc():
    for cls, _key, field in SENSORS:
        entity = getattr(sensor, cls)(_with(field, "2026-12-28T09:30:05"), "entry1")
        assert entity.native_value == dt.datetime(2026, 12, 28, 9, 30, 5, tzinfo=UTC), cls


def test_junk_or_missing_values_read_as_unknown():
    for cls, _key, field in SENSORS:
        for junk in (None, "", "not a time", "2026-99-99T00:00:00"):
            entity = getattr(sensor, cls)(_with(field, junk), "entry1")
            assert entity.native_value is None, (cls, junk)


def test_the_sensors_are_always_available_even_with_the_bus_down():
    for cls, _key, field in SENSORS:
        c = _with(field, "2026-12-28T09:30:05+00:00")
        c.data = __import__("dataclasses").replace(c.data, connected=False)
        assert getattr(sensor, cls)(c, "entry1").available is True, cls


def test_the_sensors_are_timestamp_diagnostics_with_stable_ids():
    for cls, key, _field in SENSORS:
        entity = getattr(sensor, cls)(_coordinator(), "entry1")
        assert entity._attr_device_class == sensor.SensorDeviceClass.TIMESTAMP, cls
        assert entity._attr_entity_category == sensor.EntityCategory.DIAGNOSTIC, cls
        assert entity._attr_unique_id == f"entry1_{key}", cls
        assert entity._attr_translation_key == key, cls


def test_the_sensors_are_registered_in_setup():
    import asyncio

    class Hass:
        data = {}

    class Entry:
        entry_id = "entry1"

    hass = Hass()
    hass.data = {sensor.DOMAIN: {"entry1": _coordinator()}}
    added = []
    asyncio.run(sensor.async_setup_entry(hass, Entry(), added.extend))
    names = {type(e).__name__ for e in added}
    assert {"LastInletFlushSensor", "LastAutoRefreshSensor"} <= names


def test_the_strings_name_both_sensors():
    base = os.path.join(os.path.dirname(__file__), "..", "custom_components", "rainwater_harvesting")
    for path in ("strings.json", os.path.join("translations", "en.json")):
        with open(os.path.join(base, path), encoding="utf-8") as fh:
            names = json.load(fh)["entity"]["sensor"]
        assert names["last_inlet_flush"]["name"] == "Last inlet flush", path
        assert names["last_auto_refresh"]["name"] == "Last auto refresh", path


if __name__ == "__main__":
    failures = 0
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for test in tests:
        try:
            test()
            print(f"PASS  {test.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL  {test.__name__}: {exc!r}")
        except Exception as exc:  # surface wiring errors clearly
            failures += 1
            print(f"ERROR {test.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
