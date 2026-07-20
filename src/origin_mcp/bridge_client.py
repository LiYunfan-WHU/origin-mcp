from __future__ import annotations

import json
import math
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._bridge_tasks import read_task_snapshot
from .bridge_handshake import read_handshake
from .errors import OriginBridgeError
from .refs import GraphRef, WorksheetRef

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 47631
# Origin runs every request on its single UI thread, and a heavy plot + export +
# style pass can take well over 10s — especially once a project accumulates many
# windows. A short timeout makes the client give up on requests the bridge is
# still executing; see request() for why those must not be retried.
DEFAULT_BRIDGE_TIMEOUT = 30.0
_PROCESS_CLIENT_ID = os.environ.get("ORIGIN_MCP_CLIENT_ID") or str(uuid.uuid4())
_PROCESS_CLIENT_NAME = os.environ.get("ORIGIN_MCP_CLIENT_NAME") or f"origin-mcp:{os.getpid()}"
_project_lease_lock = threading.Lock()
_project_lease_credentials: dict[tuple[str, int, str | None, str], tuple[str, int]] = {}


def _parse_bridge_port(value: Any, source: str) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise OriginBridgeError(
            f"Invalid {source}: expected an integer port, got {value!r}.",
            "invalid_bridge_config",
        ) from exc
    if not 1 <= port <= 65535:
        raise OriginBridgeError(
            f"Invalid {source}: port must be between 1 and 65535, got {value!r}.",
            "invalid_bridge_config",
        )
    return port


