"""Immutable Executor snapshots referenced by PostgreSQL job transactions."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from uuid import uuid4

import psycopg

from ..observability import append_json, safe_metadata, utc_now
from ..runtime import RuntimeContractError
from ..storage import ArtifactIntegrityError, LocalStore, digest
from .db import Claim, Database, NotFound, result_roles


DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_SNAPSHOT_NAME = "executor-state"


class PublicationInvalid(RuntimeContractError):
    code = "RESULT_MANIFEST_INVALID"


class AttemptStopped(BaseException):
    """Abort an Executor attempt without recording ownership loss as node failure."""


@dataclass(frozen=True)
class StagedRun:
    run_id: str
    state_ref: dict
    state: dict


def load_run_snapshot(store: LocalStore, run_id: str, reference: dict) -> dict:
    """Read a PostgreSQL-bound immutable snapshot without creating a staging or Worker store."""
    store.run_dir(run_id)
    if not isinstance(reference, dict):
        raise ArtifactIntegrityError("Executor snapshot reference is unavailable.")
    artifact_id = reference.get("artifact_id")
    expected_path = f"runs/{run_id}/artifacts/{artifact_id}-{_SNAPSHOT_NAME}.json"
    if reference.get("path") != expected_path:
        raise ArtifactIntegrityError("Executor snapshot belongs to a different run or role.")
    state = store.read_json(reference)
    if (not isinstance(state, dict) or state.get("run_id") != run_id or
            state.get("schema_version") != "m1.local.v1" or
            digest(state.get("execution_config")) != state.get("config_hash")):
        raise ArtifactIntegrityError("Executor snapshot metadata is inconsistent.")
    return state


class SnapshotStore(LocalStore):
    def __init__(self, root: Path, db: Database):
        super().__init__(root)
        self.db = db
        self._immutable = LocalStore(self.root)

    def _load_snapshot(self, run_id: str, reference: dict) -> dict:
        return load_run_snapshot(self._immutable, run_id, reference)

    def _publish_snapshot(self, state: dict) -> dict:
        return self.put_json(state["run_id"], _SNAPSHOT_NAME, state)

    def put_bytes(self, run_id: str, name: str, content: bytes,
                  media_type: str = "application/octet-stream") -> dict:
        reference = self._immutable.put_bytes(run_id, name, content, media_type)
        self.read_bytes(reference)
        return reference


class StagingStore(SnapshotStore):
    """Keep create/fork intermediate state outside the queue."""

    def __init__(self, root: Path, db: Database, *, parent_run_id: str | None = None):
        super().__init__(root, db)
        self.parent_run_id = parent_run_id
        self.command_id = uuid4().hex
        self.staged: dict[str, dict] = {}

    def run_dir(self, run_id: str) -> Path:
        directory = super().run_dir(run_id)
        if run_id == self.parent_run_id:
            return directory / "fork-staging" / self.command_id
        return directory

    def read_state(self, run_id: str) -> dict:
        if run_id == self.parent_run_id:
            return self._load_snapshot(run_id, self.db.state_ref(run_id))
        if run_id in self.staged:
            return copy.deepcopy(self.staged[run_id])
        # Executor.fork constructs its child using an ordinary local store.
        # Only a newly created child of this command is read via that path.
        return self._immutable.read_state(run_id)

    def write_state(self, state: dict) -> None:
        state["storage_mode"] = "postgresql_fenced_m2"
        self.staged[state["run_id"]] = copy.deepcopy(state)

    def publish(self, run_id: str) -> StagedRun:
        child_state = self._immutable.run_dir(run_id) / "state.json" if self.parent_run_id else None
        reference = None
        try:
            state = self.read_state(run_id)
            state["storage_mode"] = "postgresql_fenced_m2"
            self.read_bytes(state["initial_input_ref"])
            return StagedRun(run_id, self._publish_snapshot(state), state)
        finally:
            if child_state is not None:
                child_state.unlink(missing_ok=True)


class LeaseGuard:
    """Stop attempting writes once ownership or connectivity is uncertain."""

    def __init__(self):
        self.stopped = Event()
        self.reason: Exception | None = None
        self._lock = Lock()

    def stop(self, reason: Exception) -> None:
        with self._lock:
            if not self.stopped.is_set():
                self.reason = reason
                self.stopped.set()

    def check(self) -> None:
        if self.stopped.is_set():
            raise AttemptStopped("The Worker attempt can no longer persist state.") from self.reason


class FencedStore(SnapshotStore):
    def __init__(self, root: Path, db: Database, claim: Claim, guard: LeaseGuard):
        super().__init__(root, db)
        self.claim = claim
        self.guard = guard
        self.state_ref = claim.state_ref
        self.terminal_status: str | None = None
        self._pending_terminal_status: str | None = None

    def run_dir(self, run_id: str) -> Path:
        if run_id != self.claim.run_id:
            raise ArtifactIntegrityError("Executor claim belongs to a different run.")
        # Each token gets a distinct OS lock and journal. Artifacts use the
        # canonical LocalStore so a replacement can consume prior checkpoints.
        return super().run_dir(run_id) / "attempts" / str(self.claim.fencing_token)

    def read_state(self, run_id: str) -> dict:
        self.guard.check()
        if run_id != self.claim.run_id:
            raise ArtifactIntegrityError("Executor claim belongs to a different run.")
        return self._load_snapshot(run_id, self.state_ref)

    def write_state(self, state: dict) -> None:
        self.guard.check()
        if state["run_id"] != self.claim.run_id:
            raise ArtifactIntegrityError("Executor claim belongs to a different run.")
        try:
            status = self._commit_status(state)
            results = self._results(state) if status == "succeeded" else None
            reference = self._publish_snapshot(state)
            self.guard.check()
            if status == "succeeded":
                self.db.finish(self.claim, reference, state, results)
            elif status == "paused_debug":
                self.db.pause(self.claim, reference, state)
            elif status == "failed":
                self.db.fail(self.claim, state["error_code"], state_ref=reference, state=state)
            else:
                self.db.checkpoint(self.claim, reference, state)
        except psycopg.Error as exc:
            # A lost acknowledgement can follow a successful COMMIT. The
            # exact immutable snapshot pointer confirms that transaction.
            if not self._was_committed(reference):
                self.guard.stop(exc)
                raise AttemptStopped("The Worker attempt could not confirm its database commit.") from exc
        except Exception as exc:
            self.guard.stop(exc)
            raise AttemptStopped("The Worker attempt could not commit state.") from exc
        self.state_ref = reference
        if status in {"succeeded", "paused_debug", "failed"}:
            self.terminal_status = status

    def _was_committed(self, reference: dict | None) -> bool:
        if reference is None:
            return False
        try:
            return self.db.state_ref(self.claim.run_id) == reference
        except (NotFound, psycopg.Error):
            return False

    def _commit_status(self, state: dict) -> str:
        status = state["status"]
        latest = state["execution_attempts"][-1] if state["execution_attempts"] else {}
        if status in {"succeeded", "paused_debug"} and latest.get("status") == "running":
            # Executor has completed the node and will record its job trace
            # after this save. Preserve the checkpoint now and publish only
            # when the trace-aware terminal save arrives.
            self._pending_terminal_status = status
            state["status"] = "running"
        elif status == "running" and self._pending_terminal_status is not None and latest.get("status") == "paused_debug":
            state["status"] = latest["status"] = self._pending_terminal_status
        return state["status"]

    def _results(self, state: dict) -> dict:
        if state.get("artifact_scope", "standard") != "standard":
            raise PublicationInvalid("Diagnostic runs cannot publish ordinary result files.")
        node = state["nodes"][-1]
        output = self.read_json(node["output_ref"])["data"]
        files = output.get("files")
        required = result_roles(state["execution_config"].get("pipeline"))
        if not isinstance(files, dict) or set(files) != required:
            raise PublicationInvalid("The final node must supply the complete result manifest.")
        for ref in files.values():
            if (not isinstance(ref, dict) or ref.get("media_type") != DOCX_MEDIA_TYPE or
                    not str(ref.get("path")).startswith(f"runs/{self.claim.run_id}/artifacts/")):
                raise PublicationInvalid("A result file lacks a valid reference for this run.")
            self.read_bytes(ref)
        if len({ref["artifact_id"] for ref in files.values()}) != len(required):
            raise PublicationInvalid("The result manifest contains duplicate file references.")
        return files

    def event(self, name: str, metadata: dict | None = None) -> None:
        append_json(self.run_dir(self.claim.run_id) / "events.jsonl", {
            "time": utc_now(), "event": name, "run_id": self.claim.run_id,
            "project_id": self.claim.project_id, "job_id": self.claim.job_id,
            "fencing_token": self.claim.fencing_token, **safe_metadata(metadata),
        })
