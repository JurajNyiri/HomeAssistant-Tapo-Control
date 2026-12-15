import asyncio
import logging
import os
import shlex
import time
from functools import partial
from importlib import import_module
from urllib.parse import unquote, urlsplit

from haffmpeg.camera import CameraMjpeg
from haffmpeg.tools import IMAGE_JPEG, ImageFrame
from typing import Callable
from pytapo.media_stream.snapshot import getSnapshot
from pytapo.media_stream.streamer import Streamer

from homeassistant.const import STATE_UNAVAILABLE, CONF_USERNAME, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.components.camera import (
    CameraEntityFeature,
    Camera,
    WebRTCAnswer,
    WebRTCClientConfiguration,
    WebRTCError,
)
from homeassistant.components.ffmpeg import CONF_EXTRA_ARGUMENTS, DATA_FFMPEG
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_platform
from homeassistant.requirements import async_process_requirements
from homeassistant.helpers.aiohttp_client import async_aiohttp_proxy_stream
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.importlib import async_import_module
from homeassistant.util import slugify
from homeassistant.components.stream import (
    Stream,
)

try:
    from homeassistant.components.camera import CameraEntityCapabilities
except ImportError:
    # Keep supporting Home Assistant versions before the 2026.11 preview.
    CameraEntityCapabilities = None

from .const import (
    CONF_RTSP_TRANSPORT,
    RTSP_TRANS_PROTOCOLS,
    SERVICE_SAVE_PRESET,
    SCHEMA_SERVICE_SAVE_PRESET,
    SERVICE_DELETE_PRESET,
    SCHEMA_SERVICE_DELETE_PRESET,
    SERVICE_SET_RECORD_PLAN,
    SCHEMA_SERVICE_SET_RECORD_PLAN,
    DOMAIN,
    LOGGER,
    NAME,
    BRAND,
    HAS_STREAM_6,
    HAS_STREAM_7,
    CONF_DIRECT_STREAM_ARGUMENTS,
    CONF_LIVE_VIEW_MODE,
    CONF_GO2RTC_API_URL,
    CONF_SHOW_ON_MAP,
    LIVE_VIEW_HOME_ASSISTANT,
    LIVE_VIEW_MJPEG,
    LIVE_VIEW_NATIVE_WEBRTC,
)
from .utils import (
    async_force_entry_refresh,
    build_device_info,
    get_custom_stream_source,
    getStreamSource,
)

GO2RTC_PLAYBACK_MODULE = f"{__package__}.go2rtc_playback"


def _clear_location_coordinates(attributes: dict) -> None:
    attributes.pop("longitude", None)
    attributes.pop("latitude", None)


def _normalize_tapo_coordinate(value, max_abs: int):
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, int):
        value = value / 10000

    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return None

    if -max_abs <= coordinate <= max_abs:
        return coordinate
    return None


def _update_location_attributes(attributes: dict, show_on_map: bool = True) -> None:
    if not show_on_map or attributes.get("has_set_location_info") != 1:
        _clear_location_coordinates(attributes)
        return

    longitude = _normalize_tapo_coordinate(attributes.get("longitude"), 180)
    latitude = _normalize_tapo_coordinate(attributes.get("latitude"), 90)

    if longitude is None or latitude is None:
        _clear_location_coordinates(attributes)
        return

    attributes["longitude"] = longitude
    attributes["latitude"] = latitude


