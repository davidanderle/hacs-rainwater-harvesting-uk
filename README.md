[![hassfest](https://github.com/davidanderle/hacs-rainwater-harvesting-uk/actions/workflows/hassfest.yml/badge.svg)](https://github.com/davidanderle/hacs-rainwater-harvesting-uk/actions/workflows/hassfest.yml)
[![Tests](https://github.com/davidanderle/hacs-rainwater-harvesting-uk/actions/workflows/tests.yml/badge.svg)](https://github.com/davidanderle/hacs-rainwater-harvesting-uk/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

# RainWater Harvesting LTD Rain Director — Home Assistant Integration
A Home Assistant Marketplace (formerly HACS) integration for the [Rain Director](https://www.rainwaterharvesting.co.uk/product/rain-director/)
control unit, built on top of a fully reverse-engineered RS485 protocol for system health monitoring purposes.

## 1. Disclaimer
This project is an independent Home Assistant integration and is not affiliated with, endorsed by, or sponsored by RainWater Harvesting LTD. RainWater Harvesting LTD and the RainWater Harvesting LTD logo are trademarks of their respective owners.

## 2. Purpose
This integration exposes **read only** entities that allow you to reconstruct the Rain Director's front LED panel ("display"), and monitor the **attic tank's water level** and **run mode** in real time:
![Rain Director as a Home Assistant card](resources/rain_director_as_ha_card.png)

| Entities | What they show |
|---|---|
| Attic tank level | Water level in % |
| Mode, Display, Last action | What the Rain Director is doing |
| Drop, No rainwater, Tap, Holiday, Recycle, Engineering mode, Rain filling and Mains filling LEDs | The lights on the front panel |
| Drop, Tap, Holiday and Recycle buttons | Whether a front panel button is pressed |
| Rainwater saved | How many litres of **freshwater you've saved** ([how it's counted](docs/water-counters.md)) |
| Rainwater filled, Mains water filled | Litres delivered into the attic tank from each source |
| Bus connection | Whether the integration is receiving data |

A few more diagnostic entities are described in the [developer notes](developers.md#entities).

If your pump **hunts** (keeps turning on for a moment between fills), you can also use these entities to power it only when it's needed: see [Cycling the pump](docs/pump-control.md).

## 3. Hardware setup
An [Elfin EW11/EW11A](http://www.hi-flying.com/elfin-ew10-elfin-ew11) RS485-to-WiFi bridge is connected to the Rain Director's RS485 bus (valve controller ↔ LED/button controller ↔ attic tank level sensor) with a custom RJ45 harness, configured in TCP-server mode. This setup exposes the bus as a raw TCP stream: anything that opens a TCP connection to it sees every message on the wire, unencrypted.

### 3.1. Wiring
| EW11[A] Pin | Rain Director Pin | Colour | Signal | Function                  |
|-------------|-------------------|--------|--------|---------------------------|
| 1           |-                  |        |-       |                           |
| 2           |-                  |        |-       |                           |
| 3           |-                  |        |-       |                           |
| 4           |                   | W-Brown|R       | Optional EW11[A] reset<sup>1</sup> |
| 5           | 3                 | Blue   |A+      | RS485 A+ line             |
| 6           | 6                 | W-Blue |B-      | RS485 B- line             |
| 7           | 7                 | Orange |12V     | Power supply              |
| 8           | 4                 | Brown  |0V      | Ground                    |
> <sup>1</sup> The EW11[A]'s reset pin can optionally be wired to `pin 5` on the rain director's connection through a N/O pushbutton

> Colour coding is optional, but the RS485 line should be kept as a twisted pair

#### 3.1.1. Rain Director connector
<table>
<tr>
<td>

| Pin | Signal | Function     |
|-----|--------|--------------|
| 1   |        |              |
| 2   |        |              |
| 3   | A+     | RS485 A+ line|
| 4   | 0V     | Ground       |
| 5   | 0V     | Ground       |
| 6   | B-     | RS485 B- line|
| 7   | 12V    | Power supply |
| 8   | 12V    | Power supply |

</td>
<td>
<img src="resources/rain_director_pinout.jpg" alt="Rain director pinout" width="362">
</td>
</tr>
</table>

#### 3.1.2. EW11[A] connector
<table>
<tr>
<td>

| Pin | Signal | Function     |
|-----|--------|--------------|
| 1   |        |              |
| 2   |        |              |
| 3   |        |              |
| 4   | Reload | Reset        |
| 5   | A+     | RS485 A+ line|
| 6   | B-     | RS485 B- line|
| 7   | VCC    | Power supply |
| 8   | GND    | Ground       |

</td>
<td>
<img src="resources/ew11_pinout.jpg" alt="EW11A pinout" width="362">
</td>
</tr>
</table>

### 3.2. EW11/EW11A setup
1. Power up the device by plugging it into the `Rain Director`, and connect to its advertised WiFi AP, likely named `EW11_<PARTIAL_MAC_ADDRESS>`
2. Go to 10.10.100.254 and log in with username: `admin`, password: `admin` credentials
3. Under `System settings` > `WAN settings`, set up the network properties, something like
    ```
    DHCP: off
    WAN IP: 192.168.1.26
    Subnet mask: 255.255.255.0
    Gateway: 192.168.1.1
    DNS: 192.168.1.1
    ```
4. Under `System settings` > `WiFi settings`, set `WiFi mode` to `STA`, and set your home WiFi's `SSID` + `Password` to connect to. 
5. Press submit
6. Now to set up the RS485 sniffing, go `Serial port settings` > `Basic settings`, and set `9600 8N1` with `flow control disabled`
7. In the communication settings, check that the bridge is a `TCP server` on port `8899`, which is the factory default
8. Change the default `admin` password: anyone on your network can otherwise change these settings
9. Press submit, and **power cycle**

## 4. Installation
Requires Home Assistant 2026.3 or newer.

1. Add `https://github.com/davidanderle/hacs-rainwater-harvesting-uk` as a custom repository:
    - Home Assistant 2026.11 or newer: `Settings` > `Marketplace` > `Add from link`. This needs a connected GitHub account.
    - Older versions, with HACS: `HACS` > three-dot menu > `Custom repositories`, category **Integration**.
2. Install **RainWater Harvesting**, and restart Home Assistant.
3. Go to `Settings` > `Devices & services` > `Add integration`, and search for "RainWater Harvesting".
4. Enter the EW11[A]'s IP address and port (default `8899`), and your attic tank's volume in litres (default `100`). The setup connects to the bridge and waits a few seconds for bus traffic to confirm that it's the right port.

To change any of these later (e.g. after replacing the EW11[A]), go to `Settings` > `Devices & services` > `RainWater Harvesting`, and select `Reconfigure` from the entry's three-dot menu. Entities, history and water totals are kept.

## License
MIT - see [LICENSE](LICENSE).