"""Capture requires operator opt-in. B0 probes stay outside the distribution."""

from deerflow.extensions import loader

ENTRY = "deerflow_extension_research_evidence:install"


def test_disabled_extension_does_not_resolve_entry_point(monkeypatch):
    def unexpected_import(path):
        raise AssertionError(path)

    monkeypatch.setattr(loader, "resolve_variable", unexpected_import)
    loaded, diagnostics = loader.load_extensions([loader.ExtensionSpec(use=ENTRY, enabled=False)])
    assert not diagnostics and not loaded.needs_task_store


def test_unconfigured_loader_keeps_capture_off():
    spec = loader.ExtensionSpec(use=ENTRY, required=True)
    loaded, diagnostics = loader.load_extensions([spec])
    assert not diagnostics
    assert not loaded.needs_task_store
    assert not loaded.middleware_contributors
    assert not loaded.task_lifecycle and not loaded.routers and not loaded.services
    assert not loaded.knowledge_providers


def test_operator_enable_registers_only_session_actions(tmp_path):
    spec = loader.ExtensionSpec(use=ENTRY, required=True, config={"enabled": True, "storage_dir": str(tmp_path)})
    loaded, diagnostics = loader.load_extensions([spec])
    assert not diagnostics and loaded.needs_task_store
    assert len(loaded.middleware_contributors) == len(loaded.task_lifecycle) == len(loaded.services) == 1
    assert not loaded.routers and not loaded.knowledge_providers
    [(_, plugin)] = loaded.plugins
    assert plugin.namespace == "research-evidence" and not plugin.tools
    assert {action.name for action in plugin.backend} == {
        "start_study",
        "get_study",
        "cancel_study",
        "list_studies",
        "delete_excerpts",
    }
    assert set(plugin.frontend.files) == {"index.mjs", "study.css", "uploads.mjs", "checks.mjs"}
    assert not list(tmp_path.iterdir())


def test_controlled_uploads_are_separately_enabled(tmp_path):
    spec = loader.ExtensionSpec(
        use=ENTRY, required=True, config={"enabled": True, "controlled_uploads": True, "storage_dir": str(tmp_path)}
    )
    loaded, diagnostics = loader.load_extensions([spec])
    assert not diagnostics
    [(_, plugin)] = loaded.plugins
    assert not plugin.tools and not loaded.routers
    assert {"begin_upload", "append_upload_chunk", "seal_upload", "discard_upload"} <= {a.name for a in plugin.backend}
    assert plugin.frontend.public_fields == ("controlled_uploads",)
