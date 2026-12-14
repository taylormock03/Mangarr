"""Worker_Request rows: created by the Web_App, claimed and finished by the Background_Worker.

Every function runs in its own short transaction, so the worker never holds one
open across the slow work between ``claim_next`` and ``finish``.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from sqlalchemy import delete, exists, func, insert, literal, select, update
from sqlalchemy.orm import Session, sessionmaker

from models.models import WorkerRequest, utc_now
from services.database_utils import run_write, session_scope

KIND_BULK_ADD = "bulk_add"
KIND_CHECK_NOW = "check_now"
KIND_RENAME = "rename"
KIND_DEVICE_COPY = "device_copy"
KIND_RESYNC = "resync"
KIND_IMPORT = "import"
KIND_RUN_TASK = "run_task"
KINDS = frozenset({
    KIND_BULK_ADD,
    KIND_CHECK_NOW,
    KIND_RENAME,
    KIND_DEVICE_COPY,
    KIND_RESYNC,
    KIND_IMPORT,
    KIND_RUN_TASK,
})
# Kinds where a second request for the same scope joins the active one instead of repeating the work.
REUSED_KINDS = frozenset({
    KIND_CHECK_NOW,
    KIND_DEVICE_COPY,
    KIND_RESYNC,
    KIND_RUN_TASK,
})

STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
ACTIVE_STATES = (STATE_PENDING, STATE_RUNNING)
FINISHED_STATES = (STATE_COMPLETED, STATE_FAILED)


def _scope_value(scope: Any) -> Optional[str]:
    # The column is text; a manga id arrives as an int, and None means the whole Library.
    return None if scope is None else str(scope)


def _active_select(kind: str, scope: Optional[str]):
    scope_match = WorkerRequest.scope.is_(None) if scope is None else WorkerRequest.scope == scope
    return (
        select(WorkerRequest)
        .where(WorkerRequest.kind == kind, scope_match, WorkerRequest.state.in_(ACTIVE_STATES))
        .order_by(WorkerRequest.created_at, WorkerRequest.id)
    )


def _create_in(
    session: Session, kind: str, scope: Any, payload: Optional[dict], user_id: Optional[int]
) -> WorkerRequest:
    if kind not in KINDS:
        raise ValueError(f"unknown worker request kind {kind!r}")
    scope = _scope_value(scope)
    # The model has no user column; handlers read the submitter from the payload.
    payload = {**(payload or {}), "user_id": user_id}
    now = utc_now()
    if kind not in REUSED_KINDS:
        req = WorkerRequest(
            kind=kind, scope=scope, payload=payload, state=STATE_PENDING, created_at=now, updated_at=now
        )
        session.add(req)
        session.flush()
        return req
    # One INSERT ... SELECT ... WHERE NOT EXISTS, so two web workers racing on the
    # same scope cannot both insert; a select-then-insert would leave that gap.
    columns = WorkerRequest.__table__.c
    values = {
        "kind": kind,
        "scope": scope,
        "payload": payload,
        "state": STATE_PENDING,
        "created_at": now,
        "updated_at": now,
    }
    row = select(*(literal(value, columns[name].type) for name, value in values.items())).where(
        ~exists(_active_select(kind, scope).with_only_columns(WorkerRequest.id))
    )
    session.execute(insert(WorkerRequest).from_select(list(values), row))
    return session.scalars(_active_select(kind, scope).limit(1)).one()


def create(
    kind: str,
    scope: Any,
    payload: Optional[dict] = None,
    user_id: Optional[int] = None,
    *,
    session_factory: Optional[sessionmaker] = None,
) -> WorkerRequest:
    """Create a pending request; a kind in REUSED_KINDS reuses the active one for the same scope."""
    return run_write(lambda s: _create_in(s, kind, scope, payload, user_id), session_factory)


def create_many(
    kind: str,
    items: Iterable[tuple[Any, Optional[dict]]],
    user_id: Optional[int] = None,
    *,
    session_factory: Optional[sessionmaker] = None,
) -> list[WorkerRequest]:
    """Create one pending request per ``(scope, payload)`` item, all or none."""
    items = list(items)
    return run_write(
        lambda s: [_create_in(s, kind, scope, payload, user_id) for scope, payload in items],
        session_factory,
    )


def find_active(
    kind: str, scope: Any, *, session_factory: Optional[sessionmaker] = None
) -> Optional[WorkerRequest]:
    """Return the oldest pending or running request of ``kind`` for ``scope``, if any."""
    with session_scope(session_factory) as session:
        return session.scalars(_active_select(kind, _scope_value(scope)).limit(1)).first()


def find_latest(
    kind: str, scope: Any, *, session_factory: Optional[sessionmaker] = None
) -> Optional[WorkerRequest]:
    """Return the newest request of ``kind`` for ``scope`` in any state, if any."""
    scope = _scope_value(scope)
    scope_match = WorkerRequest.scope.is_(None) if scope is None else WorkerRequest.scope == scope
    query = (
        select(WorkerRequest)
        .where(WorkerRequest.kind == kind, scope_match)
        .order_by(WorkerRequest.created_at.desc(), WorkerRequest.id.desc())
        .limit(1)
    )
    with session_scope(session_factory) as session:
        return session.scalars(query).first()


def claim_next(now: datetime, *, session_factory: Optional[sessionmaker] = None) -> Optional[WorkerRequest]:
    """Claim the oldest pending request, or return None when none is left."""
    skipped: list[int] = []
    while True:
        with session_scope(session_factory) as session:
            query = (
                select(WorkerRequest.id)
                .where(WorkerRequest.state == STATE_PENDING, WorkerRequest.id.not_in(skipped))
                .order_by(WorkerRequest.created_at, WorkerRequest.id)
                .limit(1)
            )
            candidate = session.scalars(query).first()
        if candidate is None:
            return None

        def _claim(session: Session) -> Optional[WorkerRequest]:
            result = session.execute(
                update(WorkerRequest)
                .where(WorkerRequest.id == candidate, WorkerRequest.state == STATE_PENDING)
                .values(state=STATE_RUNNING, updated_at=now)
            )
            # Zero rows means another claimer won the row between the read and the update.
            if result.rowcount != 1:
                return None
            return session.get(WorkerRequest, candidate)

        claimed = run_write(_claim, session_factory)
        if claimed is not None:
            return claimed
        skipped.append(candidate)


def finish(
    req: WorkerRequest,
    state: str,
    message: Optional[str],
    *,
    now: Optional[datetime] = None,
    session_factory: Optional[sessionmaker] = None,
) -> None:
    """Mark ``req`` completed or failed with its result message."""
    if state not in FINISHED_STATES:
        raise ValueError(f"a worker request finishes as completed or failed, not {state!r}")
    finished_at = now or utc_now()
    run_write(
        lambda s: s.execute(
            update(WorkerRequest)
            .where(WorkerRequest.id == req.id)
            .values(state=state, result_message=message, updated_at=finished_at)
        ),
        session_factory,
    )
    req.state = state
    req.result_message = message
    req.updated_at = finished_at


def recover_running(*, session_factory: Optional[sessionmaker] = None) -> int:
    """Return every running request to pending; a running row at startup was interrupted."""
    return run_write(
        lambda s: s.execute(
            update(WorkerRequest)
            .where(WorkerRequest.state == STATE_RUNNING)
            .values(state=STATE_PENDING)
        ).rowcount,
        session_factory,
    )


def cleanup_older_than(
    days: int,
    *,
    now: Optional[datetime] = None,
    session_factory: Optional[sessionmaker] = None,
) -> int:
    """Delete completed and failed requests finished more than ``days`` days ago."""
    cutoff = (now or utc_now()) - timedelta(days=days)
    # updated_at is the finish time; created_at covers rows that never got one.
    finished_at = func.coalesce(WorkerRequest.updated_at, WorkerRequest.created_at)
    return run_write(
        lambda s: s.execute(
            delete(WorkerRequest).where(
                WorkerRequest.state.in_(FINISHED_STATES), finished_at < cutoff
            )
        ).rowcount,
        session_factory,
    )

