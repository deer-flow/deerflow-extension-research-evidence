# Copyright (c) 2026 WillemJiang
# SPDX-License-Identifier: MIT

from pathlib import Path

from deerflow_extension_api import (
    BackendAction,
    BrowserAssets,
    PluginContribution,
    extension,
)


@extension(api="0.2.16", name="research-evidence")
def install(registry, config):
    """Require operator activation in addition to per-study consent."""
    if config.get("enabled") is not True:
        return
    directory = Path(config.get("storage_dir", ""))
    if not directory.is_absolute():
        raise ValueError("Set an absolute private storage_dir for synthetic research")
    from .actions import Actions
    from .service import ResearchService

    service = ResearchService(directory)
    actions = Actions(service)
    plugin = PluginContribution(
        namespace="research-evidence",
        title="研究证据 / Research evidence",
        description="Capture selected passages from a synthetic sample for one run.",
        enabled=True,
        frontend=BrowserAssets("research-evidence.v1", Path(__file__).parent / "ui"),
        backend=tuple(
            BackendAction(name, getattr(actions, name))
            for name in ("start_study", "get_study", "cancel_study", "list_studies", "delete_excerpts")
        ),
    )
    if registry.plugin(plugin) is not True:
        raise RuntimeError("Research evidence requires session-bound plugin actions")
    registry.service(service)
    registry.task_lifecycle(service)
    registry.middlewares(service)
