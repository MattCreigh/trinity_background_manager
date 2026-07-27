"""Shared pytest fixtures for trinity tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import respx

from trinity.providers.builtin import _http


@pytest.fixture(autouse=True)
def _isolate_xdg_env(tmp_path, monkeypatch):
    """Redirect XDG dirs to a tmp path so tests never touch real config.

    ``XDG_RUNTIME_DIR`` is included so ``systemd.is_paused`` never reads
    the developer's real ``/run/user/<uid>`` mask symlinks.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg_cache"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg_runtime"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # Provide a writable "shared" wallpaper dir under tmp for tests.
    monkeypatch.setenv("TRINITY_SHARED_DIR", str(tmp_path / "shared_wallpapers"))
    yield


@pytest.fixture(autouse=True)
def _isolate_dbus(tmp_path, monkeypatch):
    """Point both D-Bus bus addresses at a socket that does not exist.

    XDG redirection sandboxes the filesystem but not the *session bus*:
    an apply test that forgets to stub the live D-Bus helpers shells out
    to ``qdbus6`` against the developer's real bus — a leaked
    ``evaluateScript`` once live-applied a tmp_path wallpaper to the
    real Plasma desktop and persisted it into the real appletsrc. With
    an unreachable address such a call fails ``qdbus_call``'s soft-fail
    path instead of reaching a real service.
    """
    bogus = f"unix:path={tmp_path}/no-such-dbus-socket"
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", bogus)
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", bogus)


@pytest.fixture
def home_dir() -> Path:
    """Return the per-test HOME directory created by the autouse fixture."""
    return Path(os.environ["HOME"])


@pytest.fixture
def respx_mock():
    """A respx mock router scoped to the test."""
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture(autouse=True)
def _pin_plasma_version(monkeypatch):
    """Pin the detected Plasma version for the whole suite.

    The orchestrator skips all QML patching when the version is unknown
    (no plasmashell on CI runners) but patches for real when the host
    has one — so without a pin, test behavior depends on the machine
    (three tests failed on CI while passing on dev boxes). 6.7.0 is
    inside every packaged descriptor's supported range. Tests that
    exercise detection itself override or delete this variable.
    """
    monkeypatch.setenv("TRINITY_PLASMA_VERSION", "6.7.0")


@pytest.fixture(autouse=True)
def _no_dns_pinning(monkeypatch):
    """Disable the pre-flight DNS safety check in ``_http`` for tests.

    respx mocks by hostname and the mock hosts don't resolve.
    Production code still runs the SSRF pre-flight — this is purely a
    test isolation aid.
    """
    monkeypatch.setattr(_http, "_resolve_safely_hook", lambda host: host)


@pytest.fixture(autouse=True)
def _mock_is_plasmalogin_active(monkeypatch):
    """Disable plasmalogin active check by default for all tests."""
    from trinity.backends import login

    monkeypatch.setattr(login, "is_plasmalogin_active", lambda: False)


@pytest.fixture(autouse=True)
def _mock_sddm_fork_paths(tmp_path, monkeypatch):
    """Redirect SDDM fork directories to tmp_path for all tests."""
    from trinity.backends import sddm_fork

    themes = tmp_path / "sddm" / "themes"
    dropin = tmp_path / "etc" / "sddm.conf.d" / "trinity.conf"
    monkeypatch.setattr(sddm_fork, "FORK_THEME_DIR", themes / "trinity-breeze")
    monkeypatch.setattr(sddm_fork, "DROPIN_PATH", dropin)
    monkeypatch.setattr(sddm_fork, "VENDOR_BREEZE_DIR", themes / "breeze")


@pytest.fixture(autouse=True)
def _mock_login_surface_paths(tmp_path, monkeypatch):
    """Redirect the *login backend's* vendor paths into tmp_path.

    The fork paths above were sandboxed; these were not. Nineteen tests
    call ``apply_to_surfaces(dry_run=False)`` with the real backend list,
    so ``LoginBackend.apply()`` ran against the genuine
    ``/usr/share/sddm/themes/breeze/theme.conf.user`` — and wrote a
    pytest ``tmp_path`` into it. The audit host still had::

        # Written by Trinity — unified surface manager.
        background=/tmp/pytest-of-matt/pytest-32/.../last_wallpaper.jpg

    sitting in the real SDDM theme directory, pointing the greeter at a
    path that no longer exists.

    It only *succeeded* because a separate defect (the blanket chown in
    ``manifest.restore``) had already handed that directory to the
    invoking user. On an intact system ``_can_write`` returns False and
    the backend raises instead — so the two bugs masked each other.
    """
    from trinity.backends import login

    breeze = tmp_path / "sddm" / "themes" / "breeze"
    plasmalogin_dir = tmp_path / "etc" / "plasmalogin.conf.d"
    monkeypatch.setattr(login, "_THEME_CONF_PATH", breeze / "theme.conf")
    monkeypatch.setattr(login, "_THEME_CONF_USER_PATH", breeze / "theme.conf.user")
    monkeypatch.setattr(login, "_PLASMALOGIN_CONF_DIR", plasmalogin_dir)
    monkeypatch.setattr(login, "_PLASMALOGIN_DROPIN", plasmalogin_dir / "trinity.conf")


@pytest.fixture(autouse=True)
def _reset_plasmalogin_cache():
    """Clear the memoised greeter probe between tests.

    ``is_plasmalogin_active`` is memoised per process (it used to fork
    ``systemctl`` several times per apply); without this, the first
    test to resolve it would pin the answer for the whole session.
    """
    from trinity.backends import login

    login._reset_plasmalogin_cache_for_tests()
    yield
    login._reset_plasmalogin_cache_for_tests()
