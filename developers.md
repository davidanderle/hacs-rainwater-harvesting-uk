# For developers
- `traffic_decoder.py` -- standalone sniffer/decoder script, run against the raw bus stream from the command line. Useful for debugging or for capturing new frame types before wiring them into the integration.
- `custom_components/rainwater_harvesting/` -- the HACS integration itself.
- `simulate_ew11a.py` -- a fake bridge that streams synthetic bus traffic, for trying the integration without the hardware.
- `tests/` -- each file is a standalone script, e.g. `python3 tests/test_protocol.py`. `test_protocol.py` and `test_water.py` test plain Python; the others run the integration's own modules against small Home Assistant stand-ins (`ha_stubs.py`), so they don't prove that Home Assistant itself accepts the result.
- [docs/water-counters.md](docs/water-counters.md) -- what the litre counters count, and their limits.

## Standalone: sniffing from the command line

```
nc 192.168.1.46 8899 | python3 traffic_decoder.py
```

This prints a human-readable, change-filtered log of bus traffic -- handy for debugging, or for capturing an unfamiliar frame before adding a decoder for it. See the module docstring in `traffic_decoder.py` for the full frame format writeup (checksum, frame types, the JSON debug messages interleaved on the same line).

## Home Assistant integration

The EW11A only being reachable over raw TCP -- no MODBUS, nothing pollable, no request/response protocol on a schedule -- ruled out both a polling `DataUpdateCoordinator` and needing an MQTT broker in the middle. Instead, the integration opens **one persistent TCP connection**
to the EW11A for as long as it's loaded and reads continuously, exactly like the `nc` command above. That connection feeds a decoder ported from `traffic_decoder.py` (checksum validation, frame parsing, JSON handling, poll/reply pairing), which produces immutable state snapshots; an entity's state only changes when a decoded value actually differs from last time. The bus itself does roughly 100 messages/sec, but the vast majority are re-announcements of state that hasn't moved, so this filtering is what keeps Home Assistant's recorder database from filling up with identical rows.

If the connection drops (WiFi blip, EW11A reboot), it reconnects with exponential backoff (5s -> 10s -> 20s -> ... capped at 60s), starting over at 5s once a connection has delivered data. A connection that stays silent for 30s is treated as lost too, because a bridge that loses power doesn't close its connection. An outage is logged as one warning; the retries are only logged at debug level. After a drop all live values are unknown until the bus reports them again.

> [!Note]
> the EW11A accepts at least two simultaneous TCP connections in this mode, so you can run `nc` (or `traffic_decoder.py`) alongside the integration to watch the bus while it runs.

### Entities

| Entity | Platform | Notes |
|---|---|---|
| Attic tank level | sensor | 0-100%, from the `2053` reply |
| Mode | sensor | Decoded from `{"tanklevels":{"state": ...}}` |
| Display | sensor | Screen shown on the control unit (`mains_only`, `normal`, `holiday`, `refresh`), from the `(display)` log lines. **Latched** |
| Last action | sensor | Last announced action (`fill_from_mains`, `fill_from_rainwater`, `holiday_drain_tank`, `refresh_tank`, `flush_inlet`, ...). **Latched** |
| Last inlet flush / Last auto refresh | sensor | Diagnostic timestamps of the last `Flush inlet` / `Auto refresh` announcement (UTC, shown in local time). Every announcement is recorded, including repeats. **Latched** |
| Unknown messages | sensor | Diagnostic; counts frames, JSON or text lines no decoder recognises. `last_message` holds the latest and `context` the raw bus lines (up to 12, oldest first) that came just before it; the same lines are appended to the warning in the log |
| Rainwater refill count / Mains refill count | sensor | Diagnostic counters (`r` / `m` in the tank-levels JSON): how many times a rainwater / mains refill has been triggered. `total_increasing`; restart from 0 when the unit is re-commissioned |
| Commissioning drain/mains/rainwater | sensor | Diagnostic, disabled by default. Sent by the unit once, at power-up / commissioning. **Latched** |
| Bus connection | binary_sensor | Connectivity; the one entity that stays available even when the bus is down |
| Drop / No rainwater / Tap / Holiday / Recycle / Engineering mode LED | binary_sensor | From the `1053` push frame |
| Rain filling / Mains filling LED | binary_sensor | Low byte of the `1053` frame (`0x01` / `0x02`). Lit while the tank is being filled from rainwater / the mains (confirmed on the unit during real refills) |
| Rainwater saved | sensor | Litres, net: rain filled minus rain drained. Can go down; see [Water counters](docs/water-counters.md) |
| Rainwater filled / Mains water filled | sensor | Litres delivered into the tank by each source (always increasing) |
| Rainwater drained | sensor | Diagnostic: litres drained back out in holiday/refresh cycles |
| Drop / Tap / Holiday / Recycle button | binary_sensor | From the `4033` reply |

**Latched values.** The unit sends its commissioning data only once (at power-up) and its display/action lines only when something happens, and never repeats them. So *Display*, *Last action* and the three *Commissioning* sensors keep their **last known value**: it is saved to `.storage` within seconds of changing and restored when Home Assistant restarts, and these sensors stay available while the bus is down instead of flipping to unavailable. They read *unknown* only if the unit has never sent the value since the integration started saving it (power-cycle the unit once to make it send the commissioning data again). They have their own store, separate from the water totals; both are deleted when the integration entry is deleted. Everything else (level, mode, `r`, `m`, LEDs, buttons) is live and goes unavailable while the bus is down.