async def async_setup_entry(
    hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: Callable
):
    entry: dict = hass.data[DOMAIN][config_entry.entry_id]

    platform = entity_platform.current_platform.get()
    platform.async_register_entity_service(
        SERVICE_SAVE_PRESET,
        SCHEMA_SERVICE_SAVE_PRESET,
        "save_preset",
    )
    platform.async_register_entity_service(
        SERVICE_DELETE_PRESET,
        SCHEMA_SERVICE_DELETE_PRESET,
        "delete_preset",
    )
    platform.async_register_entity_service(
        SERVICE_SET_RECORD_PLAN,
        SCHEMA_SERVICE_SET_RECORD_PLAN,
        "set_record_plan",
    )

    live_view_mode = config_entry.data.get(CONF_LIVE_VIEW_MODE, LIVE_VIEW_HOME_ASSISTANT)
    if live_view_mode == LIVE_VIEW_NATIVE_WEBRTC:
        await async_process_requirements(
            hass,
            DOMAIN,
            ["aiortc==1.16.0", "go2rtc-client==0.4.0"],
            is_built_in=False,
        )
        # Register the playback session before the browser can send trickled ICE.
        await async_import_module(hass, GO2RTC_PLAYBACK_MODULE)
        rtsp_entity_class = TapoNativeRTSPCamEntity
        direct_entity_class = TapoNativeDirectCamEntity
    elif live_view_mode == LIVE_VIEW_MJPEG:
        rtsp_entity_class = TapoMJPEGRTSPCamEntity
        direct_entity_class = TapoMJPEGDirectCamEntity
    else:
        rtsp_entity_class = TapoRTSPCamEntity
        direct_entity_class = TapoDirectCamEntity

    async def setupEntities(entry):
        chn_id_0 = None
        chn_id_1 = None
        ch_info = entry.get("chInfo") or []
        if isinstance(ch_info, list):
            if len(ch_info) > 0:
                chn_id_0 = ch_info[0].get("chn_id")
            if len(ch_info) > 1:
                chn_id_1 = ch_info[1].get("chn_id")
        has_camera_rtsp = (
            not entry["controller"].isKLAP
            and bool(config_entry.data.get(CONF_USERNAME))
            and bool(config_entry.data.get(CONF_PASSWORD))
        )
        streams = [("stream1", True, chn_id_0), ("stream2", True, chn_id_0)]
        if not entry["isChild"]:
            streams.extend(
                [
                    ("stream6", config_entry.data.get(HAS_STREAM_6), chn_id_1),
                    ("stream7", config_entry.data.get(HAS_STREAM_7), chn_id_1),
                ]
            )

        rtsp_entities = []
        for stream, has_default, chn_id in streams:
            # Custom links belong to the config entry, not to individual hub children.
            has_custom_source = not entry["isChild"] and get_custom_stream_source(
                config_entry, stream
            )
            if (has_camera_rtsp and has_default) or has_custom_source:
                entity = rtsp_entity_class(
                    hass, config_entry, entry, stream, chn_id=chn_id
                )
                entry["entities"].append({"entity": entity, "entry": entry})
                rtsp_entities.append(entity)
        if rtsp_entities:
            async_add_entities(rtsp_entities)

        if not entry["isParent"] and not entry["controller"].isKLAP:
            allChnInfo = entry.get("camData", {}).get("allChnInfo", {})
            if allChnInfo:
                channel_info = allChnInfo.get("system", {}).get("chn_info", {})
                chn_0_alias = (
                    channel_info[0].get("chn_alias")
                    if isinstance(channel_info, list) and channel_info
                    else None
                )
                chn_1_alias = (
                    channel_info[1].get("chn_alias")
                    if isinstance(channel_info, list) and channel_info
                    else None
                )
            else:
                channel_info = None
                chn_0_alias = None
                chn_1_alias = None

            directStreamHD = direct_entity_class(
                hass,
                config_entry,
                entry,
                "stream1",
                enabledByDefault=not has_camera_rtsp,
                stream_label=f"{chn_0_alias} HD" if chn_0_alias is not None else None,
                chn_id=chn_id_0,
            )
            directStreamSD = direct_entity_class(
                hass,
                config_entry,
                entry,
                "stream2",
                enabledByDefault=False,
                stream_label=f"{chn_0_alias} SD" if chn_0_alias is not None else None,
                chn_id=chn_id_0,
            )
            entry["entities"].append({"entity": directStreamHD, "entry": entry})
            entry["entities"].append({"entity": directStreamSD, "entry": entry})
            async_add_entities([directStreamHD, directStreamSD])

            if channel_info:
                directMinorStreamHD = direct_entity_class(
                    hass,
                    config_entry,
                    entry,
                    "stream6",
                    enabledByDefault=not has_camera_rtsp,
                    videoStream=1,
                    stream_label=(
                        f"{chn_1_alias} HD" if chn_1_alias is not None else None
                    ),
                    chn_id=chn_id_1,
                )
                directMinorStreamSD = direct_entity_class(
                    hass,
                    config_entry,
                    entry,
                    "stream7",
                    enabledByDefault=False,
                    videoStream=1,
                    stream_label=(
                        f"{chn_1_alias} SD" if chn_1_alias is not None else None
                    ),
                    chn_id=chn_id_1,
                )
                entry["entities"].append(
                    {"entity": directMinorStreamHD, "entry": entry}
                )
                entry["entities"].append(
                    {"entity": directMinorStreamSD, "entry": entry}
                )
                async_add_entities([directMinorStreamHD, directMinorStreamSD])

    await setupEntities(entry)
    for childDevice in entry["childDevices"]:
        await setupEntities(childDevice)


