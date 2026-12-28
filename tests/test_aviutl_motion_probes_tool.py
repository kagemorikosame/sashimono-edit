"""``tools/aviutl_motion_probes.py`` の並べ方と測り方（#605 #606 #661）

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


#: 回ごとに並ぶ見本の名前 書き出しの測った結果（``docs/development.md``）はこの名前で引く
#: 定義（``probes()``）から作ると、見本を消したときに期待の側からも消え、欠けに気付けない
#: （PR #647 の CodeRabbit の指摘）
ROUNDS: dict[str, tuple[str, ...]] = {
    "m6": (
        "m6hk01_two",
        "m6hk02_f5mv03",
        "m6hk03_line_even",
        "m6hk04_line_uneven",
        "m6hk05_zigzag4",
        "m6hk06_rise4",
        "m6hk07_wave5",
        "m6hk08_hold_then",
        "m6hk09_flags3",
        "m6hk10_half",
        "m6hk11_xy",
        "m6hk12_late_mid",
        "m6hk13_flags1",
        "m6hk14_two_flags1",
        "m6hk15_y_only",
        "m6rt01_x_wide",
        "m6rt02_x_0_100",
        "m6rt03_x_set180",
        "m6rt04_x_same",
        "m6rt05_xy",
        "m6rt06_angle",
        "m6rt07_f5mv07",
        "m6rt08_mid",
        "m6rt09_long",
        "m6rt10_set90",
        "m6rt11_zoom",
        "m6lr01_line_x",
        "m6lr02_line_xy",
        "m6lr03_line_angle",
        "m6lr04_plain_angle",
        "m6lr05_hokan_mid",
        "m6lr06_hokan_x",
        "m6lr07_line_y",
        "m6lr08_line_x_only",
        "m6lr09_line_x_0_100",
        "m6lr10_line_mid",
        "m6gu01_force0",
        "m6gu02_force2",
        "m6gu03_force5",
        "m6gu04_force1",
        "m6gu05_force_neg",
        "m6ap01_pos0",
        "m6ap02_pos15",
        "m6ap03_pos4",
        "m6ap04_default",
        "m6ap05_blur_only",
        "m6ap06_pos_neg",
    ),
    "m7": (
        "m7hk01_two_30",
        "m7hk02_two_120",
        "m7hk03_two_small",
        "m7hk04_two_flags2",
        "m7hk05_two_flags3",
        "m7rt01_y_alone",
        "m7rt02_xy_unequal",
        "m7rt03_z_alone",
        "m7rt04_centre_x",
        "m7rt05_xrot",
        "m7lr01_xyz",
        "m7lr02_angles",
        "m7lr03_y_only_value",
        "m7gu01_long_force2",
        "m7gu02_force3",
    ),
    "m8": (
        "m8lr01_zoom_alone",
        "m8lr02_x_wrap",
        "m8lr03_angle_wrap",
        "m8lr04_y_wrap",
    ),
    "m9": (
        "m9hk01_ratio5",
        "m9hk02_ratio2",
        "m9hk03_ratio05",
        "m9hk04_ratio02",
        "m9hk05_hold_end",
        "m9hk06_ratio15",
        "m9hk07_long_first",
        "m9hk08_short_first_y",
        "m9hk09_long_first_y_line",
        "m9hk10_rise5",
        "m9hk11_zigzag_uneven",
        "m9hk12_long",
        "m9hk13_rise_fall",
        "m9hk14_turn_flags2",
        "m9hk15_line_flags1",
        "m9hk16_line_flags2",
        "m9hk17_line_flags3",
        "m9hk18_rise4_flags3",
        "m9hk19_pair_turn",
        "m9hk20_pair_line",
        "m9hk21_pair_small_turn",
        "m9hk22_pair_hold",
        "m9hk23_pair_still",
        "m9hk24_pair_ratio2",
        "m9hk25_pair_ratio05",
        "m9hk26_pair_turn_neg",
        "m9hk27_pair_big_turn",
        "m9hk28_pair_uneven_turn",
        "m9hk29_pair_four",
        "m9hk30_pair_two",
        "m9hk31_pair_two_still",
        "m9hk32_mid_hold",
        "m9hk33_mid_uneven",
        "m9hk34_mid_ratio",
        "m9hk35_mid_rise",
        "m9hk36_mid_slant",
        "m9hk37_mid_start_still",
        "m9hk38_mid_corner",
        "m9hk39_mid_corner_long",
        "m9hk47_corner_equal",
        "m9hk48_corner_half",
        "m9hk49_corner_double",
        "m9hk50_bend60_equal",
        "m9hk51_bend120_equal",
        "m9hk52_bend60_half",
        "m9hk40_start_turn",
        "m9hk41_start_small_turn",
        "m9hk42_start_hold",
        "m9hk43_start_ratio",
        "m9hk44_start_corner",
        "m9hk45_start_big_turn",
        "m9hk46_start_rise",
        "m9hk53_pair_mixed_flags",
        "m9hk54_pair_corner_mixed",
        "m9hk55_centre_corner",
        "m9hk56_centre_turn",
        "m9hk57_z_corner",
        "m9hk58_angle_corner",
        "m9lr01_line",
        "m9lr02_ratio",
        "m9lr03_four",
        "m9lr04_small_line",
        "m9lr05_small_ratio",
        "m9lr06_small_turn",
        "m9lr07_ratio_wrapped",
        "m9lr08_long_step",
        "m9lr09_y_turn",
        "m9lr14_two_170",
        "m9lr15_two_150",
        "m9lr16_turn130",
        "m9lr17_turn140",
        "m9lr18_turn150",
        "m9lr19_turn155",
        "m9lr20_turn165",
        "m9lr21_two_132",
        "m9lr22_two_134",
        "m9lr23_two_136",
        "m9lr24_two_138",
        "m9lr25_two_140",
        "m9lr26_two_130",
        "m9lr27_turn_flags3",
        "m9lr28_two_flags1",
        "m9lr29_two_flags2",
        "m9lr10_pair_turn",
        "m9lr11_pair_bend",
        "m9lr12_pair_corner",
        "m9lr13_pair_mixed",
    ),
}


def test_every_round_is_written(tool: ModuleType, tmp_path: Path) -> None:
    # 見本が欠けるか増えると、AviUtl2 に描かせて書き出しを測るまで気付けず、錠を取ってから止まる
    rounds: tuple[tuple[dict[str, bool], str], ...] = (
        ({}, "m6"),
        ({"second": True}, "m7"),
        ({"third": True}, "m8"),
        ({"fourth": True}, "m9"),
    )
    for flags, head in rounds:
        work = tmp_path / head
        work.mkdir()
        assert tool.command_build(work, "", **flags) == 0
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
        assert tuple(str(case["name"]) for case in manifest["cases"]) == ROUNDS[head]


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
