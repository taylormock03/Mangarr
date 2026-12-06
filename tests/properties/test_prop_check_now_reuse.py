"""Check-now requests for a scope that already has a pending or running one reuse it."""
from datetime import datetime
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select

from models.models import WorkerRequest
from services import worker_requests
from services.worker_requests import (
    ACTIVE_STATES,
    FINISHED_STATES,
    KIND_CHECK_NOW,
    KIND_RENAME,
    STATE_PENDING,
    STATE_RUNNING,
)

# A few scopes so that repeated requests for the same one are common; None is the whole Library.
scopes = st.one_of(st.none(), st.integers(min_value=1, max_value=4))

operations = st.lists(
    st.one_of(
        st.tuples(st.just("check_now"), scopes),
        st.tuples(st.just("check_now_many"), st.lists(scopes, min_size=1, max_size=4)),
        st.tuples(st.just("rename"), scopes),
        st.tuples(st.just("claim")),
        st.tuples(st.just("finish"), st.integers(min_value=0), st.sampled_from(FINISHED_STATES)),
        st.tuples(st.just("recover")),
    ),
    max_size=15,
)


def _stored(scope):
    # The scope column is text, so a manga id comes back as a string.
    return None if scope is None else str(scope)


class _Model:
    def __init__(self):
        self.rows = {}
        self.objects = {}

    def active_check_now(self, scope):
        return [
            row_id
            for row_id, (kind, row_scope, state) in self.rows.items()
            if kind == KIND_CHECK_NOW and row_scope == _stored(scope) and state in ACTIVE_STATES
        ]

    def record_check_now(self, scope, req):
        existing = self.active_check_now(scope)
        if existing:
            assert req.id == existing[0], f"scope {scope!r} got a second active check-now request"
        else:
            assert req.id not in self.rows, "a finished request was handed back instead of a new one"
            assert req.state == STATE_PENDING
            self.rows[req.id] = (KIND_CHECK_NOW, _stored(scope), STATE_PENDING)
            self.objects[req.id] = req


def _apply(op, model, factory):
    name = op[0]
    if name == "check_now":
        scope = op[1]
        model.record_check_now(scope, worker_requests.create(KIND_CHECK_NOW, scope, session_factory=factory))
    elif name == "check_now_many":
        created = worker_requests.create_many(
            KIND_CHECK_NOW, [(scope, None) for scope in op[1]], session_factory=factory
        )
        assert len(created) == len(op[1])
        for scope, req in zip(op[1], created):
            model.record_check_now(scope, req)
    elif name == "rename":
        # A different kind for the same scope must neither be reused nor block a check-now request.
        req = worker_requests.create(KIND_RENAME, op[1], session_factory=factory)
        assert req.id not in model.rows
        model.rows[req.id] = (KIND_RENAME, _stored(op[1]), STATE_PENDING)
        model.objects[req.id] = req
    elif name == "claim":
        claimed = worker_requests.claim_next(datetime.utcnow(), session_factory=factory)
        pending = [row_id for row_id, row in model.rows.items() if row[2] == STATE_PENDING]
        if claimed is None:
            assert not pending
        else:
            assert claimed.id in pending
            kind, scope, _ = model.rows[claimed.id]
            model.rows[claimed.id] = (kind, scope, STATE_RUNNING)
    elif name == "finish":
        active = sorted(row_id for row_id, row in model.rows.items() if row[2] in ACTIVE_STATES)
        if active:
            row_id = active[op[1] % len(active)]
            worker_requests.finish(model.objects[row_id], op[2], None, session_factory=factory)
            kind, scope, _ = model.rows[row_id]
            model.rows[row_id] = (kind, scope, op[2])
    elif name == "recover":
        worker_requests.recover_running(session_factory=factory)
        for row_id, (kind, scope, state) in model.rows.items():
            if state == STATE_RUNNING:
                model.rows[row_id] = (kind, scope, STATE_PENDING)


def _database_rows(factory):
    with factory() as session:
        return {
            row.id: (row.kind, row.scope, row.state)
            for row in session.scalars(select(WorkerRequest))
        }


# One database per test, emptied per example: creating a file per example is slow on this mount.
@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(ops=operations)
def test_check_now_reuses_active_request_for_same_scope(db_session_factory, ops):
    with db_session_factory.begin() as session:
        session.execute(delete(WorkerRequest))
    model = _Model()

    for op in ops:
        _apply(op, model, db_session_factory)
        rows = _database_rows(db_session_factory)
        assert rows == model.rows
        for scope in (None, 1, 2, 3, 4):
            assert len(model.active_check_now(scope)) <= 1