class TapoNativeWebRTC:
    """Opt-in native signaling; ordinary cameras retain HA provider selection."""

    def _go2rtc_stream_name(self, source):
        if not (
            source
            and get_custom_stream_source(self._config_entry, self._stream_id) == source
        ):
            return None

        try:
            url = urlsplit(source)
        except ValueError:
            return None
        name = unquote(url.path.removeprefix("/"))
        # go2rtc treats a src with a protocol as a dynamic stream definition.
        if url.scheme not in ("rtsp", "rtsps") or not name or ":" in name:
            return None

        return name

    async def _async_handle_playback_offer(
        self, session_class, api_url, name, offer_sdp, session_id, send_message
    ):
        config = self.async_get_webrtc_client_configuration()
        session = session_class(
            self.hass,
            api_url,
            name,
            send_message,
            on_close=lambda: self._webrtc_sessions.pop(session_id, None),
        )
        self._webrtc_sessions[session_id] = session

        try:
            await session.start(offer_sdp, config.configuration.ice_servers)
        except asyncio.CancelledError:
            await session.close()
            raise
        except Exception:
            await session.fail("Could not connect to the go2rtc WebRTC API.")

    async def async_handle_async_webrtc_offer(
        self, offer_sdp, session_id, send_message
    ):
        source = None if self._directStream else await self.stream_source()
        if (api_url := self._config_entry.data.get(CONF_GO2RTC_API_URL)) and (
            name := self._go2rtc_stream_name(source)
        ):
            module = await async_import_module(self.hass, GO2RTC_PLAYBACK_MODULE)
            if module.is_playback_offer(offer_sdp):
                await self._async_handle_playback_offer(
                    module.Go2RtcPlaybackSession,
                    api_url,
                    name,
                    offer_sdp,
                    session_id,
                    send_message,
                )
                return

        LOGGER.debug(
            "[%s] Native WebRTC stream requested (%s)",
            self.entity_id,
            "Direct" if self._directStream else "RTSP",
        )
        module = await self.hass.async_add_executor_job(
            import_module, "pytapo.media_stream.webrtc"
        )
        config = self.async_get_webrtc_client_configuration()

        def on_error(error):
            message = (
                str(error).replace(source, "[camera stream]") if source else str(error)
            )
            send_message(WebRTCError("tapo_talk_failed", message))

        session = module.WebRTCSession(
            self._controller,
            source=source,
            quality="HD" if self._stream_id in ("stream1", "stream6") else "VGA",
            video_stream=getattr(self, "videoStream", 0),
            ff_args=self._direct_stream_arguments() if self._directStream else None,
            rtsp_transport=self.stream_options.get(CONF_RTSP_TRANSPORT) or "tcp",
            two_way_audio=self._two_way_audio,
            ice_servers=[
                server.to_dict() for server in config.configuration.ice_servers
            ],
            on_error=on_error,
            on_close=lambda: self._webrtc_sessions.pop(session_id, None),
        )
        self._webrtc_sessions[session_id] = session
        try:
            send_message(WebRTCAnswer(await session.answer(offer_sdp)))
        except Exception as error:
            await session.close()
            message = (
                str(error).replace(source, "[camera stream]") if source else str(error)
            )
            LOGGER.warning("WebRTC failed for %s: %s", self.entity_id, message)
            send_message(WebRTCError("tapo_webrtc_failed", message))

    async def async_on_webrtc_candidate(self, session_id, candidate):
        if session := self._webrtc_sessions.get(session_id):
            await session.add_candidate(candidate.to_dict())

    @callback
    def close_webrtc_session(self, session_id):
        if session := self._webrtc_sessions.get(session_id):
            self.hass.async_create_task(session.close())


