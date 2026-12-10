import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from app.validators import ValidationError, validate_password

# Characters of 1, 2, 3 and 4 UTF-8 bytes, so short strings still reach the byte limit.
_MIXED_WIDTH = st.text(alphabet=st.sampled_from(["a", " ", "é", "€", "😀"]), max_size=80)
_PASSWORDS = st.one_of(st.text(max_size=100), _MIXED_WIDTH)


def _meets_rule(password: str) -> bool:
    # Written from the rule itself rather than the module constants, so a wrong constant fails.
    return len(password) >= 8 and len(password.encode("utf-8")) <= 72


@given(_PASSWORDS)
@example("a" * 7)
@example("a" * 8)
@example("a" * 72)
@example("a" * 73)
@example("é" * 36)
@example("é" * 37)
@example("😀" * 18)
@example("😀" * 19)
@example("       ")
@example("        ")
def test_password_accepted_only_within_length_rule(password):
    if _meets_rule(password):
        assert validate_password(password) == password
    else:
        with pytest.raises(ValidationError) as caught:
            validate_password(password)
        assert caught.value.field == "password"
        # The rejection must tell the user the rule, not just that it failed.
        assert "8" in caught.value.message
        assert "72" in caught.value.message
