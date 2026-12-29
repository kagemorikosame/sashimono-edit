"""音の見本を測る道具（tools/aviutl_sound_probes.py） AviUtl2 は起動しない"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "aviutl_sound_probes", ROOT / "tools" / "aviutl_sound_probes.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("short", "code"), [(0, 0), (1, 1)])
def test_a_short_recording_is_not_measured(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short: int, code: int
) -> None:
    """途中で切れた書き出しを測ると、NaN の差を結果として残し、合っていると読み違える

    最後の見本の後ろの間は AviUtl2 が書き出さない そこまで求めると、正しい書き出しを断る
    """
    from sashimono.compat.aviutl.report import CompatibilityReport

    count = len(tool.probes(tmp_path))
    per_frame = tool.RATE // tool.FPS
    enough = (count * (tool.LENGTH + tool.GAP) - tool.GAP) * per_frame
    (tmp_path / "aviutl").mkdir()
    (tmp_path / "aviutl" / "frame.avi").write_bytes(b"")
    monkeypatch.setattr(tool, "read_sound", lambda _path: np.zeros((enough - short, 2)))
    monkeypatch.setattr(
        tool,
        "ours",
        lambda _work, *, layered: (np.zeros((enough, 2)), CompatibilityReport()),
    )
    assert tool.command_measure(tmp_path) == code
    assert (tmp_path / "measure.json").exists() == (code == 0)