class TapoCamEntity(Camera):
    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: dict,
        entry: dict,
        directStream: bool,
        stream: str = "stream1",
        stream_label: str | None = None,
        stream_unique_id: str | None = None,
        chn_id: int | None = None,
    ):
        super().__init__()
        self.stream_options[CONF_RTSP_TRANSPORT] = config_entry.data.get(
            CONF_RTSP_TRANSPORT
        )
        self.stream_options["use_wallclock_as_timestamps"] = True
        self._controller = entry["controller"]
        self._coordinator = entry["coordinator"]
        self._entry = entry
        self._ffmpeg = hass.data[DATA_FFMPEG]
        self._config_entry = config_entry
        self._hass = hass
        self._enabled = False
        self._directStream = directStream
        self._stream_id = stream
        self.chn_id = chn_id
        self.read_chn_id = str(chn_id) if chn_id else "1"
        default_labels = {
            "stream1": ("HD", "hd"),
            "stream2": ("SD", "sd"),
            "stream6": ("Telephoto HD", "telephoto_hd"),
            "stream7": ("Telephoto SD", "telephoto_sd"),
        }
        fallback_label, fallback_uid = default_labels.get(
            stream, (stream.upper(), stream)
        )
        self._stream_label = stream_label or fallback_label
        self._stream_unique_id = stream_unique_id or fallback_uid
        self._extra_arguments = config_entry.data.get(CONF_EXTRA_ARGUMENTS)
        self._attr_extra_state_attributes = dict(entry["camData"]["basic_info"])
        self._attr_icon = "mdi:cctv"
        self._attr_should_poll = True
        self._is_cam_entity = True
        self._is_noise_sensor = False
        self._webrtc_sessions = {}
        self._two_way_audio = bool(
            isinstance(self, TapoNativeWebRTC)
            and CameraEntityCapabilities is not None
            and self._controller.cloudPassword
            and entry["camData"].get("speakerVolume") is not None
        )
        if CameraEntityCapabilities is not None:
            self._attr_camera_entity_capabilities = CameraEntityCapabilities(
                two_way_audio=self._two_way_audio
            )

        self.updateTapo(entry["camData"])

    async def async_added_to_hass(self) -> None:
        self._enabled = True
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        self._enabled = False
        await asyncio.gather(
            *(session.close() for session in list(self._webrtc_sessions.values()))
        )
        await super().async_will_remove_from_hass()

    @property
    def supported_features(self):
        return CameraEntityFeature.STREAM | CameraEntityFeature.ON_OFF

    @property
    def name(self) -> str:
        name = self._attr_extra_state_attributes["device_alias"]
        name += f" {self._stream_label} Stream"
        if self._directStream:
            name += " (Direct)"
        return name

    @property
    def unique_id(self) -> str:
        return slugify(
            f"{self._attr_extra_state_attributes['mac']}_{self._stream_unique_id}{'_direct' if self._directStream else ''}_tapo_control"
        )

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self._attr_extra_state_attributes)

    @property
    def motion_detection_enabled(self):
        return self._motion_detection_enabled

    @property
    def brand(self):
        return BRAND

    @property
    def model(self):
        return self._attr_extra_state_attributes["device_model"]

    async def async_update(self) -> None:
        await self._coordinator.async_request_refresh()

    async def async_create_stream(self) -> Stream | None:
        LOGGER.debug(
            "[%s] Home Assistant stream requested (HLS or recording)", self.entity_id
        )
        return await super().async_create_stream()

    @callback
    def _async_get_webrtc_client_configuration(self) -> WebRTCClientConfiguration:
        if provider := self.webrtc_provider:
            LOGGER.debug(
                "[%s] Home Assistant WebRTC setup requested (provider: %s)",
                self.entity_id,
                provider.domain,
            )
        return super()._async_get_webrtc_client_configuration()

    def updateTapo(self, camData):
        LOGGER.debug("updateTapo - camera")
        if not camData:
            self._attr_state = STATE_UNAVAILABLE
        else:
            self._attr_state = "idle"
            motion_enabled = camData["motion_detection_enabled"]
            if isinstance(motion_enabled, dict):
                motion_enabled = motion_enabled.get(self.read_chn_id)
            self._motion_detection_enabled = motion_enabled

            _clear_location_coordinates(self._attr_extra_state_attributes)
            for attr, value in camData["basic_info"].items():
                self._attr_extra_state_attributes[attr] = value
            if "alarm_config" in self._attr_extra_state_attributes:
                self._attr_extra_state_attributes["alarm"] = camData["alarm_config"][
                    "automatic"
                ]
            if "user" in camData:
                self._attr_extra_state_attributes["user"] = camData["user"]
            _update_location_attributes(
                self._attr_extra_state_attributes,
                self._config_entry.data.get(CONF_SHOW_ON_MAP, True),
            )
            # lists below
            self._attr_extra_state_attributes["presets"] = camData["presets"]
            if camData["recordPlan"]:
                self._attr_extra_state_attributes["record_plan"] = {
                    "sunday": (
                        camData["recordPlan"]["sunday"]
                        if "sunday" in camData["recordPlan"]
                        else None
                    ),
                    "monday": (
                        camData["recordPlan"]["monday"]
                        if "monday" in camData["recordPlan"]
                        else None
                    ),
                    "tuesday": (
                        camData["recordPlan"]["tuesday"]
                        if "tuesday" in camData["recordPlan"]
                        else None
                    ),
                    "wednesday": (
                        camData["recordPlan"]["wednesday"]
                        if "wednesday" in camData["recordPlan"]
                        else None
                    ),
                    "thursday": (
                        camData["recordPlan"]["thursday"]
                        if "thursday" in camData["recordPlan"]
                        else None
                    ),
                    "friday": (
                        camData["recordPlan"]["friday"]
                        if "friday" in camData["recordPlan"]
                        else None
                    ),
                    "saturday": (
                        camData["recordPlan"]["saturday"]
                        if "saturday" in camData["recordPlan"]
                        else None
                    ),
                }

    async def async_enable_motion_detection(self):
        LOGGER.debug("async_enable_motion_detection - camera")
        await self.hass.async_add_executor_job(
            self._controller.setMotionDetection,
            True,
            None,
            [self.chn_id] if self.chn_id else None,
        )
        await self._coordinator.async_request_refresh()

    async def async_disable_motion_detection(self):
        LOGGER.debug("async_disable_motion_detection - camera")
        await self.hass.async_add_executor_job(
            self._controller.setMotionDetection,
            False,
            None,
            [self.chn_id] if self.chn_id else None,
        )
        await self._coordinator.async_request_refresh()

    async def async_turn_on(self):
        LOGGER.debug("async_turn_on - camera")
        await self._hass.async_add_executor_job(
            self._controller.setPrivacyMode,
            False,
        )
        await async_force_entry_refresh(self._hass, self._entry)

    async def async_turn_off(self):
        LOGGER.debug("async_turn_off - camera")
        await self._hass.async_add_executor_job(
            self._controller.setPrivacyMode,
            True,
        )
        await async_force_entry_refresh(self._hass, self._entry)

    async def set_record_plan(self, enabled, **days):
        # pytapo checks for exact list types; HA YAML lists can be subclasses.
        days = {day: list(periods) for day, periods in days.items()}
        LOGGER.debug(
            "set_record_plan for %s: enabled=%s, days=%s",
            self.entity_id,
            enabled,
            days,
        )
        result = await self.hass.async_add_executor_job(
            partial(self._controller.setRecordPlan, enabled, **days)
        )
        LOGGER.debug("set_record_plan for %s: response=%s", self.entity_id, result)
        await self._coordinator.async_request_refresh()

    async def save_preset(self, name):
        LOGGER.debug("save_preset - camera")
        if not name == "" and not name.isnumeric():
            await self.hass.async_add_executor_job(self._controller.savePreset, name)
            await self._coordinator.async_request_refresh()
        else:
            LOGGER.error(
                "Incorrect " + NAME + " value. It cannot be empty or a number."
            )

    async def delete_preset(self, preset):
        LOGGER.debug("delete_preset - camera")
        if preset.isnumeric():
            await self.hass.async_add_executor_job(
                self._controller.deletePreset, preset
            )
            await self._coordinator.async_request_refresh()
        else:
            foundKey = False
            for key, value in self._attr_extra_state_attributes["presets"].items():
                if value == preset:
                    foundKey = key
            if foundKey:
                await self.hass.async_add_executor_job(
                    self._controller.deletePreset, foundKey
                )
                await self._coordinator.async_request_refresh()
            else:
                LOGGER.error("Preset " + preset + " does not exist.")


