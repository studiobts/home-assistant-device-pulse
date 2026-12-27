"""Device Pulse Integration."""

import asyncio
from dataclasses import dataclass, field
from functools import partial
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.ping import PingDataICMPLib, PingDataSubProcess, _can_use_icmp_lib_with_privilege
from homeassistant.components import zeroconf
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_DEVICE_ID,
    ATTR_AREA_ID,
    ATTR_LABEL_ID,
    ATTR_FLOOR_ID
)
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import event
from homeassistant.helpers import target as target_helpers
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.hass_dict import HassKey

from . import utils
from . import websocket_api
from .arping import PingDataARP
from .const import (
    CONF_DEVICE_SELECTION_MODE,
    CONF_ENTRY_TYPE,
    CONF_INTEGRATION,
    CONF_GROUP_ID,
    CONF_GROUP_NAME,
    CONF_GROUP_DEVICES_LIST,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_DEVICE_NAME,
    CONF_GROUP_DEVICE_HOST,
    CONF_PING_ATTEMPTS_BEFORE_FAILURE,
    CONF_PING_REQUESTS_PER_ATTEMPT,
    CONF_PING_INTERVAL,
    CONF_PING_METHOD,
    CONF_LOG_LEVEL_DEVICE_OFFLINE,
    CONF_LOG_LEVEL_FAILED_PINGS,
    CONF_SELECTED_DEVICES,
    DEFAULT_PING_ATTEMPTS_BEFORE_FAILURE,
    DEFAULT_PING_REQUESTS_PER_ATTEMPT,
    DEFAULT_PING_INTERVAL,
    DEFAULT_PING_METHOD,
    DEFAULT_LOG_LEVEL_DEVICE_OFFLINE,
    DEFAULT_LOG_LEVEL_FAILED_PINGS,
    DEVICE_SELECTION_ALL,
    DEVICE_SELECTION_EXCLUDE,
    DEVICE_SELECTION_INCLUDE,
    DOMAIN,
    ENTITY_TAG_PING_STATUS,
    ENTITY_TAG_TOTAL_FAILED_PINGS_COUNT,
    ENTRY_TYPE_CUSTOM_GROUP,
    ENTRY_TYPE_INTEGRATION,
    ENTRY_TYPE_NETWORK_SUMMARY,
    EVENT_PING_STATUS_UPDATED,
    EVENT_DEVICE_WENT_OFFLINE,
    EVENT_DEVICE_CAME_ONLINE,
    NETWORK_SUMMARY_ENTRY_ID,
    PING_METHOD_ARP,
    PING_METHOD_ICMP,
    PLATFORMS,
    SERVICE_RESET_TOTAL_FAILED_PINGS,
)
from .coordinator import DevicePingCoordinator

_LOGGER = logging.getLogger(__name__)

DATA_CONFIG_KEY: HassKey["ConfigData"] = HassKey(DOMAIN)

CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)

RESET_TOTAL_FAILED_PINGS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): vol.Any(None, cv.entity_ids),
        vol.Optional(ATTR_DEVICE_ID): vol.Any(None, str, [str]),
        vol.Optional(ATTR_AREA_ID): vol.Any(None, str, [str]),
        vol.Optional(ATTR_LABEL_ID): vol.Any(None, str, [str]),
        vol.Optional(ATTR_FLOOR_ID): vol.Any(None, str, [str]),
    },
    extra=vol.ALLOW_EXTRA,
)

@dataclass
class ConfigMonitoredIntegrationData:
    """Holds configuration data for a monitored config entry."""

    domain: str
    config_entry_id: str


@dataclass
class ConfigData:
    """Holds configuration data for the Device Pulse integration."""

    ping_icmp_privileged: bool | None # Flag to true if privileged ICMP ping is available
    ping_arp_available: bool | None # Flag to true if ARP ping is available
    integrations: dict[str, utils.IntegrationData]
    monitored: dict[str, ConfigMonitoredIntegrationData] = field(default_factory=dict)


@dataclass
class ConfigMonitoredDeviceData:
    """Holds runtime data for a monitored device."""

    device: dr.DeviceEntry
    coordinator: DevicePingCoordinator
    pulse_device_id: str | None = None


@dataclass
class ConfigEntryRuntimeData:
    """Holds runtime data for a Device Pulse config entry."""

    integration: utils.IntegrationData
    monitored: dict[str, ConfigMonitoredDeviceData] = field(default_factory=dict)
    unresolved_device_ids: set[str] = field(default_factory=set)
    reload_task: asyncio.Task[Any] | None = None