def _parse_bridge_timeout(value: Any, source: str) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise OriginBridgeError(
            f"Invalid {source}: expected a numeric timeout, got {value!r}.",
            "invalid_bridge_config",
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise OriginBridgeError(
            f"Invalid {source}: timeout must be a positive finite number, got {value!r}.",
            "invalid_bridge_config",
        )
    return timeout


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class OriginBridgeConfig:
    host: str = DEFAULT_BRIDGE_HOST
    port: int = DEFAULT_BRIDGE_PORT
    token: str | None = None
    timeout: float = DEFAULT_BRIDGE_TIMEOUT
    generation: str | None = None
    lease_id: str | None = None
    origin_pid: int | None = None
    handshake_managed: bool = False
    task_state_path: Path | None = None
    task_snapshot_path: Path | None = None

    def __post_init__(self) -> None:
        if not str(self.host).strip():
            raise OriginBridgeError(
                "Invalid bridge host: expected a non-empty host.",
                "invalid_bridge_config",
            )
        _parse_bridge_port(self.port, "bridge port")
        _parse_bridge_timeout(self.timeout, "bridge timeout")

    @classmethod
    def from_env(
        cls,
        host: str | None = None,
        port: int | None = None,
        token: str | None = None,
        timeout: float | None = None,
    ) -> OriginBridgeConfig:
        """Build a config from explicit args, env vars, then the handshake file.

        For each field the precedence is: explicit argument, then the matching
        ``ORIGIN_MCP_BRIDGE_*`` environment variable, then the value the running
        bridge published in its handshake file (see ``bridge_handshake``), then
        the built-in default. The handshake fallback is what makes the bridge's
        auto-generated token reach this client with no configuration.
        """

        env = os.environ
        handshake = read_handshake() or {}

        resolved_host = host or env.get("ORIGIN_MCP_BRIDGE_HOST")
        if not resolved_host:
            resolved_host = str(handshake.get("host") or DEFAULT_BRIDGE_HOST)

        resolved_port = port
        if resolved_port is None:
            env_port = env.get("ORIGIN_MCP_BRIDGE_PORT")
            if env_port:
                resolved_port = _parse_bridge_port(env_port, "ORIGIN_MCP_BRIDGE_PORT")
            elif handshake.get("port"):
                resolved_port = _parse_bridge_port(handshake["port"], "bridge handshake port")
            else:
                resolved_port = DEFAULT_BRIDGE_PORT

        if token is not None:
            resolved_token: str | None = token
            handshake_managed = False
        elif "ORIGIN_MCP_BRIDGE_TOKEN" in env:
            resolved_token = env["ORIGIN_MCP_BRIDGE_TOKEN"] or None
            handshake_managed = False
        else:
            handshake_token = handshake.get("token")
            resolved_token = handshake_token if isinstance(handshake_token, str) else None
            handshake_managed = True

        resolved_timeout = (
            timeout
            if timeout is not None
            else _parse_bridge_timeout(
                env.get("ORIGIN_MCP_BRIDGE_TIMEOUT", DEFAULT_BRIDGE_TIMEOUT),
                "ORIGIN_MCP_BRIDGE_TIMEOUT",
            )
        )

        task_state_value = env.get("ORIGIN_MCP_BRIDGE_TASK_STATE") or handshake.get(
            "task_state_path"
        )
        task_snapshot_value = env.get("ORIGIN_MCP_BRIDGE_TASK_SNAPSHOT") or handshake.get(
            "task_snapshot_path"
        )

        return cls(
            host=resolved_host,
            port=resolved_port,
            token=resolved_token,
            timeout=resolved_timeout,
            generation=_optional_string(handshake.get("generation")),
            lease_id=_optional_string(handshake.get("lease_id")),
            origin_pid=_optional_int(handshake.get("origin_pid") or handshake.get("pid")),
            handshake_managed=handshake_managed,
            task_state_path=Path(task_state_value).expanduser() if task_state_value else None,
            task_snapshot_path=(
                Path(task_snapshot_value).expanduser() if task_snapshot_value else None
            ),
        )


class OriginBridgeClient:
    """JSON-lines client for the Origin GUI bridge with a persistent connection.

    The client transparently reconnects when the server closes the socket, so it
    works with both the threaded bridge (which keeps the connection open) and the
    embedded cooperative bridge (which services one request per connection).
    """

    def __init__(
        self,
        config: OriginBridgeConfig | None = None,
        *,
        client_id: str | None = None,
        client_name: str | None = None,
    ) -> None:
        self.config = config or OriginBridgeConfig.from_env()
        self.client_id = client_id or _PROCESS_CLIENT_ID
        self.client_name = client_name or _PROCESS_CLIENT_NAME
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._stream: Any = None

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        for refresh_attempt in (0, 1):
            try:
                return self._request_once(method, params)
            except OriginBridgeError as exc:
                snapshot_result = self._snapshot_fallback(method, params, exc)
                if snapshot_result is not None:
                    return snapshot_result
                if (
                    refresh_attempt
                    or not self.config.handshake_managed
                    or exc.error_code
                    not in {
                        "origin_bridge_unauthorized",
                        "origin_bridge_generation_mismatch",
                    }
                ):
                    raise
                refreshed = OriginBridgeConfig.from_env(timeout=self.config.timeout)
                if refreshed == self.config:
                    raise
                self.close()
                self.config = refreshed
        raise OriginBridgeError("Origin bridge authentication refresh failed.")

    def _snapshot_fallback(
        self,
        method: str,
        params: dict[str, Any] | None,
        exc: OriginBridgeError,
    ) -> dict[str, Any] | None:
        if method not in {"task_status", "list_tasks"}:
            return None
        if exc.error_code not in {
            "origin_bridge_timeout",
            "origin_bridge_unavailable",
            "origin_bridge_failed",
        }:
            return None
        try:
            result = read_bridge_task_snapshot(self.config, method, params)
        except OriginBridgeError:
            return None
        return {
            key: value
            for key, value in result.items()
            if key
            not in {
                "source",
                "snapshot_path",
                "snapshot_generation",
                "snapshot_updated_at",
                "snapshot_age_seconds",
            }
        }

    def _request_once(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "id": request_id,
            "method": method,
            "params": _bridge_json_safe(params or {}),
            "client_id": self.client_id,
            "client_name": self.client_name,
        }
        if self.config.token:
            payload["token"] = self.config.token
        if self.config.generation:
            payload["generation"] = self.config.generation
        if self.config.lease_id:
            payload["lease_id"] = self.config.lease_id
        lease_credentials = _get_project_lease_credentials(self.config, self.client_id)
        if lease_credentials is not None:
            payload["project_lease_token"] = lease_credentials[0]
            payload["fencing_token"] = lease_credentials[1]
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"

        with self._lock:
            line: bytes | None = None
            last_error: OSError | None = None
            for attempt in (1, 2):
                wrote = False
                try:
                    self._ensure_connection_locked()
                    assert self._stream is not None
                    self._stream.write(encoded)
                    self._stream.flush()
                    wrote = True
                    line = self._stream.readline()
                    if not line:
                        # Server closed the socket. Retry once with a fresh connection.
                        self._close_locked()
                        if attempt == 1:
                            continue
                        raise OriginBridgeError(
                            "Origin bridge closed the connection without a response.",
                        )
                    break
                except TimeoutError as exc:
                    # A read timeout after the request was sent is ambiguous: the
                    # bridge may still be executing it on Origin's single UI
                    # thread. Retrying would re-run non-idempotent work (e.g.
                    # duplicate a plot) and pile more load on an already-slow
                    # bridge, snowballing into a backlog. Fail fast instead.
                    self._close_locked()
                    if wrote:
                        raise OriginBridgeError(
                            (
                                "Origin bridge did not respond within "
                                f"{self.config.timeout:g}s; it may still be busy "
                                "processing the request or blocked on a dialog."
                            ),
                            "origin_bridge_timeout",
                        ) from exc
                    last_error = exc
                    if attempt == 1:
                        continue
                    raise OriginBridgeError(
                        (
                            "Origin bridge is unavailable at "
                            f"{self.config.host}:{self.config.port}: {exc}"
                        ),
                        "origin_bridge_unavailable",
                    ) from exc
                except OSError as exc:
                    last_error = exc
                    self._close_locked()
                    if attempt == 1:
                        continue
                    raise OriginBridgeError(
                        (
                            "Origin bridge is unavailable at "
                            f"{self.config.host}:{self.config.port}: {exc}"
                        ),
                        "origin_bridge_unavailable",
                    ) from exc
            if line is None:
                # Defensive: the loop above always sets line or raises.
                raise OriginBridgeError(
                    "Origin bridge did not return a response.",
                ) from last_error

        try:
            response = json.loads(line.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise OriginBridgeError("Origin bridge returned invalid JSON.") from exc

        if response.get("id") != request_id:
            raise OriginBridgeError("Origin bridge returned a response with the wrong id.")
        if not response.get("ok", False):
            raise OriginBridgeError(
                str(response.get("message") or "Origin bridge request failed."),
                str(response.get("error_code") or "origin_bridge_failed"),
            )
        result = response.get("result")
        normalized = result if isinstance(result, dict) else {"result": result}
        self._capture_project_lease(method, normalized)
        return normalized

    def _capture_project_lease(self, method: str, result: dict[str, Any]) -> None:
        if method in {"acquire_project_lease", "renew_project_lease"}:
            lease = result.get("lease")
            if not isinstance(lease, dict):
                return
            token = lease.get("lease_token")
            fencing = lease.get("fencing_token")
            if isinstance(token, str) and token and fencing is not None:
                _set_project_lease_credentials(self.config, self.client_id, token, int(fencing))
                lease.pop("lease_token", None)
                lease["lease_token_configured"] = True
        elif method == "release_project_lease" and result.get("released"):
            _clear_project_lease_credentials(self.config, self.client_id)

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _ensure_connection_locked(self) -> None:
        if self._socket is not None:
            return
        connection = socket.create_connection(
            (self.config.host, self.config.port),
            timeout=self.config.timeout,
        )
        connection.settimeout(self.config.timeout)
        self._socket = connection
        self._stream = connection.makefile("rwb")

    def _close_locked(self) -> None:
        stream = self._stream
        sock = self._socket
        self._stream = None
        self._socket = None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def __del__(self) -> None:  # best-effort cleanup
        try:
            self.close()
        except Exception:
            pass


class OriginBridgeProxy:
    """Proxy object with OriginClient-like methods backed by the bridge.

    The proxy holds only its config and resolves the socket from the shared
    client pool on each call rather than owning a private ``OriginBridgeClient``.
    This keeps a single source of truth for live connections: a bridge shutdown
    (``request_bridge("shutdown")`` -> ``close_shared_bridge_clients``) discards
    the pooled socket, and the proxy's next call transparently reconnects a fresh
    one instead of clinging to a stale connection.
    """

    def __init__(self, config: OriginBridgeConfig | None = None) -> None:
        self._config = config or OriginBridgeConfig.from_env()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args: Any, **kwargs: Any) -> Any:
            response = _shared_client(self._config).request(
                "call_client",
                {
                    "method": name,
                    "args": list(args),
                    "kwargs": kwargs,
                },
            )
            return _deserialize_bridge_value(response.get("value"))

        return call


_shared_client_lock = threading.Lock()
_shared_clients: dict[OriginBridgeConfig, OriginBridgeClient] = {}


def _shared_client(config: OriginBridgeConfig) -> OriginBridgeClient:
    with _shared_client_lock:
        client = _shared_clients.get(config)
        if client is None:
            client = OriginBridgeClient(config)
            _shared_clients[config] = client
        return client


def close_shared_bridge_clients(config: OriginBridgeConfig | None = None) -> None:
    """Close cached bridge client sockets.

    Tool calls reuse persistent sockets for normal bridge traffic. After a
    bridge shutdown request those sockets should be discarded immediately so
    this MCP process cannot keep stale connections or retry against a stopped
    bridge instance.
    """

    with _shared_client_lock:
        if config is None:
            clients = list(_shared_clients.values())
            _shared_clients.clear()
        else:
            client = _shared_clients.pop(config, None)
            clients = [] if client is None else [client]
    for client in clients:
        client.close()


def _project_lease_key(
    config: OriginBridgeConfig,
    client_id: str,
) -> tuple[str, int, str | None, str]:
    return (config.host, config.port, config.generation, client_id)


def _get_project_lease_credentials(
    config: OriginBridgeConfig,
    client_id: str,
) -> tuple[str, int] | None:
    with _project_lease_lock:
        return _project_lease_credentials.get(_project_lease_key(config, client_id))


def _set_project_lease_credentials(
    config: OriginBridgeConfig,
    client_id: str,
    lease_token: str,
    fencing_token: int,
) -> None:
    with _project_lease_lock:
        _project_lease_credentials[_project_lease_key(config, client_id)] = (
            lease_token,
            fencing_token,
        )


def _clear_project_lease_credentials(config: OriginBridgeConfig, client_id: str) -> None:
    with _project_lease_lock:
        _project_lease_credentials.pop(_project_lease_key(config, client_id), None)


def request_bridge(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    token: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    config = OriginBridgeConfig.from_env(host=host, port=port, token=token, timeout=timeout)
    try:
        return _shared_client(config).request(method, params=params)
    finally:
        if method == "shutdown":
            close_shared_bridge_clients(config)


def read_bridge_task_snapshot(
    config: OriginBridgeConfig,
    method: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read task status directly from disk without opening a bridge socket."""

    if method not in {"task_status", "list_tasks"}:
        raise OriginBridgeError(
            f"Task snapshots do not support bridge method: {method}",
            "invalid_request",
        )
    snapshot = read_task_snapshot(config.task_snapshot_path)
    if not isinstance(snapshot, dict):
        raise OriginBridgeError(
            "Origin bridge task snapshot is unavailable.",
            "bridge_task_snapshot_unavailable",
        )
    snapshot_generation = snapshot.get("generation")
    if (
        config.generation
        and snapshot_generation
        and str(snapshot_generation) != config.generation
    ):
        raise OriginBridgeError(
            "Origin bridge task snapshot belongs to a stale bridge generation.",
            "origin_bridge_generation_mismatch",
        )
    tasks = snapshot.get("tasks")
    if not isinstance(tasks, list):
        raise OriginBridgeError(
            "Origin bridge task snapshot has no valid task list.",
            "bridge_task_snapshot_invalid",
        )
    current_tasks = [
        task
        for task in tasks
        if isinstance(task, dict)
        and task.get("generation") in {None, snapshot_generation}
    ]
    metadata = {
        "source": "snapshot",
        "snapshot_path": str(config.task_snapshot_path) if config.task_snapshot_path else None,
        "snapshot_generation": snapshot_generation,
        "snapshot_updated_at": snapshot.get("updated_at"),
        "snapshot_age_seconds": (
            max(0.0, time.time() - float(snapshot["updated_at"]))
            if isinstance(snapshot.get("updated_at"), (int, float))
            else None
        ),
    }
    if method == "list_tasks":
        limit = max(1, min(int((params or {}).get("limit", 20)), 100))
        return {
            "tasks": current_tasks[:limit],
            **metadata,
        }
    task_id = str((params or {}).get("task_id") or "")
    task = next(
        (item for item in current_tasks if item.get("task_id") == task_id),
        None,
    )
    if task is None:
        raise OriginBridgeError(
            f"Bridge task not found in snapshot: {task_id}",
            "bridge_task_not_found",
        )
    return {"task": task, **metadata}


def _bridge_json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return {"__origin_mcp_type__": "Path", "value": str(value)}
    if isinstance(value, dict):
        return {str(key): _bridge_json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_bridge_json_safe(item) for item in value]
    return value


def _deserialize_bridge_value(value: Any) -> Any:
    if isinstance(value, dict):
        value_type = value.get("__origin_mcp_type__")
        if value_type == "WorksheetRef":
            data = value["data"]
            return WorksheetRef(
                book_name=data["book_name"],
                sheet_name=data["sheet_name"],
                columns=list(data.get("columns", [])),
                rows=int(data.get("rows", 0)),
            )
        if value_type == "GraphRef":
            data = value["data"]
            return GraphRef(
                graph_name=data["graph_name"],
                export_path=data.get("export_path"),
                template=data.get("template"),
                style_mode=data.get("style_mode", "origin_default"),
                requested_graph_name=data.get("requested_graph_name"),
                display_name=data.get("display_name"),
                visual_defaults=data.get("visual_defaults"),
            )
        if value_type == "Path":
            return Path(str(value["value"]))
        return {key: _deserialize_bridge_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_deserialize_bridge_value(item) for item in value]
    return value
