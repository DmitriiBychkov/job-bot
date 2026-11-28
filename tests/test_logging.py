import logging

from jobbot.logging_setup import SecretFilter


def test_secret_is_masked():
    record = logging.LogRecord("x", logging.INFO, "", 0, "token=%s", ("123:ABC",), None)
    SecretFilter(["123:ABC"]).filter(record)
    assert record.getMessage() == "token=***"


def test_no_secrets_noop():
    record = logging.LogRecord("x", logging.INFO, "", 0, "hello", None, None)
    assert SecretFilter([]).filter(record)
    assert record.getMessage() == "hello"
