"""The reconciliation task must survive a connection the database dropped.

The task is the first thing a fresh Celery worker child does with the database
for up to a quarter of an hour, and a worker child is replaced whenever one is
killed (an out-of-memory kill, a restart).  If the connection under the task's
session has been invalidated by then, SQLAlchemy refuses every statement with
`PendingRollbackError` until somebody rolls back -- and the first statement is
`get_due_groups`, which sits outside the per-group `try`.  The run then dies
before it reprices anybody, and every due group waits another fifteen minutes
for a run that is in no better position.

These use a real SQLAlchemy session on SQLite, so the error is the one
SQLAlchemy raises in production, not a stand-in for it.
"""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError, PendingRollbackError
from sqlalchemy.orm import Session

from indico_group_registration import reconcile


@pytest.fixture
def session(monkeypatch):
    engine = create_engine('sqlite://')
    with Session(engine) as session:
        monkeypatch.setattr(reconcile, 'db', type('FakeDB', (), {'session': session}))
        yield session


def _query_that_finds_nothing(session):
    def get_due_groups(reference_dt=None):
        session.execute(text('SELECT 1'))
        return []
    return get_due_groups


def test_a_session_left_on_a_dropped_connection_is_rolled_back_first(session, monkeypatch):
    session.execute(text('SELECT 1'))
    # What a disconnect does to the connection under a session: the statement
    # that saw it is gone, and the transaction is left for somebody to roll back.
    session.connection().invalidate()
    with pytest.raises(PendingRollbackError):
        session.execute(text('SELECT 1'))

    monkeypatch.setattr(reconcile, 'get_due_groups', _query_that_finds_nothing(session))
    assert reconcile.reconcile_due_groups() == []


def test_a_disconnect_during_the_lookup_is_retried_once(session, monkeypatch):
    calls = []

    def get_due_groups(reference_dt=None):
        calls.append(reference_dt)
        session.execute(text('SELECT 1'))
        if len(calls) == 1:
            session.connection().invalidate()
            raise OperationalError('SELECT ...', {}, Exception('server closed the connection unexpectedly'),
                                   connection_invalidated=True)
        return []

    monkeypatch.setattr(reconcile, 'get_due_groups', get_due_groups)
    assert reconcile.reconcile_due_groups('deadline') == []
    assert calls == ['deadline', 'deadline']


def test_a_second_disconnect_is_not_swallowed(session, monkeypatch):
    def get_due_groups(reference_dt=None):
        raise OperationalError('SELECT ...', {}, Exception('server closed the connection unexpectedly'),
                               connection_invalidated=True)

    monkeypatch.setattr(reconcile, 'get_due_groups', get_due_groups)
    with pytest.raises(OperationalError):
        reconcile.reconcile_due_groups()


def test_an_error_that_is_not_a_disconnect_is_not_retried(session, monkeypatch):
    calls = []

    def get_due_groups(reference_dt=None):
        calls.append(reference_dt)
        raise OperationalError('SELECT ...', {}, Exception('relation does not exist'))

    monkeypatch.setattr(reconcile, 'get_due_groups', get_due_groups)
    with pytest.raises(OperationalError):
        reconcile.reconcile_due_groups()
    assert len(calls) == 1
