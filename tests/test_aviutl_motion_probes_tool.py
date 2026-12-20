"""``tools/aviutl_motion_probes.py`` の並べ方と測り方（#605 #606）

AviUtl2 は起動しない 書いたプロジェクトと、測る見本の選び方だけを見る
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "aviutl_motion_probes", ROOT / "tools" / "aviutl_motion_probes.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_every_round_is_written(tool: ModuleType, tmp_path: Path) -> None:
    # 見本の並べ方が壊れると、AviUtl2 に描かせる前に気付けず、錠を取ってから止まる
    for flags, head in (({}, "m6"), ({"second": True}, "m7"), ({"third": True}, "m8")):
        work = tmp_path / head
        work.mkdir()
        assert tool.command_build(work, "", **flags) == 0
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["cases"]
        assert all(str(case["name"]).startswith(head) for case in manifest["cases"])


def test_measuring_nothing_fails(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 選んだ見本が無いのに 0 で終わると、前の measure.json が残って測り直した物と見分けられない
    assert tool.command_build(tmp_path, "", second=True) == 0

    def no_reading(*_args: object) -> None:
        # 書き出しを読みに行く所まで進むと、書き出しの無い作業フォルダでも 1 で終わり、
        # 選んだ見本が無いのを断る所が無くなっても気付けない（PR #647 の CodeRabbit の指摘）
        raise AssertionError("選んだ見本が無いのに書き出しを読んだ")

    monkeypatch.setattr(tool.aviutl_compare, "each_reference_frame", no_reading)

    before = tmp_path / "measure.json"
    before.write_text("{}", encoding="utf-8")
    assert tool.command_measure(tmp_path, False, only="m6hk") == 1
    assert before.read_text(encoding="utf-8") == "{}"