### Extending it
- New frame type or JSON message: add a decode function in `protocol.py` and a case in `BusFrameDecoder`, following the existing ones -- it's plain, dependency-free Python with its own test file (`tests/test_protocol.py`), so new decoding logic can be validated against captured frames without touching Home Assistant at all.
- New confirmed meaning for `r`/`m` or an unmapped `state` code: update the tables/docstrings at the top of `protocol.py`. A new mode, display or action name also needs a translated state in `strings.json` and `translations/en.json` (keep the two identical).

## Known unknowns

Carried over from the original sniffing notes:

- Exactly what `r` / `m` count. Two weeks of real use show they are counters of how many times a rainwater / mains refill was triggered, and the commissioning steps count too (a run ends at `r=1,m=2`, and both start again from 0 on re-commissioning). During commissioning `m` was already 1 before any mains-filling light had come on, so they may count more than refills. They are not derived from the stored commissioning values (two runs with different values followed the identical path). Two checks need no code, only Home Assistant's history: (1) over any period, does the change in each counter equal the number of times the matching *Rain filling* / *Mains filling* LED switched on? (2) *Rainwater filled* (or *Mains water filled*) litres divided by the change in its counter is the average litres per refill: roughly constant means the unit refills in fixed steps; widely varying means it counts triggers that don't all complete.
- The second byte of the `2053` tank-level payload (`tank_level_unknown_byte`): meaning unknown, exposed as a sensor attribute in case a pattern emerges.
- LED bits `0x40` and `0x80` in the high byte of the `1053` frame. Seen only during commissioning, identically in every run: `0xC000` from the start of the drain, `0x4001` from "Level sensor auto commission" (rain filling), `0x4002` from "Auto commission - mains fill", then `0x0100` (Drop LED) at completion. Left **unmapped on purpose**: the warning is the instrument for settling it. Two readings fit all the data: independent flags (`0x40` = commissioning in progress, `0x80` = draining) or `0x40` = "filling" with `0xC0` a 2-bit drain code. They differ on two things you'll see anyway: a normal top-up (flags reading: no `0x40`) and a holiday/refresh drain outside commissioning (flags reading: `0x80` alone). If `0x80` turns out to be "draining" it is a direct, immediate signal that could replace the unconfirmed `DRAIN_MODES` state codes in the water accounting.
- The `commisiondata` values (`drain`, `mains`, `rainwater`). Observed runs: `0 / 73 / 100`, `0 / 228 / 105`, `0 / 243 / 105`. `drain` was always 0 although the drain took ~4 minutes, so it is not a timed drain. In the last run the 10% rainwater step (59% to 69%) took exactly 21 s and `rainwater` was 105 (5.0 per second); the mains step does not fit the same unit (10% took 154 s for 243). `rainwater` is stable across runs while `mains` varies about 3x, so `mains` looks sensitive to supply conditions. Unconfirmed; more runs with full level lines are needed. Since `r`/`m` are counts, these values are a different kind of quantity. One idea to test: they are the unit's own time-outs for supervising a refill (the manual lists a "slow fill" commissioning time-out). Cutting the rainwater supply for one refill and timing how long the unit takes to light *No rainwater* / fall back to the mains would give a direct number to compare with `rainwater`.
- Which operating states are *drains* (`DRAIN_MODES = {3, 5}` in `water.py`, from the original state naming): not independently confirmed. After a holiday or refresh drain, **Rainwater drained** should rise by about one tank; if it doesn't, the state codes need adjusting.
- The `30xx` device: polled regularly (`<30123c`), never replies on this installation. Not implemented as an entity since there's nothing to show. **Seen once doing something else, see the next item.**
- `Flush inlet`, `Auto refresh` and the frame `<30153b`. **`Flush inlet`** was seen twice while the house was empty, the first time about 32 h after the last refill; the Rain filling LED came on during that refill and the Recycle LED stayed off. The frame `<30153b` followed it both times: type `30`, code `15`, no payload, checksum OK. The second capture shows a completed poll/reply cycle (`<20123d` / `<2053...`, `<30123c`, `<40123b` / `<4033...`) before `Flush inlet`, so the frame is not the reply to the never-answered `<30123c` poll. It is a **command from the controller**, and is recognised by exact value only (`KNOWN_COMMAND_FRAMES`); any other type-30 frame is still flagged, and the frame does not consume a pending poll. **`Auto refresh`** was seen once on an otherwise idle bus (level steady at 77 %, Drop LED only) with **no** `<30153b`, so it is a different routine from `Flush inlet`. It is probably the manufacturer's documented automatic refresh after 72 h (3 days) of inactivity, whose panel lists a *Flush through* light (presumably the Recycle light); `Flush inlet` at under 32 h with that light off does not fit that description. Both are recorded as actions (`flush_inlet`, `auto_refresh`) using the unit's own wording only; what they physically do, and what triggers them, is unconfirmed. Each announcement is stamped with the time and exposed as *Last inlet flush* / *Last auto refresh*; a repeat is always recorded. To capture around the next one, from Home Assistant's history: the tank level (did it fall before it rose?), *Mode* and its `mode_code` (a state code not in `STATE_NAMES` shows as `unknown_N`), *Display*, *Last action*, the Rain/Mains filling LEDs (on and off times), *Rainwater refill count* and *Mains refill count* (did `r` or `m` move?), and the water counters (*Rainwater filled* and *Rainwater drained* deltas). The last ones matter most: if either routine drains the tank in a state outside `DRAIN_MODES`, the water counters would over-count.