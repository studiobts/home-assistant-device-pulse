"""Regression tests: device validation must not touch deprecated device registry properties.

Since Home Assistant 2026.8 `DeviceEntry.primary_config_entry` and `DeviceEntry.config_entries`
are deprecated shims: every access runs a (slow) stack inspection to report the usage.
Home Assistant itself is stubbed here so the tests run without installing it.
"""
import importlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _load_utils():
    """Import device_pulse.utils with Home Assistant and zeroconf stubbed out."""
    for name in (
        "zeroconf", "zeroconf.asyncio", "homeassistant", "homeassistant.config_entries",
        "homeassistant.components", "homeassistant.components.zeroconf",
        "homeassistant.components.zeroconf.models", "homeassistant.components.network",
        "homeassistant.core", "homeassistant.loader", "homeassistant.helpers",
        "homeassistant.helpers.device_registry", "homeassistant.helpers.entity_registry",
        "homeassistant.helpers.entity",
    ):
        sys.modules.setdefault(name, MagicMock())
    # `from homeassistant.helpers import device_registry as dr` reads the attribute, not sys.modules
    sys.modules["homeassistant.helpers"].device_registry = sys.modules["homeassistant.helpers.device_registry"]
    sys.modules["homeassistant.components"].zeroconf = sys.modules["homeassistant.components.zeroconf"]
    # Make the package importable without running its __init__ (which needs the real HA)
    pkg = ModuleType("device_pulse")
    pkg.__path__ = ["custom_components/device_pulse"]
    sys.modules["device_pulse"] = pkg
    return importlib.import_module("device_pulse.utils")


utils = _load_utils()


class NewStyleDevice:
    """Mimics DeviceEntry on HA >= 2026.8: deprecated properties must not be touched."""

    def __init__(self, config_entry_id, via_device_id=None):
        self.config_entry_id = config_entry_id
        self.via_device_id = via_device_id
        self.name = "dev"
        self.name_by_user = None
        self.deprecated_accesses = 0

    @property
    def primary_config_entry(self):
        self.deprecated_accesses += 1
        return self.config_entry_id

    @property
    def config_entries(self):
        self.deprecated_accesses += 1
        return {self.config_entry_id}


class OldStyleDevice:
    """Mimics DeviceEntry on HA < 2026.8: only primary_config_entry/config_entries exist."""

    def __init__(self, primary_config_entry, config_entries=None):
        self.primary_config_entry = primary_config_entry
        self.config_entries = config_entries or {primary_config_entry}
        self.via_device_id = None
        self.name = "dev"
        self.name_by_user = None


def _hass(domains):
    """hass whose config entries map entry_id -> domain."""
    entries = {k: SimpleNamespace(domain=v) for k, v in domains.items()}
    return SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=entries.get))


def test_helpers_new_style_do_not_touch_deprecated_properties():
    dev = NewStyleDevice("e1")
    assert utils.get_device_config_entry_id(dev) == "e1"
    assert utils.get_device_config_entry_ids(dev) == {"e1"}
    assert dev.deprecated_accesses == 0


def test_helpers_old_style_fall_back():
    dev = OldStyleDevice("e1", {"e1", "e2"})
    assert utils.get_device_config_entry_id(dev) == "e1"
    assert utils.get_device_config_entry_ids(dev) == {"e1", "e2"}


def test_validation_does_not_trigger_deprecation_for_any_device():
    """The startup scenario: many devices, none may hit the deprecated shims."""
    hass = _hass({"e1": "tasmota", "e2": "device_pulse"})
    devices = [NewStyleDevice("e1") for _ in range(500)]
    registry = SimpleNamespace(async_get=lambda _id: None)
    integration = utils.IntegrationData("tasmota", "Tasmota", 0, False)

    valid = [d for d in devices if utils.is_device_valid_for_monitoring(hass, registry, d, integration)]

    assert len(valid) == 500
    assert sum(d.deprecated_accesses for d in devices) == 0


@pytest.mark.parametrize(
    ("child_entry", "parent_entry", "expected"),
    [("e1", "e1", False), ("e1", "e2", True)],
)
def test_via_device_behaviour_is_unchanged(child_entry, parent_entry, expected):
    """Child devices of the same config entry are skipped, children of another entry stay valid."""
    hass = _hass({"e1": "tasmota", "e2": "fritz"})
    parent = NewStyleDevice(parent_entry)
    registry = SimpleNamespace(async_get=lambda _id: parent)
    child = NewStyleDevice(child_entry, via_device_id="parent")

    assert utils.is_device_valid_for_monitoring(hass, registry, child) is expected
    assert child.deprecated_accesses == parent.deprecated_accesses == 0


def test_own_and_unknown_devices_are_still_invalid():
    hass = _hass({"own": "device_pulse"})
    registry = SimpleNamespace(async_get=lambda _id: None)
    assert not utils.is_device_valid_for_monitoring(hass, registry, NewStyleDevice("own"))
    assert not utils.is_device_valid_for_monitoring(hass, registry, NewStyleDevice("missing"))
