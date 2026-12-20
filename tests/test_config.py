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


# --- M2.4: deep-sync allowlist (default deny) --------------------------------


def test_deep_sync_allowlist_defaults_to_no_account(monkeypatch):
    monkeypatch.delenv("DEEP_SYNC_ALLOWED_GITHUB_IDS", raising=False)
    settings = Settings(deep_sync_enabled=True)
    assert settings.deep_sync_allowed_ids == frozenset()
    assert settings.deep_sync_permits(1) is False


def test_deep_sync_allowlist_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("DEEP_SYNC_ENABLED", "true")
    monkeypatch.setenv("DEEP_SYNC_ALLOWED_GITHUB_IDS", " 583231, 42 ,42")
    settings = Settings()
    assert settings.deep_sync_allowed_github_ids == "42,583231"
    assert settings.deep_sync_allowed_ids == frozenset({42, 583231})
    assert settings.deep_sync_permits(583231) is True
    assert settings.deep_sync_permits(7) is False
    assert settings.deep_sync_permits(None) is False


def test_deep_sync_allowlist_needs_deep_sync_enabled():
    settings = Settings(deep_sync_enabled=False, deep_sync_allowed_github_ids="42")
    assert settings.deep_sync_permits(42) is False


@pytest.mark.parametrize("raw", ["octocat", "42,octocat", "0", "-3", "4.2"])
def test_deep_sync_allowlist_rejects_anything_but_github_ids(raw):
    with pytest.raises(ValueError, match="numeric GitHub account ids"):
        Settings(deep_sync_allowed_github_ids=raw)
