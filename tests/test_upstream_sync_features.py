"""Tests for synced upstream Portainer features and bugfixes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pyportainer import PortainerError
from pyportainer.exceptions import PortainerNotFoundError
from pyportainer.models.docker import (
    DockerContainer,
    DockerContainerState,
    LocalImageInformation,
    PortainerImageUpdateStatus,
)
from pyportainer.models.portainer import Endpoint
import pytest

from homeassistant.components.update import UpdateEntityFeature
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.portainer import (
    async_cleanup_excluded_entities,
    async_remove_config_entry_device,
)
from custom_components.portainer.button import (
    CHECK_IMAGE_UPDATES_BUTTON,
    PortainerCheckImageUpdatesButton,
    _async_pull_image,
    _async_recreate_container,
)
from custom_components.portainer.const import CONF_ENABLE_UPDATES, DOMAIN
from custom_components.portainer.coordinator import (
    PortainerContainerData,
    PortainerCoordinator,
    PortainerCoordinatorData,
    PortainerStackData,
    PortainerVolumeData,
)
from custom_components.portainer.sensor import CONTAINER_SENSORS, STACK_SENSORS
from custom_components.portainer.update import (
    CONTAINER_IMAGE,
    PortainerContainerImageUpdateEntity,
)
from custom_components.portainer.util import is_portainer_container


def _make_coordinator(hass, client) -> PortainerCoordinator:
    """Create a PortainerCoordinator with a mock config entry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-instance-12345",
        data={
            CONF_URL: "http://192.0.2.10:9001",
            CONF_API_TOKEN: "valid-token-secret",
            CONF_VERIFY_SSL: False,
        },
        options={},
    )
    entry.add_to_hass(hass)
    return PortainerCoordinator(hass, entry, client)


@pytest.mark.asyncio
async def test_coordinator_skips_non_docker_endpoints(hass):
    """Test that non-Docker endpoints are skipped during update_data."""
    client = AsyncMock()
    client.get_endpoints.return_value = [
        Endpoint(
            id=9,
            name="K8s",
            status=1,
            type=5,
            url="https://192.0.2.50:6443",
        )
    ]
    coordinator = _make_coordinator(hass, client)
    data = await coordinator.update_data()

    assert data == {}
    client.get_containers.assert_not_called()


@pytest.mark.asyncio
async def test_coordinator_skips_missing_local_image(hass):
    """Test that PortainerNotFoundError returns a placeholder without caching."""
    client = AsyncMock()
    client.get_image.side_effect = PortainerNotFoundError("not found")
    coordinator = _make_coordinator(hass, client)

    image = await coordinator._get_local_image(1, "missing:latest")

    assert image == LocalImageInformation(id="missing:latest")
    assert (1, "missing:latest") not in coordinator._image_cache


@pytest.mark.asyncio
async def test_coordinator_caches_failed_image_status(hass):
    """Test that failed image status checks are cached until the next watcher run."""
    client = AsyncMock()
    client.container_image_status.side_effect = PortainerError("registry error")
    coordinator = _make_coordinator(hass, client)
    coordinator.watcher = MagicMock(results={}, last_check=100.0)

    container = DockerContainer(
        id="abc123",
        names=["/app"],
        image="ghcr.io/example/app:latest",
        state=DockerContainerState.RUNNING,
    )

    first = await coordinator._get_image_status(1, container)
    second = await coordinator._get_image_status(1, container)

    assert first is None
    assert second is None
    assert client.container_image_status.call_count == 1
    assert (1, "ghcr.io/example/app:latest") in coordinator._image_status_cache
    assert coordinator._image_status_cache[(1, "ghcr.io/example/app:latest")][1] is None


def test_update_installed_version_prefers_matching_registry_digest():
    """Test installed_version picks the matching multi-repo digest."""
    desc = CONTAINER_IMAGE[0]
    local_image = LocalImageInformation(
        id="sha256:local",
        repo_digests=[
            "docker.io/library/nginx@sha256:1111111111111111",
            "ghcr.io/example/nginx@sha256:2222222222222222",
        ],
    )
    status = PortainerImageUpdateStatus(
        update_available=False,
        registry_digest="sha256:2222222222222222",
    )

    assert desc.installed_version(local_image, status) == "sha256:222222222222"


def test_new_sensor_descriptions():
    """Test container_exit_code and stack_last_deployed sensor descriptions."""
    exit_code_desc = next(d for d in CONTAINER_SENSORS if d.key == "container_exit_code")
    stopped_container = SimpleNamespace(
        container_inspect=SimpleNamespace(
            state=SimpleNamespace(running=False, exit_code=137)
        )
    )
    running_container = SimpleNamespace(
        container_inspect=SimpleNamespace(
            state=SimpleNamespace(running=True, exit_code=0)
        )
    )
    assert exit_code_desc.value_fn(stopped_container) == 137
    assert exit_code_desc.value_fn(running_container) is None

    last_deployed_desc = next(d for d in STACK_SENSORS if d.key == "stack_last_deployed")
    stack_data = PortainerStackData(
        stack=SimpleNamespace(creation_date=1700000000, update_date=1700000100),
        container_count=2,
    )
    assert last_deployed_desc.value_fn(stack_data) == datetime.fromtimestamp(
        1700000100, tz=UTC
    )


