import asyncio
import re
import time

from homeassistant.core import HomeAssistant, callback
from homeassistant.components.ffmpeg import DATA_FFMPEG
from homeassistant.const import EntityCategory, STATE_UNAVAILABLE

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)

from homeassistant.components.ffmpeg import (
    FFmpegManager,
    get_ffmpeg_manager,
)

from homeassistant.const import (
    STATE_ON,
    STATE_OFF,
    CONF_IP_ADDRESS,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.enum import try_parse_enum
from .const import (
    CONF_ONVIF_TRANSPORT,
    DOMAIN,
    LOGGER,
    ENABLE_SOUND_DETECTION,
    DOORBELL_UDP_DISCOVERED,
    DOORBELL_UDP_PORT,
    SOUND_DETECTION_PEAK,
    SOUND_DETECTION_DURATION,
    SOUND_DETECTION_RESET,
    SIGNAL_ONVIF_EVENTS,
    ONVIF_TRANSPORT_AUTO,
)
from .utils import build_device_info, getStreamSource, redactStreamSource
from .tapo.entities import TapoBinarySensorEntity

import haffmpeg.sensor as ffmpeg_sensor


class TapoUdpBinarySensor(TapoBinarySensorEntity):
    """Binary sensor that pulses on UDP packet receipt."""

    def __init__(self, entry: dict, hass: HomeAssistant, config_entry):
        super().__init__(
            "Doorbell",
            entry,
            hass,
            config_entry,
            icon="mdi:doorbell",
            device_class=BinarySensorDeviceClass.SOUND,
        )
        self._attr_is_on = False
        self._attr_state = STATE_OFF

    def turn_on(self):
        self._attr_is_on = True
        self._attr_state = STATE_ON
        self.async_write_ha_state()

    def turn_off(self):
        self._attr_is_on = False
        self._attr_state = STATE_OFF
        self.async_write_ha_state()


DOORBELL_UDP_COOLDOWN_SECONDS = 2


class TapoUdpMonitor:
    """Background UDP listener for Tapo device broadcasts."""

    def __init__(
        self,
        hass: HomeAssistant,
        device_ip: str | None,
        entry: dict,
        config_entry: ConfigEntry,
        async_add_entities,
        sensor_precreated: bool,
    ):
        self._hass = hass
        self._device_ip = device_ip.strip() if isinstance(device_ip, str) else None
        self._entry = entry
        self._config_entry = config_entry
        self._async_add_entities = async_add_entities
        self._transport: asyncio.DatagramTransport | None = None
        self._binary_sensor: TapoUdpBinarySensor | None = None
        self._turn_off_task: asyncio.Task | None = None
        self._last_datagram_time: float | None = None
        self._sensor_marked_seen = bool(
            self._config_entry.data.get(DOORBELL_UDP_DISCOVERED)
        )
        if sensor_precreated:
            self._hass.async_create_task(
                self.async_ensure_sensor_created(reason="precreate on startup")
            )

    def handle_datagram(self):
        """Schedule handling of an incoming UDP packet."""
        now = time.monotonic()
        if (
            self._last_datagram_time is not None
            and now - self._last_datagram_time < DOORBELL_UDP_COOLDOWN_SECONDS
        ):
            return
        self._last_datagram_time = now
        self._hass.async_create_task(self._async_handle_datagram())

    async def _async_handle_datagram(self):
        """Create the sensor on first packet and pulse it on subsequent packets."""
        await self.async_ensure_sensor_created(reason="incoming UDP packet")

        if self._turn_off_task:
            self._turn_off_task.cancel()
            self._turn_off_task = None

        self._binary_sensor.turn_on()
        self._turn_off_task = self._hass.async_create_task(self._async_turn_off())

    async def _async_turn_off(self):
        try:
            await asyncio.sleep(DOORBELL_UDP_COOLDOWN_SECONDS)
            if self._binary_sensor is not None:
                self._binary_sensor.turn_off()
        except asyncio.CancelledError:
            return
        finally:
            self._turn_off_task = None

    async def async_ensure_sensor_created(self, reason: str | None = None):
        if self._binary_sensor is None:
            LOGGER.debug(
                "Creating doorbell UDP binary sensor (%s)",
                reason or "no reason provided",
            )
            self._binary_sensor = TapoUdpBinarySensor(
                self._entry, self._hass, self._config_entry
            )
            self._async_add_entities([self._binary_sensor])
            await self._async_mark_sensor_seen()

    async def _async_mark_sensor_seen(self):
        if self._sensor_marked_seen:
            return

        self._sensor_marked_seen = True
        new_data = {**self._config_entry.data, DOORBELL_UDP_DISCOVERED: True}
        self._hass.config_entries.async_update_entry(self._config_entry, data=new_data)

    async def async_start(self):
        """Start listening on DOORBELL_UDP_PORT for broadcasts."""
        if not self._device_ip:
            LOGGER.warning(
                "TapoUdpMonitor requires a configured device IP; "
                "UDP doorbell pulses will be disabled."
            )
            return

        loop = asyncio.get_running_loop()

        try:
            self._transport, _ = await loop.create_datagram_endpoint(
                lambda: _TapoUdpProtocol(self, self._device_ip),
                local_addr=("0.0.0.0", DOORBELL_UDP_PORT),
                allow_broadcast=True,
                reuse_port=True,
            )

            LOGGER.debug(
                "TapoUdpMonitor started on UDP port %s for device IP %s",
                DOORBELL_UDP_PORT,
                self._device_ip,
            )
        except OSError as err:
            LOGGER.warning(
                "TapoUdpMonitor could not bind UDP port %s (already in use?): %s. "
                "UDP doorbell pulses will be disabled.",
                DOORBELL_UDP_PORT,
                err,
            )

    async def async_stop(self):
        """Stop listening."""
        if self._turn_off_task:
            self._turn_off_task.cancel()
            self._turn_off_task = None

        self._last_datagram_time = None

        if self._transport is not None:
            self._transport.close()
            self._transport = None
            LOGGER.debug("TapoUdpMonitor stopped")


class _TapoUdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, monitor: TapoUdpMonitor, device_ip: str | None):
        super().__init__()
        self._monitor = monitor
        self._device_ip = device_ip

    def datagram_received(self, data: bytes, addr):
        ip, _port = addr
        # Ignore empty datagrams and only react to packets from the configured device.
        if data and self._device_ip and ip == self._device_ip:
            self._monitor.handle_datagram()


