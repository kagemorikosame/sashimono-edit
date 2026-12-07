"""英語に切り替えた画面で出す、AI と外の AI の編集の取り消しの名前（#583 の 2 段目）

取り消しの名前は AI へ送る操作の履歴と同じ値なので、どの言語でも日本語のまま持つ 画面に
出す所（:func:`tr_filled`）でだけ訳すので、持っている値が日本語のままであることと、同じ値が
表示の言語に合わせて切り替わることの両方を見る
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sashimono.ai.direction_plan import APPLY_LABEL
from sashimono.ai.fixes import fix_label
from sashimono.ai.operations import find_operation
from sashimono.ai.remote import Caller, history_label, label_prefix
from sashimono.compat.aviutl.catalog import PREFIX
from sashimono.core.commands import Author, Document, RenameProject
from sashimono.core.i18n import Catalog, Filled, scan, tr_filled, using
from sashimono.core.model import Clip, Project, Track, TrackKind
from sashimono.effects import EffectDefinition, TrackSpec, registry
from sashimono.effects.emphasis import emphasis_label
from sashimono.effects.sources import TEXT
from tests.ai.conftest import FakeHost
from tests.ui.test_language_settings import JAPANESE

#: 試験で足す AviUtl のスクリプト 名前は本体の「ぼかし」とたまたま同じ日本語にする
SCRIPT_KIND = f"{PREFIX}試験/ぼかし.anm:ぼかし"


@pytest.fixture
def english(tmp_path: Path) -> Iterator[Catalog]:
    catalog = scan(placed=tmp_path / "no-packs").catalog("en")
    assert catalog is not None
    with using(catalog):
        yield catalog


@pytest.fixture
def script() -> Iterator[EffectDefinition]:
    definition = EffectDefinition(
        kind=SCRIPT_KIND,
        label="ぼかし",
        category="AviUtl",
        parameters=(TrackSpec("strength", "範囲", 0, 100, 10),),
    )
    registry.register(definition, replace=True)
    try:
        yield definition
    finally:
        registry.unregister(SCRIPT_KIND)


def _host() -> tuple[FakeHost, Clip]:
    clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="Hi"))
    project = Project.create()
    timeline = replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),))
    return FakeHost(project.with_timeline(timeline)), clip


def _call(host: FakeHost, tool: str, /, **arguments: Any) -> Any:
    operation = find_operation(tool)
    assert operation is not None, f"{tool} という道具が無い"
    return operation(host, arguments)


def _last(host: FakeHost) -> str:
    return host.document.history_labels[-1]


class TestAiLabels:
    def test_the_ai_edits_are_named_in_the_language_shown(self, english: Catalog) -> None:
        # 壊れると、英語を選んだ人が AI に編集を頼んだ後の〔元に戻す〕に「エフェクトを追加: ぼかし」
        # のような日本語が出る（#583 の目標 2）
        host, clip = _host()
        _call(host, "add_effect", clip_id=str(clip.id), kind="blur")
        _call(host, "add_markers", markers=[{"frame": 10}])
        _call(host, "duplicate_clips", clip_ids=[str(clip.id)])
        shown = [tr_filled(label) for label in host.document.history_labels]
        assert shown == ["Add effect: Blur", "Add marker", "Duplicate: 1 clip(s)"]
        for text in shown:
            assert not JAPANESE.search(text), text

    def test_the_kept_names_stay_japanese_and_follow_the_language(self, english: Catalog) -> None:
        # 壊れると、英語の人だけ履歴の値が英語になり、AI へ送る履歴（get_history）が日本語の人と
        # 食い違う あるいは言語を日本語へ戻しても英語の名前が残る
        host, clip = _host()
        _call(host, "add_effect", clip_id=str(clip.id), kind="blur")
        label = _last(host)
        assert label == "エフェクトを追加: ぼかし"
        assert tr_filled(label) == "Add effect: Blur"
        with using(None):
            assert tr_filled(label) == "エフェクトを追加: ぼかし"
        with using(english):
            assert tr_filled(label) == "Add effect: Blur"

    def test_a_script_name_is_not_translated(
        self, english: Catalog, script: EffectDefinition
    ) -> None:
        # 壊れると、「ぼかし」という名前のスクリプトを AI が足した取り消しの名前が本体の Blur と
        # 同じに見え、どちらを足したのか履歴で見分けられない（#583 の目標 4）
        host, clip = _host()
        _call(host, "add_effect", clip_id=str(clip.id), kind=script.kind)
        assert tr_filled(_last(host)) == "Add effect: ぼかし"

    def test_the_named_steps_of_the_ai_are_english(self, english: Catalog) -> None:
        # 壊れると、強調の動き・演出の計画・検査の直しの段の名前が英語の画面で日本語のまま出る
        del english
        assert tr_filled(emphasis_label("zoom")) == "Emphasis: Zoom in"
        assert tr_filled(APPLY_LABEL) == "Apply direction plan"
        assert tr_filled(fix_label(2)) == "AI: Check fix (round 2)"
        assert fix_label(2) == "AI: 検査の直し（2 回目）"


class TestExternalLabels:
    def test_the_external_head_and_the_step_are_both_translated(self, english: Catalog) -> None:
        # 壊れると、外の AI の編集の名前が頭を文字でつないだ所で形を失い、「〔外の AI codex〕
        # テキストを追加: こんにちは」のまま英語の画面に出る
        del english
        caller = Caller(name="codex")
        label = history_label(caller, ["マーカーを置く"])
        assert label == "〔外の AI codex〕マーカーを置く"
        assert tr_filled(label) == "[External AI codex] Add marker"
        assert tr_filled(history_label(caller, [])) == "[External AI codex] Edit"

    def test_an_unnamed_caller_is_english(self, english: Catalog) -> None:
        # 壊れると、名乗りの無い外の AI の編集が「[External AI 名乗り無し] Edit」のように、
        # アプリが付けた名乗りの所だけ日本語で出る（PR #614 のレビュー）
        del english
        label = history_label(Caller(), [])
        assert label == "〔外の AI 名乗り無し〕編集"
        assert tr_filled(label) == "[External AI unnamed] Edit"

    def test_steps_inside_keep_their_translatable_form(
        self, english: Catalog, project: Project
    ) -> None:
        # 壊れると、段の中の小さな段に付けた頭を外すときに形が落ち、外の AI が 2 つ以上の手で
        # 変えた編集の名前の中身が日本語のまま出る
        del english
        caller = Caller(name="codex")
        document = Document(project)
        with document.labelled(label_prefix(caller)), document.checkpoint("編集", by=Author.AI):
            document.execute(RenameProject("1"))
            document.execute(RenameProject("2"))
            steps = document.steps_in_checkpoint
            assert steps[0] == "〔外の AI codex〕" + RenameProject("1").label
            # 文字で見るだけでは、頭と名前を文字でつないで形を落としても通る（PR #614 のレビュー）
            assert isinstance(steps[0], Filled)
            assert steps[0].template == "{head}{label}"
            assert steps[0].values["label"] == RenameProject("1").label
            renamed = tr_filled(RenameProject("1").label)
            assert renamed != RenameProject("1").label
            label = history_label(caller, steps)
        assert label == "〔外の AI codex〕{0}・{0}".format(RenameProject("1").label)
        assert isinstance(label, Filled)
        assert tr_filled(label) == f"[External AI codex] {renamed} / {renamed}"
