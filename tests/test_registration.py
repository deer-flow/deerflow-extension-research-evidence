"""The starter remains inert. All B0 probes live outside the distribution."""

from deerflow.extensions import loader

ENTRY = "deerflow_extension_research_evidence:install"


def test_disabled_extension_does_not_resolve_entry_point(monkeypatch):
    def unexpected_import(path):
        raise AssertionError(path)

    monkeypatch.setattr(loader, "resolve_variable", unexpected_import)
    loaded, diagnostics = loader.load_extensions([loader.ExtensionSpec(use=ENTRY, enabled=False)])
    assert not diagnostics and not loaded.needs_task_store


def test_loader_does_not_install_test_probes():
    spec = loader.ExtensionSpec(use=ENTRY, required=True)
    loaded, diagnostics = loader.load_extensions([spec])
    assert not diagnostics
    assert not loaded.needs_task_store
    assert not loaded.middleware_contributors
    assert not loaded.task_lifecycle and not loaded.routers and not loaded.services
    assert not loaded.knowledge_providers