async def async_setup_entry(hass, config_entry, async_add_entities):
    LOGGER.debug("Setting up binary sensor for motion.")
    entry = hass.data[DOMAIN][config_entry.entry_id]
    model = entry.get("camData", {}).get("basic_info", {}).get("device_model")
    device_type = entry.get("camData", {}).get("basic_info", {}).get("device_type")
    is_doorbell_model = (
        isinstance(model, str) and model.upper().startswith("D")
    ) or device_type == "SMART.TAPODOORBELL"

    # Check child devices for doorbell models or types
    has_doorbell_child = False
    for child in entry.get("childDevices", []):
        if not isinstance(child, dict):
            continue
        child_model = child.get("camData", {}).get("basic_info", {}).get("device_model")
        child_type = child.get("camData", {}).get("basic_info", {}).get("device_type")
        if (
            isinstance(child_model, str) and child_model.upper().startswith("D")
        ) or child_type == "SMART.TAPODOORBELL":
            has_doorbell_child = True
            break
    is_child_device = bool(entry.get("isChild"))
    device_ip = config_entry.data.get(CONF_IP_ADDRESS)

    if entry["onvifMotionEnabled"] and not (entry["isChild"] or entry["isParent"]):
        async_setup_motion_sensors(hass, config_entry, entry, async_add_entities)
        async_add_entities([TapoOnvifConnectionSensor(entry, config_entry.entry_id)])

    binarySensors = []

    if config_entry.data.get(ENABLE_SOUND_DETECTION):
        LOGGER.debug("Adding TapoNoiseBinarySensor...")
        binarySensors.append(TapoNoiseBinarySensor(entry, hass, config_entry))

    if binarySensors:
        async_add_entities(binarySensors)

    if (is_doorbell_model or has_doorbell_child) and not is_child_device:
        precreate_udp_sensor = bool(config_entry.data.get(DOORBELL_UDP_DISCOVERED))

        udp_monitor = TapoUdpMonitor(
            hass,
            config_entry.data.get(CONF_IP_ADDRESS),
            entry,
            config_entry,
            async_add_entities,
            precreate_udp_sensor,
        )
        await udp_monitor.async_start()
        hass.data[DOMAIN][config_entry.entry_id]["udp_monitor"] = udp_monitor
    else:
        LOGGER.debug(
            "Skipping doorbell UDP binary sensor setup; model=%s, is_child=%s, Parent IP=%s",
            model,
            is_child_device,
            device_ip,
        )

    return True


