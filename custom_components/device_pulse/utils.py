"""Utility functions for Device Pulse integration."""
from dataclasses import dataclass
import ipaddress
import logging
import re
import socket
from zeroconf.asyncio import AsyncServiceInfo

from homeassistant.config_entries import ConfigEntry, SOURCE_ZEROCONF
from homeassistant.components import zeroconf
from homeassistant.components.network import async_get_adapters, async_get_source_ip, Adapter
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_registry import RegistryEntry as EntityEntry

from .const import (
    DOMAIN,
    ENTITY_TAG_PING_STATUS,
    ENTITY_TAG_PINGS_FAILED_COUNT,
    ENTITY_TAG_TOTAL_FAILED_PINGS_COUNT,
    ENTITY_TAG_RESET_TOTAL_FAILED_PINGS,
    ENTITY_TAG_DISCONNECTED_SINCE,
    ENTITY_TAG_LAST_RESPONSE_TIME,
    HOST_PARAM_NAMES,
    CONF_ENTRY_TYPE,
    ENTRY_TYPE_CUSTOM_GROUP,
    CONF_GROUP_DEVICES_LIST,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_DEVICE_HOST,
    HOST_SOURCE_MANUAL_ENTRY,
    HOST_SOURCE_CUSTOM_RESOLVER,
    HOST_SOURCE_CONFIG_ENTRY,
    HOST_SOURCE_ZEROCONF,
)
from .host_resolvers import resolve as resolve_host

_LOGGER = logging.getLogger(__name__)


async def async_get_integration_name(hass: HomeAssistant, domain: str) -> str:
    """Return the friendly name for an integration."""
    try:
        integration = await async_get_integration(hass, domain)
    except Exception:  # noqa: BLE001
        return domain.replace("_", " ").title()
    else:
        return integration.name

@dataclass
class IntegrationData:
    """Holds integration data."""
    domain: str
    friendly_name: str
    device_count: int
    custom_group: bool

async def get_valid_integrations_for_monitoring(hass: HomeAssistant, zc: zeroconf.models.HaZeroconf) -> dict[str, IntegrationData]:
    """Find all integrations that have devices with a hostname or IP address in the configuration."""
    device_registry = dr.async_get(hass)
    integrations: dict[str, IntegrationData] = {}

    all_devices = list(device_registry.devices)

    for device in all_devices:
        if not is_device_valid_for_monitoring(hass, device_registry, device):
            continue
        # Get the config entry for the device
        device_config_entry = hass.config_entries.async_get_entry(device.config_entry_id)
        # Check if the configuration contains a valid Host parameter
        host, _ = await extract_device_host(hass, device, zc, device_config_entry)

        if host and device_config_entry.domain not in integrations:
            # Get the friendly name of the integration
            friendly_name = await async_get_integration_name(hass, device_config_entry.domain)
            integrations[device_config_entry.domain] = IntegrationData(device_config_entry.domain, friendly_name, 0, False)

        if host:
            # Increment the device count for the integration
            integrations[device_config_entry.domain].device_count += 1

    return integrations

async def _async_get_host_from_zeroconf(zc: zeroconf.models.HaZeroconf, config_entry: ConfigEntry) -> str | None:
    try:
        service_type = config_entry.discovery_keys["zeroconf"][0].key[0]
        service_name = config_entry.discovery_keys["zeroconf"][0].key[1]
    except Exception:
        _LOGGER.warning("Unable to get zeroconf discovery info for [%s][%s]: %s", config_entry.domain, config_entry.title, config_entry.discovery_keys)
        return None

    service_info = AsyncServiceInfo(service_type, service_name)

    if await service_info.async_request(zc, timeout=1500):
        for address in service_info.addresses:
            if len(address) == 4:
                return str(ipaddress.IPv4Address(address))

    return None


