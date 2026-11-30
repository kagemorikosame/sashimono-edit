"""互換の写す段（``map_template`` ``map_object``）へ壊れた値を流しても落ちないこと（#515）

読む段（ファイル → テンプレートの列・ExoFile）は ``test_compat_limits.py`` と各試験が見ている
ここはその先で、配布物の値がそのままこちらのクリップとエフェクトへ写る所 写す段は
読めない値を既定へ戻して進む約束で、例外を出すと、棚の〔置く〕や AI の道具が理由の分からない
まま止まり、同じテンプレートの正常なアイテムまで置けなくなる 値の壊し方は作品の試験
（``test_io_fuzz.py``）と同じ物を使い、決まった種で何百通りにも壊す
"""

from __future__ import annotations

import copy
import json
import math
import random
from pathlib import Path

import pytest

from sashimono.compat.aviutl.exo import ExoParseError, parse_exo
from sashimono.compat.aviutl.mapping import map_object
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.catalog import TemplateCatalog
from sashimono.compat.ymm4.template import map_template
from sashimono.compat.ymm4.values import number, whole
from sashimono.core.timebase import FrameRate
from tests.broken_values import mutate
from tests.compat.test_exo import SAMPLE
from tests.compat.test_ymm4 import group_item, shape_item, text_item

_FILES = 400
_MUTATIONS_PER_FILE = 3

#: .exo の値はどれも文字 数の欄に入りうる崩れた文字
_BROKEN_TEXTS = ("", "abc", "nan", "inf", "-inf", "1e400", "-1", "99999999999", "0,0,0", ",", "９")


def test_broken_ymm4_items_map_without_an_error() -> None:
    """NaN や無限大の長さ・レイヤー（JSON の読みは NaN と Infinity も数として通す）は、整数へ
    直す所で ValueError と OverflowError が漏れていた 辞書でない項目は AttributeError
    """
    items = [text_item(), shape_item(), group_item(), text_item(Layer=3)]
    map_template(copy.deepcopy(items), report=CompatibilityReport())
    rng = random.Random(20261130)
    leaks: list[str] = []
    for _ in range(_FILES):
        data = copy.deepcopy(items)
        for _ in range(_MUTATIONS_PER_FILE):
            mutate(data, rng)
        try:
            map_template(data, report=CompatibilityReport())
        except Exception as exc:
            leaks.append(f"{type(exc).__name__}: {exc}")
    assert leaks == [], f"{len(leaks)} 件漏れた 例: {sorted(set(leaks))[:5]}"


def test_an_item_that_is_not_a_dict_is_recorded_and_skipped() -> None:
    """辞書でない項目を黙って捨てると、互換の報告に残らず、置いたはずの物が無い理由が分からない
    捨てるのはその 1 つだけで、同じテンプレートの正常なアイテムは置く（#563 の CodeRabbit の指摘）
    """
    report = CompatibilityReport()
    mapped = map_template([None, text_item()], report=report)  # type: ignore[list-item]  # 崩れた列を渡す試験
    assert len(mapped) == 1
    assert any("1 番目 NoneType" in name for name in report.missing)


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(
            {"ItemTemplates": [{"Name": "振り子", "Items": [None, text_item(), 3]}]},
            id="テンプレートの一覧",
        ),
        pytest.param([None, text_item(), 3], id="アイテムだけの古い形"),
    ],
)
def test_items_skipped_while_reading_a_file_reach_the_report(
    tmp_path: Path, document: object
) -> None:
    """ファイルから読む道では、読み込みが辞書でない項目を先に除くので、写す所の記録まで届かず
    黙って消えていた（#563 の CodeRabbit の指摘） 棚から置くときの報告に、元の並びの何番目の
    何を除いたかが残る
    """
    (tmp_path / "崩れ.ymmt").write_text(json.dumps(document), "utf-8")
    entries = TemplateCatalog().scan((tmp_path,))
    assert len(entries) == 1
    report = CompatibilityReport()
    assert len(entries[0].load(report=report)) == 1
    assert any("1 番目 NoneType" in name for name in report.missing)
    assert any("3 番目 int" in name for name in report.missing)


def test_broken_exo_values_map_without_an_error() -> None:
    """.exo の値の欄に崩れた文字を入れても、オブジェクトを写す所で例外にならない"""
    lines = SAMPLE.splitlines()
    rng = random.Random(20261130)
    leaks: list[str] = []
    for _ in range(_FILES):
        broken = list(lines)
        for _ in range(_MUTATIONS_PER_FILE):
            index = rng.randrange(len(broken))
            if "=" in broken[index]:
                broken[index] = f"{broken[index].split('=')[0]}={rng.choice(_BROKEN_TEXTS)}"
        try:
            exo = parse_exo("\n".join(broken))
            for obj in exo.objects:
                map_object(obj, FrameRate(30, 1), report=CompatibilityReport())
        except ExoParseError:
            continue
        except Exception as exc:
            leaks.append(f"{type(exc).__name__}: {exc}")
    assert leaks == [], f"{len(leaks)} 件漏れた 例: {sorted(set(leaks))[:5]}"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "NaN", "Infinity"])
def test_a_non_finite_whole_number_falls_back_to_the_default(value: object) -> None:
    # 長さやレイヤーを整数へ直す所で非有限の値に int を掛けると、テンプレートごと読めなくなる
    assert whole(value, 7) == 7
    assert whole({"Values": [{"Value": value}]}, 7) == 7
    assert whole("12.9", 7) == 12


def test_number_still_returns_a_broken_value_as_it_is() -> None:
    # number が NaN を既定へ戻すと、呼び手が壊れた値を見分けて記録へ残せなくなる（重ね数・数など）
    assert math.isnan(number("NaN", 7.0))
