"""Retire superseded ONVIF sensors for config entry version 29."""

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from .v27_onvif_unique_ids import legacy_onvif_replacement_uid


async def async_detach_duplicate_onvif_entities(hass, config_entry):
    """Leave superseded entries in the registry as no longer provided."""
    if (MAJOR_VERSION, MINOR_VERSION) < (2026, 10):
        return

    registry = er.async_get(hass)
    prefix = f"{config_entry.unique_id}_"

    def update_entry(registered):
        if not (uid := legacy_onvif_replacement_uid(registered, prefix)):
            return None
        if not (
            entity_id := registry.async_get_entity_id("binary_sensor", DOMAIN, uid)
        ):
            return None

        replacement = registry.async_get(entity_id)
        if (
            replacement
            and replacement.config_entry_id == registered.config_entry_id
            and replacement.device_id == registered.device_id
        ):
            # Keep the entry and its device link so it can be deleted in the UI.
            return {"config_entry_id": None}
        return None

    await er.async_migrate_entries(hass, config_entry.entry_id, update_entry)
