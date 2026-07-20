from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from origin_mcp import _bridge_dispatch
from origin_mcp._bridge_tasks import BridgeTaskManager
from origin_mcp.bridge_client import (
    OriginBridgeClient,
    OriginBridgeConfig,
    read_bridge_task_snapshot,
)
from origin_mcp.errors import OriginBridgeError, OriginOperationError
from origin_mcp.origin_client import OriginClient


class _TaskClient:
    def run_labtalk(self, script: str) -> dict[str, str]:
        return {"script": script}


def test_task_idempotency_and_snapshot_are_bounded(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.jsonl"
    snapshot_path = tmp_path / "tasks.snapshot.json"
    manager = BridgeTaskManager(
        _TaskClient(),
        use_worker_thread=False,
        task_state_path=state_path,
        task_snapshot_path=snapshot_path,
        generation="generation-one",
    )

    first = manager.submit(
        "run_labtalk",
        {"script": "type ok;"},
        idempotency_key="request-1",
    )
    duplicate = manager.submit(
        "run_labtalk",
        {"script": "type ok;"},
        idempotency_key="request-1",
    )

    assert duplicate["deduplicated"] is True
    assert duplicate["task"]["task_id"] == first["task"]["task_id"]
    assert state_path.exists()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["tasks"][0]["task_id"] == first["task"]["task_id"]
    assert "params" not in snapshot["tasks"][0]

    with pytest.raises(OriginOperationError) as excinfo:
        manager.submit(
            "run_labtalk",
            {"script": "different;"},
            idempotency_key="request-1",
        )
    assert excinfo.value.error_code == "bridge_idempotency_conflict"


def test_task_state_recovery_marks_unfinished_tasks_interrupted(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.jsonl"
    snapshot_path = tmp_path / "tasks.snapshot.json"
    first_manager = BridgeTaskManager(
        _TaskClient(),
        use_worker_thread=False,
        task_state_path=state_path,
        task_snapshot_path=snapshot_path,
        generation="generation-one",
    )
    submitted = first_manager.submit("run_labtalk", {"script": "block;"})

    second_manager = BridgeTaskManager(
        _TaskClient(),
        use_worker_thread=False,
        task_state_path=state_path,
        task_snapshot_path=snapshot_path,
        generation="generation-two",
    )
    recovered = second_manager.status(submitted["task"]["task_id"])["task"]

    assert recovered["status"] == "interrupted"
    assert recovered["current_step"] == "Interrupted by bridge restart"
    latest_event = json.loads(state_path.read_text(encoding="utf-8").splitlines()[-1])
    assert latest_event["event"] == "interrupted"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert snapshot["generation"] == "generation-two"
    assert snapshot["tasks"] == []


def test_task_state_log_compacts_to_bounded_checkpoints(tmp_path: Path) -> None:
    state_path = tmp_path / "tasks.jsonl"
    manager = BridgeTaskManager(
        _TaskClient(),
        max_tasks=3,
        use_worker_thread=False,
        task_state_path=state_path,
        task_state_max_bytes=1,
    )

    for index in range(6):
        manager.submit("run_labtalk", {"script": f"type {index};"})
        manager.pump_pending()

    records = [json.loads(line) for line in state_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) <= 4
    assert any(record["event"] == "checkpoint" for record in records)


def test_task_acceptance_failure_does_not_retain_unqueued_task(tmp_path: Path) -> None:
    manager = BridgeTaskManager(
        _TaskClient(),
        use_worker_thread=False,
        task_state_path=tmp_path,
    )

    with pytest.raises(OriginOperationError) as excinfo:
        manager.submit("run_labtalk", {"script": "type ok;"})

    assert excinfo.value.error_code == "bridge_task_state_write_failed"
    assert manager.list_tasks() == {"tasks": []}


def test_snapshot_failure_is_observable_without_blocking_task(tmp_path: Path) -> None:
    manager = BridgeTaskManager(
        _TaskClient(),
        use_worker_thread=False,
        task_snapshot_path=tmp_path,
    )

    submitted = manager.submit("run_labtalk", {"script": "type ok;"})
    manager.pump_pending()

    task = manager.status(submitted["task"]["task_id"])["task"]
    assert task["status"] == "completed"
    assert manager.summary()["task_snapshot_error"]


def test_task_status_falls_back_to_snapshot_when_bridge_times_out(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "tasks.snapshot.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "version": 1,
                "tasks": [{"task_id": "task-1", "status": "running"}],
            }
        ),
        encoding="utf-8",
    )
    client = OriginBridgeClient(
        OriginBridgeConfig(
            host="127.0.0.1",
            port=1,
            timeout=0.1,
            task_snapshot_path=snapshot_path,
        )
    )

    def fail_request(method: str, params: dict[str, object] | None = None) -> dict[str, object]:
        raise OriginBridgeError("bridge busy", "origin_bridge_timeout")

    client._request_once = fail_request  # type: ignore[method-assign]
    result = client.request("task_status", {"task_id": "task-1"})

    assert result == {"task": {"task_id": "task-1", "status": "running"}}


