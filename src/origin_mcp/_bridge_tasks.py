from __future__ import annotations

import hashlib
import json
import os
import queue
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._bridge_dispatch import TASKABLE_METHODS, call_origin_method
from ._bridge_protocol import error_code, json_safe
from .errors import OriginOperationError
from .origin_client import OriginClient

DEFAULT_MAX_TASKS = 200
DEFAULT_TASK_STATE_MAX_BYTES = 4 * 1024 * 1024
MAX_IDEMPOTENCY_KEY_LENGTH = 256
TERMINAL_TASK_STATUSES = {"completed", "failed", "cancelled", "interrupted"}
TASK_SNAPSHOT_VERSION = 1
TASK_SNAPSHOT_DEBOUNCE_SECONDS = 0.25


def default_task_state_path() -> Path:
    configured = os.environ.get("ORIGIN_MCP_BRIDGE_TASK_STATE")
    if configured:
        return Path(configured).expanduser()
    return Path(tempfile.gettempdir()) / "origin-mcp" / "tasks.jsonl"


def default_task_snapshot_path(state_path: Path | None = None) -> Path:
    configured = os.environ.get("ORIGIN_MCP_BRIDGE_TASK_SNAPSHOT")
    if configured:
        return Path(configured).expanduser()
    source = state_path or default_task_state_path()
    return source.with_name("tasks.snapshot.json")


