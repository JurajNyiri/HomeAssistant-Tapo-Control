"""Tapo automation events from Home Assistant's ONVIF subscriptions."""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re

from aiohttp import ClientConnectorError, ClientError
from homeassistant.components.onvif.event_manager import EventManager
from homeassistant.components.onvif.models import (
    Event,
    PullPointManagerState,
    WebHookManagerState,
)
from homeassistant.core import callback
from homeassistant.util import dt as dt_util
from onvif import ONVIFCamera
from onvif.exceptions import ONVIFError
from onvif_parsers.errors import UnknownTopicError
from onvif_parsers.registry import get_parser
from yarl import URL
from zeep.exceptions import Fault, TransportError, XMLParseError

from .const import EVENT_ONVIF, LOGGER

_PULLPOINT_XADDR = "http://www.onvif.org/ver10/events/wsdl/PullPointSubscription"


class TapoOnvifCamera(ONVIFCamera):
    """Use a reachable PullPoint endpoint and observe the existing Core requests."""

    pullpoint_result = None
    _observed_pullpoint_service = None
    _observed_subscription_service = None
    _use_configured_pullpoint_port = False

    async def create_subscription_service(self, port_type=None):
        if port_type != "PullPointSubscription":
            return await super().create_subscription_service(port_type)
        if self._use_configured_pullpoint_port:
            self._rewrite_pullpoint_port()
        service = await super().create_subscription_service(port_type)
        if service is not self._observed_subscription_service:

            async def recreate():
                return await self.create_subscription_service(port_type)

            service.Renew = self._with_pullpoint_port_fallback(
                service, "Renew", recreate
            )
            service.Unsubscribe = self._with_pullpoint_port_fallback(
                service, "Unsubscribe", recreate
            )
            self._observed_subscription_service = service
        return service

    async def create_pullpoint_service(self):
        if self._use_configured_pullpoint_port:
            self._rewrite_pullpoint_port()
        service = await super().create_pullpoint_service()
        if service is self._observed_pullpoint_service:
            return service
        pull_messages = self._with_pullpoint_port_fallback(
            service, "PullMessages", self.create_pullpoint_service
        )

        async def async_pull_messages(params):
            try:
                response = await pull_messages(params)
            except (
                ClientError,
                TimeoutError,
                ONVIFError,
                Fault,
                TransportError,
                XMLParseError,
            ) as err:
                if self.pullpoint_result:
                    error = type(err).__name__
                    if isinstance(err, ClientConnectorError):
                        error += f" (port {err.port})"
                    self.pullpoint_result(error)
                raise
            if self.pullpoint_result:
                self.pullpoint_result(
                    None if response is not None else "empty_response"
                )
            return response

        service.PullMessages = async_pull_messages
        self._observed_pullpoint_service = service
        return service

    def _rewrite_pullpoint_port(self) -> None:
        if xaddr := self.xaddrs.get(_PULLPOINT_XADDR):
            address = URL(xaddr)
            if address.host == self.host:
                self.xaddrs[_PULLPOINT_XADDR] = str(address.with_port(self.port))

    def _with_pullpoint_port_fallback(self, service, operation, recreate):
        call = getattr(service, operation)

        async def async_call(params=None):
            nonlocal call
            try:
                return await call(params)
            except ClientConnectorError as err:
                if err.host != self.host or err.port == self.port:
                    raise
                LOGGER.debug(
                    "ONVIF %s failed to connect on port %s; retrying on port %s.",
                    operation,
                    err.port,
                    self.port,
                )
                self._use_configured_pullpoint_port = True
                replacement = await recreate()
                if replacement is service:
                    raise
                call = getattr(replacement, operation)
                return await call(params)

        return async_call