def _coerce_log_level(value: Any, default: int) -> int:
    """Return a logging level accepted by Logger.log."""
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        if value.isdecimal():
            return int(value)
    return default


async def _async_handle_reset_total_failed_pings_service(
    hass: HomeAssistant,
    call: ServiceCall,
) -> None:
    """Handle the reset total failed pings service."""
    target_selection = target_helpers.TargetSelection(call.data)
    if not target_selection.has_any_target:
        raise ServiceValidationError(
            "No entity, device, area, floor, or label target provided"
        )

    referenced = target_helpers.async_extract_referenced_entity_ids(
        hass,
        target_selection,
        primary_entities_only=False,
    )
    entity_registry = er.async_get(hass)
    entity_ids = referenced.referenced | referenced.indirectly_referenced
    reset_devices: set[str] = set()

    for entity_id in entity_ids:
        entity_entry = entity_registry.async_get(entity_id)
        if not utils.is_tagged_entity_entry(
            entity_entry,
            ENTITY_TAG_TOTAL_FAILED_PINGS_COUNT,
        ):
            continue

        device_id = entity_entry.device_id
        if not device_id:
            raise ServiceValidationError(f"Device not found for entity: {entity_id}")

        if device_id in reset_devices:
            continue

        config_entry = hass.config_entries.async_get_entry(entity_entry.config_entry_id)
        runtime_data = getattr(config_entry, "runtime_data", None)
        if runtime_data:
            for monitored in runtime_data.monitored.values():
                if monitored.pulse_device_id == device_id:
                    monitored.coordinator.reset_total_failed_pings(entity_id)
                    reset_devices.add(device_id)
                    break
        if device_id not in reset_devices:
            raise ServiceValidationError(
                f"Device Pulse coordinator not found for entity: {entity_id}"
            )

    if not reset_devices:
        raise ServiceValidationError(
            "No Device Pulse total failed pings sensors found in target"
        )


