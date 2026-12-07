"""英語に切り替えた画面で出す、AI の道具が断った文（#583 の 2 段目）

断りの文は AI へ日本語のまま返す（AI が次の手を決める文で、言語で変えない） 人の画面に
出す所でだけ訳す AI の窓には Claude Code から文字だけで届くので、道具が断ったときに印の
付いた形を控え（:func:`remember_failure`）、届いた文と照らして訳す（:func:`shown_failure`）
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from sashimono.ai.contract import Status, run
from sashimono.ai.host import (
    FAILURE_LIMIT,
    ToolError,
    reason_of,
    remember_failure,
    shown_failure,
)
from sashimono.ai.operations import find_operation
from sashimono.ai.session import _summarize
from sashimono.core.i18n import Catalog, fill_later, scan, tr_error, tr_filled, tr_later, using
from tests.ui.test_language_settings import JAPANESE


@pytest.fixture
def english(tmp_path: Path) -> Iterator[Catalog]:
    catalog = scan(placed=tmp_path / "no-packs").catalog("en")
    assert catalog is not None
    with using(catalog):
        yield catalog


def _refused(error: ToolError) -> str:
    """道具を契約どおりに呼んで ``error`` で断らせ、断られた文（AI へ返す文）を返す"""
    operation = find_operation("list_clips")
    assert operation is not None

    def invoke(called: Any, checked: dict[str, Any]) -> object:
        del called, checked
        raise error

    reply = run(operation, {}, invoke)
    assert reply.status is Status.REFUSED, reply
    return reply.message


class TestShownFailure:
    def test_a_refusal_reaches_the_ai_in_japanese_and_the_person_in_english(
        self, english: Catalog
    ) -> None:
        # 壊れると、英語の人の AI の窓に「× 字幕が見つかりません: s1」のような日本語が出る
        # あるいは AI へ返す文まで英語になり、日本語の人と AI の読む文が食い違う
        del english
        error = ToolError(
            fill_later(
                "字幕が見つかりません: {segment_id}（get_subtitles で ID が分かる）",
                segment_id="s1",
            )
        )
        message = _refused(error)
        assert message == "字幕が見つかりません: s1（get_subtitles で ID が分かる）"
        assert JAPANESE.search(message)
        shown = shown_failure(_summarize([{"type": "text", "text": message}]))
        # 空や一部だけの文でも日本語が無いと通ってしまうので、全文で見る（PR #615 のレビュー）
        assert shown == "Subtitle not found: s1 (get_subtitles shows the IDs)"

    def test_the_same_detail_follows_the_language(self, english: Catalog) -> None:
        # 壊れると、言語を日本語に戻しても英語の断りが残るか、日本語の人の窓まで英語になる
        error = ToolError(fill_later("クリップが見つかりません: {clip_id}", clip_id="c1"))
        remember_failure(reason_of(error))
        assert shown_failure(str(error)) == "Clip not found: c1"
        with using(None):
            assert shown_failure(str(error)) == "クリップが見つかりません: c1"
        with using(english):
            assert tr_error(error) == "Clip not found: c1"

    def test_a_cut_detail_is_translated_and_cut_again(self, english: Catalog) -> None:
        # 壊れると、長い断りが 160 字で切られて届いたときに照らせず日本語のまま出るか、
        # 英語にした後の文が窓の 1 行より長くなる
        del english
        long = fill_later(
            "{resolved} は AI が書ける場所の外です 書けるのは {places} の中だけです"
            " ほかの場所へは、人がファイルの窓で選んで保存してもらってください",
            resolved="C:/" + "a" * 80,
            places="D:/" + "b" * 40,
        )
        remember_failure(long)
        detail = _summarize([{"type": "text", "text": str(long)}])
        assert detail.endswith("…")
        shown = shown_failure(detail)
        whole = (
            f"C:/{'a' * 80} is outside where the AI can write. Writing is allowed only inside "
            f"D:/{'b' * 40}. For other places, have a person choose and save in a file window"
        )
        assert shown == whole[: FAILURE_LIMIT - 1] + "…"

    def test_a_cut_detail_matching_two_refusals_is_not_translated(self, english: Catalog) -> None:
        # 壊れると、頭の 159 字が同じ別の断り（別の場所の名前を含む）を訳して出してしまう
        # （PR #615 のレビュー）
        del english
        template = (
            "{resolved} は AI が書ける場所の外です 書けるのは {places} の中だけです"
            " ほかの場所へは、人がファイルの窓で選んで保存してもらってください"
        )
        first = fill_later(template, resolved="C:/" + "a" * 200, places="D:/one")
        second = fill_later(template, resolved="C:/" + "a" * 200, places="D:/two")
        remember_failure(first)
        remember_failure(second)
        detail = _summarize([{"type": "text", "text": str(first)}])
        assert shown_failure(detail) == detail

    def test_failures_can_be_remembered_while_the_window_reads_them(self, english: Catalog) -> None:
        # 壊れると、道具が別のスレッドで断るのと窓が控えを走査するのが重なったとき、
        # 「deque mutated during iteration」で窓の知らせの処理が止まる（PR #615 の Codex の指摘）
        del english
        stop = threading.Event()

        def keep_failing() -> None:
            while not stop.is_set():
                remember_failure(tr_later("書き出しがもう走っています"))

        worker = threading.Thread(target=keep_failing)
        worker.start()
        try:
            for _ in range(2000):
                shown_failure("Error: tool timed out")
        finally:
            stop.set()
            worker.join()

    def test_an_exception_inside_a_refusal_is_translated(self, english: Catalog) -> None:
        # 壊れると、捕まえた例外の理由を埋めた断りで、説明は英語なのに理由だけ日本語で出る
        # （PR #615 のレビュー）
        del english
        inner = ValueError(tr_later("中断されました"))
        outer = fill_later("{exc}（source_start_seconds と長さの内側の秒を渡す）", exc=inner)
        assert (
            tr_filled(outer)
            == "Interrupted (pass seconds within source_start_seconds and the length)"
        )

    def test_an_unknown_detail_stays_as_it_came(self, english: Catalog) -> None:
        # 壊れると、Claude Code が自分で出した失敗（道具の外の文）が消えるか崩れる
        del english
        assert shown_failure("Error: tool timed out") == "Error: tool timed out"
        assert (
            shown_failure(tr_later("書き出しがもう走っています")) == "An export is already running"
        )

    def test_reason_of_keeps_the_form_but_not_for_key_errors(self) -> None:
        # 壊れると、包み直した断りが形を落として訳せないか、KeyError の文（引用符付き）が
        # AI へ返す文として変わる
        filled = fill_later("クリップが見つかりません: {clip_id}", clip_id="c1")
        assert reason_of(ValueError(filled)) is filled
        assert reason_of(KeyError("x")) == "'x'"
