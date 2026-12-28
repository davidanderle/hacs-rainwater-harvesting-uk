# Water counters
The integration turns changes in the tank level into litres (using the tank volume you configured: 1% = 1 L for 100 L) and attributes them with the unit's own filling lights. Four sensors, all kept across restarts and reloads in their own store (`.storage/rainwater_harvesting.<entry id>.water`):

| Sensor | Meaning |
|---|---|
| **Rainwater filled** | Litres pushed into the tank while the *Rain filling* light is on. Only increases. |
| **Mains water filled** | Litres pushed into the tank while the *Mains filling* light is on. Only increases. |
| **Rainwater drained** | Litres the unit emptied back out in a holiday or refresh drain. Only increases. Diagnostic. |
| **Rainwater saved** | *Rainwater filled* minus *Rainwater drained*. |

*Rainwater saved* is the rainwater delivered into the tank, i.e. mains water that did not have to be used. A refresh or holiday cycle drains the tank and later pushes fresh rainwater back in, and that refill is not a saving, so the drain is subtracted and the refill adds it back: a full cycle nets to about zero. Because it can go down, it is a `total` sensor (not `total_increasing`, which Home Assistant would read as a meter reset). Use it with the Energy dashboard or `utility_meter` for daily/monthly figures.

What is counted: only level changes in normal operation. Commissioning (states 9, 15) and engineering mode (13) are ignored entirely; falls in normal use are the house drawing water and are never counted; if both filling lights are on at once the source is ambiguous and the rise is skipped. After a bus reconnect the first level reading only sets a new baseline, so a reconnect can never look like a fill. Counting resumes once the unit has reported its mode again, which takes a few seconds.

Limits, all small: the level moves in 1% steps; water drawn by the house *during* a fill hides part of that fill (only the net rise is visible); the unit reports its mode about every 7 s, so the first/last few percent of a drain can be missed; and a drain is assumed to be rainwater, so if mains backup water was in the tank at the time *Rainwater saved* dips slightly too low. Deliberately **not** done: attributing consumption to a source, which would need a model of what is mixed in the tank and would often be wrong.

Changing the tank volume only affects water counted from then on; totals already recorded are not rewritten.
