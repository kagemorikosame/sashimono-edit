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
from sashimono.compat.ymm4.template import Ymm4ParseError, load_template, map_template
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


def test_a_flood_of_skipped_items_keeps_the_record_small(tmp_path: Path) -> None:
    """数十万の 0 を並べた列で、除いた項目ごとに記録を作ると、64 MB に収まる入力から数 GB の
    記録ができて棚の走査がメモリを使い切る（#563 の CodeRabbit の指摘） 少ないときは位置と型を
    書き、超えた分は件数だけにする 正しい項目は読む
    """
    flood = [text_item(), *([0] * 300_000)]
    path = tmp_path / "大量.ymmt"
    path.write_text(json.dumps({"ItemTemplates": [{"Name": "あ", "Items": flood}]}), "utf-8")
    template = load_template(path)[0]
    assert len(template.items) == 1
    assert len(template.skipped) == 21
    assert "2 番目 int" in template.skipped[0]
    assert "ほかに 299980 件" in template.skipped[-1]
    assert sum(len(note) for note in template.skipped) < 2000
    # 直に渡したときも同じ上限で記録する
    report = CompatibilityReport()
    assert len(map_template(flood, report=report)) == 1  # type: ignore[arg-type]  # 崩れた列を渡す試験
    assert sum(report.missing.values()) == 21


def test_templates_without_readable_items_are_listed_with_a_reason(tmp_path: Path) -> None:
    """読める項目の無いテンプレート（Items が列でない・辞書でない物だけ）を黙って落とすと、同じ
    ファイルの正しいテンプレートだけが棚に出て、除いた訳が誰にも届かない（#563 の CodeRabbit の
    指摘） 理由付きで並べ、正しいテンプレートは今まで通り置ける 空の列は壊れていないので並べない
    """
    document = {
        "ItemTemplates": [
            {"Name": "数", "Items": 3},
            {"Name": "空", "Items": []},
            {"Name": "null だけ", "Items": [None]},
            {"Name": "正しい", "Items": [text_item()]},
        ]
    }
    (tmp_path / "混ざり.ymmt").write_text(json.dumps(document), "utf-8")
    entries = {entry.name: entry for entry in TemplateCatalog().scan((tmp_path,))}
    assert set(entries) == {"数", "null だけ", "正しい"}
    assert "Items が列でない（int）" in entries["数"].error
    assert "1 番目 NoneType" in entries["null だけ"].error
    assert not entries["正しい"].error
    assert len(entries["正しい"].load(report=CompatibilityReport())) == 1
    with pytest.raises(Ymm4ParseError, match="列でない"):
        entries["数"].load(report=CompatibilityReport())


def test_a_file_with_only_broken_templates_says_why(tmp_path: Path) -> None:
    # 読める物が 1 つも無いファイルの断りに理由が無いと、何を直せばよいかが分からない
    document = {"ItemTemplates": [{"Name": "数", "Items": 3}, {"Name": "空", "Items": []}]}
    path = tmp_path / "全部壊れ.ymmt"
    path.write_text(json.dumps(document), "utf-8")
    with pytest.raises(Ymm4ParseError, match="列でない"):
        load_template(path)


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