@pytest.mark.asyncio
async def test_pull_image_button_action_and_error():
    """Test pull image action calls image_pull and wraps PortainerError."""
    container_data = PortainerContainerData(
        container=DockerContainer(
            id="cid1",
            names=["/app"],
            image="nginx",
            state=DockerContainerState.RUNNING,
        ),
        container_inspect=SimpleNamespace(config=SimpleNamespace(image="nginx")),
        local_image=LocalImageInformation(id="sha256:1"),
        stack=None,
        stats=None,
        stats_pre=None,
    )

    async def _empty_stream(*_args, **_kwargs):
        if False:
            yield None

    portainer = MagicMock()
    portainer.image_pull = MagicMock(return_value=_empty_stream())

    await _async_pull_image(portainer, 1, container_data)
    portainer.image_pull.assert_called_once_with(1, "nginx")

    async def _failing_stream(*_args, **_kwargs):
        raise PortainerError("private registry")
        yield None

    portainer.image_pull = MagicMock(return_value=_failing_stream())
    with pytest.raises(HomeAssistantError) as err_info:
        await _async_pull_image(portainer, 1, container_data)
    assert err_info.value.translation_key == "image_pull_failed"


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("portainer/agent:latest", True),
        ("portainer/portainer-ce:2.33.0", True),
        ("portainer/portainer-ee@sha256:abcdef", True),
        ("registry.example:5000/portainer/agent:2.33", True),
        ("registry.example:5000/portainer/portainer-ce", True),
        ("nginx:latest", False),
        ("myorg/portainer-helper:latest", False),
    ],
)
def test_is_portainer_container_detection(image, expected):
    """Test Portainer server/agent image detection across tags, ports, and digests."""
    container_data = PortainerContainerData(
        container=DockerContainer(
            id="cid1",
            names=["/svc"],
            image=image,
            state=DockerContainerState.RUNNING,
        ),
        container_inspect=SimpleNamespace(config=SimpleNamespace(image=image)),
        local_image=LocalImageInformation(id="sha256:1"),
        stack=None,
        stats=None,
        stats_pre=None,
    )
    assert is_portainer_container(container_data) is expected


@pytest.mark.asyncio
async def test_recreate_button_blocks_portainer_agent():
    """Test recreating a Portainer agent container raises ServiceValidationError."""
    agent_data = PortainerContainerData(
        container=DockerContainer(
            id="agent-1",
            names=["/portainer_agent"],
            image="portainer/agent:latest",
            state=DockerContainerState.RUNNING,
        ),
        container_inspect=SimpleNamespace(
            config=SimpleNamespace(image="portainer/agent:latest")
        ),
        local_image=LocalImageInformation(id="sha256:1"),
        stack=None,
        stats=None,
        stats_pre=None,
    )
    portainer = AsyncMock()
    with pytest.raises(ServiceValidationError) as err_info:
        await _async_recreate_container(portainer, 1, agent_data)
    assert err_info.value.translation_key == "recreate_portainer_container"
    portainer.container_recreate.assert_not_called()


def test_update_entity_supported_features_guards_unavailable_and_portainer(hass):
    """Test supported_features returns 0 when unavailable or targeting Portainer."""
    client = AsyncMock()
    coordinator = _make_coordinator(hass, client)
    endpoint = Endpoint(
        id=1, name="Docker", status=1, type=1, url="tcp://192.0.2.10:9001"
    )
    agent_data = PortainerContainerData(
        container=DockerContainer(
            id="agent-1",
            names=["/portainer_agent"],
            image="portainer/agent:latest",
            state=DockerContainerState.RUNNING,
        ),
        container_inspect=SimpleNamespace(
            config=SimpleNamespace(image="portainer/agent:latest")
        ),
        local_image=LocalImageInformation(id="sha256:1"),
        stack=None,
        stats=None,
        stats_pre=None,
    )
    app_data = PortainerContainerData(
        container=DockerContainer(
            id="app-1",
            names=["/app"],
            image="nginx:latest",
            state=DockerContainerState.RUNNING,
        ),
        container_inspect=SimpleNamespace(
            config=SimpleNamespace(image="nginx:latest")
        ),
        local_image=LocalImageInformation(id="sha256:2"),
        stack=None,
        stats=None,
        stats_pre=None,
    )
    ep_data = PortainerCoordinatorData(
        id=1,
        name="Docker",
        endpoint=endpoint,
        containers={"portainer_agent": agent_data, "app": app_data},
        docker_version=MagicMock(),
        docker_info=MagicMock(),
        stacks={},
        volumes={},
    )
    coordinator.data = {1: ep_data}
    coordinator.last_update_success = True
    coordinator.async_register_endpoint_and_stack_devices(coordinator.data, {1}, set())

    agent_entity = PortainerContainerImageUpdateEntity(
        coordinator, CONTAINER_IMAGE[0], agent_data, ep_data
    )
    app_entity = PortainerContainerImageUpdateEntity(
        coordinator, CONTAINER_IMAGE[0], app_data, ep_data
    )

    assert agent_entity.supported_features == UpdateEntityFeature(0)
    assert app_entity.supported_features == (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )

    # Unavailable entity must not raise KeyError when container data is gone (#197755)
    coordinator.data = {}
    assert app_entity.available is False
    assert app_entity.supported_features == UpdateEntityFeature(0)


