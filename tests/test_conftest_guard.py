"""The test-database guard, checked in-process.

These tests call the URL guard directly and never request the database
fixtures, so no engine is created and no connection is opened.
"""

import pytest
from sqlalchemy.engine import make_url

import tests.conftest as conftest


@pytest.fixture(autouse=True)
def forbid_engines(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the guard must not create a database engine")

    monkeypatch.setattr(conftest, "create_engine", refuse)


def test_guard_rejects_development_database_url(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", conftest._admin_url().render_as_string(hide_password=False))

    with pytest.raises(pytest.exit.Exception, match="separate from the development database"):
        conftest._test_database_url()


def test_guard_rejects_name_without_test_suffix(monkeypatch):
    other = conftest._admin_url().set(database="querymind_scratch")
    monkeypatch.setenv("TEST_DATABASE_URL", other.render_as_string(hide_password=False))

    with pytest.raises(pytest.exit.Exception):
        conftest._test_database_url()


def test_guard_default_is_separate_test_database(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    dev = conftest._admin_url()

    url = conftest._test_database_url()

    assert url.database == f"{dev.database}_test"
    assert url.database != dev.database
