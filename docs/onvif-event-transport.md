# ONVIF event transport

Turn on **Enable ONVIF detection events** in the camera’s integration options, then choose an **ONVIF event transport**.

| Mode | How it works |
| --- | --- |
| **Auto** | Starts PullPoint when the camera supports it and tries webhooks when Home Assistant has a usable HTTP URL. Home Assistant pauses polling once the camera delivers a webhook. PullPoint can resume if the webhook fails and polling is available. |
| **Webhooks** | The camera pushes events to Home Assistant. Use this when the camera works reliably with webhooks and can reach Home Assistant over HTTP. |
| **PullPoint** | Home Assistant polls the camera for events. Use this when the camera cannot reach Home Assistant or when it works better with polling alone. |

Set the local Home Assistant URL under **Settings → System → Network** for webhooks. Use an HTTP address and port reachable from the camera. For Docker bridge networking, use the Docker host’s LAN address and the published Home Assistant port. You can keep an HTTPS external URL.

Open **ONVIF connection** to see the selected mode, active transport, last response, and any webhook URL issue. If it says **Awaiting camera response**, trigger a detection and check [the event stream](../README.md#onvif-detection-events). An idle camera may take longer to confirm a connection.

## Automation examples

The examples use `binary_sensor.guest_room_person_detection`. Replace it with your camera’s detection entity.

### Keep a brief detection on for longer

This template binary sensor catches even a brief **On** pulse and waits for 10 continuous seconds of **Off** before clearing. Each new detection cancels the pending clear. Use the helper as the trigger for automations that should treat one visit as a single detection.

Add this to `configuration.yaml`, or create a **Template → Binary sensor** helper under **Settings → Devices & services → Helpers**. In the UI, enter the same **State** and **Availability** templates and set **Delay off** to 10 seconds under **Additional options**. [Template binary sensor documentation](https://www.home-assistant.io/integrations/template/#binary-sensor)

```yaml
template:
  - binary_sensor:
      - name: Guest Room Person Detection Filtered
        unique_id: guest_room_person_detection_filtered
        device_class: motion
        state: "{{ is_state('binary_sensor.guest_room_person_detection', 'on') }}"
        availability: "{{ has_value('binary_sensor.guest_room_person_detection') }}"
        delay_off:
          seconds: 10
```

### Turn a light on immediately and delay turning it off

This automation uses the camera’s sensor directly. Even a brief **On** pulse turns on the light. The light turns off only after the sensor stays **Off** for 10 seconds. Replace `light.guest_room` with your light entity. A pending `for:` timer resets when Home Assistant restarts or automations reload. [State trigger documentation](https://www.home-assistant.io/triggers/state/)

```yaml
alias: Guest Room light on person detection
triggers:
  - trigger: state
    entity_id: binary_sensor.guest_room_person_detection
    to: "on"
    id: detected
  - trigger: state
    entity_id: binary_sensor.guest_room_person_detection
    to: "off"
    for: "00:00:10"
    id: cleared
actions:
  - if:
      - condition: trigger
        id: detected
    then:
      - action: light.turn_on
        target:
          entity_id: light.guest_room
    else:
      - action: light.turn_off
        target:
          entity_id: light.guest_room
```