def test_task_snapshot_direct_read_never_opens_bridge_socket(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "tasks.snapshot.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "version": 1,
                "generation": "generation-one",
                "updated_at": 100.0,
                "tasks": [{"task_id": "task-1", "status": "completed"}],
            }
        ),
        encoding="utf-8",
    )
    config = OriginBridgeConfig(
        generation="generation-one",
        task_snapshot_path=snapshot_path,
    )

    result = read_bridge_task_snapshot(config, "list_tasks", {"limit": 10})

    assert result["source"] == "snapshot"
    assert result["snapshot_generation"] == "generation-one"
    assert result["tasks"] == [{"task_id": "task-1", "status": "completed"}]


def test_task_snapshot_rejects_stale_generation(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "tasks.snapshot.json"
    snapshot_path.write_text(
        json.dumps({"generation": "old", "tasks": []}),
        encoding="utf-8",
    )

    with pytest.raises(OriginBridgeError) as excinfo:
        read_bridge_task_snapshot(
            OriginBridgeConfig(generation="current", task_snapshot_path=snapshot_path),
            "list_tasks",
        )

    assert excinfo.value.error_code == "origin_bridge_generation_mismatch"


def test_task_snapshot_filters_entries_from_previous_generations(tmp_path: Path) -> None:
    snapshot_path = tmp_path / "tasks.snapshot.json"
    snapshot_path.write_text(
        json.dumps(
            {
                "generation": "current",
                "tasks": [
                    {"task_id": "current-task", "generation": "current"},
                    {"task_id": "old-task", "generation": "old"},
                ],
            }
        ),
        encoding="utf-8",
    )

    result = read_bridge_task_snapshot(
        OriginBridgeConfig(generation="current", task_snapshot_path=snapshot_path),
        "list_tasks",
    )

    assert [task["task_id"] for task in result["tasks"]] == ["current-task"]


def test_project_identity_uses_lightweight_file_metadata(tmp_path: Path) -> None:
    project_path = tmp_path / "sample.opju"
    project_path.write_bytes(b"project")

    class FakeOp:
        def __init__(self) -> None:
            self.project_path = project_path
            self.dirty = True

        class pe:
            @staticmethod
            def root_folder() -> SimpleNamespace:
                return SimpleNamespace(path="/UNTITLED")

    client = OriginClient()
    client._op = FakeOp()
    identity = client.project_identity()

    assert identity["project_path"] == str(project_path.resolve())
    assert identity["project_root"] == "/UNTITLED"
    assert identity["dirty"] is True
    assert identity["size_bytes"] == 7
    assert identity["project_fingerprint"]
    assert identity["project_path_available"] is True
    assert identity["project_root_available"] is True
    assert identity["project_identity_complete"] is True
    assert identity["project_path_source"] == "originpro.project_path"


def test_project_identity_uses_origin_project_string_registers(tmp_path: Path) -> None:
    project_path = tmp_path / "saved-project.opju"
    project_path.write_bytes(b"project")

    class FakeOp:
        @staticmethod
        def path(kind: str) -> str:
            assert kind == "p"
            return str(tmp_path)

        @staticmethod
        def get_lt_str(register: str) -> str:
            return {"%G": "saved-project", "%@Q": "opju"}[register]

        class pe:
            @staticmethod
            def root_folder() -> SimpleNamespace:
                return SimpleNamespace(path="/saved-project/")

    client = OriginClient()
    client._op = FakeOp()

    identity = client.project_identity()

    assert identity["project_path"] == str(project_path.resolve())
    assert identity["project_path_source"] == "originpro.path('p')+%G+%@Q"
    assert identity["project_identity_complete"] is True


def test_project_identity_does_not_invent_missing_registered_project_file(
    tmp_path: Path,
) -> None:
    class FakeOp:
        @staticmethod
        def path(_kind: str) -> str:
            return str(tmp_path)

        @staticmethod
        def get_lt_str(register: str) -> str:
            return {"%G": "missing-project", "%@Q": "opju"}[register]

        class pe:
            @staticmethod
            def root_folder() -> SimpleNamespace:
                return SimpleNamespace(path="/missing-project/")

    client = OriginClient()
    client._op = FakeOp()

    identity = client.project_identity()

    assert identity["project_path"] is None
    assert identity["project_identity_available"] is True
    assert identity["project_path_available"] is False
    assert identity["project_root_available"] is True
    assert identity["project_identity_complete"] is False


def test_project_identity_mismatch_rejects_origin_call() -> None:
    class IdentityClient:
        _origin_call_lock = threading.RLock()

        def project_identity(self) -> dict[str, object]:
            return {
                "project_identity_available": True,
                "project_path": r"C:\work\sample.opju",
                "project_root": "/UNTITLED",
                "project_fingerprint": "fingerprint",
            }

        def run_labtalk(self, script: str) -> dict[str, str]:
            return {"script": script}

    client = IdentityClient()
    with pytest.raises(OriginOperationError) as excinfo:
        _bridge_dispatch.call_client_method(
            client,
            "run_labtalk",
            [],
            {"script": "type ok;", "expected_project_root": "/wrong"},
        )

    assert excinfo.value.error_code == "project_identity_mismatch"


def test_project_root_identity_uses_project_explorer_path_rules() -> None:
    class IdentityClient:
        _origin_call_lock = threading.RLock()

        def project_identity(self) -> dict[str, object]:
            return {
                "project_identity_available": True,
                "project_root": "/UNTITLED/Figure 2",
            }

        def run_labtalk(self, script: str) -> dict[str, str]:
            return {"script": script}

    result = _bridge_dispatch.call_client_method(
        IdentityClient(),
        "run_labtalk",
        [],
        {"script": "type ok;", "expected_project_root": r"\\untitled\\figure 2\\"},
    )

    assert result == {"script": "type ok;"}


def test_project_identity_check_and_write_share_origin_lock() -> None:
    class Guard:
        entered = False

        def __enter__(self) -> None:
            self.entered = True

        def __exit__(self, *args: object) -> None:
            self.entered = False

    class IdentityClient:
        def __init__(self) -> None:
            self._origin_call_lock = Guard()

        def project_identity(self) -> dict[str, object]:
            assert self._origin_call_lock.entered
            return {
                "project_identity_available": True,
                "project_root": "/UNTITLED",
            }

        def run_labtalk(self, script: str) -> dict[str, str]:
            assert self._origin_call_lock.entered
            return {"script": script}

    result = _bridge_dispatch.call_client_method(
        IdentityClient(),
        "run_labtalk",
        [],
        {"script": "type ok;", "expected_project_root": "/UNTITLED"},
    )

    assert result == {"script": "type ok;"}


def test_missing_expected_project_identity_field_rejects_origin_call() -> None:
    class IdentityClient:
        _origin_call_lock = threading.RLock()

        def project_identity(self) -> dict[str, object]:
            return {
                "project_identity_available": True,
                "project_root": "/UNTITLED",
                "project_path": None,
            }

        def run_labtalk(self, script: str) -> dict[str, str]:
            return {"script": script}

    with pytest.raises(OriginOperationError) as excinfo:
        _bridge_dispatch.call_client_method(
            IdentityClient(),
            "run_labtalk",
            [],
            {"script": "type ok;", "expected_project_path": r"C:\\work\\sample.opju"},
        )

    assert excinfo.value.error_code == "project_identity_unavailable"
