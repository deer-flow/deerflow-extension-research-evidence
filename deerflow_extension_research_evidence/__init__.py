# Copyright (c) 2026 WillemJiang
# SPDX-License-Identifier: MIT

from pathlib import Path

from deerflow_extension_api import (
    BackendAction,
    BrowserAssets,
    PluginContribution,
    SettingsField,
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

    uploads = config.get("controlled_uploads") is True
    checks = uploads and config.get("claim_checks") is True
    service = ResearchService(directory, controlled_uploads=uploads, claim_checks=checks)
    names = ("start_study", "get_study", "cancel_study", "list_studies", "delete_excerpts")
    if uploads:
        names += ("begin_upload", "append_upload_chunk", "seal_upload", "discard_upload")
    fields = (SettingsField("controlled_uploads", "合成材料上传 / Synthetic uploads", "boolean", uploads),)
    if checks:
        names += ("wait_for_checks", "begin_practice", "get_check_candidates", "resolve_operand", "revoke_practice")
        fields += (SettingsField("claim_checks", "报告核验 / Claim checks", "boolean", True),)
    actions = Actions(service)
    plugin = PluginContribution(
        namespace="research-evidence",
        title="研究证据 / Research evidence",
        description="Capture selected passages from public synthetic material for one run.",
        enabled=True,
        fields=fields,
        frontend=BrowserAssets(
            "research-evidence.v1",
            Path(__file__).parent / "ui",
            public_fields=("controlled_uploads", "claim_checks") if checks else ("controlled_uploads",),
        ),
        backend=tuple(BackendAction(name, getattr(actions, name)) for name in names),
    )
    if registry.plugin(plugin) is not True:
        raise RuntimeError("Research evidence requires session-bound plugin actions")
    registry.service(service)
    registry.task_lifecycle(service)
    registry.middlewares(service)
