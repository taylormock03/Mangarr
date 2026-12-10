"""The database holds only the SHA-256 of each issued Session_Token, never the token itself."""
import base64
import hashlib
import string
from datetime import datetime

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, text

from app import auth
from models.models import Base, LoginAttempt, User, UserSession

# Fixed rather than read from the module, so lowering the token size there fails this test.
MIN_TOKEN_BYTES = 32
_URLSAFE_ALPHABET = set(string.ascii_letters + string.digits + "-_")

_IPS = st.one_of(st.none(), st.ip_addresses().map(str))
_NOWS = st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1))
_REQUESTS = st.lists(st.tuples(st.integers(min_value=0, max_value=2), _IPS, _NOWS), min_size=1, max_size=5)


def _decoded_length(token):
    return len(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))


def _stored_values(factory):
    # Read every column of every table through a new connection, so only committed data counts.
    values = []
    with factory() as session:
        for table in Base.metadata.sorted_tables:
            for row in session.execute(text(f'SELECT * FROM "{table.name}"')):
                values.extend(str(value) for value in row if value is not None)
    return values


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(requests=_REQUESTS)
def test_only_token_hash_is_stored(db_session_factory, requests):
    with db_session_factory.begin() as session:
        session.execute(delete(UserSession))
        session.execute(delete(LoginAttempt))
        session.execute(delete(User))
        user_ids = []
        for index in range(3):
            user = User(username=f"user{index}", email=f"user{index}@example.com", password_hash="unused")
            session.add(user)
            session.flush()
            user_ids.append(user.id)
        issued = []
        for user_index, ip, now in requests:
            token, record = auth.create_session(session, user_ids[user_index], ip=ip, now=now)
            issued.append((token, record.id))

    with db_session_factory() as session:
        stored_hashes = dict(session.execute(text("SELECT id, token_hash FROM user_sessions")).all())
    stored = _stored_values(db_session_factory)

    tokens = [token for token, _ in issued]
    assert len(set(tokens)) == len(tokens)
    for token, row_id in issued:
        assert set(token) <= _URLSAFE_ALPHABET
        assert _decoded_length(token) >= MIN_TOKEN_BYTES
        # Computed here from the definition, not with the module's helper.
        assert stored_hashes[row_id] == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert not any(token in value for value in stored)
