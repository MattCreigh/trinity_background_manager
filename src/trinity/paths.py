"""XDG-aware paths for trinity state, config, and cache.

All paths are absolute. ``shared_wallpapers_dir()`` returns the
plasmalogin-visible location and accepts ``$TRINITY_SHARED_DIR`` to
override at runtime.
"""

from __future__ import annotations

import os
from pathlib import Path

from platformdirs import user_cache_dir, user_config_dir, user_state_dir

_APP_NAME = "trinity"


def invoking_user_home() -> Path | None:
    """Return the original user's home directory if running via sudo, else None."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and os.geteuid() == 0:
        import pwd

        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            pass
    return None


def invoking_user_uid_gid() -> tuple[int, int] | None:
    """Return (uid, gid) of the user who invoked a sudo session.

    Returns ``None`` if the process is not running as root or if the
    original user cannot be resolved. This lets code that writes to a
    shared system directory (e.g. ``/usr/local/share/wallpapers``) restore
    ownership to the invoking user so a daily user-mode service can still
    overwrite the file later.
    """
    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user or os.geteuid() != 0:
        return None
    import pwd

    try:
        pw = pwd.getpwnam(sudo_user)
        return pw.pw_uid, pw.pw_gid
    except KeyError:
        return None


def config_dir() -> Path:
    """Return ``~/.config/trinity`` (XDG_CONFIG_HOME aware)."""
    sudo_home = invoking_user_home()
    if sudo_home:
        return sudo_home / ".config" / _APP_NAME
    return Path(user_config_dir(_APP_NAME, roaming=False))


def state_dir() -> Path:
    """Return ``~/.local/state/trinity`` (XDG_STATE_HOME aware)."""
    sudo_home = invoking_user_home()
    if sudo_home:
        return sudo_home / ".local" / "state" / _APP_NAME
    return Path(user_state_dir(_APP_NAME, roaming=False))


def cache_dir() -> Path:
    """Return ``~/.cache/trinity`` (XDG_CACHE_HOME aware)."""
    sudo_home = invoking_user_home()
    if sudo_home:
        return sudo_home / ".cache" / _APP_NAME
    return Path(user_cache_dir(_APP_NAME))


def config_file() -> Path:
    """Default path to the user's ``config.toml``."""
    return config_dir() / "config.toml"


def manifest_file() -> Path:
    """Default path to the append-only manifest log."""
    return state_dir() / "manifest.jsonl"


def templates_dir() -> Path:
    """Per-user pristine QML templates."""
    return state_dir() / "templates"


def shared_wallpapers_dir() -> Path:
    """Return the plasmalogin-visible shared wallpaper directory.

    Resolution order, highest first:

    1. ``$TRINITY_SHARED_DIR`` (runtime override, used by the tests).
    2. ``[surface.behaviour] shared_dir`` from the user's config.
    3. ``/usr/local/share/wallpapers``, the plasmalogin-readable default.

    (2) used to be missing, so ``install`` created — and ``doctor``
    reported on — a directory that ``apply`` would never write to
    whenever the user had configured a different ``shared_dir``.
    ``doctor`` cheerfully printed ``[ok] shared dir writable:
    /usr/local/share/wallpapers`` about a path with nothing in it.
    """
    override = os.environ.get("TRINITY_SHARED_DIR")
    if override:
        return Path(override)
    configured = _configured_shared_dir()
    if configured is not None:
        return configured
    return Path("/usr/local/share/wallpapers")


def _configured_shared_dir() -> Path | None:
    """``surface.behaviour.shared_dir`` from the config, if readable.

    Best-effort by design: every caller has a sensible default, and a
    malformed config must not stop ``doctor`` from reporting the rest of
    the install (``config validate`` is the command that explains the
    parse error).
    """
    if not config_file().exists():
        return None
    try:
        from trinity.config import expand_behaviour_paths, load_config

        expanded = expand_behaviour_paths(load_config(None))
        return Path(expanded.surface.behaviour.shared_dir)
    except Exception:
        return None


def shared_wallpaper() -> Path | None:
    """Path to the current plasmalogin-visible wallpaper file, or None.

    Wallpaper filenames are content-addressed
    (``last_wallpaper-<digest>.jpg``) so every new image is a new file
    URI — Plasma only repaints when the configured value changes.  This
    returns the newest matching file in the shared directory, or None
    when no wallpaper has been applied yet.
    """
    candidates: list[Path] = []
    for path in shared_wallpapers_dir().glob("last_wallpaper*"):
        try:
            if path.suffix in (".jpg", ".png") and path.is_file():
                candidates.append(path)
        except OSError:
            continue
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)