class TapoRTSPCamEntity(TapoCamEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: dict,
        entry: dict,
        stream: str,
        stream_label: str | None = None,
        stream_unique_id: str | None = None,
        chn_id: int | None = None,
    ):
        super().__init__(
            hass,
            config_entry,
            entry,
            False,
            stream,
            stream_label,
            stream_unique_id,
            chn_id,
        )

    def _ffmpeg_input(self) -> tuple[str, str]:
        streaming_url = getStreamSource(
            self._config_entry,
            self._stream_id,
        )
        transport = self.stream_options.get(CONF_RTSP_TRANSPORT)
        if (
            transport in RTSP_TRANS_PROTOCOLS
            and streaming_url.startswith(("rtsp://", "rtsps://"))
            and not any(char.isspace() for char in streaming_url)
        ):
            # Pass transport as an FFmpeg input option before -i.
            return (
                f"-rtsp_transport {transport} -i {shlex.quote(streaming_url)}",
                transport,
            )
        return streaming_url, "from FFmpeg input"

    async def async_camera_image(self, width=None, height=None):
        ffmpeg_input, transport = self._ffmpeg_input()
        LOGGER.debug(
            "[%s] RTSP snapshot requested (transport: %s)", self.entity_id, transport
        )
        ffmpeg = ImageFrame(self._ffmpeg.binary)
        return await asyncio.shield(
            ffmpeg.get_image(
                ffmpeg_input,
                output_format=IMAGE_JPEG,
                extra_cmd=self._extra_arguments,
            )
        )

    async def handle_async_mjpeg_stream(self, request):
        LOGGER.debug("[%s] MJPEG stream requested (RTSP)", self.entity_id)
        ffmpeg_input, transport = self._ffmpeg_input()
        LOGGER.debug(
            "[%s] Opening RTSP MJPEG (transport: %s, extra FFmpeg arguments: %s)",
            self.entity_id,
            transport,
            bool(self._extra_arguments),
        )
        stream = CameraMjpeg(self._ffmpeg.binary)
        if not await stream.open_camera(ffmpeg_input, extra_cmd=self._extra_arguments):
            LOGGER.debug("[%s] RTSP MJPEG could not start FFmpeg", self.entity_id)
            return None

        process = stream.process
        debug_reader = None
        try:
            stream_reader = await stream.get_reader()
            content_type = self._ffmpeg.ffmpeg_stream_content_type
            LOGGER.debug(
                "[%s] RTSP MJPEG FFmpeg started (PID %s, content type: %s)",
                self.entity_id,
                process.pid,
                content_type,
            )
            if LOGGER.isEnabledFor(logging.DEBUG):
                debug_reader = _MjpegDebugReader(stream_reader, self.entity_id)
            return await async_aiohttp_proxy_stream(
                self.hass,
                request,
                debug_reader if debug_reader is not None else stream_reader,
                content_type,
            )
        finally:
            if debug_reader is not None:
                LOGGER.debug(
                    "[%s] RTSP MJPEG ended after %.1fs (received output: %s, "
                    "stdout EOF: %s, FFmpeg exit code: %s)",
                    self.entity_id,
                    time.monotonic() - debug_reader.started_at,
                    debug_reader.received_output,
                    stream_reader.at_eof(),
                    process.returncode,
                )
            await stream.close()

    async def stream_source(self):
        return getStreamSource(
            self._config_entry,
            self._stream_id,
        )


