"""Tests for the XDG-aware paths module."""

from __future__ import annotations

from pathlib import Path

import pytest

from trinity import paths


def test_config_dir_under_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert paths.config_dir() == tmp_path / "trinity"


def test_state_dir_under_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert paths.state_dir() == tmp_path / "trinity"


def test_cache_dir_under_xdg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert paths.cache_dir() == tmp_path / "trinity"


def test_shared_dir_uses_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    custom = tmp_path / "custom-share"
    monkeypatch.setenv("TRINITY_SHARED_DIR", str(custom))
    assert paths.shared_wallpapers_dir() == custom


def test_shared_wallpaper_returns_newest_hash_named_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Wallpaper files are content-addressed; the helper returns the
    newest one (or None before the first apply)."""
    import os

    custom = tmp_path / "custom-share"
    custom.mkdir()
    monkeypatch.setenv("TRINITY_SHARED_DIR", str(custom))
    assert paths.shared_wallpaper() is None

    older = custom / "last_wallpaper-aaaaaaaaaaaa.jpg"
    newer = custom / "last_wallpaper-bbbbbbbbbbbb.jpg"
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    os.utime(older, (1_000_000, 1_000_000))
    os.utime(newer, (2_000_000, 2_000_000))
    assert paths.shared_wallpaper() == newer


def test_shared_dir_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRINITY_SHARED_DIR", raising=False)
    assert paths.shared_wallpapers_dir() == __import__("pathlib").Path(
        "/usr/local/share/wallpapers"
    )


def test_shared_wallpapers_dir_honours_configured_shared_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1: install/doctor must look at the dir apply actually writes.

    paths.shared_wallpapers_dir() read only $TRINITY_SHARED_DIR or the
    hardcoded default, so `doctor` cheerfully reported
    "[ok] shared dir writable: /usr/local/share/wallpapers" about a path
    that apply never touched whenever shared_dir was configured.
    """
    from trinity import paths

    monkeypatch.delenv("TRINITY_SHARED_DIR", raising=False)
    configured = tmp_path / "my-wallpapers"
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[surface]\nschema_version = 1\n"
        '[surface.source]\nprovider = "bing"\n'
        f'[surface.behaviour]\nshared_dir = "{configured}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(paths, "config_file", lambda: cfg)

    assert paths.shared_wallpapers_dir() == configured


def test_shared_wallpapers_dir_env_override_still_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """$TRINITY_SHARED_DIR outranks the config (the tests rely on it)."""
    from trinity import paths

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[surface]\nschema_version = 1\n"
        '[surface.source]\nprovider = "bing"\n'
        f'[surface.behaviour]\nshared_dir = "{tmp_path / "from-config"}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(paths, "config_file", lambda: cfg)
    monkeypatch.setenv("TRINITY_SHARED_DIR", str(tmp_path / "from-env"))

    assert paths.shared_wallpapers_dir() == tmp_path / "from-env"


def test_shared_wallpapers_dir_falls_back_on_broken_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed config must not stop doctor reporting the rest."""
    from trinity import paths

    monkeypatch.delenv("TRINITY_SHARED_DIR", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text("this is not [valid toml", encoding="utf-8")
    monkeypatch.setattr(paths, "config_file", lambda: cfg)

    assert paths.shared_wallpapers_dir() == Path("/usr/local/share/wallpapers")
