"""Utility functions for the Portainer integration."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .coordinator import PortainerContainerData

# Recreating these through Portainer cuts it off from the environment
PORTAINER_IMAGES = (
    "portainer/agent",
    "portainer/portainer-ce",
    "portainer/portainer-ee",
)


def sanitize_container_name(container_name: str) -> str:
    """Sanitize to get a proper container name."""
    return container_name.replace("/", " ").strip()


def _is_portainer_image(image: str) -> bool:
    """Return whether an image reference is a Portainer server or agent image."""
    repository = image.partition("@")[0]
    name, _, tag = repository.rpartition(":")
    # A colon before the last slash is a registry port, not a tag
    if name and "/" not in tag:
        repository = name
    return any(
        repository == path or repository.endswith(f"/{path}")
        for path in PORTAINER_IMAGES
    )


def is_portainer_container(container: PortainerContainerData) -> bool:
    """Return whether the container runs Portainer itself or its agent."""
    config = container.container_inspect.config
    return any(
        image and _is_portainer_image(image)
        for image in (config and config.image, container.container.image)
    )