def resolve_selected_devices(devices: list[dr.DeviceEntry], selected: list[str]) -> list[str]:
    """Resolve saved composite IDs only within the monitored integration."""
    if not selected:
        return []
    replacements: dict[str, list[str]] = {}
    for device in devices:
        if device.composite_device_id:
            replacements.setdefault(device.composite_device_id, []).append(device.id)
    resolved = (current for saved in selected for current in replacements.get(saved, [saved]))
    return list(dict.fromkeys(resolved))


def get_pulse_devices(
    registry: dr.DeviceRegistry, source: dr.DeviceEntry, entry_id: str
) -> list[dr.DeviceEntry]:
    """Find devices owned by this monitor, including pre-split associations."""
    matches = registry.async_get_devices(
        identifiers=source.identifiers, connections=source.connections, config_entry_id=entry_id
    )
    if source.composite_device_id and len(matches) != 1:
        siblings = registry.async_get_devices_for_composite_device_id(source.composite_device_id)
        return [device for device in siblings if device.config_entry_id == entry_id] or matches
    return matches


def resolve_device_identifier(
    hass: HomeAssistant, config_entry: ConfigEntry, device: dr.DeviceEntry, domain: str
) -> tuple[str, dict[str, list[str]]]:
    """Prefer registered IDs over the arbitrary order of device identifiers."""
    if len(device.identifiers) <= 1 and not device.composite_device_id:
        return next(iter(device.identifiers), (None, device.id))[1], {}

    ordered = sorted(device.identifiers, key=lambda item: (item[0] != domain, item))
    candidates = dict.fromkeys(identifier for _, identifier in ordered)
    if not candidates:
        candidates[device.id] = None
    conflicts: set[str] = set()
    registry = er.async_get(hass)
    # A split can drop identifiers from the source. Its Device Pulse sibling
    # still owns the original entities, including any disabled by the user.
    legacy = []
    if device.composite_device_id:
        matches = get_pulse_devices(dr.async_get(hass), device, config_entry.entry_id)
        if len(matches) == 1:
            legacy = er.async_entries_for_device(registry, matches[0].id, include_disabled_entities=True)
    existing: dict[str, list[str]] = {}
    preferred = None
    # Ping is always enabled. Keep any different historical ID for each optional entity.
    for platform, tag in (
        ("binary_sensor", ENTITY_TAG_PING_STATUS),
        ("sensor", ENTITY_TAG_PINGS_FAILED_COUNT),
        ("sensor", ENTITY_TAG_TOTAL_FAILED_PINGS_COUNT),
        ("sensor", ENTITY_TAG_DISCONNECTED_SINCE),
        ("sensor", ENTITY_TAG_LAST_RESPONSE_TIME),
        ("button", ENTITY_TAG_RESET_TOTAL_FAILED_PINGS),
    ):
        for entry in legacy:
            if (
                entry.config_entry_id == config_entry.entry_id
                and entry.platform == DOMAIN
                and entry.domain == platform
                and entry.unique_id.startswith(f"{DOMAIN}_")
                and entry.unique_id.endswith(f"_{tag}")
            ):
                identifier = entry.unique_id.removeprefix(f"{DOMAIN}_").removesuffix(f"_{tag}")
                candidates[identifier] = None
        for identifier in candidates:
            unique_id = f"{DOMAIN}_{identifier}_{tag}"
            entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
            if not entity_id or not (entry := registry.async_get(entity_id)):
                continue
            if entry.config_entry_id != config_entry.entry_id:
                conflicts.add(identifier)
                continue
            if preferred is None:
                preferred = identifier
            existing.setdefault(tag, []).append(unique_id)
        if len(existing.get(tag, ())) > 1:
            _LOGGER.warning("Preserving multiple registered IDs for device %s (%s)", device.id, tag)

    if preferred is None or preferred in conflicts:
        preferred = next((value for value in candidates if value not in conflicts), device.id)
    return preferred, existing