@pytest.mark.asyncio
async def test_check_image_updates_button_and_cleanup_preservation(hass):
    """Test check_image_updates button calls watcher.check_now and survives cleanup."""
    client = AsyncMock()
    coordinator = _make_coordinator(hass, client)
    coordinator.watcher = AsyncMock()
    coordinator.data = {1: MagicMock()}
    coordinator.config_entry.runtime_data = coordinator
    hass.config_entries.async_update_entry(
        coordinator.config_entry, options={CONF_ENABLE_UPDATES: True}
    )

    button = PortainerCheckImageUpdatesButton(coordinator, CHECK_IMAGE_UPDATES_BUTTON)
    await button._async_press_call()
    coordinator.watcher.check_now.assert_awaited_once()

    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        domain="button",
        platform=DOMAIN,
        unique_id=f"{coordinator.config_entry.entry_id}_check_image_updates",
        config_entry=coordinator.config_entry,
    )
    async_cleanup_excluded_entities(hass, coordinator.config_entry)
    assert (
        entity_registry.async_get_entity_id(
            "button",
            DOMAIN,
            f"{coordinator.config_entry.entry_id}_check_image_updates",
        )
        is not None
    )


@pytest.mark.asyncio
async def test_coordinator_keeps_healthy_endpoints_and_fails_when_all_unavailable(hass):
    """Test partial endpoint errors keep healthy environments, all-down raises UpdateFailed."""
    client = AsyncMock()
    ep_ok = Endpoint(id=1, name="OK", status=1, type=1, url="tcp://192.0.2.10:9001")
    ep_err = Endpoint(id=2, name="Err", status=1, type=1, url="tcp://192.0.2.11:9001")
    client.get_endpoints.return_value = [ep_ok, ep_err]

    async def _get_containers(ep_id):
        if ep_id == 2:
            raise PortainerError("agent unreachable")
        return []

    client.get_containers.side_effect = _get_containers
    client.docker_version.return_value = MagicMock()
    client.docker_info.return_value = MagicMock(swarm=None)
    client.get_stacks.return_value = []

    coordinator = _make_coordinator(hass, client)
    data = await coordinator.update_data()
    assert list(data.keys()) == [1]
    assert coordinator._unavailable_endpoints == {2}

    # Now fail all endpoints -> must raise UpdateFailed
    client.get_endpoints.return_value = [ep_err]
    with pytest.raises(UpdateFailed) as err_info:
        await coordinator.update_data()
    assert err_info.value.translation_key == "endpoints_unavailable"


@pytest.mark.asyncio
async def test_remove_config_entry_device_protects_all_active_device_types(hass):
    """Test server, endpoint, container, stack, and volume devices cannot be removed while active."""
    client = AsyncMock()
    coordinator = _make_coordinator(hass, client)
    entry = coordinator.config_entry
    entry.runtime_data = coordinator
    coordinator.data = {
        1: PortainerCoordinatorData(
            id=1,
            name="Docker",
            endpoint=Endpoint(
                id=1, name="Docker", status=1, type=1, url="tcp://192.0.2.10:9001"
            ),
            containers={"app": MagicMock()},
            docker_version=MagicMock(),
            docker_info=MagicMock(),
            stacks={
                "web": PortainerStackData(
                    stack=SimpleNamespace(id=42), container_count=1
                )
            },
            volumes={"data_vol": PortainerVolumeData(volume=MagicMock())},
        )
    }

    protected = [
        {(DOMAIN, entry.entry_id)},
        {(DOMAIN, f"{entry.entry_id}_1")},
        {(DOMAIN, f"{entry.entry_id}_1_app")},
        {(DOMAIN, f"{entry.entry_id}_app")},
        {(DOMAIN, f"{entry.entry_id}_1_stack_42")},
        {(DOMAIN, f"{entry.entry_id}_1_volume_data_vol")},
    ]
    for identifiers in protected:
        assert (
            await async_remove_config_entry_device(
                hass, entry, SimpleNamespace(identifiers=identifiers)
            )
            is False
        )

    stale = SimpleNamespace(identifiers={(DOMAIN, f"{entry.entry_id}_1_removed")})
    assert await async_remove_config_entry_device(hass, entry, stale) is True

