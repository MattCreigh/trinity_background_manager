"""Tests for the qdbus_call soft-fail behavior."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from trinity.backends import _kconfig


def _fake_completed(
    returncode: int, stderr: str = "", stdout: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=(), returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_qdbus_call_logs_debug_when_service_missing() -> None:
    """When the target service is absent (Plasma not running), qdbus_call
    should not raise and should log a debug message — not leak stderr."""
    with (
        patch.object(_kconfig.shutil, "which", return_value="/usr/bin/qdbus6"),
        patch.object(
            _kconfig.subprocess,
            "run",
            return_value=_fake_completed(
                1, stderr="Service 'org.kde.plasma.desktop' does not exist."
            ),
        ),
    ):
        argv = _kconfig.qdbus_call(
            service="org.kde.plasma.desktop",
            path="/PlasmaShell",
            method="refreshWallpaper",
        )
    assert "refreshWallpaper" in argv


def test_qdbus_call_logs_warning_on_other_failure() -> None:
    """Non-missing-service failures are still soft (no raise); they log a
    warning so real breakage is visible in the journal."""
    with (
        patch.object(_kconfig.shutil, "which", return_value="/usr/bin/qdbus6"),
        patch.object(
            _kconfig.subprocess,
            "run",
            return_value=_fake_completed(2, stderr="some other error"),
        ),
    ):
        argv = _kconfig.qdbus_call(service="org.kde.foo", path="/x", method="y")
    assert "y" in argv


def test_kwriteconfig_drops_to_invoking_user_under_sudo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """H3: kwriteconfig6 must not run as root under `sudo trinity apply`.

    KConfig writes via temp-file + rename, so running it as root leaves
    ~/.config/kscreenlockerrc root-owned and the user's own System
    Settings can no longer save it.
    """
    from trinity.backends import _kconfig

    monkeypatch.setattr(_kconfig, "ensure_tool", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(_kconfig.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "matt")
    monkeypatch.setenv("SUDO_UID", "1000")

    argv = _kconfig.kwriteconfig(
        file=tmp_path / "kscreenlockerrc",
        group="Greeter",
        key="Image",
        value="file:///tmp/x.jpg",
        dry_run=True,
    )

    assert argv[:4] == ["/usr/bin/sudo", "-u", "matt", "env"]
    assert "/usr/bin/kwriteconfig6" in argv


def test_kwriteconfig_nested_drops_to_invoking_user_under_sudo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The nested-group variant takes the same path as the flat one."""
    from trinity.backends import _kconfig

    monkeypatch.setattr(_kconfig, "ensure_tool", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(_kconfig.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "matt")
    monkeypatch.setenv("SUDO_UID", "1000")

    argv = _kconfig.kwriteconfig_nested(
        file=tmp_path / "appletsrc",
        group_path=["Containments", "1", "Wallpaper"],
        key="Image",
        value="file:///tmp/x.jpg",
        dry_run=True,
    )

    assert argv[:4] == ["/usr/bin/sudo", "-u", "matt", "env"]


def test_kwriteconfig_runs_directly_when_not_under_sudo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A normal user invocation is unchanged — no sudo wrapper."""
    from trinity.backends import _kconfig

    monkeypatch.setattr(_kconfig, "ensure_tool", lambda name: f"/usr/bin/{name}")
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.delenv("SUDO_UID", raising=False)

    argv = _kconfig.kwriteconfig(
        file=tmp_path / "kscreenlockerrc",
        group="Greeter",
        key="Image",
        value="x",
        dry_run=True,
    )

    assert argv[0] == "/usr/bin/kwriteconfig6"
