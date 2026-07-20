from __future__ import annotations

import ntpath
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from .errors import OriginOperationError

DEFAULT_PROJECT_LEASE_TTL_SECONDS = 120.0
MIN_PROJECT_LEASE_TTL_SECONDS = 10.0
MAX_PROJECT_LEASE_TTL_SECONDS = 3600.0


def _normalize_project_path(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    return ntpath.normcase(ntpath.abspath(str(value)))


@dataclass
class ProjectWriteLease:
    token: str
    client_id: str
    client_name: str | None
    project_path: str | None
    project_fingerprint: str | None
    owner_since: float
    expires_at: float
    fencing_token: int
    active_task: str | None = None

    def public_dict(self, *, include_token: bool = False) -> dict[str, Any]:
        result = {
            "client_id": self.client_id,
            "client_name": self.client_name,
            "project_path": self.project_path,
            "project_fingerprint": self.project_fingerprint,
            "owner_since": self.owner_since,
            "expires_at": self.expires_at,
            "fencing_token": self.fencing_token,
            "active_task": self.active_task,
        }
        if include_token:
            result["lease_token"] = self.token
        return result


class ProjectLeaseManager:
    """Coordinate one project writer while allowing multiple read clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lease: ProjectWriteLease | None = None
        self._fencing_counter = 0
        self._clients: dict[str, dict[str, Any]] = {}

    def register_client(self, client_id: str, client_name: str | None = None) -> None:
        now = time.time()
        with self._lock:
            current = self._clients.get(client_id)
            if current is None:
                self._clients[client_id] = {
                    "client_id": client_id,
                    "client_name": client_name,
                    "connected_at": now,
                    "last_seen_at": now,
                }
            else:
                current["last_seen_at"] = now
                if client_name:
                    current["client_name"] = client_name

    def acquire(
        self,
        *,
        client_id: str,
        client_name: str | None,
        identity: dict[str, Any],
        project_path: str | None = None,
        ttl_seconds: float = DEFAULT_PROJECT_LEASE_TTL_SECONDS,
    ) -> dict[str, Any]:
        ttl = max(
            MIN_PROJECT_LEASE_TTL_SECONDS,
            min(float(ttl_seconds), MAX_PROJECT_LEASE_TTL_SECONDS),
        )
        now = time.time()
        actual_path = _normalize_project_path(identity.get("project_path"))
        explicit_path = _normalize_project_path(project_path)
        if explicit_path and actual_path is None:
            raise OriginOperationError(
                "The active Origin project path is unavailable; refusing to issue a path lease.",
                error_code="project_identity_unavailable",
            )
        requested_path = explicit_path or actual_path
        if requested_path and actual_path and requested_path != actual_path:
            raise OriginOperationError(
                "Requested project lease does not match the active Origin project.",
                error_code="project_identity_mismatch",
            )
        fingerprint = identity.get("project_fingerprint")
        with self._lock:
            self._purge_expired_locked(now)
            existing = self._lease
            if existing is not None:
                if existing.client_id != client_id:
                    raise OriginOperationError(
                        "The active Origin project is leased to another client.",
                        error_code="project_lease_conflict",
                    )
                if existing.project_path != requested_path:
                    raise OriginOperationError(
                        "This client already owns a lease for a different project.",
                        error_code="project_lease_conflict",
                    )
                existing.expires_at = now + ttl
                existing.client_name = client_name or existing.client_name
                return {"lease": existing.public_dict(include_token=True), "renewed": True}
            self._fencing_counter += 1
            lease = ProjectWriteLease(
                token=secrets.token_urlsafe(32),
                client_id=client_id,
                client_name=client_name,
                project_path=requested_path,
                project_fingerprint=str(fingerprint) if fingerprint else None,
                owner_since=now,
                expires_at=now + ttl,
                fencing_token=self._fencing_counter,
            )
            self._lease = lease
            return {"lease": lease.public_dict(include_token=True), "renewed": False}

    def renew(
        self,
        *,
        client_id: str,
        lease_token: str,
        ttl_seconds: float = DEFAULT_PROJECT_LEASE_TTL_SECONDS,
    ) -> dict[str, Any]:
        ttl = max(
            MIN_PROJECT_LEASE_TTL_SECONDS,
            min(float(ttl_seconds), MAX_PROJECT_LEASE_TTL_SECONDS),
        )
        now = time.time()
        with self._lock:
            lease = self._validated_lease_locked(client_id, lease_token, None, now)
            lease.expires_at = now + ttl
            return {"lease": lease.public_dict(include_token=True)}

    def release(self, *, client_id: str, lease_token: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            lease = self._validated_lease_locked(client_id, lease_token, None, now)
            released = lease.public_dict()
            self._lease = None
            return {"released": True, "lease": released}

    def authorize_write(
        self,
        *,
        client_id: str,
        lease_token: str | None,
        fencing_token: int | None,
        identity: dict[str, Any],
        strict: bool,
        active_task: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            self._purge_expired_locked(now)
            if self._lease is None:
                if strict:
                    raise OriginOperationError(
                        "A project write lease is required for this Origin operation.",
                        error_code="project_lease_required",
                    )
                return
            if not lease_token:
                raise OriginOperationError(
                    "The active Origin project is leased to another client.",
                    error_code="project_lease_conflict",
                )
            lease = self._validated_lease_locked(
                client_id,
                lease_token,
                fencing_token,
                now,
            )
            actual_path = _normalize_project_path(identity.get("project_path"))
            if lease.project_path:
                if actual_path is None:
                    raise OriginOperationError(
                        "The active Origin project path is unavailable; refusing leased write.",
                        error_code="project_identity_unavailable",
                    )
                if lease.project_path != actual_path:
                    raise OriginOperationError(
                        "The active Origin project changed after the write lease was issued.",
                        error_code="project_lease_stale",
                    )
            lease.active_task = active_task

    def clear_active_task(self, task_id: str) -> None:
        with self._lock:
            if self._lease is not None and self._lease.active_task == task_id:
                self._lease.active_task = None
                self._lease.expires_at = max(
                    self._lease.expires_at,
                    time.time() + DEFAULT_PROJECT_LEASE_TTL_SECONDS,
                )

    def rebind_owner(self, client_id: str, identity: dict[str, Any]) -> None:
        with self._lock:
            if self._lease is None or self._lease.client_id != client_id:
                return
            self._lease.project_path = _normalize_project_path(identity.get("project_path"))
            fingerprint = identity.get("project_fingerprint")
            self._lease.project_fingerprint = str(fingerprint) if fingerprint else None

    def list_leases(self) -> dict[str, Any]:
        with self._lock:
            self._purge_expired_locked(time.time())
            return {
                "leases": [] if self._lease is None else [self._lease.public_dict()],
            }

    def list_clients(self) -> dict[str, Any]:
        with self._lock:
            clients = sorted(
                (dict(value) for value in self._clients.values()),
                key=lambda value: float(value["last_seen_at"]),
                reverse=True,
            )
            return {"clients": clients}

    def _purge_expired_locked(self, now: float) -> None:
        if (
            self._lease is not None
            and self._lease.expires_at <= now
            and self._lease.active_task is None
        ):
            self._lease = None

    def _validated_lease_locked(
        self,
        client_id: str,
        lease_token: str,
        fencing_token: int | None,
        now: float,
    ) -> ProjectWriteLease:
        self._purge_expired_locked(now)
        lease = self._lease
        if lease is None:
            raise OriginOperationError(
                "The project write lease expired or was released.",
                error_code="project_lease_expired",
            )
        if lease.client_id != client_id or not secrets.compare_digest(lease.token, lease_token):
            raise OriginOperationError(
                "The project write lease belongs to another client.",
                error_code="project_lease_conflict",
            )
        if fencing_token is not None and int(fencing_token) != lease.fencing_token:
            raise OriginOperationError(
                "The project write lease fencing token is stale.",
                error_code="project_lease_stale",
            )
        return lease
