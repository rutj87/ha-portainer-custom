"""The Portainer integration."""

from datetime import timedelta
import logging
from typing import TYPE_CHECKING

from pyportainer import Portainer, PortainerImageWatcher
from pyportainer.exceptions import (
    PortainerAuthenticationError,
    PortainerConnectionError,
    PortainerError,
    PortainerTimeoutError,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_API_KEY,
    CONF_API_TOKEN,
    CONF_HOST,
    CONF_URL,
    CONF_VERIFY_SSL,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_create_clientsession
import homeassistant.helpers.config_validation as cv
import homeassistant.helpers.device_registry as dr
try:
    from homeassistant.helpers.device_registry import AnyDeviceEntry
except ImportError:
    from homeassistant.helpers.device_registry import DeviceEntry as AnyDeviceEntry  # type: ignore[attr-defined]
import homeassistant.helpers.entity_registry as er
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .const import (
    API_MAX_RETRIES,
    CONF_ENABLE_BUTTONS,
    CONF_ENABLE_CONTAINER_SENSORS,
    CONF_ENABLE_SWITCHES,
    CONF_ENABLE_UPDATES,
    CONF_ENABLE_VOLUMES,
    CONF_ENDPOINTS,
    DOMAIN,
)
from .coordinator import (
    PortainerCoordinator,
    PortainerDockerDiskSpaceCoordinator,
    PortainerSystemVersionCoordinator,
)
from .services import async_setup_services

_PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type PortainerConfigEntry = ConfigEntry[PortainerCoordinator]

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: PortainerConfigEntry) -> bool:
    """Set up Portainer from a config entry."""

    session = async_create_clientsession(
        hass=hass, verify_ssl=entry.data[CONF_VERIFY_SSL]
    )

    client = Portainer(
        api_url=entry.data[CONF_URL],
        api_key=entry.data[CONF_API_TOKEN],
        session=session,
        request_timeout=10,
        max_retries=API_MAX_RETRIES,
    )
    watcher = PortainerImageWatcher(client, interval=timedelta(hours=24))

    coordinator = PortainerCoordinator(hass, entry, client)
    coordinator.watcher = watcher
    await coordinator.async_config_entry_first_refresh()

    docker_system_df_client = Portainer(
        api_url=entry.data[CONF_URL],
        api_key=entry.data[CONF_API_TOKEN],
        session=session,
        request_timeout=120,
        max_retries=API_MAX_RETRIES,
    )

    docker_disk_space_coordinator = PortainerDockerDiskSpaceCoordinator(
        hass, entry, docker_system_df_client
    )
    coordinator.docker_disk_space = docker_disk_space_coordinator

    system_version_coordinator = PortainerSystemVersionCoordinator(hass, entry, client)
    coordinator.system_version = system_version_coordinator

    entry.runtime_data = coordinator

    # Register the endpoint and stack devices up front so that container, stack and
    # volume entities can deterministically resolve them as their via device when
    # their platforms are set up below, regardless of platform/entity add order.
    coordinator.async_register_endpoint_and_stack_devices(
        coordinator.data,
        set(coordinator.data),
        {
            (endpoint_id, stack_name, stack_data.stack.id)
            for endpoint_id, endpoint_data in coordinator.data.items()
            for stack_name, stack_data in endpoint_data.stacks.items()
        },
    )

    # Clean up entities and devices excluded by options
    async_cleanup_excluded_entities(hass, entry)

    # Listen for options changes and reload
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)

    async def _defer_initial_refreshes(_: HomeAssistant) -> None:
        """Defer the first refresh until Home Assistant has started."""
        hass.async_create_task(
            docker_disk_space_coordinator.async_refresh(),
            "portainer_docker_disk_space_initial_refresh",
        )
        if entry.options.get(CONF_ENABLE_UPDATES, False):
            hass.async_create_task(
                system_version_coordinator.async_refresh(),
                "portainer_system_version_initial_refresh",
            )

    # On lower-end hardware, the DF endpoint can take long, and the version check
    # waits for GitHub. Do not block the setup, but defer both until HA has started.
    # Registered after the platforms, so the DF refresh sees the enabled entities.
    entry.async_on_unload(async_at_started(hass, _defer_initial_refreshes))

    if entry.options.get(CONF_ENABLE_UPDATES, False):
        @callback
        def _start_watcher(_hass: HomeAssistant) -> None:
            """Start the image watcher in the event loop."""
            watcher.start()

        @callback
        def _stop_watcher(_event: Event) -> None:
            """Stop the image watcher in the event loop."""
            watcher.stop()

        entry.async_on_unload(async_at_started(hass, _start_watcher))
        entry.async_on_unload(watcher.stop)
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop_watcher)
        )

    @callback
    def _start_event_listeners(_hass: HomeAssistant) -> None:
        """Start the Docker event listeners in the event loop."""
        coordinator.async_start_event_listeners()

    @callback
    def _stop_event_listeners(_event: Event) -> None:
        """Stop the Docker event listeners in the event loop."""
        coordinator.async_stop_event_listeners()

    # Defer the event listener, to avoid a thunderherd of connections during startup
    entry.async_on_unload(async_at_started(hass, _start_event_listeners))
    entry.async_on_unload(coordinator.async_stop_event_listeners)
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop_event_listeners)
    )

    return True