class TapoNoiseBinarySensor(TapoBinarySensorEntity):
    def __init__(self, entry: dict, hass: HomeAssistant, config_entry):
        LOGGER.debug("TapoNoiseBinarySensor - init - start")
        TapoBinarySensorEntity.__init__(
            self,
            "Noise",
            entry,
            hass,
            config_entry,
            None,
            BinarySensorDeviceClass.SOUND,
        )

        self._hass = hass
        self._config_entry = config_entry
        self._is_noise_sensor = True
        self._ffmpeg = hass.data[DATA_FFMPEG]
        self._enable_sound_detection = config_entry.data.get(ENABLE_SOUND_DETECTION)
        self._sound_detection_peak = config_entry.data.get(SOUND_DETECTION_PEAK)
        self._sound_detection_duration = config_entry.data.get(SOUND_DETECTION_DURATION)
        self._sound_detection_reset = config_entry.data.get(SOUND_DETECTION_RESET)
        self.latestCamData = entry["camData"]

        manager = get_ffmpeg_manager(hass)

        self._noiseSensor = ffmpeg_sensor.SensorNoise(
            manager.binary, self._noiseCallback
        )
        self._noiseSensor.set_options(
            time_duration=int(self._sound_detection_duration),
            time_reset=int(self._sound_detection_reset),
            peak=int(self._sound_detection_peak),
        )

        self._attr_state = STATE_UNAVAILABLE

        LOGGER.debug("TapoNoiseBinarySensor - init - end")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # ffmpeg runs as a separate process; without closing it here it outlives HA.
        self.async_on_remove(
            self._hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_stop_noise_detection
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        await self._async_stop_noise_detection()
        await super().async_will_remove_from_hass()

    async def _async_stop_noise_detection(self, _event=None) -> None:
        LOGGER.debug("stopNoiseDetection")
        await self._noiseSensor.close()

    async def startNoiseDetection(self):
        LOGGER.debug("startNoiseDetection")
        self._hass.data[DOMAIN][self._config_entry.entry_id][
            "noiseSensorStarted"
        ] = True
        stream_source = getStreamSource(self._config_entry, "stream2")
        LOGGER.debug(redactStreamSource(stream_source))
        LOGGER.debug(
            str(self._sound_detection_duration)
            + ","
            + str(self._sound_detection_reset)
            + ","
            + str(self._sound_detection_peak),
        )
        await self._noiseSensor.open_sensor(
            input_source=stream_source,
            extra_cmd="-nostats",
        )

    @callback
    def _noiseCallback(self, noiseDetected):
        LOGGER.debug("_noiseCallback")
        LOGGER.debug(noiseDetected)
        if not self.latestCamData or self.latestCamData["privacy_mode"] == "on":
            self._attr_state = STATE_UNAVAILABLE
        else:
            self._attr_state = "on" if noiseDetected else "off"
        self.async_write_ha_state()

    def updateTapo(self, camData):
        self.latestCamData = camData
        if not self.latestCamData or self.latestCamData["privacy_mode"] == "on":
            self._attr_state = STATE_UNAVAILABLE


@callback
def async_setup_motion_sensors(hass, config_entry, entry, async_add_entities):
    """Restore known sensors and add advertised or observed detections."""
    signal = SIGNAL_ONVIF_EVENTS.format(config_entry.entry_id)
    registry = er.async_get(hass)
    prefix = f"{config_entry.unique_id}_"
    added_uids = set()
    bound_uids = set()
    advertised = {}
    checked_fields = set()
    registered_sensors = []
    restored = []
    for registered in er.async_entries_for_config_entry(
        registry, config_entry.entry_id
    ):
        if (
            registered.domain != "binary_sensor"
            or registered.platform != DOMAIN
            or not registered.unique_id.startswith(prefix)
        ):
            continue
        registered_sensors.append(registered)
        sensor = TapoMotionSensor(
            registered.unique_id, entry, signal, registered=registered
        )
        added_uids.add(registered.unique_id)
        if sensor.advertised:
            advertised[sensor.topic_field] = sensor
            if sensor.event_uid:
                bound_uids.add(sensor.event_uid)
        restored.append(sensor)
    if restored:
        async_add_entities(restored)

    @callback
    def async_check_entities():
        if not (events := entry["events"]):
            return
        new_entities = []
        for field_key, template in events.advertised_fields.items():
            if field_key in checked_fields:
                continue
            checked_fields.add(field_key)
            if field_key in advertised or any(
                _registered_onvif_field(registered, prefix, field_key, template.name)
                or events.event_fields.get(registered.unique_id) == field_key
                for registered in registered_sensors
            ):
                continue
            sensor = TapoMotionSensor(
                template.uid,
                entry,
                signal,
                event=template,
                topic_field=field_key,
                advertised=True,
            )
            advertised[field_key] = sensor
            added_uids.add(template.uid)
            new_entities.append(sensor)

        for event in events.get_platform("binary_sensor"):
            if event.uid in added_uids or event.uid in bound_uids:
                continue
            field_key = events.event_fields.get(event.uid)
            if (sensor := advertised.get(field_key)) and sensor.event_uid is None:
                sensor.async_bind_event(registry, event.uid)
                bound_uids.add(event.uid)
                continue
            added_uids.add(event.uid)
            new_entities.append(
                TapoMotionSensor(
                    event.uid, entry, signal, event=event, topic_field=field_key
                )
            )
        if new_entities:
            async_add_entities(new_entities)

    config_entry.async_on_unload(
        async_dispatcher_connect(hass, signal, async_check_entities)
    )
    async_check_entities()


def _registered_onvif_field(registered, prefix, field_key, name):
    """Recognize sensors created before the camera's advertised fields were stored."""
    topic, field = field_key
    capabilities = registered.capabilities or {}
    if "onvif_topic" in capabilities:
        return (
            capabilities["onvif_topic"],
            capabilities.get("onvif_field"),
        ) == field_key

    uid = registered.unique_id.removeprefix(prefix)
    same_topic = re.match(rf"{re.escape(topic)}[/.]*_", uid)
    if same_topic and uid.endswith(f"_{field}"):
        return True
    if same_topic or uid.startswith("onvif_"):
        original_name = registered.original_name or ""
        return original_name == name or original_name.endswith(f" {name}")
    return False


class TapoMotionSensor(BinarySensorEntity):
    """A binary sensor backed by the latest ONVIF state."""

    _attr_should_poll = False
    _attr_capability_attributes = None

    def __init__(
        self,
        uid,
        entry,
        signal,
        *,
        event=None,
        registered=None,
        topic_field=None,
        advertised=False,
    ):
        self._attr_unique_id = uid
        self._entry = entry
        self._signal = signal
        self._attr_device_info = build_device_info(entry["camData"]["basic_info"])
        if registered is not None:
            self._attr_capability_attributes = registered.capabilities
            self._attr_name = registered.original_name
            self._attr_device_class = try_parse_enum(
                BinarySensorDeviceClass, registered.original_device_class
            )
            self._attr_entity_category = registered.entity_category
        else:
            self._attr_name = f"{entry['name']} {event.name}"
            self._attr_device_class = try_parse_enum(
                BinarySensorDeviceClass, event.device_class
            )
            self._attr_entity_category = event.entity_category
            self._attr_entity_registry_enabled_default = event.entity_enabled
            if topic_field:
                self._attr_capability_attributes = {
                    "onvif_topic": topic_field[0],
                    "onvif_field": topic_field[1],
                    "onvif_advertised": advertised,
                }

        capabilities = self._attr_capability_attributes or {}
        self.advertised = capabilities.get("onvif_advertised", False)
        self.topic_field = (
            capabilities.get("onvif_topic"),
            capabilities.get("onvif_field"),
        )
        self.event_uid = capabilities.get("onvif_event_uid") if self.advertised else uid

    @callback
    def async_bind_event(self, registry, uid):
        """Keep the advertised entity ID and remember which source supplies its state."""
        self.event_uid = uid
        self._attr_capability_attributes = {
            **self._attr_capability_attributes,
            "onvif_event_uid": uid,
        }
        if entity_id := registry.async_get_entity_id(
            "binary_sensor", DOMAIN, self._attr_unique_id
        ):
            registry.async_update_entity(
                entity_id, capabilities=self._attr_capability_attributes
            )

    @property
    def available(self) -> bool:
        """Allow an active subscription to report an unknown detection state."""
        if self.is_on is not None:
            return True
        events = self._entry["events"]
        return bool(events and events.connection_state is not False)

    @property
    def is_on(self) -> bool | None:
        if (
            self.event_uid
            and (events := self._entry["events"])
            and (event := events.get_uid(self.event_uid)) is not None
        ):
            return event.value
        return None

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self.async_write_ha_state)
        )