def remove_config_entry_orphan_entities(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entities: list[Entity],
    domain: str,
) -> None:
    """Remove orphan entities for a given config entry."""
    entity_registry = er.async_get(hass)
    integration = config_entry.runtime_data.integration
    valid_unique_ids = {valid_entry.unique_id for valid_entry in entities}
    # Protect ambiguous matches only while the corresponding entity is enabled.
    for monitored in config_entry.runtime_data.monitored.values():
        for matches in monitored.coordinator.registered_unique_ids.values():
            if matches[0] in valid_unique_ids:
                valid_unique_ids.update(matches)

    # Find all entities for this config entry that are not in the valid list
    orphan_entities = [
        entity_entry
        for entity_entry in er.async_entries_for_config_entry(entity_registry, config_entry.entry_id)
        if (
            entity_entry.unique_id not in valid_unique_ids
            and entity_entry.device_id not in config_entry.runtime_data.unresolved_device_ids
            and entity_entry.platform == DOMAIN
            and entity_entry.domain == domain
        )
    ]

    for orphan_entity in orphan_entities:
        entity_registry.async_remove(orphan_entity.entity_id)
        _LOGGER.warning(
            "[%s] Removed orphan entity [%s]",
            integration.friendly_name,
            orphan_entity.name or orphan_entity.original_name,
        )


