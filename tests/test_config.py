"""Tests for configuration loading and normalization."""

import pytest
from app.config import Settings


def test_default_database_url():
    settings = Settings(_env_file=None)
    assert settings.database_url == "postgresql+psycopg://trace:trace@localhost:5432/trace"


def test_psycopg_url_passthrough():
    url = "postgresql+psycopg://u:p@db:5432/db"
    assert Settings(database_url=url, _env_file=None).database_url == url


def test_plain_postgres_url_is_normalized():
    settings = Settings(
        database_url="postgres://u:p@db:5432/db",
        _env_file=None,
    )
    assert settings.database_url == "postgresql+psycopg://u:p@db:5432/db"


def test_plain_postgresql_url_is_normalized():
    settings = Settings(
        database_url="postgresql://u:p@db:5432/db",
        _env_file=None,
    )
    assert settings.database_url == "postgresql+psycopg://u:p@db:5432/db"

# --- deployed commit (RENDER_GIT_COMMIT) ---------------------------------------

SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (SHA.upper(), SHA),
        (" abc1234 ", "abc1234"),
        ("", None),
        ("abc12", None),  # too short to identify a commit
        ("main", None),
        (SHA + "8", None),  # 41 characters
    ],
)
def test_render_git_commit_is_normalized(raw, expected):
    assert Settings(_env_file=None, render_git_commit=raw).render_git_commit == expected


def test_render_git_commit_defaults_to_none(monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    assert Settings(_env_file=None).render_git_commit is None
