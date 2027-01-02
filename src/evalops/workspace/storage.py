"""Crash-safe local JSON storage for the Workspace registry."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from evalops.workspace.comparison.models import ComparisonFailureArtifact, ComparisonRecord
from evalops.workspace.export.models import ExportManifest
from evalops.workspace.ingestion.models import (
    MAX_INPUT_BYTES,
    InputKind,
    InputManifest,
    InputSourceMode,
)
from evalops.workspace.jobs.models import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidJobTransitionError,
    JobRecord,
    JobState,
    SafeJobError,
)
from evalops.workspace.models import (
    WORKSPACE_REGISTRY_SCHEMA_VERSION,
    WORKSPACE_SCHEMA_VERSION,
    WORKSPACE_STATE_SCHEMA_VERSION,
    WorkspaceRecord,
    WorkspaceRegistry,
    WorkspaceState,
)


class WorkspaceStorageError(Exception):
    """Base error for safe, user-facing Workspace storage failures."""


class DuplicateWorkspaceError(WorkspaceStorageError):
    """The registry contains the same workspace ID more than once."""


class UnknownWorkspaceError(WorkspaceStorageError):
    """A referenced workspace is not registered or is missing on disk."""


class UnsupportedSchemaVersionError(WorkspaceStorageError):
    """A persisted document uses a schema version this runtime cannot read."""


class UnknownInputError(WorkspaceStorageError):
    """A requested input does not belong to the selected workspace."""


class UnknownRunError(WorkspaceStorageError):
    """Run config is not available inside the selected Workspace."""


class UnknownJobError(WorkspaceStorageError):
    """Job does not exist or is not owned by the selected Workspace."""


class UnknownComparisonError(WorkspaceStorageError):
    """Comparison does not belong to the selected workspace."""


class InputHashChangedError(WorkspaceStorageError):
    """Referenced or imported content no longer matches its registered digest."""


_WORKSPACE_ID_RE = re.compile(r"^ws-[0-9a-f]{32}$")
_INPUT_ID_RE = re.compile(r"^input-[0-9a-f]{32}$")
_RUN_ID_RE = re.compile(r"^run-[0-9a-f]{32}$")
_JOB_ID_RE = re.compile(r"^job-[0-9a-f]{32}$")
_COMPARISON_ID_RE = re.compile(r"^comparison-[0-9a-f]{32}$")
# Metadata that Finder and Windows Explorer drop into folders a user opens.
_DESKTOP_METADATA_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

if TYPE_CHECKING:
    from evalops.models.runs import EvaluationResult
    from evalops.workspace.application.runs import RunProvenance, RunSnapshot


def _is_desktop_metadata(path: Path) -> bool:
    """Match only regular files; a symlink or directory using the name stays suspicious."""

    return path.name in _DESKTOP_METADATA_FILES and not path.is_symlink() and path.is_file()


def _replace_with_windows_retry(source: Path, destination: Path) -> None:
    """Retry brief Windows file-sharing locks, preserving atomic replace semantics."""

    for attempt in range(8):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 7:
                raise
            time.sleep(0.005 * (attempt + 1))


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_windows_retry(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary_path = Path(name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_windows_retry(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _atomic_create_bytes(path: Path, data: bytes) -> None:
    """Atomically create immutable content without overwriting an existing file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary_path = Path(name)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # Same-filesystem hard link is an atomic create-if-absent on NTFS/POSIX.
            os.link(temporary_path, path)
        except FileExistsError as error:
            raise WorkspaceStorageError("immutable workspace record already exists") from error
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _atomic_create_json(path: Path, payload: Mapping[str, object]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    _atomic_create_bytes(path, data)


class WorkspaceStore:
    """Persist only Workspace-owned metadata below an explicit local root."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._registry_path = root / "registry.json"
        self._workspaces_path = root / "workspaces"
        self._job_lock = threading.RLock()

    def initialize(self) -> None:
        self._workspaces_path.mkdir(parents=True, exist_ok=True)
        if not self._registry_path.exists():
            _atomic_write_json(
                self._registry_path,
                WorkspaceRegistry(
                    schema_version=WORKSPACE_REGISTRY_SCHEMA_VERSION,
                    workspace_ids=[],
                ).model_dump(mode="json"),
            )
        else:
            self._load_registry()

    def list_workspaces(self) -> list[WorkspaceRecord]:
        registry = self._load_registry()
        return [self._load_workspace(workspace_id) for workspace_id in registry.workspace_ids]

    def create_workspace(self, display_name: str) -> WorkspaceRecord:
        self.initialize()
        normalized_name = _normalize_display_name(display_name)
        registry = self._load_registry()
        workspace_id = self._new_workspace_id(set(registry.workspace_ids))
        now = datetime.now(UTC)
        record = WorkspaceRecord(
            schema_version=WORKSPACE_SCHEMA_VERSION,
            workspace_id=workspace_id,
            display_name=normalized_name,
            created_at=now,
            updated_at=now,
        )
        _atomic_write_json(self._workspace_path(workspace_id), record.model_dump(mode="json"))
        _atomic_write_json(
            self._registry_path,
            WorkspaceRegistry(
                schema_version=WORKSPACE_REGISTRY_SCHEMA_VERSION,
                workspace_ids=sorted([*registry.workspace_ids, workspace_id]),
            ).model_dump(mode="json"),
        )
        return record

    def get_workspace(self, workspace_id: str) -> WorkspaceRecord:
        registry = self._load_registry()
        if workspace_id not in registry.workspace_ids:
            raise UnknownWorkspaceError("workspace is not registered")
        return self._load_workspace(workspace_id)

    def rename_workspace(self, workspace_id: str, display_name: str) -> WorkspaceRecord:
        current = self.get_workspace(workspace_id)
        renamed = current.model_copy(
            update={
                "display_name": _normalize_display_name(display_name),
                "updated_at": datetime.now(UTC),
            }
        )
        _atomic_write_json(self._workspace_path(workspace_id), renamed.model_dump(mode="json"))
        return renamed

    def get_workspace_state(self, workspace_id: str) -> WorkspaceState:
        """Read the private baseline pointer, or default to no baseline."""

        self.get_workspace(workspace_id)
        path = self._workspace_state_path(workspace_id)
        if not path.exists() and not path.is_symlink():
            return WorkspaceState()
        if path.is_symlink() or not path.is_file():
            raise WorkspaceStorageError("workspace state path is unsafe")
        payload = _read_json(path)
        _require_schema(payload, WORKSPACE_STATE_SCHEMA_VERSION)
        try:
            return WorkspaceState.model_validate(payload)
        except ValidationError as error:
            raise WorkspaceStorageError("workspace state is invalid") from error

    def save_workspace_state(self, workspace_id: str, state: WorkspaceState) -> None:
        """Atomically replace only mutable workspace state, never run evidence."""

        self.get_workspace(workspace_id)
        if not isinstance(state, WorkspaceState):
            raise WorkspaceStorageError("workspace state contract is invalid")
        path = self._workspace_state_path(workspace_id)
        if path.is_symlink():
            raise WorkspaceStorageError("workspace state path is unsafe")
        _atomic_write_json(path, state.model_dump(mode="json"))

    def _workspace_state_path(self, workspace_id: str) -> Path:
        return self._workspace_path(workspace_id).with_name("workspace-state.json")

    def _export_manifests_directory(self, workspace_id: str) -> Path:
        base = (self._workspaces_path / workspace_id).resolve(strict=True)
        if not base.is_relative_to(self._workspaces_path.resolve(strict=True)):
            raise WorkspaceStorageError("unsafe export manifest directory")
        exports = base / "exports"
        manifests = exports / "manifests"
        if exports.is_symlink() or manifests.is_symlink():
            raise WorkspaceStorageError("unsafe export manifest directory")
        # is_symlink() does not report Windows junctions, so also check containment.
        if not manifests.resolve().is_relative_to(base):
            raise WorkspaceStorageError("unsafe export manifest directory")
        return manifests

    def save_export_manifest(
        self, workspace_id: str, export_id: str, payload: Mapping[str, object]
    ) -> None:
        """Record a completed explicit export privately; never overwrite history."""

        self.get_workspace(workspace_id)
        if not re.fullmatch(r"export-[0-9a-f]{32}", export_id):
            raise WorkspaceStorageError("invalid export manifest identifier")
        manifests = self._export_manifests_directory(workspace_id)
        manifests.mkdir(parents=True, exist_ok=True)
        path = manifests / f"{export_id}.json"
        if path.is_symlink() or path.exists():
            raise WorkspaceStorageError("export manifest already exists")
        _atomic_create_json(path, payload)

    def list_export_manifests(self, workspace_id: str) -> list[ExportManifest]:
        """Read only owner-scoped immutable completed-export history."""

        self.get_workspace(workspace_id)
        manifests = self._export_manifests_directory(workspace_id)
        if not manifests.exists():
            return []
        if not manifests.is_dir():
            raise WorkspaceStorageError("invalid export manifest directory")
        results = []
        for path in sorted(manifests.iterdir()):
            if (
                path.is_symlink()
                or not path.is_file()
                or not re.fullmatch(r"export-[0-9a-f]{32}\.json", path.name)
            ):
                raise WorkspaceStorageError("invalid export manifest entry")
            try:
                manifest = ExportManifest.model_validate(_read_json(path))
            except (ValidationError, ValueError) as error:
                raise WorkspaceStorageError("invalid export manifest evidence") from error
            if manifest.export_id != path.stem:
                raise WorkspaceStorageError("invalid export manifest identity")
            results.append(manifest)
        return sorted(results, key=lambda row: (row.created_at, row.export_id))

    def list_inputs(self, workspace_id: str) -> list[InputManifest]:
        self.get_workspace(workspace_id)
        directory = self._input_section(workspace_id, "manifests")
        if not directory.exists():
            return []
        return [
            self.get_input(workspace_id, path.stem) for path in sorted(directory.glob("*.json"))
        ]

    def get_input(self, workspace_id: str, input_id: str) -> InputManifest:
        self.get_workspace(workspace_id)
        path = self._input_manifest_path(workspace_id, input_id)
        if not path.is_file() or path.is_symlink():
            raise UnknownInputError("input is not registered in this workspace")
        payload = _read_json(path)
        _require_schema(payload, "workspace-input-v1")
        try:
            manifest = InputManifest.model_validate(payload)
        except ValidationError as error:
            raise WorkspaceStorageError("input manifest is invalid") from error
        if manifest.input_id != input_id:
            raise WorkspaceStorageError("input manifest identity mismatch")
        return manifest

    def save_input_manifest(self, workspace_id: str, manifest: InputManifest) -> None:
        self.get_workspace(workspace_id)
        path = self._input_manifest_path(workspace_id, manifest.input_id)
        if path.exists() or path.is_symlink():
            raise WorkspaceStorageError("input manifest is already registered")
        if manifest.source_mode == InputSourceMode.IMPORTED:
            expected = f"inputs/imported/{manifest.input_id}.jsonl"
            if manifest.stored_relative_path != expected or manifest.source_path is not None:
                raise WorkspaceStorageError("invalid imported input manifest")
            if not self._imported_path(workspace_id, manifest.input_id).is_file():
                raise WorkspaceStorageError("imported input content is missing")
        elif manifest.source_path is None or manifest.stored_relative_path is not None:
            raise WorkspaceStorageError("invalid referenced input manifest")
        _atomic_create_json(path, manifest.model_dump(mode="json"))

    def save_imported_input(self, workspace_id: str, input_id: str, data: bytes) -> str:
        self.get_workspace(workspace_id)
        path = self._imported_path(workspace_id, input_id)
        if path.exists() or path.is_symlink():
            raise WorkspaceStorageError("imported input already exists")
        _atomic_create_bytes(path, data)
        return f"inputs/imported/{input_id}.jsonl"

    def discard_imported_input(self, workspace_id: str, input_id: str) -> None:
        self.get_workspace(workspace_id)
        self._imported_path(workspace_id, input_id).unlink(missing_ok=True)

    def read_input_bytes(self, workspace_id: str, input_id: str) -> bytes:
        """Read an owned source, refusing checksum drift before run creation/execution."""

        manifest = self.get_input(workspace_id, input_id)
        try:
            if manifest.source_mode == InputSourceMode.IMPORTED:
                path = self._imported_path(workspace_id, input_id)
                if path.is_symlink() or not path.is_file():
                    raise WorkspaceStorageError("imported input content is unavailable")
            else:
                if manifest.source_path is None:
                    raise WorkspaceStorageError("referenced input has no source")
                # Persisted metadata and filesystem redirects may change after
                # owner registration. Re-enforce the local-path boundary here.
                original = Path(manifest.source_path)
                if not original.is_absolute() or str(original).startswith(("\\\\", "//")):
                    raise WorkspaceStorageError("referenced input source path is unsafe")
                path = original.resolve(strict=True)
                if str(path).startswith(("\\\\", "//")):
                    raise WorkspaceStorageError("referenced input source path is unsafe")
                if not path.is_file():
                    raise WorkspaceStorageError("referenced input content is unavailable")
                if path.stat().st_size > MAX_INPUT_BYTES:
                    raise InputHashChangedError("referenced input exceeds 10 MiB limit")
            # Never trust a size check alone: bound reads even if the file grows.
            with path.open("rb") as handle:
                data = handle.read(MAX_INPUT_BYTES + 1)
            if len(data) > MAX_INPUT_BYTES:
                raise InputHashChangedError("registered input exceeds 10 MiB limit")
        except (OSError, RuntimeError) as error:
            raise WorkspaceStorageError("registered input cannot be read") from error
        if hashlib.sha256(data).hexdigest() != manifest.content_sha256:
            raise InputHashChangedError("registered input checksum has changed")
        return data

    def save_run_snapshot(self, workspace_id: str, snapshot: RunSnapshot) -> None:
        """Create, but never replace, an owned immutable run config."""

        self.get_workspace(workspace_id)
        if snapshot.workspace_id != workspace_id or snapshot.config.run_id != snapshot.run_id:
            raise WorkspaceStorageError("run snapshot ownership or identity mismatch")
        for input_id, expected_hash, expected_kind in (
            (
                snapshot.ground_truth_input_id,
                snapshot.ground_truth_content_sha256,
                InputKind.RETRIEVAL_GROUND_TRUTH,
            ),
            (
                snapshot.predictions_input_id,
                snapshot.predictions_content_sha256,
                InputKind.RETRIEVAL_PREDICTIONS,
            ),
        ):
            manifest = self.get_input(workspace_id, input_id)
            if manifest.kind != expected_kind or manifest.content_sha256 != expected_hash:
                raise WorkspaceStorageError("run snapshot input integrity mismatch")
        path = self._run_config_path(workspace_id, snapshot.run_id)
        if path.exists() or path.is_symlink():
            raise WorkspaceStorageError("run snapshot already exists")
        _atomic_create_json(path, snapshot.model_dump(mode="json"))

    def list_run_snapshots(self, workspace_id: str) -> list[RunSnapshot]:
        """List only registered owned run configs; fail closed on malformed metadata."""

        self.get_workspace(workspace_id)
        workspace_root = (self._workspaces_path / workspace_id).resolve()
        runs_root = workspace_root / "runs"
        if not runs_root.resolve().is_relative_to(workspace_root):
            raise WorkspaceStorageError("workspace runs directory is unsafe")
        if not runs_root.exists():
            return []
        if not runs_root.is_dir():
            raise WorkspaceStorageError("workspace runs directory is invalid")
        snapshots = []
        for item in sorted(runs_root.iterdir()):
            if _is_desktop_metadata(item):
                continue
            if item.is_symlink() or not item.is_dir():
                raise WorkspaceStorageError("unexpected run storage entry")
            snapshots.append(self.get_run_snapshot(workspace_id, item.name))
        return sorted(snapshots, key=lambda run: (run.created_at, run.run_id))

    def get_run_snapshot(self, workspace_id: str, run_id: str) -> RunSnapshot:
        """Load only the current workspace's persisted, versioned run snapshot."""

        from evalops.workspace.application.runs import RunSnapshot

        self.get_workspace(workspace_id)
        path = self._run_config_path(workspace_id, run_id)
        if not path.is_file() or path.is_symlink():
            raise UnknownRunError("run snapshot is unavailable")
        payload = _read_json(path)
        _require_schema(payload, "workspace-run-v1")
        try:
            snapshot = RunSnapshot.model_validate(payload)
        except ValidationError as error:
            raise WorkspaceStorageError("run snapshot is invalid") from error
        if snapshot.workspace_id != workspace_id or snapshot.run_id != run_id:
            raise WorkspaceStorageError("run snapshot ownership or identity mismatch")
        if snapshot.config.run_id != run_id:
            raise WorkspaceStorageError("run snapshot config identity mismatch")
        return snapshot

    def _run_config_path(self, workspace_id: str, run_id: str) -> Path:
        if not _WORKSPACE_ID_RE.fullmatch(workspace_id):
            raise UnknownWorkspaceError("workspace identifier is invalid")
        if not _RUN_ID_RE.fullmatch(run_id):
            raise WorkspaceStorageError("run identifier is invalid")
        workspace_root = (self._workspaces_path / workspace_id).resolve()
        if not workspace_root.is_relative_to(self._workspaces_path.resolve()):
            raise WorkspaceStorageError("workspace directory is unsafe")
        runs_root = workspace_root / "runs"
        if not runs_root.resolve().is_relative_to(workspace_root):
            raise WorkspaceStorageError("workspace runs directory is unsafe")
        directory = runs_root / run_id
        if not directory.resolve().is_relative_to(runs_root.resolve()):
            raise WorkspaceStorageError("run directory is unsafe")
        return directory / "config.json"

    def write_run_artifacts(
        self,
        workspace_id: str,
        job_id: str,
        result_bytes: bytes,
        provenance: RunProvenance | None,
    ) -> None:
        """Commit local evidence only from WRITING_ARTIFACT; never overwrite COMPLETE."""

        from evalops.models.runs import EvaluationResult
        from evalops.workspace.application.runs import RunProvenance

        with self._job_lock:
            job = self.get_job_record(workspace_id, job_id)
            if job.state != JobState.WRITING_ARTIFACT or job.cancel_requested:
                raise WorkspaceStorageError("job is not eligible for artifact promotion")
            if not isinstance(provenance, RunProvenance):
                raise WorkspaceStorageError("run provenance is required")
            snapshot = self.get_run_snapshot(workspace_id, job.run_id)
            try:
                result = EvaluationResult.model_validate_json(result_bytes)
            except ValidationError as error:
                raise WorkspaceStorageError("result payload is invalid") from error
            if result.run != snapshot.config:
                raise WorkspaceStorageError("result config differs from immutable run snapshot")
            if (
                provenance.run_id != snapshot.run_id
                or provenance.ground_truth_input_id != snapshot.ground_truth_input_id
                or provenance.predictions_input_id != snapshot.predictions_input_id
                or provenance.ground_truth_content_sha256 != snapshot.ground_truth_content_sha256
                or provenance.predictions_content_sha256 != snapshot.predictions_content_sha256
                or provenance.evaluator_versions != snapshot.config.evaluator_versions
                or provenance.git_commit != snapshot.config.git_commit
                or provenance.result_sha256 != hashlib.sha256(result_bytes).hexdigest()
            ):
                raise WorkspaceStorageError("run artifact provenance integrity mismatch")
            for previous in self.list_job_records(workspace_id):
                if previous.run_id == job.run_id and previous.state == JobState.COMPLETE:
                    raise WorkspaceStorageError("completed run evidence is immutable")
            run_dir = self._run_config_path(workspace_id, job.run_id).parent
            result_path, provenance_path = run_dir / "result.json", run_dir / "provenance.json"
            if result_path.exists() or provenance_path.exists():
                raise WorkspaceStorageError("run evidence already exists")
            try:
                _atomic_create_bytes(result_path, result_bytes)
                _atomic_create_json(provenance_path, provenance.model_dump(mode="json"))
                self.update_job_record(
                    workspace_id,
                    job_id,
                    expected_revision=job.revision,
                    next_state=JobState.COMPLETE,
                )
            except Exception:
                # A failure before COMPLETE cannot expose a partial canonical pair.
                if self.get_job_record(workspace_id, job_id).state != JobState.COMPLETE:
                    provenance_path.unlink(missing_ok=True)
                    result_path.unlink(missing_ok=True)
                raise

    def get_run_artifacts(
        self, workspace_id: str, run_id: str
    ) -> tuple[EvaluationResult, RunProvenance]:
        """Verify immutable result checksum and provenance for a COMPLETE local job."""

        from evalops.models.runs import EvaluationResult
        from evalops.workspace.application.runs import RunProvenance

        with self._job_lock:
            snapshot = self.get_run_snapshot(workspace_id, run_id)
            completed = [
                job
                for job in self.list_job_records(workspace_id)
                if job.run_id == run_id and job.state == JobState.COMPLETE
            ]
            if len(completed) != 1:
                raise WorkspaceStorageError("completed run evidence is unavailable")
            run_dir = self._run_config_path(workspace_id, run_id).parent
            result_path, provenance_path = run_dir / "result.json", run_dir / "provenance.json"
            if not result_path.is_file() or not provenance_path.is_file():
                raise WorkspaceStorageError("run evidence is incomplete")
            if result_path.is_symlink() or provenance_path.is_symlink():
                raise WorkspaceStorageError("run evidence paths are unsafe")
            try:
                bytes_data = result_path.read_bytes()
                raw_provenance = _read_json(provenance_path)
                provenance = RunProvenance.model_validate(raw_provenance)
                if provenance.result_sha256 != hashlib.sha256(bytes_data).hexdigest():
                    raise WorkspaceStorageError("run evidence checksum mismatch")
                result = EvaluationResult.model_validate_json(bytes_data)
            except (OSError, ValidationError, ValueError) as error:
                raise WorkspaceStorageError("run evidence is invalid") from error
            if (
                result.run != snapshot.config
                or provenance.run_id != run_id
                or provenance.ground_truth_input_id != snapshot.ground_truth_input_id
                or provenance.predictions_input_id != snapshot.predictions_input_id
                or provenance.ground_truth_content_sha256 != snapshot.ground_truth_content_sha256
                or provenance.predictions_content_sha256 != snapshot.predictions_content_sha256
                or provenance.evaluator_versions != snapshot.config.evaluator_versions
                or provenance.git_commit != snapshot.config.git_commit
            ):
                raise WorkspaceStorageError("run evidence does not match its snapshot")
            return result, provenance

    def discard_unfinished_run_artifacts(self, workspace_id: str, run_id: str) -> None:
        """Clean crash-left provisional evidence only when no job is active/COMPLETE."""

        with self._job_lock:
            self.get_run_snapshot(workspace_id, run_id)
            for job in self.list_job_records(workspace_id):
                if job.run_id == run_id and job.state == JobState.COMPLETE:
                    raise WorkspaceStorageError("completed run evidence is immutable")
                if job.run_id == run_id and job.state not in TERMINAL_STATES:
                    raise WorkspaceStorageError("run has an active job")
            run_dir = self._run_config_path(workspace_id, run_id).parent
            for name in ("result.json", "provenance.json"):
                path = run_dir / name
                if path.is_symlink():
                    raise WorkspaceStorageError("run evidence path is unsafe")
                path.unlink(missing_ok=True)

    def _comparisons_directory(self, workspace_id: str) -> Path:
        self.get_workspace(workspace_id)
        workspace_root = (self._workspaces_path / workspace_id).resolve()
        if not workspace_root.is_relative_to(self._workspaces_path.resolve()):
            raise WorkspaceStorageError("workspace directory is unsafe")
        directory = workspace_root / "comparisons"
        if directory.is_symlink() or not directory.resolve().is_relative_to(workspace_root):
            raise WorkspaceStorageError("workspace comparisons directory is unsafe")
        return directory

    def _comparison_directory(self, workspace_id: str, comparison_id: str) -> Path:
        if not _COMPARISON_ID_RE.fullmatch(comparison_id):
            raise UnknownComparisonError("invalid comparison identifier")
        base = self._comparisons_directory(workspace_id)
        directory = base / comparison_id
        if directory.is_symlink() or not directory.resolve().is_relative_to(base.resolve()):
            raise WorkspaceStorageError("comparison directory is unsafe")
        return directory

    def save_comparison_record(
        self,
        workspace_id: str,
        record: ComparisonRecord,
        *,
        failure_artifact: ComparisonFailureArtifact | None = None,
    ) -> None:
        """Create private immutable result and optional checksum-bound failures."""

        with self._job_lock:
            if not isinstance(record, ComparisonRecord) or record.workspace_id != workspace_id:
                raise WorkspaceStorageError("comparison ownership is invalid")
            if failure_artifact is not None and (
                not isinstance(failure_artifact, ComparisonFailureArtifact)
                or failure_artifact.comparison_id != record.comparison_id
            ):
                raise WorkspaceStorageError("comparison failure identity is invalid")
            directory = self._comparison_directory(workspace_id, record.comparison_id)
            config_path, result_path = directory / "config.json", directory / "result.json"
            failures_path = directory / "failures.json"
            if any(
                path.exists() or path.is_symlink()
                for path in (config_path, result_path, failures_path)
            ):
                raise WorkspaceStorageError("immutable comparison already exists")
            result_bytes = (
                json.dumps(
                    record.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True
                )
                + "\n"
            ).encode("utf-8")
            config = {
                "schema_version": "workspace-comparison-config-v1",
                "comparison_id": record.comparison_id,
                "workspace_id": workspace_id,
                "mode": record.mode.value,
                "baseline_run_id": record.baseline_run_id,
                "baseline_result_sha256": record.baseline_result_sha256,
                "candidate_run_id": record.candidate_run_id,
                "candidate_result_sha256": record.candidate_result_sha256,
                "policy_version": record.policy_version,
                "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
            }
            failure_bytes = None
            if failure_artifact is not None:
                failure_bytes = (
                    json.dumps(
                        failure_artifact.model_dump(mode="json"),
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n"
                ).encode("utf-8")
                config["failures_sha256"] = hashlib.sha256(failure_bytes).hexdigest()
            created: list[Path] = []
            try:
                _atomic_create_bytes(result_path, result_bytes)
                created.append(result_path)
                if failure_bytes is not None:
                    _atomic_create_bytes(failures_path, failure_bytes)
                    created.append(failures_path)
                _atomic_create_json(config_path, config)
            except Exception:
                for created_path in reversed(created):
                    created_path.unlink(missing_ok=True)
                try:
                    directory.rmdir()
                except OSError:
                    pass
                raise

    def get_comparison_record(self, workspace_id: str, comparison_id: str) -> ComparisonRecord:
        """Reject partial, symlinked or hash-inconsistent comparison evidence."""

        directory = self._comparison_directory(workspace_id, comparison_id)
        config_path, result_path = directory / "config.json", directory / "result.json"
        if any(path.is_symlink() or not path.is_file() for path in (config_path, result_path)):
            raise UnknownComparisonError("comparison evidence is unavailable")
        config = _read_json(config_path)
        _require_schema(config, "workspace-comparison-config-v1")
        try:
            result_bytes = result_path.read_bytes()
            if hashlib.sha256(result_bytes).hexdigest() != config.get("result_sha256"):
                raise WorkspaceStorageError("comparison result checksum mismatch")
            record = ComparisonRecord.model_validate_json(result_bytes)
        except (OSError, ValidationError, ValueError) as error:
            raise WorkspaceStorageError("comparison evidence is invalid") from error
        expected = {
            "comparison_id": record.comparison_id,
            "workspace_id": record.workspace_id,
            "mode": record.mode.value,
            "baseline_run_id": record.baseline_run_id,
            "baseline_result_sha256": record.baseline_result_sha256,
            "candidate_run_id": record.candidate_run_id,
            "candidate_result_sha256": record.candidate_result_sha256,
            "policy_version": record.policy_version,
        }
        if (
            record.workspace_id != workspace_id
            or record.comparison_id != comparison_id
            or any(config.get(key) != value for key, value in expected.items())
        ):
            raise WorkspaceStorageError("comparison identity or metadata is invalid")
        return record

    def get_comparison_failures(
        self, workspace_id: str, comparison_id: str
    ) -> ComparisonFailureArtifact:
        """Require complete checksum-bound private per-query evidence; no fake empty list."""

        self.get_comparison_record(workspace_id, comparison_id)
        directory = self._comparison_directory(workspace_id, comparison_id)
        config = _read_json(directory / "config.json")
        expected_sha = config.get("failures_sha256")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise WorkspaceStorageError("comparison failure evidence is unavailable")
        path = directory / "failures.json"
        if path.is_symlink() or not path.is_file():
            raise WorkspaceStorageError("comparison failure evidence is unavailable")
        try:
            payload = path.read_bytes()
            if hashlib.sha256(payload).hexdigest() != expected_sha:
                raise WorkspaceStorageError("comparison failure checksum mismatch")
            failure_artifact = ComparisonFailureArtifact.model_validate_json(payload)
        except (OSError, ValueError, ValidationError) as error:
            raise WorkspaceStorageError("comparison failure evidence is invalid") from error
        if failure_artifact.comparison_id != comparison_id:
            raise WorkspaceStorageError("comparison failure identity mismatch")
        identifiers = [row.query_id for row in failure_artifact.transitions]
        if not identifiers or identifiers != sorted(set(identifiers)):
            raise WorkspaceStorageError("comparison failure query identities are invalid")
        return failure_artifact

    def list_comparison_records(self, workspace_id: str) -> list[ComparisonRecord]:
        directory = self._comparisons_directory(workspace_id)
        if not directory.exists():
            return []
        if not directory.is_dir():
            raise WorkspaceStorageError("comparison directory is invalid")
        records = []
        for item in sorted(directory.iterdir()):
            if _is_desktop_metadata(item):
                continue
            if item.is_symlink() or not item.is_dir():
                raise WorkspaceStorageError("unexpected comparison storage entry")
            records.append(self.get_comparison_record(workspace_id, item.name))
        return sorted(records, key=lambda item: (item.created_at, item.comparison_id))

    def _jobs_directory(self, workspace_id: str) -> Path:
        self.get_workspace(workspace_id)
        workspace_root = (self._workspaces_path / workspace_id).resolve()
        if not workspace_root.is_relative_to(self._workspaces_path.resolve()):
            raise WorkspaceStorageError("workspace directory is unsafe")
        directory = workspace_root / "jobs"
        if not directory.resolve().is_relative_to(workspace_root):
            raise WorkspaceStorageError("workspace jobs directory is unsafe")
        return directory

    def _job_path(self, workspace_id: str, job_id: str) -> Path:
        if not _JOB_ID_RE.fullmatch(job_id):
            raise WorkspaceStorageError("invalid job identifier")
        directory = self._jobs_directory(workspace_id)
        child = directory / job_id
        if not child.resolve().is_relative_to(directory.resolve()):
            raise WorkspaceStorageError("job directory is unsafe")
        return child / "job.json"

    def save_job_record(self, job: JobRecord) -> None:
        """Persist only a brand-new QUEUED job belonging to an existing run."""
        with self._job_lock:
            snapshot = self.get_run_snapshot(job.workspace_id, job.run_id)
            if snapshot.workspace_id != job.workspace_id:
                raise WorkspaceStorageError("job workspace does not match its run")
            if job.state != JobState.QUEUED or job.revision != 0 or job.cancel_requested:
                raise WorkspaceStorageError("new jobs must begin in QUEUED state")
            path = self._job_path(job.workspace_id, job.job_id)
            if path.exists() or path.is_symlink():
                raise WorkspaceStorageError("job already exists")
            _atomic_create_json(path, job.model_dump(mode="json"))

    def get_job_record(self, workspace_id: str, job_id: str) -> JobRecord:
        self.get_workspace(workspace_id)
        path = self._job_path(workspace_id, job_id)
        if not path.is_file() or path.is_symlink():
            raise UnknownJobError("job is unavailable")
        payload = _read_json(path)
        _require_schema(payload, "workspace-job-v1")
        try:
            record = JobRecord.model_validate(payload)
        except ValidationError as error:
            raise WorkspaceStorageError("job record is invalid") from error
        if record.job_id != job_id or record.workspace_id != workspace_id:
            raise WorkspaceStorageError("job identity mismatch")
        self.get_run_snapshot(workspace_id, record.run_id)
        return record

    def list_job_records(self, workspace_id: str) -> list[JobRecord]:
        directory = self._jobs_directory(workspace_id)
        if not directory.exists():
            return []
        if not directory.is_dir():
            raise WorkspaceStorageError("job storage is invalid")
        records = []
        for path in sorted(directory.iterdir()):
            if _is_desktop_metadata(path):
                continue
            if not path.is_dir() or path.is_symlink():
                raise WorkspaceStorageError("unexpected job storage entry")
            records.append(self.get_job_record(workspace_id, path.name))
        return sorted(records, key=lambda record: (record.created_at, record.job_id))

    def find_job_record(self, job_id: str) -> JobRecord:
        if not _JOB_ID_RE.fullmatch(job_id):
            raise WorkspaceStorageError("invalid job identifier")
        matching = [
            record
            for workspace in self.list_workspaces()
            for record in self.list_job_records(workspace.workspace_id)
            if record.job_id == job_id
        ]
        if len(matching) != 1:
            raise UnknownJobError("job is unavailable or ambiguous")
        return matching[0]

    def update_job_record(
        self,
        workspace_id: str,
        job_id: str,
        *,
        expected_revision: int,
        next_state: JobState | None = None,
        cancel_requested: bool | None = None,
        safe_error: SafeJobError | None = None,
    ) -> JobRecord:
        """Atomically validate and advance exactly one persisted revision."""
        with self._job_lock:
            current = self.get_job_record(workspace_id, job_id)
            if current.revision != expected_revision:
                raise InvalidJobTransitionError("stale job revision")
            if current.state in TERMINAL_STATES:
                raise InvalidJobTransitionError("terminal job cannot be modified")
            target = current.state if next_state is None else next_state
            if next_state is not None and target not in ALLOWED_TRANSITIONS[current.state]:
                raise InvalidJobTransitionError("unsupported job state transition")
            cancel = current.cancel_requested if cancel_requested is None else cancel_requested
            if current.cancel_requested and not cancel:
                raise InvalidJobTransitionError("cancellation cannot be withdrawn")
            if current.cancel_requested and target not in {
                current.state,
                JobState.CANCELLED,
                JobState.FAILED,
                JobState.INTERRUPTED,
            }:
                raise InvalidJobTransitionError("cancelled job cannot advance")
            if safe_error is not None and target not in {JobState.FAILED, JobState.INTERRUPTED}:
                raise InvalidJobTransitionError("safe error requires failed or interrupted state")
            if target == JobState.FAILED and safe_error is None:
                raise InvalidJobTransitionError("failed job requires a safe error")
            if target == current.state and cancel == current.cancel_requested:
                raise InvalidJobTransitionError("job update is a no-op")
            updated = JobRecord.model_validate(
                {
                    **current.model_dump(mode="python"),
                    "state": target,
                    "revision": current.revision + 1,
                    "cancel_requested": cancel,
                    "safe_error": safe_error,
                    "updated_at": datetime.now(UTC),
                }
            )
            _atomic_write_json(
                self._job_path(workspace_id, job_id), updated.model_dump(mode="json")
            )
            return updated

    def _inputs_directory(self, workspace_id: str) -> Path:
        if not _WORKSPACE_ID_RE.fullmatch(workspace_id):
            raise UnknownWorkspaceError("workspace identifier is invalid")
        workspace_root = (self._workspaces_path / workspace_id).resolve()
        if not workspace_root.is_relative_to(self._workspaces_path.resolve()):
            raise WorkspaceStorageError("workspace directory is unsafe")
        directory = workspace_root / "inputs"
        if not directory.resolve().is_relative_to(workspace_root):
            raise WorkspaceStorageError("workspace input directory is unsafe")
        return directory

    def _input_section(self, workspace_id: str, section: str) -> Path:
        base = self._inputs_directory(workspace_id)
        candidate = base / section
        if not candidate.resolve().is_relative_to(base.resolve()):
            raise WorkspaceStorageError("workspace input section is unsafe")
        return candidate

    def _input_manifest_path(self, workspace_id: str, input_id: str) -> Path:
        if not _INPUT_ID_RE.fullmatch(input_id):
            raise UnknownInputError("invalid input identifier")
        return self._input_section(workspace_id, "manifests") / f"{input_id}.json"

    def _imported_path(self, workspace_id: str, input_id: str) -> Path:
        if not _INPUT_ID_RE.fullmatch(input_id):
            raise UnknownInputError("invalid input identifier")
        return self._input_section(workspace_id, "imported") / f"{input_id}.jsonl"

    def _load_registry(self) -> WorkspaceRegistry:
        if not self._registry_path.is_file():
            raise WorkspaceStorageError("workspace registry is unavailable")
        payload = _read_json(self._registry_path)
        _require_schema(payload, WORKSPACE_REGISTRY_SCHEMA_VERSION)
        try:
            registry = WorkspaceRegistry.model_validate(payload)
        except ValidationError as error:
            raise WorkspaceStorageError("workspace registry is invalid") from error
        if len(registry.workspace_ids) != len(set(registry.workspace_ids)):
            raise DuplicateWorkspaceError("workspace registry contains duplicate IDs")
        if any(not _WORKSPACE_ID_RE.fullmatch(item) for item in registry.workspace_ids):
            raise WorkspaceStorageError("workspace registry contains invalid identifiers")
        return registry

    def _load_workspace(self, workspace_id: str) -> WorkspaceRecord:
        path = self._workspace_path(workspace_id)
        if path.is_symlink() or not path.is_file():
            raise UnknownWorkspaceError("registered workspace metadata is missing")
        payload = _read_json(path)
        _require_schema(payload, WORKSPACE_SCHEMA_VERSION)
        try:
            record = WorkspaceRecord.model_validate(payload)
        except ValidationError as error:
            raise WorkspaceStorageError("workspace metadata is invalid") from error
        if record.workspace_id != workspace_id:
            raise WorkspaceStorageError("workspace metadata identity mismatch")
        return record

    def _workspace_path(self, workspace_id: str) -> Path:
        if not _WORKSPACE_ID_RE.fullmatch(workspace_id):
            raise UnknownWorkspaceError("workspace identifier is invalid")
        base = self._workspaces_path.resolve()
        directory = (self._workspaces_path / workspace_id).resolve()
        if not directory.is_relative_to(base):
            raise WorkspaceStorageError("workspace directory is unsafe")
        return directory / "workspace.json"

    @staticmethod
    def _new_workspace_id(existing: set[str]) -> str:
        workspace_id = f"ws-{uuid.uuid4().hex}"
        while workspace_id in existing:
            workspace_id = f"ws-{uuid.uuid4().hex}"
        return workspace_id


def _normalize_display_name(display_name: str) -> str:
    normalized = display_name.strip()
    if not normalized:
        raise ValueError("workspace display name must not be empty")
    return normalized


def _read_json(path: Path) -> dict[str, object]:
    # Another Store instance/process can replace job.json between open() and
    # Windows sharing checks. Retry only transient file-sharing PermissionError.
    for attempt in range(8):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            break
        except PermissionError as error:
            if os.name != "nt" or attempt == 7:
                raise WorkspaceStorageError("workspace metadata is unreadable") from error
            time.sleep(0.005 * (attempt + 1))
        except (OSError, json.JSONDecodeError) as error:
            raise WorkspaceStorageError("workspace metadata is unreadable") from error
    if not isinstance(payload, dict):
        raise WorkspaceStorageError("workspace metadata must be a JSON object")
    return payload


def _require_schema(payload: Mapping[str, object], expected: str) -> None:
    if payload.get("schema_version") != expected:
        raise UnsupportedSchemaVersionError("workspace metadata schema is unsupported")