def remove_orphan_devices(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Remove only empty Device Pulse devices after all platforms have loaded."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(device_registry, config_entry.entry_id)

    for device in devices:
        if not er.async_entries_for_device(entity_registry, device.id, include_disabled_entities=True):
            device_registry.async_remove_device(device.id)
            _LOGGER.warning(
                "[%s] Removed orphan device [%s]",
                config_entry.runtime_data.integration.friendly_name,
                device.name_by_user or device.name,
            )


async def get_integration_devices_valid(hass: HomeAssistant, integration: IntegrationData) -> list:
    """Find all valid devices for the integration including disabled ones."""
    device_registry = dr.async_get(hass)

    return [
        device
        for device in device_registry.devices
        if is_device_valid_for_monitoring(hass, device_registry, device, integration)
    ]


def is_device_valid_for_monitoring(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    device: dr.DeviceEntry,
    integration: IntegrationData | None = None,
) -> bool:
    device_name = device.name_by_user or device.name

    entry = hass.config_entries.async_get_entry(device.config_entry_id)
    if not entry:
        _LOGGER.info(
            "Device not valid: %s (config_entry_id %s not found)",
            device_name,
            device.config_entry_id,
        )
        return False

    # Skip our own devices
    if entry.domain == DOMAIN:
        return False

    # Filter device by integration
    if integration and entry.domain != integration.domain:
        return False

    # Exclude devices connected through another device
    if device.via_device_id:
        # If the parent device's config entry is different from the current device's,
        # the current device is considered valid. This ensures that devices managed by different
        # config entries are not excluded, even if they are linked as parent/child.
        # For example, the Fritz!Box integration performs internal matching to associate devices
        # (e.g., a Tasmota device connected via Wi-Fi to the router) as children of its own devices.
        # This logic prevents such associations from invalidating the current device.
        connected_device = device_registry.async_get(device.via_device_id)
        if connected_device and connected_device.config_entry_id == device.config_entry_id:
            _LOGGER.debug(
                "Device not valid: %s (connected via_device_id: %s, %s)",
                device_name,
                device.via_device_id,
                connected_device.name_by_user or connected_device.name,
            )
            return False

    return True


def is_tagged_entity_entry(entry: EntityEntry, tag: str) -> bool:
    """Check if entity is a tagged entity entry of the integration."""
    return (
        entry
        and entry.platform == DOMAIN
        and tag in entry.unique_id
    )

def is_valid_ip(value: str) -> bool:
    """Check if a value is a valid IPv4 address."""
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False

def is_valid_hostname_or_ip(value) -> bool:
    """Check if a value is a valid hostname or IP address."""
    if is_valid_ip(value):
        return True

    # Check hostname (RFC 1123)
    hostname_regex = re.compile(
        r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)(?:\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*\.?$"
    )
    if hostname_regex.match(value):
        return True

    return False

async def extract_device_host(
    hass: HomeAssistant, device: dr.DeviceEntry, zc: zeroconf.models.HaZeroconf, device_config_entry: ConfigEntry | None = None
) -> tuple[str | None, str | None]:
    """Extract Host for device based on integration type."""
    # Get the config entry for the device
    device_config_entry = device_config_entry or hass.config_entries.async_get_entry(
        device.config_entry_id
    )

    host = None
    source = None

    if device_config_entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_CUSTOM_GROUP:
        group_devices = device_config_entry.options.get(CONF_GROUP_DEVICES_LIST)
        for group_device in group_devices:
            if next(iter(device.identifiers))[1] == group_device.get(CONF_GROUP_DEVICE_ID):
                host = group_device.get(CONF_GROUP_DEVICE_HOST)
                source = HOST_SOURCE_MANUAL_ENTRY
                break
    # Check if there is a Host Resolver for the integration
    elif host := await resolve_host(device_config_entry, device):
        source = HOST_SOURCE_CUSTOM_RESOLVER
        _LOGGER.debug("Found Host '%s' with host resolver for device %s", host, device.name)
    else:
        for param_name in HOST_PARAM_NAMES:
            if param_name in device_config_entry.data:
                host = device_config_entry.data[param_name]
                source = HOST_SOURCE_CONFIG_ENTRY
                _LOGGER.debug("Found Host '%s' in data parameter '%s' for device %s",host, param_name, device.name)
                break
            if param_name in device_config_entry.options:
                host = device_config_entry.options[param_name]
                source = HOST_SOURCE_CONFIG_ENTRY
                _LOGGER.debug("Found Host '%s' in options parameter '%s' for device %s",host, param_name, device.name)
                break

    # Last chance, check if device was added through zeroconf and query it
    if not host and device_config_entry.source == SOURCE_ZEROCONF:
        if host := await _async_get_host_from_zeroconf(zc, device_config_entry):
            source = HOST_SOURCE_ZEROCONF
            _LOGGER.debug("Found Host '%s' from zeroconf for device %s", host, device.name)

    # Validate the host value
    return (host, source) if host and is_valid_hostname_or_ip(host) else (None, None)

def format_duration(seconds: float) -> str:
    """Convert a duration in seconds into a human-readable string (%d %h %m %s)."""
    seconds = round(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)

    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")

    parts.append(f"{secs}s")

    return " ".join(parts)


async def resolve_hostname_to_ip(hass: HomeAssistant, hostname: str) -> str | None:
    """Resolve a hostname to an IP address."""
    try:
        # Use executor to avoid blocking the event loop
        ip_address = await hass.async_add_executor_job(
            socket.gethostbyname, hostname
        )
        _LOGGER.debug("Resolved hostname %s to IP %s", hostname, ip_address)
        return ip_address
    except socket.gaierror as err:
        _LOGGER.debug("Failed to resolve hostname %s: %s", hostname, err)
        return None
    except Exception as err:
        _LOGGER.warning("Unexpected error resolving hostname %s: %s", hostname, err)
        return None

async def is_arping_available(hass: HomeAssistant) -> bool:
    """Check if arping command is available on the system."""
    import shutil

    try:
        # Check if arping is in PATH
        # noinspection PyUnresolvedReferences,PyTypeChecker
        arping_path = await hass.async_add_executor_job(shutil.which, "arping")
        if arping_path:
            _LOGGER.debug("arping command found at: %s", arping_path)
            return True

        _LOGGER.debug("arping command not found in system PATH")
        return False
    except Exception as err:
        _LOGGER.warning("Error checking arping availability: %s", err)
        return False

async def get_network_adapter_for_ip(hass: HomeAssistant, ip_address: str) -> tuple[Adapter | None, str | None, int | None]:
    """Get the network adapter for an IP address, returns also HA IP address and netmask."""
    ha_ip = await async_get_source_ip(hass, target_ip=ip_address)
    if not ha_ip:
        _LOGGER.debug("Cannot determine Home Assistant IP address")
        return None, None, None

    # Get network adapters information to retrieve actual subnet mask
    adapters = await async_get_adapters(hass)
    if not adapters:
        _LOGGER.debug("Cannot retrieve network adapters information")
        return None, None, None

    # Find the adapter that has the HA IP and get its subnet mask
    for adapter in adapters:
        for ip_info in adapter.get("ipv4", []):
            if ip_info.get("address") == ha_ip:
                return adapter, ha_ip, ip_info.get("network_prefix")

    return None, None, None


async def is_host_in_local_subnet(hass: HomeAssistant, host: str) -> bool | str:
    """Check if a host (IP or hostname) is in the same subnet as Home Assistant.
    If true, returns the IP address of the host. Otherwise, returns False.
    """
    try:
        # Resolve the hostname if needed
        if not is_valid_ip(host):
            host_ip = await resolve_hostname_to_ip(hass, host)
            if not host_ip:
                _LOGGER.debug("Cannot determine subnet for hostname %s: resolution failed", host)
                return False
        else:
            host_ip = host

        # Find the adapter that has the HA IP and get its subnet mask
        adapter, ha_ip, ha_netmask = await get_network_adapter_for_ip(hass, host_ip)
        if not adapter:
            _LOGGER.debug("Cannot determine subnet for IP %s: no matching adapter found", host_ip)
            return False

        # Create networks with actual subnet mask
        host_network = ipaddress.IPv4Network(f"{host_ip}/{ha_netmask}", strict=False)
        ha_network = ipaddress.IPv4Network(f"{ha_ip}/{ha_netmask}", strict=False)

        in_same_subnet = host_network == ha_network

        _LOGGER.debug(
            "Subnet check: host=%s (%s), HA=%s (%s), mask=/%s, same_subnet=%s",
            host,
            host_network,
            ha_ip,
            ha_network,
            ha_netmask,
            in_same_subnet,
        )

        return host_ip if in_same_subnet else False

    except (ValueError, ipaddress.AddressValueError) as err:
        _LOGGER.debug("Error checking subnet for %s: %s", host, err)
        return False
    except Exception as err:
        _LOGGER.warning("Unexpected error checking subnet for %s: %s", host, err)
        return False


async def check_integration_devices_support_arp_ping(
    hass: HomeAssistant, devices: list[dr.DeviceEntry], zc: zeroconf.models.HaZeroconf
) -> tuple[bool, str | None]:
    """Check if at least one device in the list supports ARP ping (is in the local subnet).

    Returns:
        tuple[bool, str | None]: (supports_arp, reason_if_not_supported)
    """
    # First, check if arping is available
    if not await is_arping_available(hass):
        _LOGGER.debug("arping not available, ARP ping not supported")
        return False, "arping_not_installed"

    # Then check if any device is in the local subnet
    for device in devices:
        host, _ = await extract_device_host(hass, device, zc)
        if host and await is_host_in_local_subnet(hass, host):
            return True, None

    return False, "no_local_devices"

async def check_custom_group_devices_support_arp_ping(hass: HomeAssistant, devices: list[dict]) -> tuple[bool, str | None]:
    """Check if any device in the custom group supports ARP ping

    Returns:
        tuple[bool, str | None]: (supports_arp, reason_if_not_supported)
    """
    # First, check if arping is available
    if not await is_arping_available(hass):
        _LOGGER.debug("arping not available, ARP ping not supported")
        return False, "arping_not_installed"

    # Then check if any device is in the local subnet
    for device in devices:
        host = device.get(CONF_GROUP_DEVICE_HOST)
        if host and await is_host_in_local_subnet(hass, host):
            return True, None

    return False, "no_local_devices"