async def _async_get_or_create_integration(
    hass: HomeAssistant, domain: str, zc: zeroconf.models.HaZeroconf | None = None
) -> utils.IntegrationData:
    """Return integration data, refreshing the cache or creating a fallback."""
    integrations = hass.data[DATA_CONFIG_KEY].integrations
    if integration := integrations.get(domain):
        return integration

    if zc is None:
        zc = await zeroconf.async_get_instance(hass)

    integrations = await utils.get_valid_integrations_for_monitoring(hass, zc)
    hass.data[DATA_CONFIG_KEY].integrations = integrations

    if integration := integrations.get(domain):
        return integration

    friendly_name = await utils.async_get_integration_name(hass, domain)
    integration = utils.IntegrationData(domain, friendly_name, 0, False)
    integrations[domain] = integration
    return integration


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration."""
    # Determine if privileged ICMP ping is available
    ping_icmp_privileged = await _can_use_icmp_lib_with_privilege()
    _LOGGER.info("Privileged ICMP ping available: %s", ping_icmp_privileged)

    # Check if arping is available for ARP ping support
    if ping_arp_available := await utils.is_arping_available(hass):
        _LOGGER.info("ARP ping support available (arping command found)")
    else:
        _LOGGER.warning(
            "ARP ping support not available (arping command not found). "
            "Install iputils-arping package to enable ARP ping functionality"
        )

    zc = await zeroconf.async_get_instance(hass)
    # Build initial list of integrations valid for monitoring
    integrations = await utils.get_valid_integrations_for_monitoring(hass, zc)
    _LOGGER.info("Found %d valid integrations for monitoring: %s",
        len(integrations),
        [integration.friendly_name for integration in integrations.values()]
    )
    # Store in hass data
    hass.data[DATA_CONFIG_KEY] = ConfigData(
        ping_icmp_privileged,
        ping_arp_available,
        integrations
    )

    # Register listeners for device registry updates
    hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, partial(_device_registry_updated, hass=hass))
    # Register listener for state changes of our entities
    event.async_track_state_change_filtered(
        hass, event.TrackStates(
            all_states=False,
            entities=set(),
            domains={"binary_sensor"}
        ),
        partial(_state_changed, hass=hass)
    )
    # Register service for total failed pings reset
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESET_TOTAL_FAILED_PINGS,
        partial(_async_handle_reset_total_failed_pings_service, hass),
        schema=RESET_TOTAL_FAILED_PINGS_SCHEMA,
    )

    websocket_api.async_setup(hass)

    return True


async def async_setup_entry(
    hass: HomeAssistant, config_entry: ConfigEntry[ConfigEntryRuntimeData]
) -> bool:
    """Set up Device Pulse from a config entry."""
    entry_type = config_entry.data.get(CONF_ENTRY_TYPE)
    # Create network summary entry if not already exists
    # Setup device ping coordinators used by all platforms
    if entry_type in [ENTRY_TYPE_INTEGRATION, ENTRY_TYPE_CUSTOM_GROUP]:
        await _ensure_network_summary_entry_exists(hass)

        device_registry = dr.async_get(hass)
        zc = await zeroconf.async_get_instance(hass)

        if entry_type == ENTRY_TYPE_INTEGRATION:
            # Get integration domain to monitor
            domain = config_entry.data.get(CONF_INTEGRATION)
            # Push monitored domain to hass data
            hass.data[DATA_CONFIG_KEY].monitored.update({domain: ConfigMonitoredIntegrationData(domain, config_entry.entry_id)})
            # If domain is not into cached integrations list, update it
            if domain not in hass.data[DATA_CONFIG_KEY].integrations:
                hass.data[DATA_CONFIG_KEY].integrations = await utils.get_valid_integrations_for_monitoring(hass, zc)
                _LOGGER.info("Update cache: found %d valid integrations for monitoring: %s",
                    len(hass.data[DATA_CONFIG_KEY].integrations),
                    [integration.friendly_name for integration in hass.data[DATA_CONFIG_KEY].integrations.values()]
                )
            # Get integration data (fallback if still missing)
            integration = await _async_get_or_create_integration(hass, domain, zc)

            device_mode = config_entry.options.get(CONF_DEVICE_SELECTION_MODE, DEVICE_SELECTION_ALL)
            selected_devices = config_entry.options.get(CONF_SELECTED_DEVICES, [])

            # Find all valid devices related to the monitored integration
            devices = await utils.get_integration_devices_valid(hass, integration)
            selected_devices = utils.resolve_selected_devices(devices, selected_devices)

            _LOGGER.info("[%s] Setting-Up Monitors:", integration.friendly_name)
            _LOGGER.info("[%s]   Mode: %s", integration.friendly_name, device_mode)
            _LOGGER.info("[%s]   Devices: %s", integration.friendly_name, selected_devices or "None")
        else:
            group_id = config_entry.data.get(CONF_GROUP_ID)
            group_name = config_entry.options.get(CONF_GROUP_NAME)
            group_devices_list = config_entry.options.get(CONF_GROUP_DEVICES_LIST)

            devices = []
            for group_device in group_devices_list:
                device = device_registry.async_get_or_create(
                    config_entry_id=config_entry.entry_id,
                    identifiers={(DOMAIN, group_device.get(CONF_GROUP_DEVICE_ID))},
                    name=group_device.get(CONF_GROUP_DEVICE_NAME),
                )
                devices.append(device)

            domain = f"{DOMAIN}_group_{group_id}"
            integration = utils.IntegrationData(domain, group_name, len(devices), True)

            device_mode = None
            selected_devices = []

            _LOGGER.info("[%s] Setting-Up Monitors:", group_name)

        # Create runtime data for the config entry
        config_entry.runtime_data = ConfigEntryRuntimeData(integration)

        ping_attempts_before_failure: int = int(config_entry.options.get(CONF_PING_ATTEMPTS_BEFORE_FAILURE, DEFAULT_PING_ATTEMPTS_BEFORE_FAILURE))
        ping_requests_per_attempt: int = int(config_entry.options.get(CONF_PING_REQUESTS_PER_ATTEMPT, DEFAULT_PING_REQUESTS_PER_ATTEMPT))
        ping_interval: int = int(config_entry.options.get(CONF_PING_INTERVAL, DEFAULT_PING_INTERVAL))
        ping_method: str = config_entry.options.get(CONF_PING_METHOD, DEFAULT_PING_METHOD)
        log_level_failed_pings = _coerce_log_level(
            config_entry.options.get(
                CONF_LOG_LEVEL_FAILED_PINGS, DEFAULT_LOG_LEVEL_FAILED_PINGS
            ),
            DEFAULT_LOG_LEVEL_FAILED_PINGS,
        )
        log_level_device_offline = _coerce_log_level(
            config_entry.options.get(
                CONF_LOG_LEVEL_DEVICE_OFFLINE, DEFAULT_LOG_LEVEL_DEVICE_OFFLINE
            ),
            DEFAULT_LOG_LEVEL_DEVICE_OFFLINE,
        )

        _LOGGER.info("[%s]   Attempts Before Failure: %d", integration.friendly_name, ping_attempts_before_failure)
        _LOGGER.info("[%s]   Requests per Attempt: %d", integration.friendly_name, ping_requests_per_attempt)
        _LOGGER.info("[%s]   Interval: %ds", integration.friendly_name, ping_interval)
        _LOGGER.info("[%s]   Ping Method: %s", integration.friendly_name, ping_method)
        _LOGGER.info("[%s]   Failed Pings Log Level: %s",integration.friendly_name, logging.getLevelName(log_level_failed_pings))
        _LOGGER.info("[%s]   Device Offline Log Level: %s",integration.friendly_name, logging.getLevelName(log_level_device_offline))
        _LOGGER.info("[%s] Found [%d] valid devices", integration.friendly_name, len(devices))

        # Determine the ICMP ping client based on method and privileges
        ping_icmp: type[PingDataICMPLib | PingDataSubProcess]
        ping_icmp_privileged = hass.data[DATA_CONFIG_KEY].ping_icmp_privileged
        ping_icmp = PingDataSubProcess if ping_icmp_privileged is None else PingDataICMPLib

        ping_arp: type[PingDataARP] | None = None
        if ping_method == PING_METHOD_ARP:
            # Verify arping is available when the ARP method is selected
            if not hass.data[DATA_CONFIG_KEY].ping_arp_available:
                _LOGGER.error(
                    "[%s] ARP ping method selected but arping command not found. "
                    "Please install iputils-arping package. Falling back to ICMP ping",
                    integration.friendly_name,
                )
            else:
                ping_arp = PingDataARP

        for device in devices:
            if device_mode == DEVICE_SELECTION_EXCLUDE and device.id in selected_devices:
                _LOGGER.warning("[%s]   Device excluded [%s]", integration.friendly_name, device.name)
                continue
            if device_mode == DEVICE_SELECTION_INCLUDE and device.id not in selected_devices:
                _LOGGER.warning("[%s]   Device not included [%s]", integration.friendly_name, device.name)
                continue

            # Extract host for the device
            host, host_source = await utils.extract_device_host(hass, device, zc)

            if host:
                # For ARP ping, check if device ip address is in local subnet,
                # otherwise fallback to ICMP ping
                if ping_arp and (resolved_ip := await utils.is_host_in_local_subnet(hass, host)):
                    ping_instance = PingDataARP(hass, resolved_ip, ping_requests_per_attempt)
                else:
                    ping_instance = ping_icmp(hass, host, ping_requests_per_attempt, ping_icmp_privileged)

                coordinator = DevicePingCoordinator(
                    hass,
                    config_entry,
                    integration,
                    device,
                    host_source,
                    ping_instance,
                    ping_attempts_before_failure,
                    ping_requests_per_attempt,
                    ping_interval,
                    log_level_failed_pings,
                    log_level_device_offline,
                )
                await coordinator.async_config_entry_first_refresh()

                config_entry.runtime_data.monitored.update({device.id: ConfigMonitoredDeviceData(device, coordinator)})

                _LOGGER.info(
                    "[%s] Created monitor for [%s] at [%s] - Initial state: {%s}",
                        integration.friendly_name,
                    device.name,
                    host,
                    "CONNECTED" if coordinator.data.is_alive else "DISCONNECTED",
                )
            else:
                # A failed lookup at startup is not a request to delete existing entities.
                config_entry.runtime_data.unresolved_device_ids.update(
                    match.id for match in utils.get_pulse_devices(device_registry, device, config_entry.entry_id)
                )
                _LOGGER.warning("[%s] Could not extract Host for device [%s]",integration.friendly_name, device.name)

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    if entry_type in (ENTRY_TYPE_INTEGRATION, ENTRY_TYPE_CUSTOM_GROUP):
        for monitored in config_entry.runtime_data.monitored.values():
            source = monitored.device
            if entry_type == ENTRY_TYPE_CUSTOM_GROUP:
                monitored.pulse_device_id = source.id
                continue
            # HA now registers our entities on a separate device owned by this entry.
            matches = utils.get_pulse_devices(device_registry, source, config_entry.entry_id)
            if len(matches) == 1:
                monitored.pulse_device_id = matches[0].id
                _sync_device_disabled(device_registry, matches[0], source.disabled)
        utils.remove_orphan_devices(hass, config_entry)

    return True


def _sync_device_disabled(
    registry: dr.DeviceRegistry, pulse_device: dr.DeviceEntry, disabled: bool
) -> None:
    """Mirror the source state without overriding user or config entry choices."""
    if pulse_device.disabled_by not in (None, dr.DeviceEntryDisabler.INTEGRATION):
        return
    if pulse_device.disabled != disabled:
        registry.async_update_device(
            pulse_device.id, disabled_by=dr.DeviceEntryDisabler.INTEGRATION if disabled else None
        )


async def _device_registry_updated(device_event: Event, hass: HomeAssistant) -> None:
    """Follow source devices only. Home Assistant manages their config entry state."""
    device_id = device_event.data.get("device_id")
    if not device_id:
        return

    action = device_event.data["action"]
    monitored = hass.data[DATA_CONFIG_KEY].monitored
    registry = dr.async_get(hass)
    if action == "remove":
        # The source device is no longer in the registry. Locate its active monitor.
        for item in monitored.values():
            config_entry = hass.config_entries.async_get_entry(item.config_entry_id)
            runtime = getattr(config_entry, "runtime_data", None)
            if runtime and device_id in runtime.monitored:
                break
        else:
            return
    else:
        device = registry.async_get(device_id, include_child_devices=False)
        if not device:
            return
        owner = hass.config_entries.async_get_entry(device.config_entry_id)
        if not owner or owner.domain not in monitored:
            return
        config_entry = hass.config_entries.async_get_entry(monitored[owner.domain].config_entry_id)
        runtime = getattr(config_entry, "runtime_data", None)
        if not runtime:
            return
        if action == "update":
            monitor = runtime.monitored.get(device_id)
            if monitor and monitor.pulse_device_id and event_changes_has_key(device_event, "disabled_by"):
                if pulse_device := registry.async_get(monitor.pulse_device_id):
                    _sync_device_disabled(registry, pulse_device, device.disabled)
            return
        if action != "create":
            return

    if runtime.reload_task:
        runtime.reload_task.cancel()

    async def delayed_reload() -> None:
        await asyncio.sleep(2)
        runtime.reload_task = None
        await hass.config_entries.async_reload(config_entry.entry_id)

    runtime.reload_task = hass.async_create_task(delayed_reload())


async def _state_changed(
    state_event: Event[event.EventStateChangedData],
    hass: HomeAssistant,
) -> None:
    old_state = state_event.data.get("old_state")
    new_state = state_event.data.get("new_state")
    # We are only looking for state changes
    if old_state and new_state and old_state.state == new_state.state:
        return

    entity_registry = er.async_get(hass)
    # Get entity entry from the registry
    if not (entity_entry := entity_registry.async_get(state_event.data.get("entity_id"))):
        return

    # Check if the entity belongs to integration and is the ping status entity
    if not utils.is_tagged_entity_entry(entity_entry, ENTITY_TAG_PING_STATUS):
        return

    _LOGGER.debug(
        "State changed for entity [%s] from [%s] to [%s]",
        entity_entry.name or entity_entry.original_name,
        old_state.state if old_state else None,
        new_state.state if new_state else None,
    )

    hass.bus.async_fire(EVENT_PING_STATUS_UPDATED, state_event.data)


async def _ensure_network_summary_entry_exists(hass: HomeAssistant) -> None:
    """Ensure network summary entry exists."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.unique_id == NETWORK_SUMMARY_ENTRY_ID:
            return

    _LOGGER.info("Creating network summary entry")
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "network_summary"},
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_NETWORK_SUMMARY},
    )


def event_changes_has_key(evt: Event, key: str) -> bool:
    """Check if changes dict has disabled_by key."""
    changes = evt.data.get("changes")

    return isinstance(changes, dict) and key in changes


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_INTEGRATION:
        domain = entry.data.get(CONF_INTEGRATION)
        hass.data[DATA_CONFIG_KEY].monitored.pop(domain)
        if entry.runtime_data.reload_task:
            entry.runtime_data.reload_task.cancel()

    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle removal of an entry."""
