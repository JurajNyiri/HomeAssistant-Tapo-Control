"""Migrate legacy ONVIF sensor IDs for config entry version 27."""

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN

# onvif_parsers 2.3.1 added the field name to IDs from this legacy Tapo parser.
_LEGACY_TAPO_TOPICS = {
    "tns1:RuleEngine/CellMotionDetector/Intrusion",
    "tns1:RuleEngine/CellMotionDetector/LineCross",
    "tns1:RuleEngine/CellMotionDetector/People",
    "tns1:RuleEngine/CellMotionDetector/Tamper",
    "tns1:RuleEngine/CellMotionDetector/TpSmartEvent",
    "tns1:RuleEngine/PeopleDetector/People",
    "tns1:RuleEngine/TPSmartEventDetector/TPSmartEvent",
}
_LEGACY_TAPO_FIELDS = {
    "Vehicle Detection": "IsVehicle",
    "Person Detection": "IsPeople",
    "Pet Detection": "IsPet",
    "Line Detector Crossed": "IsLineCross",
    "Tamper Detection": "IsTamper",
    "Intrusion Detection": "IsIntrusion",
}
_FIELD_SUFFIXES = tuple(f"_{field}" for field in _LEGACY_TAPO_FIELDS.values())


def legacy_onvif_replacement_uid(registered, prefix: str) -> str | None:
    """Find the field-specific UID of an older Tapo ONVIF entity."""
    uid = registered.unique_id
    if (
        registered.domain != "binary_sensor"
        or registered.platform != DOMAIN
        or not uid.startswith(prefix)
        or uid.endswith(_FIELD_SUFFIXES)
    ):
        return None

    topic = uid.removeprefix(prefix).partition("_")[0].rstrip("/.")
    if topic not in _LEGACY_TAPO_TOPICS:
        return None

    original_name = registered.original_name or ""
    for name, field in _LEGACY_TAPO_FIELDS.items():
        if original_name == name or original_name.endswith(f" {name}"):
            return f"{uid}_{field}"
    return None


async def async_migrate_onvif_unique_ids(hass, config_entry):
    """Preserve entity IDs when the original name identifies a legacy detection."""
    # Older Core versions still emit the legacy IDs.
    if (MAJOR_VERSION, MINOR_VERSION) < (2026, 10):
        return

    registry = er.async_get(hass)
    prefix = f"{config_entry.unique_id}_"

    def update_entry(registered):
        new_uid = legacy_onvif_replacement_uid(registered, prefix)
        if (
            new_uid
            and registry.async_get_entity_id("binary_sensor", DOMAIN, new_uid) is None
        ):
            return {"new_unique_id": new_uid}
        return None

    await er.async_migrate_entries(hass, config_entry.entry_id, update_entry)