async def async_reload_entry(hass: HomeAssistant, entry: PortainerConfigEntry) -> None:
    """Reload config entry when options are updated."""
    await hass.config_entries.async_reload(entry.entry_id)


@callback
def async_cleanup_excluded_entities(
    hass: HomeAssistant, entry: PortainerConfigEntry
) -> None:
    """Clean up entities and devices excluded by options."""
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    enable_volumes = entry.options.get(CONF_ENABLE_VOLUMES, False)
    enable_updates = entry.options.get(CONF_ENABLE_UPDATES, False)
    enable_container_sensors = entry.options.get(CONF_ENABLE_CONTAINER_SENSORS, True)
    enable_buttons = entry.options.get(CONF_ENABLE_BUTTONS, True)
    enable_switches = entry.options.get(CONF_ENABLE_SWITCHES, True)
    selected_endpoints = entry.options.get(CONF_ENDPOINTS)

    coordinator = entry.runtime_data
    valid_endpoint_ids = {str(ep_id) for ep_id in coordinator.data}

    removed_legacy_ids: set[str] = set()

    # 1. Clean up entities
    entities = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    for entity in entities:
        # Purge legacy v1.0.0 entities that lack endpoint_id in unique_id
        # Valid format: {entry_id}_{endpoint_id}_... where parts[1] is a digit
        parts = entity.unique_id.split("_")
        if (
            len(parts) >= 2
            and not parts[1].isdigit()
            and not entity.unique_id.endswith(
                ("_server_update", "_check_image_updates")
            )
        ):
            removed_legacy_ids.add(entity.entity_id)
            entity_registry.async_remove(entity.entity_id)
            continue

        # Check volume entities
        if not enable_volumes and (
            "_volume_" in entity.unique_id
            or entity.entity_id.endswith(("_volume_driver", "_volume_size"))
        ):
            entity_registry.async_remove(entity.entity_id)
            continue

        # Check update entities (including the check-for-updates button)
        if not enable_updates and (
            entity.domain == Platform.UPDATE
            or entity.unique_id.endswith("_check_image_updates")
        ):
            entity_registry.async_remove(entity.entity_id)
            continue

        # Check buttons
        if not enable_buttons and entity.domain == Platform.BUTTON:
            entity_registry.async_remove(entity.entity_id)
            continue

        # Check switches
        if not enable_switches and entity.domain == Platform.SWITCH:
            entity_registry.async_remove(entity.entity_id)
            continue

        # Check container sensors
        if not enable_container_sensors and entity.domain == Platform.SENSOR and (
            any(
                k in entity.unique_id
                for k in ("_cpu_usage", "_memory_", "_state", "_started", "_image")
            )
        ):
            entity_registry.async_remove(entity.entity_id)
            continue

        # Check if entity belongs to an excluded endpoint
        if selected_endpoints is not None:
            parts = entity.unique_id.split("_")
            if (
                len(parts) >= 2
                and parts[1].isdigit()
                and parts[1] not in valid_endpoint_ids
            ):
                entity_registry.async_remove(entity.entity_id)
                continue

    # Restore clean entity IDs by removing the _2 suffix caused by the legacy collisions
    if removed_legacy_ids:
        remaining_entities = er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
        for entity in remaining_entities:
            if entity.entity_id.endswith("_2"):
                clean_id = entity.entity_id[:-2]
                if clean_id in removed_legacy_ids and not entity_registry.async_get(clean_id):
                    entity_registry.async_update_entity(
                        entity.entity_id, new_entity_id=clean_id
                    )

    # 2. Clean up devices
    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    for device in devices:
        # Check volume devices
        if not enable_volumes:
            for domain, identifier in device.identifiers:
                if domain == DOMAIN and len(identifier.split("_")[-1]) == 64:
                    device_registry.async_remove_device(device.id)
                    break

        # Check devices belonging to excluded endpoints
        if selected_endpoints is not None:
            for domain, identifier in device.identifiers:
                if domain == DOMAIN:
                    parts = identifier.split("_")
                    if (
                        len(parts) >= 2
                        and parts[1].isdigit()
                        and parts[1] not in valid_endpoint_ids
                    ):
                        device_registry.async_remove_device(device.id)
                        break


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Portainer integration."""
    async_setup_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PortainerConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, entry: PortainerConfigEntry) -> bool:
    """Migrate old entry."""

    if entry.version < 2:
        data = dict(entry.data)
        data[CONF_URL] = data.pop(CONF_HOST)
        data[CONF_API_TOKEN] = data.pop(CONF_API_KEY)
        hass.config_entries.async_update_entry(entry=entry, data=data, version=2)

    if entry.version < 3:
        data = dict(entry.data)
        data[CONF_VERIFY_SSL] = True
        hass.config_entries.async_update_entry(entry=entry, data=data, version=3)

    if entry.version < 4:
        device_registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)
        devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
        for device in devices:
            # This means it's an endpoint. This can be skipped,
            # we're only interested in the containers
            if device.via_device_id is None:
                continue

            parent_devices = device_registry.async_get(device.via_device_id)
            if TYPE_CHECKING:
                assert parent_devices is not None
            for parent_device in parent_devices.identifiers:
                if parent_device[0] == DOMAIN:
                    parent_device_identifiers = parent_device
                    break

            _LOGGER.debug("Parent device identifiers: %s", parent_device_identifiers)
            endpoint_id = parent_device_identifiers[1].split("_")[-1]
            _LOGGER.debug("Endpoint ID: %s", endpoint_id)
            current_identifier = next(iter(device.identifiers))
            _LOGGER.debug("Current identifier: %s", current_identifier)
            container = current_identifier[1].split("_", 1)[1]
            _LOGGER.debug("Container name: %s", container)
            new_identifier = f"{entry.entry_id}_{endpoint_id}_{container}"
            _LOGGER.debug("New identifier: %s", new_identifier)

            new_identifiers = set(device.identifiers)
            new_identifiers.add((DOMAIN, new_identifier))

            device_registry.async_update_device(
                device.id,
                new_identifiers=new_identifiers,
            )

            # Now also update the underlying entities with the new unique_attr_id
            entities_device = er.async_entries_for_device(
                entity_registry,
                device.id,
            )
            for entity in entities_device:
                _LOGGER.debug("Handling entity: %s", entity)
                # This time we also also have a rest tail (for instance _firefly_iii_db)
                _, _, rest_tail = entity.unique_id.split("_", 2)
                new_unique_id = f"{new_identifier}_{rest_tail}"
                _LOGGER.debug("New unique ID: %s", new_unique_id)
                entity_registry.async_update_entity(
                    entity_id=entity.entity_id, new_unique_id=new_unique_id
                )

        hass.config_entries.async_update_entry(entry=entry, version=4)

    if entry.version < 5:
        client = Portainer(
            api_url=entry.data[CONF_URL],
            api_key=entry.data[CONF_API_TOKEN],
            session=async_create_clientsession(
                hass=hass, verify_ssl=entry.data[CONF_VERIFY_SSL]
            ),
        )
        try:
            system_status = await client.portainer_system_status()
        except PortainerAuthenticationError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from err
        except PortainerConnectionError as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err
        except PortainerTimeoutError as err:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="timeout_connect",
            ) from err
        except PortainerError as err:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="instance_id_failed",
            ) from err

        hass.config_entries.async_update_entry(
            entry=entry,
            unique_id=system_status.instance_id,
            version=5,
        )

    if entry.minor_version < 3:
        _async_disable_disk_space_sensors(hass, entry)
        hass.config_entries.async_update_entry(entry=entry, minor_version=3)

    return True


# Fixed at the sensors that existed when they became opt-in.
_DISK_SPACE_TRANSLATION_KEYS = {
    "container_disk_usage_reclaimable",
    "container_disk_usage_total_size",
    "image_disk_usage_reclaimable",
    "image_disk_usage_total_size",
    "volume_disk_usage_total_size",
    "volume_size",
}


@callback
def _async_disable_disk_space_sensors(
    hass: HomeAssistant, entry: PortainerConfigEntry
) -> None:
    """Disable the disk space sensors, which became opt-in as Docker computes them slowly."""
    entity_registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        if (
            reg_entry.domain == Platform.SENSOR
            and reg_entry.translation_key in _DISK_SPACE_TRANSLATION_KEYS
            and reg_entry.disabled_by in (None, er.RegistryEntryDisabler.DEVICE)
        ):
            entity_registry.async_update_entity(
                reg_entry.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: PortainerConfigEntry,
    device: AnyDeviceEntry,
) -> bool:
    """Remove a config entry from a device."""
    coordinator = entry.runtime_data
    valid_identifiers: set[tuple[str, str]] = {(DOMAIN, entry.entry_id)}

    for endpoint_id, endpoint in coordinator.data.items():
        prefix = f"{entry.entry_id}_{endpoint_id}"
        valid_identifiers.add((DOMAIN, prefix))
        valid_identifiers.update(
            (DOMAIN, f"{prefix}_{container_name}")
            for container_name in endpoint.containers
        )
        # Keep legacy container identifiers protected for devices created
        # before container identifiers included the endpoint ID.
        valid_identifiers.update(
            (DOMAIN, f"{entry.entry_id}_{container_name}")
            for container_name in endpoint.containers
        )
        valid_identifiers.update(
            (DOMAIN, f"{prefix}_stack_{stack_data.stack.id}")
            for stack_data in endpoint.stacks.values()
        )
        valid_identifiers.update(
            (DOMAIN, f"{prefix}_volume_{volume_name}")
            for volume_name in endpoint.volumes
        )

    return not device.identifiers.intersection(valid_identifiers)
