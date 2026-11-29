"""Focused Argon2id password hashing tests (Issue #82)."""

import logging

import pytest

from app.core.password import (
    ARGON2ID_PREFIX,
    hash_password,
    verify_password,
)


def test_hash_is_argon2id_encoded_with_parameters_and_salt():
    encoded = hash_password("a-strong-password")
    assert encoded.startswith(ARGON2ID_PREFIX)
    parts = encoded.split("$")
    assert parts[1] == "argon2id"
    assert parts[2] == "v=19"
    assert "m=" in parts[3] and "t=" in parts[3] and "p=" in parts[3]
    assert parts[4]  # salt
    assert parts[5]  # digest
    assert "a-strong-password" not in encoded


def test_correct_password_verifies_and_wrong_does_not():
    encoded = hash_password("correct horse battery staple")
    assert verify_password("correct horse battery staple", encoded) is True
    assert verify_password("wrong password", encoded) is False


def test_hashing_twice_produces_different_hashes_both_verify():
    first = hash_password("same-password")
    second = hash_password("same-password")
    assert first != second
    assert verify_password("same-password", first)
    assert verify_password("same-password", second)


@pytest.mark.parametrize(
    "bad_hash",
    [
        "",
        "not-a-hash",
        "$argon2i$v=19$m=65536,t=3,p=4$c2FsdA$ZGlnZXN0",
        "$2b$12$invalidbcryptformatxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "$argon2id$v=19",
        "$argon2id$v=19$m=65536,t=3,p=4$!!!notbase64!!!$!!!notbase64!!!",
        "$argon2id$v=19$m=8,t=1,p=0$c2FsdA$ZGlnZXN0",
        "$argon2id$v=19$m=999999999999,t=1,p=1$c2FsdA$ZGlnZXN0",
        None,
    ],
)
def test_malformed_or_unsupported_hashes_fail_safely(bad_hash):
    assert verify_password("anything", bad_hash) is False


def test_password_and_hash_are_not_logged(caplog):
    password = "super-secret-value"
    with caplog.at_level(logging.DEBUG):
        encoded = hash_password(password)
        verify_password(password, encoded)
        verify_password("wrong", encoded)
    output = caplog.text
    assert password not in output
    assert encoded not in output