class TapoOnvifConnectionSensor(BinarySensorEntity):
    """Report the health of the camera's ONVIF event subscription."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "onvif_connection"

    def __init__(self, entry, entry_id: str):
        self._entry = entry
        self._signal = SIGNAL_ONVIF_EVENTS.format(entry_id)
        self._attr_unique_id = f"{entry_id}_onvif_connection"
        self._attr_device_info = build_device_info(entry["camData"]["basic_info"])

    @property
    def is_on(self) -> bool | None:
        status = self._connection_status
        if status in ("connecting", "awaiting_response"):
            return None
        return status == "connected"

    @property
    def _connection_status(self) -> str:
        events = self._entry["events"]
        if events:
            if events.connection_state is True:
                return "connected"
            if events.connection_state is None:
                return "awaiting_response"
            if events.transport_error or events.subscription_lost:
                return "disconnected"
        task = self._entry.get("onvifSetupTask")
        if not self._entry["onvifError"] and (task is None or not task.done()):
            return "connecting"
        return "disconnected"

    @property
    def extra_state_attributes(self) -> dict:
        events = self._entry["events"]
        pullpoint = events.pullpoint_manager.state.name.lower() if events else None
        webhook = events.webhook_manager.state.name.lower() if events else None
        error = self._entry["onvifError"]
        if events:
            error = events.transport_error or (
                "subscription_lost" if events.subscription_lost else error
            )
        return {
            "connection_status": self._connection_status,
            "camera_discovered": bool(self._entry["eventsDevice"]),
            "transport_mode": self._entry["entry"].data.get(
                CONF_ONVIF_TRANSPORT, ONVIF_TRANSPORT_AUTO
            ),
            "transport": events.transport if events else None,
            "pullpoint_state": pullpoint,
            "webhook_state": webhook,
            "last_response": (
                events.last_response.isoformat()
                if events and events.last_response
                else None
            ),
            "last_notification": events.last_notification if events else None,
            "last_error": error,
            "webhook_url_error": self._entry.get("onvifWebhookUrlError"),
            "advertised_topics": events.advertised_topics if events else None,
            "fixed_topic_set": events.fixed_topic_set if events else None,
            "event_properties_error": events.event_properties_error if events else None,
            "event_capabilities": self._entry.get("onvifEventCapabilities"),
            "onvif_device_info": self._entry.get("onvifDeviceInfo"),
        }

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._signal, self.async_write_ha_state)
        )
