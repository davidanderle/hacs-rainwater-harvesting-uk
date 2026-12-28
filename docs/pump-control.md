# Cycling the pump with Home Assistant

This is optional: the integration works without it.

## Why
The submersible pump is designed to be powered all the time. It has a pressure switch, and starts by itself when the Rain Director opens its rainwater valve and the pressure in the pipe drops.

The downside is that any other pressure drop starts it too. A minor leak in the Rain Director's valve, a pipe joint, the pump's non-return valve or its pressure switch makes the pump **hunt**: it keeps turning on for a moment to restore the pressure, which causes excessive wear and corrosion.

If yours hunts, you can power the pump only while the Rain Director is filling the attic tank from rainwater. A leak can then no longer start it between fills.

## Hardware
- A remote-controllable 16A relay, like the [Sonoff MINI-ZB1GSP](https://sonoff.tech/en-uk/products/sonoff-mini-one-pm-zigbee-smart-switch-mini-zb1gsp).
- An RC snubber, like the [Shelly RC snubber](https://www.shelly.com/products/rc-snubber). **The pump is an inductive load.**

Fit the relay where it has good radio coverage. In my case that is the electrical junction box inside the house that feeds the underground tank.

If the relay has a power-on setting, set it to **on**, so that the pump works as designed after a power cut even if Home Assistant doesn't come back.

## Automation
Replace the two entity IDs with your own: the Rain Director's *Rain filling LED*, and your relay.

```yaml
alias: Rainwater harvesting control pump
description: Power the pump only while the attic tank is filled from rainwater
triggers:
  - trigger: state
    entity_id: binary_sensor.rain_director_rain_filling_led
    to: null
  # Apply the right state again when the relay comes back online.
  - trigger: state
    entity_id: switch.rainwater_pump_relay
    from:
      - unavailable
      - unknown
  - trigger: homeassistant
    event: start
actions:
  # Lost sight of the Rain Director: allow it two minutes to come back.
  - if:
      - condition: template
        value_template: >-
          {{ states('binary_sensor.rain_director_rain_filling_led') not in ['on', 'off'] }}
    then:
      - delay: "00:02:00"
  - if:
      - condition: state
        entity_id: binary_sensor.rain_director_rain_filling_led
        state: "off"
    then:
      - action: switch.turn_off
        target:
          entity_id: switch.rainwater_pump_relay
    else:
      - action: switch.turn_on
        target:
          entity_id: switch.rainwater_pump_relay
mode: restart
```

| Rain filling LED | Pump |
|---|---|
| On | Powered |
| Off | Not powered |
| Unavailable or unknown for 2 minutes | Powered, as it was designed to be |

The last row is the fail-safe: if the bridge or its WiFi goes down, the system works as it did before you added the relay. It needs Home Assistant and the relay to be running. If Home Assistant itself stops, the relay stays as it was, and if that is off the pump can't deliver rainwater until you switch it on.

When it gets power, the pump runs for 10 s by default to build up pressure, and keeps running for as long as the rainwater valve is open.
