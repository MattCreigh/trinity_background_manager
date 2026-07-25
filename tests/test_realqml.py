"""Patcher tests against the vendor QML installed on *this* host.

Every other patcher test uses synthetic fixtures. That is what let the
clock patcher ship with a substring `id:` match: no fixture happened to
declare a longer id sharing the configured prefix, while the shipped
``LockScreenUi.qml`` declares ``id: clockShadow`` nineteen lines before
``id: clock``.

These tests are marked ``realqml`` and skip when the vendor file is not
installed (CI runners, containers), so they never turn a hermetic run
red — but on a developer's Plasma box, or a packaging CI image with
plasma-desktop present, they exercise the real thing.

Run explicitly with::

    pytest -m realqml
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from trinity.schema import ClockPosition
from trinity.theme.descriptors import detect_plasma_version, select
from trinity.theme.extract import DEFAULT_TARGETS
from trinity.theme.qml_patch import (
    CLOCK_BLOCK_END,
    CLOCK_BLOCK_START,
    apply_clock_position_tokens,
)
from trinity.theme.qmllint import lint_file

pytestmark = pytest.mark.realqml


def _vendor(name: str) -> Path:
    for target_name, path in DEFAULT_TARGETS:
        if target_name == name:
            return path
    raise AssertionError(f"unknown target {name!r}")


def _require(path: Path) -> None:
    if not path.is_file():
        pytest.skip(f"vendor file not installed: {path}")


def _clock_id(name: str) -> str:
    plasma = detect_plasma_version()
    if not plasma.known:
        pytest.skip("plasmashell not on PATH; cannot resolve a descriptor")
    descriptor = select(name, plasma)
    if descriptor is None:
        pytest.skip(f"no descriptor for {name} on Plasma {plasma.version_str}")
    return descriptor.clock_id


@pytest.mark.parametrize("name", [n for n, _ in DEFAULT_TARGETS])
def test_clock_patch_is_idempotent_on_vendor_file(name: str) -> None:
    """Applying twice to the installed file yields byte-identical output."""
    path = _vendor(name)
    _require(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    position = ClockPosition(enabled=True, alignment="top_right")

    first, _ = apply_clock_position_tokens(text, _clock_id(name), position)
    second, _ = apply_clock_position_tokens(first, _clock_id(name), position)

    assert first == second
    assert first.count(CLOCK_BLOCK_START) == first.count(CLOCK_BLOCK_END) <= 1


@pytest.mark.parametrize("name", [n for n, _ in DEFAULT_TARGETS])
def test_clock_patch_never_targets_a_longer_id(name: str) -> None:
    """The block must land on the descriptor's id, not one sharing its prefix."""
    path = _vendor(name)
    _require(path)
    text = path.read_text(encoding="utf-8", errors="replace")
    clock_id = _clock_id(name)

    patched, _ = apply_clock_position_tokens(
        text, clock_id, ClockPosition(enabled=True, alignment="top_right")
    )
    if CLOCK_BLOCK_START not in patched:
        pytest.skip(f"{name}: clock not repositionable on this Plasma build")

    lines = patched.splitlines()
    marker = next(i for i, ln in enumerate(lines) if CLOCK_BLOCK_START in ln)
    preceding = lines[marker - 1]
    assert f"id: {clock_id}" in preceding
    # `id: clock` must be the whole token — never a prefix of `clockShadow`.
    after = preceding.split(f"id: {clock_id}", 1)[1].strip()
    assert after == "" or after.startswith(("//", "}", ";"))


@pytest.mark.parametrize("name", [n for n, _ in DEFAULT_TARGETS])
def test_clock_patched_vendor_file_still_lints(name: str, tmp_path: Path) -> None:
    """The patched file must pass the same gate the orchestrator applies.

    In particular it must not trip `duplicate-property-binding`, which
    Qt 6's qmllint reports as a *warning* (exit 0) but which makes the
    QML engine refuse to load the component at runtime.
    """
    if shutil.which("qmllint6") is None and shutil.which("qmllint") is None:
        pytest.skip("qmllint not installed")
    path = _vendor(name)
    _require(path)
    text = path.read_text(encoding="utf-8", errors="replace")

    patched, _ = apply_clock_position_tokens(
        text, _clock_id(name), ClockPosition(enabled=True, alignment="top_right")
    )
    scratch = tmp_path / path.name
    scratch.write_text(patched, encoding="utf-8")

    result = lint_file(scratch)
    assert "duplicate-property-binding" not in f"{result.stdout}\n{result.stderr}"


def test_qmllint_rejects_a_duplicate_binding(tmp_path: Path) -> None:
    """The gate itself: a duplicated binding must fail even at exit 0.

    Verified against the real linter — `qmllint6` exits 0 for this file,
    so a bare returncode check would wave the corruption through.
    """
    binary = shutil.which("qmllint6") or shutil.which("qmllint")
    if binary is None:
        pytest.skip("qmllint not installed")

    bad = tmp_path / "Dup.qml"
    bad.write_text(
        "import QtQuick\n"
        "import QtQuick.Layouts\n"
        "ColumnLayout {\n"
        "    Text {\n"
        "        id: clock\n"
        "        Layout.alignment: Qt.AlignTop\n"
        "        Layout.alignment: Qt.AlignTop\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    raw = subprocess.run(
        [binary, str(bad)], capture_output=True, text=True, check=False, timeout=30
    )
    if "duplicate-property-binding" not in f"{raw.stdout}\n{raw.stderr}":
        pytest.skip("this qmllint build does not report duplicate-property-binding")

    assert not lint_file(bad).ok, "the gate must reject a duplicate binding"