def read_task_snapshot(path: Path | str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@dataclass
class BridgeTask:
    task_id: str
    method: str
    params: dict[str, Any]
    status: str = "queued"
    submitted_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    updated_at: float = field(default_factory=time.time)
    progress: float | None = None
    current_step: str | None = "Queued"
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    logs: list[dict[str, Any]] = field(default_factory=list)
    cancel_requested: bool = False
    idempotency_key: str | None = None
    request_fingerprint: str | None = None
    generation: str | None = None
    client_id: str = "anonymous"
    project_path: str | None = None
    lease_token: str | None = field(default=None, repr=False)
    fencing_token: int | None = None

    def as_dict(
        self,
        include_result: bool = True,
        *,
        include_logs: bool = False,
        log_limit: int = 20,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "task_id": self.task_id,
            "method": self.method,
            "status": self.status,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
            "progress": self.progress,
            "current_step": self.current_step,
            "cancel_requested": self.cancel_requested,
            "generation": self.generation,
            "client_id": self.client_id,
            "project_path": self.project_path,
            "fencing_token": self.fencing_token,
        }
        if include_result:
            if self.result is not None:
                data["result"] = self.result
            if self.error is not None:
                data["error"] = self.error
        if include_logs:
            limit = max(1, min(int(log_limit), 100))
            data["logs"] = self.logs[-limit:]
        return data


class BridgeTaskManager:
    def __init__(
        self,
        client: OriginClient,
        max_tasks: int = DEFAULT_MAX_TASKS,
        *,
        use_worker_thread: bool = True,
        task_state_path: Path | None = None,
        task_snapshot_path: Path | None = None,
        task_state_max_bytes: int = DEFAULT_TASK_STATE_MAX_BYTES,
        generation: str | None = None,
        execution_validator: Callable[[BridgeTask], None] | None = None,
        execution_finalizer: Callable[[BridgeTask], None] | None = None,
    ) -> None:
        self._client = client
        self._max_tasks = max(1, max_tasks)
        self._tasks: dict[str, BridgeTask] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._lock = threading.Lock()
        self._active_task_id: str | None = None
        self._idempotency: dict[str, tuple[str, str]] = {}
        self._generation = generation
        self._execution_validator = execution_validator
        self._execution_finalizer = execution_finalizer
        self._task_state_path = Path(task_state_path).expanduser() if task_state_path else None
        self._task_snapshot_path = (
            Path(task_snapshot_path).expanduser() if task_snapshot_path else None
        )
        self._task_state_max_bytes = max(1, int(task_state_max_bytes))
        self._last_snapshot_at = 0.0
        self._last_progress_event_at = 0.0
        self._task_state_error: str | None = None
        self._task_snapshot_error: str | None = None
        self._load_state()
        # The threaded bridge runs Origin calls off a dedicated worker thread.
        # The embedded cooperative bridge must keep originpro on Origin's UI
        # thread, so it owns no worker and drains the queue via ``pump_pending``
        # from its serving loop instead.
        self._use_worker_thread = use_worker_thread
        self._worker: threading.Thread | None = None
        if use_worker_thread:
            self._worker = threading.Thread(
                target=self._work, daemon=True, name="origin-mcp-bridge"
            )
            self._worker.start()

    def submit(
        self,
        method: str,
        params: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        client_id: str = "anonymous",
        project_path: str | None = None,
        lease_token: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        if method not in TASKABLE_METHODS:
            raise OriginOperationError(
                f"Unsupported bridge task method: {method}",
                error_code="unsupported_bridge_task_method",
            )
        clean_key = str(idempotency_key).strip() if idempotency_key is not None else None
        if clean_key == "":
            clean_key = None
        if clean_key is not None and len(clean_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise OriginOperationError(
                f"Idempotency key cannot exceed {MAX_IDEMPOTENCY_KEY_LENGTH} characters.",
                error_code="invalid_request",
            )
        clean_client_id = str(client_id or "anonymous")
        fingerprint = self._request_fingerprint(method, params)
        scoped_key = self._idempotency_scope(clean_key, clean_client_id, project_path)
        with self._lock:
            if scoped_key is not None:
                existing = self._idempotency.get(scoped_key)
                if existing is not None:
                    existing_fingerprint, existing_task_id = existing
                    if existing_fingerprint != fingerprint:
                        raise OriginOperationError(
                            "Idempotency key was reused with different task parameters.",
                            error_code="bridge_idempotency_conflict",
                        )
                    existing_task = self._tasks.get(existing_task_id)
                    if existing_task is not None:
                        return {
                            "task": existing_task.as_dict(include_result=False),
                            "deduplicated": True,
                        }
                    self._idempotency.pop(scoped_key, None)
            task = BridgeTask(
                task_id=str(uuid.uuid4()),
                method=method,
                params=params,
                idempotency_key=clean_key,
                request_fingerprint=fingerprint,
                generation=self._generation,
                client_id=clean_client_id,
                project_path=project_path,
                lease_token=lease_token,
                fencing_token=fencing_token,
            )
            self._make_room_locked()
            self._tasks[task.task_id] = task
            if scoped_key is not None:
                self._idempotency[scoped_key] = (fingerprint, task.task_id)
            try:
                self._persist_event_locked(task, "accepted", force=True, required=True)
            except OriginOperationError:
                self._tasks.pop(task.task_id, None)
                if scoped_key is not None:
                    self._idempotency.pop(scoped_key, None)
                raise
            self._write_snapshot_locked(force=True)
        self._queue.put(task.task_id)
        return {"task": task.as_dict(include_result=False)}

    def status(
        self,
        task_id: str,
        *,
        include_logs: bool = False,
        log_limit: int = 20,
        include_result: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise OriginOperationError(
                    f"Bridge task not found: {task_id}",
                    error_code="bridge_task_not_found",
                )
            return {
                "task": task.as_dict(
                    include_result=include_result,
                    include_logs=include_logs,
                    log_limit=log_limit,
                )
            }

    def cancel(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise OriginOperationError(
                    f"Bridge task not found: {task_id}",
                    error_code="bridge_task_not_found",
                )
            was_queued = task.status == "queued"
            if task.status == "queued":
                task.status = "cancelled"
                task.cancel_requested = True
                task.finished_at = time.time()
                task.updated_at = task.finished_at
                task.progress = task.progress if task.progress is not None else 0.0
                task.current_step = "Cancelled before start"
                task.logs.append(
                    {
                        "time": task.finished_at,
                        "level": "info",
                        "message": "Task cancelled before it started.",
                    }
                )
                self._persist_event_locked(task, "cancelled", force=True)
                self._write_snapshot_locked(force=True)
                changed = True
            elif task.status in TERMINAL_TASK_STATUSES:
                changed = False
            else:
                task.cancel_requested = True
                task.updated_at = time.time()
                task.logs.append(
                    {
                        "time": task.updated_at,
                        "level": "warning",
                        "message": (
                            "Cancellation requested; running Origin calls stop at the next "
                            "safe point."
                        ),
                    }
                )
                self._persist_event_locked(task, "cancel_requested")
                self._write_snapshot_locked()
                changed = True
            return {
                "cancel_requested": task.cancel_requested,
                "changed": changed,
                "interruptible": was_queued,
                "task": task.as_dict(),
            }

    def list_tasks(self, limit: int = 20) -> dict[str, Any]:
        if limit < 1:
            raise OriginOperationError("Task list limit must be at least 1.")
        with self._lock:
            tasks = sorted(
                (
                    task
                    for task in self._tasks.values()
                    if task.generation in {None, self._generation}
                ),
                key=lambda task: task.submitted_at,
                reverse=True,
            )[: min(limit, 100)]
            return {"tasks": [task.as_dict(include_result=False) for task in tasks]}

    def summary(self) -> dict[str, Any]:
        with self._lock:
            active = self._tasks.get(self._active_task_id or "")
            return {
                "queue_length": sum(task.status == "queued" for task in self._tasks.values()),
                "active_task": (
                    active.as_dict(include_result=False) if active is not None else None
                ),
                "task_state_error": self._task_state_error,
                "task_snapshot_error": self._task_snapshot_error,
            }

    def _work(self) -> None:
        while True:
            task_id = self._queue.get()
            try:
                self._run_one(task_id)
            finally:
                self._queue.task_done()

    def pump_pending(self, max_items: int | None = None) -> int:
        """Run queued tasks on the calling thread; return the number executed.

        The embedded cooperative bridge has no worker thread because originpro
        must stay on Origin's UI thread. Its serving loop calls this between
        ``handle_request`` cycles to drain the queue on that thread. ``submit``
        only enqueues, so the async ``submit_task``/``task_status`` contract is
        unchanged -- execution simply moves onto the serving (UI) thread.
        """

        executed = 0
        while max_items is None or executed < max_items:
            try:
                task_id = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._run_one(task_id)
            finally:
                self._queue.task_done()
            executed += 1
        return executed

    def _run_one(self, task_id: str) -> None:
        task = self._start_task(task_id)
        if task is None:
            return
        try:
            if self._execution_validator is not None:
                self._execution_validator(task)
            result = call_origin_method(
                self._client,
                task.method,
                task.params,
                progress=self._progress_callback(task_id),
            )
        except Exception as exc:
            self._finish_task(task_id, error=exc)
        else:
            self._finish_task(task_id, result=result)
        finally:
            if self._execution_finalizer is not None:
                self._execution_finalizer(task)

    def _start_task(self, task_id: str) -> BridgeTask | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status != "queued":
                return None
            task.status = "running"
            self._active_task_id = task.task_id
            now = time.time()
            task.started_at = now
            task.updated_at = now
            task.progress = 0.0
            task.current_step = "Starting"
            task.logs.append({"time": now, "level": "info", "message": "Task started."})
            self._persist_event_locked(task, "started", force=True)
            self._write_snapshot_locked(force=True)
            return task

    def _finish_task(
        self,
        task_id: str,
        result: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task.finished_at = time.time()
            task.updated_at = task.finished_at
            if error is not None:
                task.status = "failed"
                task.current_step = "Failed"
                task.error = {
                    "message": str(error),
                    "error_code": error_code(error),
                    "error_type": type(error).__name__,
                }
                task.logs.append(
                    {
                        "time": task.finished_at,
                        "level": "error",
                        "message": str(error),
                        "error_code": task.error["error_code"],
                    }
                )
            else:
                task.status = "completed"
                task.progress = 1.0
                task.current_step = "Completed"
                task.result = json_safe(result or {})
                task.logs.append(
                    {"time": task.finished_at, "level": "info", "message": "Task completed."}
                )
            if self._active_task_id == task.task_id:
                self._active_task_id = None
            self._persist_event_locked(task, task.status, force=True)
            self._write_snapshot_locked(force=True)
            self._prune_locked()

    def _progress_callback(self, task_id: str) -> Callable[[float | None, str, str | None], None]:
        def update(progress: float | None, step: str, message: str | None = None) -> None:
            self._update_progress(task_id, progress=progress, step=step, message=message)

        return update

    def _update_progress(
        self,
        task_id: str,
        *,
        progress: float | None,
        step: str,
        message: str | None,
    ) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status in TERMINAL_TASK_STATUSES:
                return
            now = time.time()
            previous_step = task.current_step
            previous_log = task.logs[-1]["message"] if task.logs else None
            task.updated_at = now
            if progress is not None:
                task.progress = max(0.0, min(float(progress), 1.0))
            if step:
                task.current_step = step
            if message:
                if previous_log != message:
                    task.logs.append({"time": now, "level": "info", "message": message})
            should_persist = (
                previous_step != task.current_step
                or previous_log != (message or previous_log)
                or now - self._last_progress_event_at >= TASK_SNAPSHOT_DEBOUNCE_SECONDS
            )
            if should_persist:
                self._persist_event_locked(task, "progress")
                self._last_progress_event_at = now
                self._write_snapshot_locked()

    def _prune_locked(self) -> None:
        overflow = len(self._tasks) - self._max_tasks
        if overflow <= 0:
            return
        removable = sorted(
            (task for task in self._tasks.values() if task.status in TERMINAL_TASK_STATUSES),
            key=lambda task: task.submitted_at,
        )
        for task in removable[:overflow]:
            self._tasks.pop(task.task_id, None)
            if task.idempotency_key:
                scoped_key = self._idempotency_scope(
                    task.idempotency_key,
                    task.client_id,
                    task.project_path,
                )
                if scoped_key is not None:
                    self._idempotency.pop(scoped_key, None)

    def _make_room_locked(self) -> None:
        """Make room for one task while keeping the configured hard bound."""

        if len(self._tasks) < self._max_tasks:
            return
        removable = min(
            (task for task in self._tasks.values() if task.status in TERMINAL_TASK_STATUSES),
            key=lambda task: task.submitted_at,
            default=None,
        )
        if removable is not None:
            self._tasks.pop(removable.task_id, None)
            if removable.idempotency_key:
                scoped_key = self._idempotency_scope(
                    removable.idempotency_key,
                    removable.client_id,
                    removable.project_path,
                )
                if scoped_key is not None:
                    self._idempotency.pop(scoped_key, None)
            return
        raise OriginOperationError(
            (
                f"Bridge task capacity ({self._max_tasks}) is full with queued or running "
                "tasks; wait for a task to finish or cancel a queued task."
            ),
            error_code="bridge_task_capacity_reached",
        )

    @staticmethod
    def _request_fingerprint(method: str, params: dict[str, Any]) -> str:
        payload = json.dumps(
            {"method": method, "params": params},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _idempotency_scope(
        key: str | None,
        client_id: str,
        project_path: str | None,
    ) -> str | None:
        if key is None:
            return None
        return "\0".join((client_id, project_path or "", key))

    def _persist_event_locked(
        self,
        task: BridgeTask,
        event: str,
        *,
        force: bool = False,
        required: bool = False,
    ) -> None:
        if self._task_state_path is None:
            return
        record = self._state_record(task, event)
        try:
            self._task_state_path.parent.mkdir(parents=True, exist_ok=True)
            self._compact_state_log_locked()
            with self._task_state_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
                handle.flush()
                if force:
                    os.fsync(handle.fileno())
            self._task_state_error = None
        except OSError as exc:
            self._task_state_error = str(exc)
            if required:
                raise OriginOperationError(
                    f"Could not persist bridge task state: {exc}",
                    error_code="bridge_task_state_write_failed",
                ) from exc

    def _state_record(self, task: BridgeTask, event: str) -> dict[str, Any]:
        return {
            "version": TASK_SNAPSHOT_VERSION,
            "event": event,
            "time": time.time(),
            "task": {
                "task_id": task.task_id,
                "method": task.method,
                "status": task.status,
                "submitted_at": task.submitted_at,
                "started_at": task.started_at,
                "finished_at": task.finished_at,
                "updated_at": task.updated_at,
                "progress": task.progress,
                "current_step": task.current_step,
                "cancel_requested": task.cancel_requested,
                "idempotency_key": task.idempotency_key,
                "request_fingerprint": task.request_fingerprint,
                "generation": task.generation,
                "client_id": task.client_id,
                "project_path": task.project_path,
                "fencing_token": task.fencing_token,
            },
        }

    def _compact_state_log_locked(self) -> None:
        target = self._task_state_path
        if target is None or not target.exists():
            return
        temporary: Path | None = None
        try:
            if target.stat().st_size < self._task_state_max_bytes:
                return
            temporary = target.with_name(f"{target.name}.{os.getpid()}.compact.tmp")
            records = [
                self._state_record(task, "checkpoint")
                for task in sorted(self._tasks.values(), key=lambda value: value.submitted_at)
            ]
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                for record in records:
                    handle.write(json.dumps(record, separators=(",", ":")) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except OSError:
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _write_snapshot_locked(self, *, force: bool = False) -> None:
        if self._task_snapshot_path is None:
            return
        now = time.monotonic()
        if not force and now - self._last_snapshot_at < TASK_SNAPSHOT_DEBOUNCE_SECONDS:
            return
        payload = {
            "version": TASK_SNAPSHOT_VERSION,
            "updated_at": time.time(),
            "generation": self._generation,
            "tasks": [
                task.as_dict(include_result=False)
                for task in sorted(
                    (
                        value
                        for value in self._tasks.values()
                        if value.generation in {None, self._generation}
                    ),
                    key=lambda value: value.submitted_at,
                    reverse=True,
                )[: self._max_tasks]
            ],
        }
        target = self._task_snapshot_path
        temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, target)
            self._last_snapshot_at = now
            self._task_snapshot_error = None
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            self._task_snapshot_error = str(exc)

    def _load_state(self) -> None:
        if self._task_state_path is None or not self._task_state_path.exists():
            return
        try:
            lines = self._task_state_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines[-self._max_tasks * 8 :]:
            try:
                record = json.loads(line)
                data = record.get("task") if isinstance(record, dict) else None
                if not isinstance(data, dict) or not data.get("task_id"):
                    continue
            except (TypeError, ValueError):
                continue
            task_id = str(data["task_id"])
            task = self._tasks.get(task_id)
            if task is None:
                try:
                    task = BridgeTask(
                        task_id=task_id,
                        method=str(data.get("method") or "unknown"),
                        params={},
                        submitted_at=float(data.get("submitted_at") or time.time()),
                        generation=data.get("generation"),
                        idempotency_key=data.get("idempotency_key"),
                        request_fingerprint=data.get("request_fingerprint"),
                        client_id=str(data.get("client_id") or "anonymous"),
                        project_path=data.get("project_path"),
                        fencing_token=data.get("fencing_token"),
                    )
                except (TypeError, ValueError):
                    continue
                self._tasks[task_id] = task
            for field_name in (
                "status",
                "submitted_at",
                "started_at",
                "finished_at",
                "updated_at",
                "progress",
                "current_step",
                "cancel_requested",
            ):
                if field_name in data:
                    setattr(task, field_name, data[field_name])
            if task.idempotency_key and task.request_fingerprint:
                scoped_key = self._idempotency_scope(
                    task.idempotency_key,
                    task.client_id,
                    task.project_path,
                )
                assert scoped_key is not None
                self._idempotency[scoped_key] = (
                    task.request_fingerprint,
                    task.task_id,
                )
        for task in self._tasks.values():
            if task.status not in TERMINAL_TASK_STATUSES:
                task.status = "interrupted"
                task.current_step = "Interrupted by bridge restart"
                task.finished_at = time.time()
                task.updated_at = task.finished_at
                self._persist_event_locked(task, "interrupted", force=True)
        self._prune_locked()
        self._write_snapshot_locked(force=True)
