"""Atomic file writes (tmp + fsync + rename).

A power-cut mid-write must not leave a corrupted file. We write to a
temporary file, fsync it, then ``os.replace`` over the target.

The temp file is created in the platform temp directory so that a
user-mode run can still update a destination whose parent directory is
owned by another user (for example, after an earlier ``sudo`` run left
files behind). If ``os.replace`` fails because the temp directory and the
destination live on different filesystems, we fall back to a sibling temp
file in the destination directory. If that is also unwritable we fall
back to a direct overwrite so the user gets a clear permission error on
the destination path rather than on an internal temp file.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat as stat_module
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import IO


def _default_mode(dest: Path) -> int:
    """Mode to apply when the caller did not request one.

    ``os.replace`` swaps the *inode*, so the destination ends up carrying
    the temp file's mode — and ``tempfile.mkstemp`` creates at ``0600``.
    Writing a 0644 file through this module without an explicit ``mode``
    therefore used to silently narrow it to 0600 (this bit the manifest
    log, which ``_truncate_log`` rewrites on every compaction).

    So: keep the destination's current mode when it already exists, and
    otherwise fall back to what a plain ``open(path, "wb")`` would have
    produced (``0666`` minus the process umask).
    """
    try:
        return stat_module.S_IMODE(dest.stat().st_mode)
    except OSError:
        pass
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def _fsync_dir(directory: Path) -> None:
    """Best-effort fsync of a directory so a rename survives a power cut.

    ``os.replace`` makes the *file* durable only once its directory entry
    is also flushed. Failures are ignored: some filesystems (and some
    container mounts) do not support opening directories for fsync, and
    losing the sync there only re-exposes the pre-rename state, which is
    still a consistent file.
    """
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_move(tmp_path: Path, dest: Path, mode: int | None = None) -> None:
    """Move ``tmp_path`` onto ``dest`` atomically if possible.

    The primary temp directory is the platform temp directory. On most
    Linux systems ``/tmp`` is a ``tmpfs`` mount, while ``/home`` lives on
    the root filesystem, so ``os.replace`` raises ``EXDEV``. We then try a
    sibling temp file in ``dest.parent``. If that directory is not
    writable (e.g. root-owned after a previous ``sudo`` run), we fall back
    to writing directly to ``dest``. In that case atomicity is lost but
    the user sees a permission error pointing at the real destination path
    instead of an internal temp file, and the operation still succeeds
    if the destination file itself is writable.

    The resulting mode is applied to the destination *after* the move.
    ``os.replace`` renames the temp inode over the destination, so the
    destination inherits the *temp file's* mode (0600 from ``mkstemp``) —
    not its own former mode. When the caller passes no ``mode`` we
    reinstate the destination's previous mode via :func:`_default_mode`.
    """
    if mode is None:
        mode = _default_mode(dest)
    try:
        os.replace(tmp_path, dest)
        if mode is not None:
            os.chmod(dest, mode)
        _fsync_dir(dest.parent)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        sibling_fd, sibling_name = tempfile.mkstemp(
            prefix=f".{dest.name}.",
            suffix=".tmp",
            dir=str(dest.parent),
        )
    except PermissionError:
        # Parent directory is not writable. Try a direct overwrite of the
        # destination file, which may still work if the file itself is
        # writable even though new files cannot be created in the dir.
        _direct_overwrite(tmp_path, dest)
        if mode is not None:
            os.chmod(dest, mode)
        return

    sibling_tmp = Path(sibling_name)
    try:
        with os.fdopen(sibling_fd, "wb") as f:
            with tmp_path.open("rb") as src:
                f.write(src.read())
            f.flush()
            os.fsync(f.fileno())
        os.replace(sibling_tmp, dest)
        if mode is not None:
            os.chmod(dest, mode)
        _fsync_dir(dest.parent)
    finally:
        try:
            sibling_tmp.unlink()
        except FileNotFoundError:
            pass
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass


def _direct_overwrite(src: Path, dest: Path) -> None:
    """Copy ``src`` over ``dest`` as a last-resort, non-atomic fallback."""
    try:
        shutil.copy2(str(src), str(dest))
    except OSError as exc:
        # If copy fails because dest is not writable, re-raise with a
        # helpful message naming the real destination path.
        raise PermissionError(
            errno.EACCES,
            f"Permission denied writing to {dest}. "
            f"If you previously ran trinity with sudo, run: "
            f"sudo chown -R $USER:$USER {dest.parent}",
        ) from exc
    finally:
        try:
            src.unlink()
        except FileNotFoundError:
            pass


def atomic_write_bytes(
    path: os.PathLike[str] | str,
    data: bytes,
    *,
    mode: int | None = None,
) -> Path:
    """Write ``data`` to ``path`` atomically.

    Creates a temp file, fsyncs it, then ``os.replace``s it over the
    target. Parent directory must already exist (it is created if not).

    Parameters
    ----------
    path:
        Destination file path.
    data:
        Bytes to write.
    mode:
        POSIX mode to apply to the result, e.g. ``0o644``. When omitted,
        an existing destination keeps its current mode and a new file
        gets ``0o666`` minus the umask (see :func:`_default_mode`).

    Returns
    -------
    pathlib.Path
        Resolved destination path.
    """
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=tempfile.gettempdir(),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # The destination mode is applied by _atomic_move *after* the
        # rename; chmodding the temp file here would only widen its
        # permissions while it still sits in the shared temp directory.
        _atomic_move(tmp_path, dest, mode=mode)
    except Exception:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise
    return dest


def atomic_write_text(
    path: os.PathLike[str] | str,
    text: str,
    *,
    mode: int | None = None,
    encoding: str = "utf-8",
) -> Path:
    """Text-mode convenience wrapper around :func:`atomic_write_bytes`."""
    return atomic_write_bytes(path, text.encode(encoding), mode=mode)


def atomic_replace_with(
    path: os.PathLike[str] | str,
    *,
    writer: Callable[[IO[bytes]], None],
    mode: int | None = None,
) -> Path:
    """Atomically replace ``path`` with content produced by ``writer``.

    ``writer`` receives an open binary file object positioned at offset 0;
    it must write the full desired content and may call ``flush`` /
    ``fsync`` itself, although we always fsync before rename anyway.
    """
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=tempfile.gettempdir(),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            writer(f)
            f.flush()
            os.fsync(f.fileno())
        _atomic_move(tmp_path, dest, mode=mode)
    except Exception:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise
    return dest