class TapoEventManager(EventManager):
    """Extend Core's ONVIF events with additional camera-reported states."""

    last_notification: str | None = None
    last_response: datetime | None = None
    transport_error: str | None = None
    subscription_lost = False
    _confirmed_transport: str | None = None

    @property
    def transport(self) -> str | None:
        if self.pullpoint_manager.state is PullPointManagerState.STARTED:
            return "pullpoint"
        if self.webhook_manager.state is WebHookManagerState.STARTED:
            return "webhook"
        return None

    @property
    def connection_state(self) -> bool | None:
        if not self.transport or self.subscription_lost or self.transport_error:
            return False
        if self.transport == self._confirmed_transport:
            return True
        return None

    @callback
    def async_pullpoint_result(self, error: str | None) -> None:
        if self.transport != "pullpoint":
            return
        if error is None:
            self._async_confirm_response("pullpoint")
        elif self.transport_error != error:
            self.transport_error = error
            self._confirmed_transport = None
            self.async_callback_listeners()

    @callback
    def async_webhook_working(self) -> None:
        super().async_webhook_working()
        if self.transport == "webhook":
            self._async_confirm_response("webhook")

    @callback
    def async_webhook_failed(self) -> None:
        was_webhook = self.transport == "webhook"
        super().async_webhook_failed()
        if was_webhook:
            self._confirmed_transport = None
            self.transport_error = (
                "webhook_failed" if self.transport == "webhook" else None
            )
            self.async_callback_listeners()

    @callback
    def _async_confirm_response(self, transport: str) -> None:
        now = dt_util.utcnow()
        if (
            self.connection_state is not True
            or self.last_response is None
            or now - self.last_response >= timedelta(minutes=1)
        ):
            self.last_response = now
            self.transport_error = None
            self.subscription_lost = False
            self._confirmed_transport = transport
            self.async_callback_listeners()

    @callback
    def async_mark_events_stale(self) -> None:
        self.subscription_lost = self.started
        self._confirmed_transport = None
        super().async_mark_events_stale()

    async def async_parse_messages(self, messages) -> None:
        core_messages = []
        notifications = []
        for message in messages:
            core_messages.append(message)
            topic = getattr(getattr(message, "Topic", None), "_value_1", None)
            if not topic:
                continue
            topic = topic.rstrip("/.")
            payload = getattr(getattr(message, "Message", None), "_value_1", None)
            operation = getattr(payload, "PropertyOperation", None)
            source = _simple_items(getattr(payload, "Source", None))
            key = _simple_items(getattr(payload, "Key", None))
            data_group = getattr(payload, "Data", None)
            data = _simple_items(data_group)
            states = {
                name: state
                for name, value in data.items()
                if (state := _binary_value(name, value)) is not None
            }

            if operation == "Deleted":
                prefix = self._binary_uid_prefix(topic, source, key)
                for uid in tuple(self._events):
                    if uid.startswith(prefix):
                        del self._events[uid]
            elif states:
                core_messages.extend(
                    await self._async_add_binary_fields(
                        message, topic, source, key, data_group.SimpleItem, states
                    )
                )

            notifications.append(
                {
                    "entry_id": self.config_entry.entry_id,
                    "topic": topic,
                    "operation": operation,
                    "source": source,
                    "key": key,
                    "data": data,
                },
            )
        await super().async_parse_messages(core_messages)
        if notifications:
            self.last_notification = dt_util.utcnow().isoformat()
        for notification in notifications:
            self.hass.bus.async_fire(EVENT_ONVIF, notification)

    async def _async_add_binary_fields(
        self, message, topic, source, key, items, states
    ):
        """Keep Core's IDs and create sensors for boolean fields it cannot parse."""
        parser = get_parser(topic)
        core_uids = await _async_parsed_uids(parser, self.unique_id, message)
        if core_uids is None or (core_uids and len(items) == 1):
            return []

        extra_messages = []
        claimed_uids = set()
        prefix = self._binary_uid_prefix(topic, source, key)
        for item in items:
            field = getattr(item, "Name", None)
            if parser is not None and len(items) > 1:
                # Some parsers return only the first matching field of a notification.
                single = deepcopy(message)
                single.Message._value_1.Data.SimpleItem = [item]
                single_uids = await _async_parsed_uids(parser, self.unique_id, single)
                if single_uids is None:
                    continue
                if single_uids - claimed_uids:
                    claimed_uids.update(single_uids)
                    if single_uids - core_uids:
                        extra_messages.append(single)
                        core_uids.update(single_uids)
                    continue

            if isinstance(field, str) and field in states:
                uid = f"{prefix}{field}"
                self.get_uids_by_platform("binary_sensor").add(uid)
                # Share Core's state store so subscription loss clears these too.
                self._events[uid] = Event(
                    uid=uid,
                    name=_binary_name(topic, field),
                    platform="binary_sensor",
                    value=states[field],
                )
        return extra_messages

    def _binary_uid_prefix(self, topic, source, key) -> str:
        """Identify a topic instance independently of its values and field order."""
        identity = json.dumps((topic, source, key), sort_keys=True)
        return f"{self.unique_id}_onvif_{sha256(identity.encode()).hexdigest()}_"


async def _async_parsed_uids(parser, unique_id, message) -> set[str] | None:
    """Check which IDs Core would use, or return None for an ignored topic."""
    if parser is None:
        return set()
    try:
        return {event.uid for event in await parser(unique_id, message)}
    except UnknownTopicError:
        return None
    except (AttributeError, KeyError, TypeError, ValueError):
        # A parser may require fields that are missing from the single-item probe.
        return set()


def _binary_value(name, value) -> bool | None:
    """Distinguish ONVIF boolean values from counters and other scalars."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.strip().casefold()
        if value in ("true", "false"):
            return value == "true"
        if name.startswith("Is") and name[2:3].isupper() and value in ("0", "1"):
            return value == "1"
    return None


def _binary_name(topic: str, field: str) -> str:
    if field.startswith("Is") and field[2:3].isupper():
        field = field[2:]
    if field in ("State", "Active", "Value"):
        field = topic.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", field)


def _simple_items(group) -> dict[str, str | bool | int | float]:
    """Return the named scalar fields in an ONVIF message group."""
    return {
        item.Name: item.Value
        for item in (getattr(group, "SimpleItem", None) or ())
        if isinstance(getattr(item, "Name", None), str)
        and isinstance(getattr(item, "Value", None), (str, bool, int, float))
    }