class _MjpegDebugReader:
    """Log when the MJPEG proxy reads its first FFmpeg output."""

    def __init__(self, reader: asyncio.StreamReader, entity_id: str):
        self._reader = reader
        self._entity_id = entity_id
        self.started_at = time.monotonic()
        self.received_output = False

    async def read(self, size: int) -> bytes:
        data = await self._reader.read(size)
        if data and not self.received_output:
            self.received_output = True
            LOGGER.debug(
                "[%s] RTSP MJPEG received first FFmpeg output after %.1fs (%s bytes)",
                self._entity_id,
                time.monotonic() - self.started_at,
                len(data),
            )
        return data


class TapoDirectCamEntity(TapoCamEntity):
    def _direct_stream_arguments(self, defaults=None):
        arguments = dict(defaults or {})
        for key, value in self._config_entry.data.get(
            CONF_DIRECT_STREAM_ARGUMENTS, {}
        ).items():
            if value is None:
                arguments.pop(key, None)
            else:
                arguments[key] = value
        return arguments

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: dict,
        entry: dict,
        stream: str,
        enabledByDefault: bool,
        videoStream: int = 0,  # 0 for main, 1 for substream
        stream_label: str | None = None,
        chn_id: int | None = None,
    ):
        super().__init__(
            hass, config_entry, entry, True, stream, stream_label, None, chn_id
        )

        if stream in ("stream1"):
            self._directQuality = "HD"
        else:
            self._directQuality = "VGA"

        self._HAstream: Stream | None = None
        self._streamer: Streamer | None = None
        self._stream_fd: int | None = None
        self._stream_task: asyncio.Task | None = None
        self._stream_lock = asyncio.Lock()
        self._enabled_by_default = enabledByDefault
        self.videoStream = videoStream

    @property
    def entity_registry_enabled_default(self) -> bool:
        return self._enabled_by_default

    async def async_will_remove_from_hass(self) -> None:
        self._enabled = False
        async with self._stream_lock:
            # Ending the producer releases HA's reader; keep its source FD valid
            # until the reader has stopped.
            if self._streamer:
                await self._streamer.stop()
            if self._stream_task:
                self._stream_task.cancel()
            if self._HAstream is not None:
                # A pending source restart must not clear HA's shutdown signal.
                self._HAstream._fast_restart_once = False
                await self._HAstream.stop()
                if self._HAstream.dynamic_stream_settings.preload_stream:
                    # A removed entity must also stop a preloaded worker.
                    await self._HAstream._stop()
            if self._stream_fd is not None:
                os.close(self._stream_fd)
                self._stream_fd = None
        await super().async_will_remove_from_hass()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ):
        LOGGER.debug("async_camera_image")
        # pytapo's native snapshot API has no lens selector.
        if self.videoStream == 0:
            try:
                # Leave time for FFmpeg within HA's snapshot timeout.
                async with asyncio.timeout(4):
                    # getSnapshot calls this synchronous getter; prime its cache
                    # off the HA loop so its async transport can run on that loop.
                    await self.hass.async_add_executor_job(self._controller.getUserID)
                    jpeg = await getSnapshot(self._controller)
                if jpeg:
                    LOGGER.debug("async_camera_image - Returning native jpeg")
                    return jpeg
                LOGGER.debug("Native snapshot unavailable; falling back to FFmpeg")
            except Exception as err:
                LOGGER.debug("Native snapshot failed; falling back to FFmpeg: %s", err)

        streamer = Streamer(
            self._controller,
            includeAudio=False,
            quality=self._directQuality,
            logFunction=self.logFunction,
            ff_args=self._direct_stream_arguments(
                {
                    "-frames:v": "1",
                    "-f": "image2pipe",
                    "-c:v": "mjpeg",
                    "-vsync": "0",
                    "-map-video": f"0:v:{self.videoStream}",
                }
            ),
        )
        LOGGER.debug("async_camera_image - Starting streamer")
        info = await streamer.start()

        proc = info["ffmpegProcess"]

        LOGGER.debug("Direct MJPEG: ffmpeg PID %s", proc.pid)

        try:
            jpeg = await proc.stdout.read()
            await proc.wait()
            LOGGER.debug("async_camera_image - Returning jpeg")
            return jpeg
        finally:
            LOGGER.debug("async_camera_image - Stopping streamer")
            await self._stop_direct_stream(streamer, info)

    async def handle_async_mjpeg_stream(self, request):
        LOGGER.debug("[%s] MJPEG stream requested (Direct)", self.entity_id)
        streamer = Streamer(
            self._controller,
            includeAudio=False,
            quality=self._directQuality,
            logFunction=self.logFunction,
            ff_args=self._direct_stream_arguments(
                {
                    "-c:v": "mjpeg",
                    "-f": "mpjpeg",
                    "-vsync": "0",
                    "-map-video": f"0:v:{self.videoStream}",
                }
            ),
        )
        info = await streamer.start()
        proc = info["ffmpegProcess"]

        LOGGER.debug("Direct MJPEG: ffmpeg PID %s", proc.pid)

        try:
            return await async_aiohttp_proxy_stream(
                self.hass,
                request,
                proc.stdout,
                self._ffmpeg.ffmpeg_stream_content_type,
            )
        finally:
            LOGGER.debug("Direct MJPEG: shutting ffmpeg / streamer")
            await self._stop_direct_stream(streamer, info)

    async def _stop_direct_stream(self, streamer, info):
        # Stop and await the producer before closing its FFmpeg input pipe.
        task = info["streamProcess"]
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as err:
            LOGGER.debug("Direct stream ended with an error: %s", err)
        finally:
            # pytapo also releases unread output before waiting for FFmpeg.
            try:
                await streamer.stop()
            except Exception as err:
                LOGGER.debug("Direct stream cleanup: %s", err)

    async def _log_stream(self, stream: asyncio.StreamReader, *, prefix=""):
        async for line in stream:
            LOGGER.debug("%s: %s", prefix, line.decode().rstrip())

    def logFunction(self, data):
        LOGGER.debug(data)

    async def _ensure_av_pipe(self, newStream=False) -> None:
        async with self._stream_lock:
            if not self._enabled:
                return
            LOGGER.debug("_ensure_av_pipe() called")

            if self._streamer and self._streamer.running and not newStream:
                LOGGER.debug(
                    "_ensure_av_pipe: already running (fd=%s)", self._stream_fd
                )
                return

            # Close the unused read end first, so FFmpeg can exit even when its
            # output pipe filled up after HA stopped consuming the previous stream.
            if self._stream_fd is not None:
                os.close(self._stream_fd)
                self._stream_fd = None

            if self._streamer:
                LOGGER.debug("_ensure_av_pipe: stopping previous Streamer")
                try:
                    await self._streamer.stop()
                    if self._stream_task:
                        self._stream_task.cancel()
                except Exception as err:
                    LOGGER.warning(err)
                    pass

            LOGGER.debug("_ensure_av_pipe: launching NEW Streamer")
            self._streamer = Streamer(
                self._controller,
                includeAudio=True,
                quality=self._directQuality,
                logFunction=self.logFunction,
                ff_args=self._direct_stream_arguments(),
            )
            # HA reads this pipe directly; an asyncio stdout reader would consume
            # the beginning of the stream before HA can read its codec headers.
            read_fd, write_fd = os.pipe()
            try:
                info = await self._streamer.start(stdout=write_fd)
            except BaseException:
                os.close(read_fd)
                await self._streamer.stop()
                raise
            finally:
                os.close(write_fd)
            self._stream_fd = read_fd

            if self._HAstream is not None:
                newSource = await self.stream_source()
                if self._HAstream._thread and self._HAstream._thread.is_alive():
                    self._HAstream.update_source(newSource)
                else:
                    # update_source() queues a restart even for an idle worker.
                    self._HAstream.source = newSource

            os.set_inheritable(self._stream_fd, True)
            self._stream_task = info["streamProcess"]

            LOGGER.debug(
                "_ensure_av_pipe: ready (fd=%s, task=%s)",
                self._stream_fd,
                self._stream_task,
            )

    async def stream_source(self) -> str | None:
        source = f"pipe:{self._stream_fd}"
        LOGGER.debug("stream_source: returning  %s", source)
        return source

    async def async_create_stream(self) -> Stream | None:
        await self._ensure_av_pipe()
        self._HAstream = await super().async_create_stream()
        self._HAstream.set_update_callback(self._on_stream_state)

        return self._HAstream

    def _on_stream_state(self):
        if not self._enabled or self._HAstream.available:
            return
        # Only restart while a viewer is still active. Restarting an idle stream
        # overrides HA's idle shutdown and keeps battery cameras awake.
        outputs = self._HAstream.outputs()
        if not outputs or all(output.idle for output in outputs.values()):
            LOGGER.debug("%s: HA stream unavailable and idle: not restarting", self.entity_id)
            return
        LOGGER.debug("%s: HA stream unavailable: restarting", self.entity_id)
        asyncio.create_task(self._ensure_av_pipe(newStream=True))


class TapoNativeRTSPCamEntity(TapoNativeWebRTC, TapoRTSPCamEntity):
    """Existing RTSP entity with native WebRTC explicitly enabled."""


class TapoNativeDirectCamEntity(TapoNativeWebRTC, TapoDirectCamEntity):
    """Existing Direct entity with native WebRTC explicitly enabled."""


class TapoMJPEG:
    """Use the entity's MJPEG proxy for live view."""

    @property
    def supported_features(self):
        return CameraEntityFeature.ON_OFF

    async def async_create_stream(self) -> Stream | None:
        # HA may attempt to preload a stream even without the STREAM feature.
        return None


class TapoMJPEGRTSPCamEntity(TapoMJPEG, TapoRTSPCamEntity):
    """RTSP camera with MJPEG live view."""


class TapoMJPEGDirectCamEntity(TapoMJPEG, TapoDirectCamEntity):
    """Direct camera with MJPEG live view."""
