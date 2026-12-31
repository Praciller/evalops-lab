from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from evalops.workspace import storage
from evalops.workspace.models import WORKSPACE_REGISTRY_SCHEMA_VERSION, WORKSPACE_SCHEMA_VERSION
from evalops.workspace.storage import (
    DuplicateWorkspaceError,
    UnknownWorkspaceError,
    UnsupportedSchemaVersionError,
    WorkspaceStorageError,
    WorkspaceStore,
)


def test_initialize_creates_empty_versioned_registry(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspace-root")

    store.initialize()

    registry = json.loads((tmp_path / "workspace-root" / "registry.json").read_text())
    assert registry == {
        "schema_version": WORKSPACE_REGISTRY_SCHEMA_VERSION,
        "workspace_ids": [],
    }
    assert store.list_workspaces() == []


def test_workspace_identity_survives_create_list_get_rename_and_restart(tmp_path: Path) -> None:
    root = tmp_path / "workspace-root"
    store = WorkspaceStore(root)
    store.initialize()

    created = store.create_workspace("Thai Retrieval")
    renamed = store.rename_workspace(created.workspace_id, "Renamed Workspace")
    restarted = WorkspaceStore(root)

    assert created.workspace_id.startswith("ws-")
    assert renamed.workspace_id == created.workspace_id
    assert renamed.display_name == "Renamed Workspace"
    assert restarted.get_workspace(created.workspace_id) == renamed
    assert restarted.list_workspaces() == [renamed]


def test_store_rejects_duplicate_and_unknown_workspace_ids(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "workspace-root")
    store.initialize()
    first = store.create_workspace("First")

    registry_path = tmp_path / "workspace-root" / "registry.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": WORKSPACE_REGISTRY_SCHEMA_VERSION,
                "workspace_ids": [first.workspace_id, first.workspace_id],
            }
        )
    )
    with pytest.raises(DuplicateWorkspaceError):
        store.list_workspaces()

    registry_path.write_text(
        json.dumps(
            {
                "schema_version": WORKSPACE_REGISTRY_SCHEMA_VERSION,
                "workspace_ids": ["ws-" + "0" * 32],
            }
        )
    )
    with pytest.raises(UnknownWorkspaceError):
        store.list_workspaces()
    with pytest.raises(UnknownWorkspaceError):
        store.get_workspace("ws-" + "0" * 32)


@pytest.mark.parametrize(
    "workspace_id",
    [
        "../outside",
        "/tmp/outside",
        "ws-invalid",
        "ws-" + "A" * 32,
        "ws-" + "0" * 32 + "/../ws-" + "1" * 32,
    ],
)
def test_input_and_run_paths_reject_invalid_workspace_id_before_access(
    tmp_path: Path, workspace_id: str
) -> None:
    store = WorkspaceStore(tmp_path / "workspace-root")
    store.initialize()

    with pytest.raises(UnknownWorkspaceError, match="workspace identifier is invalid"):
        store._inputs_directory(workspace_id)
    with pytest.raises(UnknownWorkspaceError, match="workspace identifier is invalid"):
        store._run_config_path(workspace_id, "run-" + "0" * 32)


def test_store_rejects_unknown_schema_versions(tmp_path: Path) -> None:
    root = tmp_path / "workspace-root"
    store = WorkspaceStore(root)
    store.initialize()
    registry_path = root / "registry.json"
    registry_path.write_text(
        json.dumps({"schema_version": "workspace-registry-v999", "workspace_ids": []})
    )

    with pytest.raises(UnsupportedSchemaVersionError):
        store.list_workspaces()


def test_failed_atomic_write_preserves_existing_canonical_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace-root"
    store = WorkspaceStore(root)
    store.initialize()
    original = (root / "registry.json").read_text()

    def fail_replace(source: str | bytes | Path, destination: str | bytes | Path) -> None:
        raise OSError("injected replace failure")

    monkeypatch.setattr(storage.os, "replace", fail_replace)
    with pytest.raises(OSError):
        store.create_workspace("Never Persisted")

    assert (root / "registry.json").read_text() == original
    assert json.loads((root / "registry.json").read_text())["workspace_ids"] == []
    assert not list(root.rglob("*.tmp"))


def test_workspace_json_has_version_and_stable_metadata(tmp_path: Path) -> None:
    root = tmp_path / "workspace-root"
    store = WorkspaceStore(root)
    store.initialize()
    record = store.create_workspace("Evidence")

    payload = json.loads((root / "workspaces" / record.workspace_id / "workspace.json").read_text())
    assert payload["schema_version"] == WORKSPACE_SCHEMA_VERSION
    assert payload["workspace_id"] == record.workspace_id
    assert payload["created_at"] == record.created_at.isoformat().replace("+00:00", "Z")


def test_rejects_tampered_workspace_registry_and_identity(tmp_path: Path) -> None:
    root = tmp_path / "workspace-root"
    store = WorkspaceStore(root)
    store.initialize()
    created = store.create_workspace("Original")
    registry = root / "registry.json"

    for unsafe_id in ("../outside", "/etc/passwd", "ws-", "ws-" + "f" * 31 + "/"):
        registry.write_text(
            json.dumps(
                {
                    "schema_version": WORKSPACE_REGISTRY_SCHEMA_VERSION,
                    "workspace_ids": [unsafe_id],
                }
            )
        )
        with pytest.raises(WorkspaceStorageError, match="invalid identifiers"):
            store.list_workspaces()

    registry.write_text(
        json.dumps(
            {
                "schema_version": WORKSPACE_REGISTRY_SCHEMA_VERSION,
                "workspace_ids": [created.workspace_id],
            }
        )
    )
    metadata_path = root / "workspaces" / created.workspace_id / "workspace.json"
    forged = json.loads(metadata_path.read_text())
    forged["workspace_id"] = "ws-" + "e" * 32
    metadata_path.write_text(json.dumps(forged))
    with pytest.raises(WorkspaceStorageError, match="identity mismatch"):
        store.get_workspace(created.workspace_id)
    with pytest.raises(WorkspaceStorageError, match="identity mismatch"):
        store.list_workspaces()


def test_rejects_symlinked_workspace_metadata(tmp_path: Path) -> None:
    root = tmp_path / "workspace-root"
    store = WorkspaceStore(root)
    store.initialize()
    created = store.create_workspace("Protected")
    target = tmp_path / "external-workspace.json"
    original = root / "workspaces" / created.workspace_id / "workspace.json"
    target.write_bytes(original.read_bytes())
    original.unlink()
    try:
        original.symlink_to(target)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"local OS cannot create file symlink: {error}")
    with pytest.raises(UnknownWorkspaceError):
        store.get_workspace(created.workspace_id)


def _redirect_directory(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        # Junctions need no privilege, and Path.is_symlink() does not report them.
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("redirected", ["exports", "exports/manifests"])
def test_export_history_does_not_follow_redirected_directories(
    tmp_path: Path, redirected: str
) -> None:
    store = WorkspaceStore(tmp_path / "private")
    store.initialize()
    workspace_id = store.create_workspace("export history").workspace_id
    outside = tmp_path / "outside"
    outside.mkdir()
    _redirect_directory(tmp_path / "private" / "workspaces" / workspace_id / redirected, outside)

    with pytest.raises(WorkspaceStorageError, match="unsafe export manifest directory"):
        store.save_export_manifest(workspace_id, "export-" + "0" * 32, {"example": True})
    with pytest.raises(WorkspaceStorageError, match="unsafe export manifest directory"):
        store.list_export_manifests(workspace_id)
    assert list(outside.iterdir()) == []
