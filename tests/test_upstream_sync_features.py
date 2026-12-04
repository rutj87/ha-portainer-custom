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

from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.portainer.button import _async_pull_image
from custom_components.portainer.const import DOMAIN
from custom_components.portainer.coordinator import (
    PortainerContainerData,
    PortainerCoordinator,
    PortainerStackData,
)
from custom_components.portainer.sensor import CONTAINER_SENSORS, STACK_SENSORS
from custom_components.portainer.update import CONTAINER_IMAGE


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
