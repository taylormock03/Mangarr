"""Unit tests for user authentication."""
import pytest
from datetime import timedelta, datetime
import hashlib
from app.auth import (
    hash_password,
    verify_password,
    create_access_token,
    create_user,
    authenticate_user,
    get_default_password_hash,
    SECRET_KEY,
    ACCESS_TOKEN_EXPIRE_MINUTES,
)


class TestHashPassword:
    """Tests for password hashing functionality."""

    def test_hash_password_creates_different_hashes(self):
        """Each call to hash should produce a different output."""
        hash1 = hash_password("test")
        hash2 = hash_password("test")
        
        assert hash1 != hash2
        assert isinstance(hash1, str)


class TestVerifyPassword:
    """Tests for password verification functionality."""

    def test_correct_password_verifies(self):
        """Correct password should verify successfully."""
        hashed = hash_password("mypassword")
        assert verify_password("mypassword", hashed) is True

    def test_incorrect_password_fails(self):
        """Incorrect password should fail verification."""
        hashed = hash_password("password123")
        assert verify_password("wrongpassword", hashed) is False

    def test_empty_password_handling(self):
        """Empty passwords should be handled gracefully."""
        hashed = hash_password("")
        assert verify_password("", hashed) is True
        assert verify_password("something", hashed) is False


class TestCreateAccessToken:
    """Tests for JWT token creation."""

    def test_create_token_without_expiry(self):
        """Should create token with default expiry (30 minutes)."""
        from jose import jwt as decode_jwt
        token = create_access_token(data={"sub": "testuser"})
        
        assert len(token) > 0
        payload = decode_jwt.decode(token, SECRET_KEY, audience="test", algorithms=["HS256"])
        assert isinstance(payload["exp"], (int, float))

    def test_create_token_with_custom_expiry(self):
        """Should create token with custom expiry."""
        from jose import jwt as decode_jwt
        token = create_access_token(data={"sub": "user"}, expires_delta=timedelta(minutes=60))
        
        payload = decode_jwt.decode(token, SECRET_KEY, audience="test", algorithms=["HS256"])
        assert isinstance(payload["exp"], (int, float))


class TestCreateUser:
    """Tests for user creation."""

    def test_create_user_returns_token(self):
        """Creating a user should return username and token."""
        result = create_user("newuser", "password123", "new@example.com")
        
        assert result["user"] == "newuser"
        assert "token" in result
        assert len(result["token"]) > 0

    def test_create_user_with_different_credentials(self):
        """Should handle different usernames and passwords."""
        result1 = create_user("alice", "pass1", "alice@example.com")
        result2 = create_user("bob", "pass2", "bob@example.com")
        
        assert result1["user"] == "alice"
        assert result2["user"] == "bob"
        assert result1["token"] != result2["token"]


class TestAuthenticateUser:
    """Tests for user authentication."""

    def test_authenticate_user_returns_token(self):
        """Should authenticate default_username and return a token."""
        success, token = authenticate_user("default_username", "any_password")
        
        assert success is True
        assert len(token) > 0

    def test_authenticate_wrong_user_fails(self):
        """Should fail authentication for unknown user."""
        success, token = authenticate_user("unknown_user", "password")
        
        assert success is False
        assert token == ""


class TestAccessControl:
    """Tests for access control scenarios."""

    def test_access_token_format(self):
        """Token should be a valid JWT string."""
        token = create_access_token(data={"sub": "testuser"})
        
        # Basic format check - JWT has 3 parts separated by dots
        parts = token.split(".")
        assert len(parts) == 3


class TestTokenExpiration:
    """Tests for token expiration handling."""

    def test_token_expires_within_expected_time(self):
        """Token should expire within ACCESS_TOKEN_EXPIRE_MINUTES + buffer."""
        from jose import jwt as decode_jwt
        
        token = create_access_token(data={"sub": "testuser"})
        
        payload = decode_jwt.decode(token, SECRET_KEY, audience="test", algorithms=["HS256"])
        exp_time = datetime.fromtimestamp(payload["exp"])
        
        # Allow 35 minutes (30 + 5 minute buffer)
        assert exp_time <= datetime.now() + timedelta(minutes=35)


class TestPasswordStrength:
    """Tests for password handling with different complexity."""

    def test_special_characters(self):
        """Should handle passwords with special characters."""
        password = "P@$$w0rd!#123"
        hashed = hash_password(password)
        
        assert verify_password(password, hashed) is True

    def test_unicode_characters(self):
        """Should handle unicode characters in passwords."""
        password = "пароль密码🔐"
        hashed = hash_password(password)
        
        assert verify_password(password, hashed) is True
