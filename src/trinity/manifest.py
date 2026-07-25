"""Append-only undo log for trinity mutations.

Every file the orchestrator writes is recorded as one JSONL entry. The
log is append-only; ``restore()`` walks newest-first and replays the
inverse op (``write`` records restore the previous SHA-256 by writing
back the captured bytes; ``delete`` records remove the file again).

Undo history is bounded: after a successful ``apply``, the log is
compacted to the most recent ``_RETENTION_ENTRIES`` entries (see
:func:`compact`), and snapshots no longer referenced by any surviving
entry are pruned. A full ``restore`` empties the log and prunes every
snapshot; a partial ``restore --to <ts>`` keeps entries with
``ts <= to`` and prunes only the snapshots those dropped entries
referenced.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat as stat_module
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from trinity import paths
from trinity.logging_setup import get_logger

_log = get_logger(__name__)

EntryOp = Literal["write", "delete"]

# Maximum number of manifest entries retained after a compaction. Older
# entries beyond this threshold are dropped along with their snapshots,
# bounding undo history so the log and snapshot dir cannot grow forever
# under the daily systemd timer.
_RETENTION_ENTRIES = 200

# Maximum total size of the snapshots directory (500 MiB).  Older
# snapshots exceeding this budget are pruned even if the entry count
# is under ``_RETENTION_ENTRIES``, bounding disk usage under the daily
# systemd timer.
_RETENTION_SNAPSHOT_BYTES = 500 * 1024 * 1024

# Snapshots older than this many days are pruned regardless of count or
# size, so stale snapshots from infrequent users don't linger forever.
_RETENTION_SNAPSHOT_DAYS = 30


@dataclass(frozen=True)
class ManifestEntry:
    """One record in the manifest log."""

    ts: str
    op: EntryOp
    path: str
    prev_sha256: str | None
    new_sha256: str | None
    prev_bytes_path: str | None = None  # path to a snapshot of previous bytes

    def to_json(self) -> str:
        return json.dumps(
            {
                "ts": self.ts,
                "op": self.op,
                "path": self.path,
                "prev_sha256": self.prev_sha256,
                "new_sha256": self.new_sha256,
                "prev_bytes_path": self.prev_bytes_path,
            },
            separators=(",", ":"),
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> ManifestEntry:
        data: dict[str, Any] = json.loads(raw)
        return cls(
            ts=data["ts"],
            op=data["op"],
            path=data["path"],
            prev_sha256=data.get("prev_sha256"),
            new_sha256=data.get("new_sha256"),
            prev_bytes_path=data.get("prev_bytes_path"),
        )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str | None:
    """Return sha256 of file contents or ``None`` if file is missing."""
    if not path.exists():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(64 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Manifest:
    """Append-only undo log backed by a JSONL file."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else paths.manifest_file()

    def append(
        self,
        *,
        op: EntryOp,
        path: str,
        prev_sha256: str | None,
        new_sha256: str | None,
        prev_bytes_path: str | None = None,
    ) -> ManifestEntry:
        entry = ManifestEntry(
            ts=_now_iso(),
            op=op,
            path=path,
            prev_sha256=prev_sha256,
            new_sha256=new_sha256,
            prev_bytes_path=prev_bytes_path,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)

        # Append with a single ``O_APPEND | O_CREAT`` write. The kernel
        # guarantees the seek-to-end + write is atomic for small writes
        # (PIPE_BUF / one page) and the file is opened in append mode so
        # a concurrent writer cannot interleave within our single line.
        # This replaces the previous read-modify-rename pattern, which
        # was O(N) per append and had a non-atomic window where two
        # concurrent ``trinity apply`` invocations could clobber each
        # other's entries.
        line = entry.to_json().encode("utf-8") + b"\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC
        try:
            fd = os.open(self.path, flags, 0o644)
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot write manifest {self.path}: permission denied. "
                "If you previously ran trinity with sudo, fix ownership with:\n"
                f"  sudo chown -R $USER:$USER {self.path.parent}"
            ) from exc
        try:
            # os.write may return a short count (e.g. on ENOSPC or a
            # signal); loop until the whole line is on disk so a partial
            # entry can never be silently recorded as complete.
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            os.close(fd)
        return entry

    def iter_entries(self) -> list[ManifestEntry]:
        """Return all entries oldest-first.

        Skips and logs unparseable lines so a single corrupted line
        (e.g. from a partial write during a crash) does not prevent
        ``status`` / ``restore`` / ``apply`` from working with the
        remaining valid entries.
        """
        if not self.path.exists():
            return []
        out: list[ManifestEntry] = []
        with self.path.open("r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(ManifestEntry.from_json(line))
                except (json.JSONDecodeError, KeyError) as exc:
                    _log.warning(
                        "manifest_corrupt_line_skipped",
                        path=str(self.path),
                        lineno=lineno,
                        error=str(exc),
                    )
        return out

    def head(self, n: int = 10) -> list[ManifestEntry]:
        return self.iter_entries()[-n:]


def snapshot_previous_bytes(
    manifest: Manifest,
    target: Path,
    snapshots_dir: Path | None = None,
) -> tuple[str | None, str | None]:
    """If ``target`` exists, copy it into the snapshots dir.

    Returns ``(prev_sha256, snapshot_path_str)``. If the file does not
    exist, returns ``(None, None)``.
    """
    if not target.exists():
        return None, None

    snapshots = snapshots_dir or paths.state_dir() / "manifest_snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    sha = sha256_file(target) or ""
    snap_path = snapshots / f"{sha}.bin"
    if not snap_path.exists():
        import shutil

        shutil.copy2(target, snap_path)
    return sha, str(snap_path)


def write_tracked(
    manifest: Manifest,
    target: Path,
    data: bytes,
    *,
    mode: int | None = None,
    snapshots_dir: Path | None = None,
) -> ManifestEntry:
    """Atomic write that also records the operation in the manifest."""
    prev_sha, prev_snap = snapshot_previous_bytes(manifest, target, snapshots_dir)
    from trinity.atomic import atomic_write_bytes

    atomic_write_bytes(target, data, mode=mode)
    new_sha = sha256_bytes(data)
    return manifest.append(
        op="write",
        path=str(target),
        prev_sha256=prev_sha,
        new_sha256=new_sha,
        prev_bytes_path=prev_snap,
    )


def _stat_owner_mode(target: Path) -> tuple[int, int, int] | None:
    """Return ``(uid, gid, mode)`` of ``target``, or ``None`` if absent.

    Captured *before* a restore rewrites the file so the original owner
    and permission bits can be put back afterwards.
    """
    try:
        st = target.stat()
    except OSError:
        return None
    return st.st_uid, st.st_gid, stat_module.S_IMODE(st.st_mode)


def _reinstate_owner(target: Path, previous: tuple[int, int, int] | None) -> None:
    """Put ``target``'s pre-restore owner back after an atomic rewrite.

    A restore must be ownership-neutral.  ``atomic_write_bytes`` replaces
    the destination inode, so under ``sudo`` every restored file lands
    owned by root — including files in the user's own home that the
    user-mode systemd timer needs to keep writing.

    The previous implementation corrected this by chowning *every*
    restored path to ``$SUDO_UID``.  That also handed the invoking user
    ownership of the system files trinity writes — ``/etc/sddm.conf.d/
    trinity.conf`` (read by the SDDM daemon as root), the forked SDDM
    theme, and the vendor lock-screen QML.  A user-writable drop-in in
    ``/etc/sddm.conf.d`` is a local privilege-escalation path, so the
    rule is now "restore whatever owner the file already had" rather
    than "give it to the invoking user".

    Files that did not exist before the restore are handled by
    :func:`_adopt_invoking_user`.
    """
    if previous is None:
        _adopt_invoking_user(target)
        return
    uid, gid, _mode = previous
    try:
        current = target.stat()
    except OSError:
        return
    if (current.st_uid, current.st_gid) == (uid, gid):
        return
    try:
        os.chown(target, uid, gid)
    except OSError:
        # Not privileged enough to hand the file back. Non-fatal: the
        # content is already restored, which is what the caller asked for.
        _log.debug(
            "restore_owner_reinstate_failed",
            path=str(target),
            uid=uid,
            gid=gid,
        )


def _adopt_invoking_user(target: Path) -> None:
    """Give a newly (re)created file to the invoking user, home-scoped.

    Only applies under ``sudo`` and only to paths inside the invoking
    user's home directory.  System paths are deliberately left owned by
    root — see :func:`_reinstate_owner`.
    """
    uid_gid = paths.invoking_user_uid_gid()
    home = paths.invoking_user_home()
    if uid_gid is None or home is None:
        return
    try:
        resolved = target.resolve(strict=False)
        home_resolved = home.resolve(strict=False)
    except (OSError, RuntimeError):
        return
    if not resolved.is_relative_to(home_resolved):
        _log.debug("restore_owner_skipped_outside_home", path=str(target))
        return
    uid, gid = uid_gid
    try:
        os.chown(target, uid, gid)
    except OSError:
        _log.debug("restore_owner_adopt_failed", path=str(target))


def restore(
    manifest: Manifest,
    *,
    to: str | None = None,
    snapshots_dir: Path | None = None,
) -> int:
    """Revert every recorded op, newest-first.

    Returns the number of entries restored. Stops at ``to`` (timestamp)
    if provided — entries with ``ts > to`` are reverted, entries with
    ``ts <= to`` are kept.

    On a fully successful return (no exception raised) the manifest is
    truncated: a full restore (``to`` is None) empties the log entirely;
    a partial restore rewrites the log keeping only entries with
    ``ts <= to``. Snapshots no longer referenced by any surviving entry
    are pruned in both cases.

    Raises ``FileNotFoundError`` *before* applying any entry if any
    referenced snapshot is missing, so the restore is transactional —
    a partial rollback never leaves the system in a half-reverted state.

    A restore is ownership- and permission-neutral: each file's owner and
    mode are captured before the rewrite and put back afterwards (see
    :func:`_reinstate_owner`), so reverting under ``sudo`` never hands an
    unprivileged user a system file such as the SDDM drop-in.
    """
    entries = list(reversed(manifest.iter_entries()))
    if to is not None:
        entries = [e for e in entries if e.ts > to]

    from trinity.atomic import atomic_write_bytes

    # Pre-flight: validate that every write entry that needs a snapshot
    # has its snapshot file present.  If any are missing, raise *before*
    # touching any file so the system is not left in a partial rollback.
    missing: list[str] = []
    for entry in entries:
        if entry.op == "write" and entry.prev_bytes_path is not None:
            if not Path(entry.prev_bytes_path).exists():
                missing.append(
                    f"  {entry.path!r} -> missing snapshot {entry.prev_bytes_path!r}"
                )
    if missing:
        raise FileNotFoundError(
            "manifest references missing snapshots; "
            "restore aborted before any changes:\n" + "\n".join(missing)
        )

    count = 0
    for entry in entries:
        target = Path(entry.path)
        if entry.op == "write":
            if entry.prev_bytes_path and Path(entry.prev_bytes_path).exists():
                prev_data = Path(entry.prev_bytes_path).read_bytes()
                # Capture owner + mode before the rewrite: os.replace swaps
                # the inode, so both are lost unless we put them back.
                previous = _stat_owner_mode(target)
                mode = previous[2] if previous is not None else 0o644
                atomic_write_bytes(target, prev_data, mode=mode)
                _reinstate_owner(target, previous)
                count += 1
            elif entry.prev_sha256 is None:
                # No previous content existed; remove the file we wrote.
                try:
                    target.unlink()
                    count += 1
                except FileNotFoundError:
                    pass
            else:
                # Previous snapshot is missing; cannot restore safely.
                raise FileNotFoundError(
                    f"manifest entry references missing snapshot "
                    f"{entry.prev_bytes_path!r} for {entry.path!r}"
                )
        elif entry.op == "delete":
            if target.exists():
                target.unlink()
                count += 1

    # Truncation: only run after a fully successful restore (no raise above).
    if to is None:
        # Full restore: drop the whole log and every snapshot.
        _truncate_log(manifest, [])
        _prune_snapshots(manifest, [], snapshots_dir=snapshots_dir)
    else:
        # Partial restore: keep entries with ts <= to.
        kept = [e for e in manifest.iter_entries() if e.ts <= to]
        _truncate_log(manifest, kept)
        _prune_snapshots(manifest, kept, snapshots_dir=snapshots_dir)
    return count


def _truncate_log(manifest: Manifest, kept: list[ManifestEntry]) -> None:
    """Rewrite the manifest log to contain exactly ``kept`` (oldest-first).

    An empty ``kept`` list empties the log. Uses the atomic-write helper
    so a crash mid-rewrite cannot corrupt the log.
    """
    from trinity.atomic import atomic_write_bytes

    manifest.path.parent.mkdir(parents=True, exist_ok=True)
    payload = b"".join(entry.to_json().encode("utf-8") + b"\n" for entry in kept)
    atomic_write_bytes(manifest.path, payload)


def _referenced_snapshots(entries: list[ManifestEntry]) -> set[str]:
    """Return the set of snapshot paths referenced by ``entries``."""
    return {e.prev_bytes_path for e in entries if e.prev_bytes_path is not None}


def _prune_snapshots(
    manifest: Manifest,
    kept: list[ManifestEntry],
    *,
    snapshots_dir: Path | None = None,
) -> list[Path]:
    """Delete snapshot files under ``manifest_snapshots/`` that are not
    referenced by any entry in ``kept``.

    Never deletes a referenced snapshot. Returns the list of deleted
    snapshot paths (for observability/testing). Snapshots deduplicate
    by SHA (existing behaviour) so a snapshot referenced by two entries
    survives until neither references it.
    """
    sdir = snapshots_dir or paths.state_dir() / "manifest_snapshots"
    if not sdir.is_dir():
        return []
    referenced = _referenced_snapshots(kept)
    deleted: list[Path] = []
    for snap in sdir.iterdir():
        if snap.is_file() and str(snap) not in referenced:
            try:
                snap.unlink()
                deleted.append(snap)
            except OSError:
                pass
    return deleted


def _enforce_snapshot_budget(
    kept: list[ManifestEntry],
    *,
    snapshots_dir: Path | None = None,
) -> int:
    """Prune snapshots older than ``_RETENTION_SNAPSHOT_DAYS`` or when
    the total directory size exceeds ``_RETENTION_SNAPSHOT_BYTES``.

    Never deletes a snapshot that is still referenced by ``kept``.
    Returns the number of deleted snapshots.
    """
    import time

    sdir = snapshots_dir or paths.state_dir() / "manifest_snapshots"
    if not sdir.is_dir():
        return 0
    referenced = _referenced_snapshots(kept)
    now = time.time()
    age_cutoff = now - (_RETENTION_SNAPSHOT_DAYS * 86400)

    # Gather snapshots with metadata for age-based and size-based pruning.
    snaps: list[tuple[float, int, Path]] = []
    for snap in sdir.iterdir():
        if not snap.is_file():
            continue
        if str(snap) in referenced:
            continue
        try:
            stat = snap.stat()
        except OSError:
            continue
        snaps.append((stat.st_mtime, stat.st_size, snap))

    deleted = 0
    # First pass: delete snapshots older than the age cutoff.
    for mtime, _size, snap in snaps:
        if mtime < age_cutoff:
            try:
                snap.unlink()
                deleted += 1
            except OSError:
                pass
    # Second pass: if total dir size still exceeds the byte budget,
    # delete oldest unreferenced snapshots until under the cap.
    remaining = [(m, s, p) for m, s, p in snaps if p.exists()]
    remaining.sort(key=lambda t: t[0])  # oldest first
    total = sum(s for _m, s, _p in remaining)
    for _mtime, size, snap in remaining:
        if total <= _RETENTION_SNAPSHOT_BYTES:
            break
        try:
            snap.unlink()
            total -= size
            deleted += 1
        except OSError:
            pass
    return deleted


def compact(manifest: Manifest, *, snapshots_dir: Path | None = None) -> int:
    """Drop oldest entries beyond ``_RETENTION_ENTRIES`` and prune their
    now-unreferenced snapshots.

    Returns the number of entries dropped. Called after a successful
    ``apply`` so the manifest and snapshot dir cannot grow unbounded
    under the daily systemd timer.
    """
    entries = manifest.iter_entries()
    dropped = 0
    if len(entries) > _RETENTION_ENTRIES:
        kept = entries[-_RETENTION_ENTRIES:]
        dropped = len(entries) - len(kept)
        _truncate_log(manifest, kept)
    else:
        kept = entries
    _prune_snapshots(manifest, kept, snapshots_dir=snapshots_dir)
    # Also enforce a size and age budget on the snapshots directory.
    _enforce_snapshot_budget(kept, snapshots_dir=snapshots_dir)
    return dropped
