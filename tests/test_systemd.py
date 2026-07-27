"""Tests for the systemd unit writer."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from trinity import systemd
from trinity.systemd import writer


def _fake_process(
    stdout: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=(), returncode=returncode, stdout=stdout, stderr=""
    )


def test_render_service_contains_trinity_bin() -> None:
    text = systemd.render_service(
        {"trinity_bin": "/usr/local/bin/trinity", "home_dir": "/home/x"}
    )
    assert "/usr/local/bin/trinity" in text
    assert "Type=oneshot" in text
    assert "WorkingDirectory=/home/x" in text
    # Enterprise hardening directives must be present.
    assert "ProtectSystem=strict" in text
    assert "NoNewPrivileges=true" in text
    assert "PrivateTmp=true" in text
    assert "TimeoutStartSec=120" in text
    # TimeoutStopSec is explicit (not the systemd 90s default) so a
    # hung D-Bus call surfaces in the unit logs in 30s, not 90s.
    assert "TimeoutStopSec=30" in text
    assert "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX" in text


def test_render_timer_has_hourly_conditional_schedule() -> None:
    text = systemd.render_timer()
    assert "OnCalendar=hourly" in text
    assert "RandomizedDelaySec=10min" in text
    assert "Persistent=true" in text


def test_render_service_uses_if_changed() -> None:
    """Hourly timer runs must be cheap: the service passes --if-changed so
    an unchanged source costs one metadata-sized request, not a download
    plus surface rewrites."""
    text = systemd.render_service({"trinity_bin": "/bin/x", "home_dir": "/home/x"})
    assert "ExecStart=/bin/x apply --if-changed" in text


def test_install_writes_units(tmp_path: Path) -> None:
    unit_dir = tmp_path / "user_systemd"
    svc, tmr = systemd.install(
        unit_dir=unit_dir, trinity_bin="/bin/true", working_dir="/tmp"
    )
    assert svc.exists()
    assert tmr.exists()
    assert "/bin/true" in svc.read_text()
    assert "OnCalendar=hourly" in tmr.read_text()


def test_install_raises_when_binary_missing(tmp_path: Path, monkeypatch) -> None:
    """A scheduled service must never point at a non-existent binary,
    which would fail with status 203/EXEC and silently stop refreshing."""
    import trinity.systemd.writer as w

    monkeypatch.setattr(w.shutil, "which", lambda _name: None)
    with pytest.raises(w.TrinityBinaryNotFound):
        systemd.install(unit_dir=tmp_path / "units")


def test_service_unit_never_passes_adopt_drift(tmp_path: Path) -> None:
    """The systemd service must NOT pass --adopt-drift: drift adoption is
    an explicit consent action, never done automatically by the timer."""
    unit_dir = tmp_path / "user_systemd"
    svc, _tmr = systemd.install(
        unit_dir=unit_dir, trinity_bin="/bin/true", working_dir="/tmp"
    )
    text = svc.read_text()
    assert "--adopt-drift" not in text
    assert "ExecStart=/bin/true apply" in text


def test_systemctl_missing_binary_returns_failed_result(monkeypatch) -> None:
    """On a host without systemd (container, other init), systemctl()
    returns a synthetic failure instead of raising FileNotFoundError, so
    `status`/`doctor` keep working."""
    monkeypatch.setattr(writer.shutil, "which", lambda _name: None)
    res = writer.systemctl("is-enabled", "trinity-pull.timer")
    assert res.returncode == 127
    assert "not found" in res.stderr


def test_render_service_includes_extended_hardening() -> None:
    text = systemd.render_service({"trinity_bin": "/bin/x", "home_dir": "/home/x"})
    for directive in (
        "SystemCallArchitectures=native",
        "RestrictRealtime=true",
        "LockPersonality=true",
        "ProtectKernelTunables=true",
        "UMask=0022",
    ):
        assert directive in text, directive


def test_render_service_omits_capability_dropping_directives() -> None:
    """ProtectClock=/ProtectKernelModules= are implemented by dropping
    capabilities, which a user manager cannot do — the unit then fails
    with 'Failed to drop capabilities' before ExecStart runs (seen on
    KDE Neon / Ubuntu 24.04). They must never reappear in the template.

    Line-anchored so the template comment explaining the omission
    doesn't count as a directive.
    """
    import re

    text = systemd.render_service({"trinity_bin": "/bin/x", "home_dir": "/home/x"})
    assert not re.search(r"^ProtectClock=", text, re.MULTILINE)
    assert not re.search(r"^ProtectKernelModules=", text, re.MULTILINE)


def test_pause_uses_runtime_mask() -> None:
    with patch.object(writer, "systemctl", return_value=_fake_process()) as mock:
        ok, msg = writer.pause()
    assert ok
    assert "runtime" in msg
    mock.assert_called_once_with("mask", "--runtime", "trinity-pull.timer")


def test_resume_uses_runtime_unmask() -> None:
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return _fake_process()

    with patch.object(writer, "systemctl", side_effect=fake_systemctl):
        ok, msg = writer.resume()
    assert ok
    assert "resumed" in msg
    assert any("--runtime" in c for c in calls)


def test_is_paused_detects_masked_state() -> None:
    with patch.object(writer, "systemctl", return_value=_fake_process("masked")):
        assert writer.is_paused() is True

    with patch.object(writer, "systemctl", return_value=_fake_process("enabled")):
        assert writer.is_paused() is False


def test_is_paused_detects_runtime_mask(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "run" / "user" / "1000" / "systemd" / "user"
    runtime_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir.parent.parent))
    link = runtime_dir / "trinity-pull.timer"
    link.symlink_to("/dev/null")
    with patch.object(writer, "systemctl", return_value=_fake_process("enabled")):
        assert writer.is_paused() is True


def test_service_readwritepaths_covers_plasma_config_files() -> None:
    """H2: the desktop and lock backends write into %h/.config directly.

    DesktopBackend writes %h/.config/plasma-org.kde.plasma.desktop-appletsrc
    and LockBackend writes %h/.config/kscreenlockerrc. Neither is under
    %h/.config/trinity, so the previous allow-list would have blocked both
    the moment the sandbox became enforcing.
    """
    text = systemd.render_service(
        {"trinity_bin": "/bin/trinity", "home_dir": "/home/x"}
    )
    rwp = next(ln for ln in text.splitlines() if ln.startswith("ReadWritePaths="))
    assert "%h/.config" in rwp.split("=", 1)[1].split()


def test_service_does_not_claim_unenforced_protecthome() -> None:
    """ProtectHome= is a no-op for user units on the target platform.

    Shipping it documented a boundary systemd did not apply, and were it
    ever to apply it would make /run/user read-only and break connect()
    to the session bus — disabling the live D-Bus wallpaper apply.
    """
    text = systemd.render_service(
        {"trinity_bin": "/bin/trinity", "home_dir": "/home/x"}
    )
    directives = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(ln.startswith("ProtectHome=") for ln in directives)
    assert "ProtectSystem=strict" in directives


def test_install_templates_configured_dirs_into_readwritepaths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M8: a custom shared_dir/user_dir must reach ReadWritePaths."""
    from trinity import paths as paths_mod

    cfg_dir = tmp_path / "config" / "trinity"
    cfg_dir.mkdir(parents=True)
    config_path = cfg_dir / "config.toml"
    shared = tmp_path / "custom-wallpapers"
    state = tmp_path / "custom-state"
    config_path.write_text(
        "[surface]\nschema_version = 1\n"
        '[surface.source]\nprovider = "bing"\n'
        f'[surface.behaviour]\nshared_dir = "{shared}"\nuser_dir = "{state}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(paths_mod, "config_file", lambda: config_path)

    svc, _tmr = systemd.install(unit_dir=tmp_path / "units", trinity_bin="/bin/trinity")
    rwp = next(
        ln for ln in svc.read_text().splitlines() if ln.startswith("ReadWritePaths=")
    )

    assert str(shared) in rwp
    assert str(state) in rwp
    assert "/usr/local/share/wallpapers" not in rwp


@pytest.mark.parametrize(
    "context",
    [
        {"trinity_bin": "/bin/trinity", "home_dir": "/home/x"},
        {
            "trinity_bin": "/bin/trinity",
            "home_dir": "/home/x",
            "user_dir": "/var/lib/trinity",
            "shared_dir": "/srv/wallpapers",
        },
    ],
)
def test_readwritepaths_entries_are_all_absolute(context: dict[str, str]) -> None:
    """systemd silently *ignores* a non-absolute ReadWritePaths= entry.

    "path is not absolute, ignoring" is a warning, not an error, so a
    `~`-prefixed default would drop the state dir out of the allow-list
    with nothing to show for it. Caught by `systemd-analyze verify`.
    """
    text = systemd.render_service(context)
    rwp = next(ln for ln in text.splitlines() if ln.startswith("ReadWritePaths="))
    for entry in rwp.split("=", 1)[1].split():
        assert entry.startswith(("/", "%h", "%t", "%S")), entry
        assert not entry.startswith("~"), entry
