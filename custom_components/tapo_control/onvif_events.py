"""Tapo automation events from Home Assistant's ONVIF subscriptions."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
from types import SimpleNamespace

from aiohttp import ClientConnectorError, ClientError, ServerDisconnectedError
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
_TOPIC_MARKER = "{http://docs.oasis-open.org/wsn/t-1}topic"
_STANDARD_TOPICS = "{http://www.onvif.org/ver10/topics}"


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
            except ServerDisconnectedError:
                # Some cameras close idle long polls. Core retries these normally.
                raise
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
    _last_pullpoint_update: datetime | None = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.advertised_topics: dict[str, list[str]] = {}
        self.advertised_fields: dict[tuple[str, str], Event] = {}
        self.event_fields: dict[str, tuple[str, str]] = {}
        self.fixed_topic_set: bool | None = None
        self.event_properties_error: str | None = None

    async def async_discover_event_properties(self) -> None:
        """Read advertised topics with a time limit so events can still start."""
        try:
            async with asyncio.timeout(5):
                service = await self.device.create_events_service()
                properties = await service.GetEventProperties()
            self.fixed_topic_set = getattr(properties, "FixedTopicSet", None)
            topic_set = getattr(properties, "TopicSet", None)
            for topic, description in _iter_advertised_topics(
                getattr(topic_set, "_value_1", None) or ()
            ):
                fields = []
                self.advertised_topics[topic] = fields
                if description is None or description.get("IsProperty") not in (
                    "true",
                    "1",
                ):
                    continue
                for item in description.findall("./{*}Data/{*}SimpleItemDescription"):
                    field = item.get("Name")
                    if field and item.get("Type", "").rsplit(":", 1)[-1] == "boolean":
                        fields.append(field)
                        self.advertised_fields[
                            topic, field
                        ] = await self._async_advertised_sensor(
                            topic, field, description
                        )
        except Exception as err:
            self.event_properties_error = type(err).__name__
            LOGGER.debug(
                "Unable to read ONVIF event properties for %s", self.name, exc_info=True
            )

    async def _async_advertised_sensor(self, topic, field, description) -> Event:
        uid = f"{self.unique_id}_advertised_{topic}|{field}"
        event = Event(
            uid=uid, name=_binary_name(topic, field), platform="binary_sensor"
        )
        if (parser := get_parser(topic)) is None:
            return event

        source = [
            SimpleNamespace(Name=item.get("Name"), Value="")
            for item in description.findall("./{*}Source/{*}SimpleItemDescription")
        ]
        message = SimpleNamespace(
            Topic=SimpleNamespace(_value_1=topic),
            Message=SimpleNamespace(
                _value_1=SimpleNamespace(
                    Source=SimpleNamespace(SimpleItem=source),
                    Data=SimpleNamespace(
                        SimpleItem=[SimpleNamespace(Name=field, Value="false")]
                    ),
                )
            ),
        )
        try:
            templates = await parser(self.unique_id, message)
        except (
            UnknownTopicError,
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
        ):
            return event
        if len(templates) == 1 and templates[0].platform == "binary_sensor":
            event.name = templates[0].name
            event.device_class = templates[0].device_class
            event.entity_enabled = templates[0].entity_enabled
        return event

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
        was_connected = self.connection_state is True
        now = dt_util.utcnow()
        self.last_response = now
        self.transport_error = None
        self.subscription_lost = False
        self._confirmed_transport = transport
        # Core already updates listeners when it delivers a webhook notification.
        # Periodically update diagnostics for empty PullPoint responses, too.
        if transport == "pullpoint" and (
            not was_connected
            or self._last_pullpoint_update is None
            or now - self._last_pullpoint_update >= timedelta(minutes=1)
        ):
            self._last_pullpoint_update = now
            self.async_callback_listeners()

    @callback
    def async_mark_events_stale(self) -> None:
        if self.transport == "webhook":
            # Resume the paused PullPoint manager while Core renews the webhook.
            super().async_webhook_failed()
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
                if (
                    state := _binary_value(
                        name, value, (topic, name) in self.advertised_fields
                    )
                )
                is not None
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
        if core_uids is None:
            return []
        if core_uids and len(items) == 1:
            self.event_fields.update(
                dict.fromkeys(core_uids, (topic, next(iter(states))))
            )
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
                    if isinstance(field, str) and field in states:
                        self.event_fields.update(
                            dict.fromkeys(single_uids - claimed_uids, (topic, field))
                        )
                    claimed_uids.update(single_uids)
                    if single_uids - core_uids:
                        extra_messages.append(single)
                        core_uids.update(single_uids)
                    continue

            if isinstance(field, str) and field in states:
                uid = f"{prefix}{field}"
                self.event_fields[uid] = (topic, field)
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


def _iter_advertised_topics(nodes, parent=""):
    for node in nodes:
        if not isinstance(getattr(node, "tag", None), str):
            continue
        name = node.tag.rsplit("}", 1)[-1]
        if name == "MessageDescription":
            continue
        prefix = getattr(node, "prefix", None)
        if not parent and node.tag.startswith(_STANDARD_TOPICS):
            prefix = "tns1"
        path = f"{prefix}:{name}" if prefix else name
        topic = f"{parent}/{path}" if parent else path
        if node.get(_TOPIC_MARKER) in ("true", "1"):
            yield topic, node.find("./{*}MessageDescription")
        yield from _iter_advertised_topics(node, topic)


def _binary_value(name, value, advertised=False) -> bool | None:
    """Distinguish ONVIF boolean values from counters and other scalars."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        value = value.strip().casefold()
        if value in ("true", "false"):
            return value == "true"
        if value in ("0", "1") and (
            advertised or (name.startswith("Is") and name[2:3].isupper())
        ):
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
