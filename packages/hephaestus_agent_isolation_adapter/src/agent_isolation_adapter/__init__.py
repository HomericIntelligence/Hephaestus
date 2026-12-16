"""Self-contained Podman isolation adapter for Hephaestus agent guests."""

from agent_isolation_adapter.lifecycle import PodmanIsolationAdapter, factory

__all__ = ["PodmanIsolationAdapter", "factory"]
