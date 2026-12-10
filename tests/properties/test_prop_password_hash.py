"""Hashing a password twice gives two different bcrypt hashes of cost 12 or more that both verify."""
import re

import bcrypt
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from app import auth

MIN_COST = 12
FAST_COST = 4
_BCRYPT_HASH = re.compile(r"^\$2[aby]\$(?P<cost>\d{2})\$(?P<salt>[./A-Za-z0-9]{22})[./A-Za-z0-9]{31}$")

# Characters of 1, 2, 3 and 4 UTF-8 bytes, so generated passwords also reach the byte limit.
_MIXED_WIDTH = st.text(alphabet=st.sampled_from(["a", " ", "é", "€", "😀"]), min_size=8, max_size=72)
valid_passwords = st.one_of(st.text(min_size=8, max_size=40), _MIXED_WIDTH).filter(
    lambda password: len(password.encode("utf-8")) <= 72
)


def _parse(password_hash):
    match = _BCRYPT_HASH.match(password_hash)
    assert match, password_hash
    return int(match["cost"]), match["salt"]


@pytest.fixture
def requested_costs(monkeypatch):
    """Record the cost Mangarr asks bcrypt for, but hash at a low cost so 100 examples stay fast."""
    costs = []
    real_gensalt = bcrypt.gensalt

    def gensalt(rounds=12, prefix=b"2b"):
        costs.append(rounds)
        return real_gensalt(rounds=FAST_COST, prefix=prefix)

    monkeypatch.setattr(bcrypt, "gensalt", gensalt)
    return costs


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(valid_passwords)
@example("a" * 8)
@example("é" * 36)
@example("😀" * 18)
@example("pass\x00word")
def test_hashing_twice_gives_different_salted_hashes_that_both_verify(requested_costs, password):
    requested_costs.clear()

    first = auth.hash_password(password)
    second = auth.hash_password(password)

    assert first != second
    (first_cost, first_salt), (second_cost, second_salt) = _parse(first), _parse(second)
    assert first_salt != second_salt
    assert auth.verify_password(password, first)
    assert auth.verify_password(password, second)
    # The patched salt is the only thing lowering the cost, so the hash must carry it unchanged.
    assert (first_cost, second_cost) == (FAST_COST, FAST_COST)
    assert len(requested_costs) == 2
    assert all(cost >= MIN_COST for cost in requested_costs)


def test_unpatched_hashes_encode_cost_of_at_least_twelve():
    # One real run at full cost, since the property above hashes at a patched low cost.
    password = "é" * 36
    first = auth.hash_password(password)
    second = auth.hash_password(password)

    assert first != second
    for password_hash in (first, second):
        cost, _ = _parse(password_hash)
        assert cost >= MIN_COST
        assert auth.verify_password(password, password_hash)
