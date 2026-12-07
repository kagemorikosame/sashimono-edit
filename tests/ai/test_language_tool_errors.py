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

from sashimono.ai.budget import LimitKind, Overrun
from sashimono.ai.contract import Status, run
from sashimono.ai.host import (
    FAILURE_LIMIT,
    ToolError,
    reason_of,
    remember_failure,
    shown_failure,
)
from sashimono.ai.host import hidden_reason as _hidden_reason
from sashimono.ai.operations import find_operation
from sashimono.ai.outbound import redact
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

    def test_a_short_detail_ending_with_dots_is_not_a_cut_one(self, english: Catalog) -> None:
        # 壊れると、短い文の末尾の「…」を切られた印と見て、届いていない値（別の ID）を持つ
        # 控えを訳して出す（PR #615 のレビュー）
        del english
        remember_failure(fill_later("クリップが見つかりません: {clip_id}", clip_id="c1"))
        assert shown_failure("クリップが見つかりません: …") == "クリップが見つかりません: …"

    def test_app_words_inside_a_refusal_are_english(self, english: Catalog) -> None:
        # 壊れると、誤植の組の例（誤・正）や「steps の各項目」のようなアプリが付けた言葉が、
        # 英語の断りの中に日本語で残る（PR #615 のレビュー） AI へ返す文は変わらない
        del english
        from sashimono.ai.ops.subtitles import _PAIR_SHAPE
        from sashimono.ai.plan import _step_title

        assert str(_PAIR_SHAPE) == '{"from": 誤, "to": 正}'
        shape = fill_later("pairs に [{pair}, …] を渡してください", pair=_PAIR_SHAPE)
        assert tr_filled(shape) == 'Pass pairs as [{"from": wrong, "to": right}, …]'
        with pytest.raises(ToolError) as caught:
            _step_title(42)
        assert str(caught.value) == "steps の各項目 は文字列で渡してください（int が来ました）"
        assert tr_error(caught.value) == "Pass each item of steps as a string (got int)"

    def test_reason_of_keeps_the_form_but_not_for_key_errors(self) -> None:
        # 壊れると、包み直した断りが形を落として訳せないか、KeyError の文（引用符付き）が
        # AI へ返す文として変わる
        filled = fill_later("クリップが見つかりません: {clip_id}", clip_id="c1")
        assert reason_of(ValueError(filled)) is filled
        assert reason_of(KeyError("x")) == "'x'"


class TestNestedForms:
    def test_a_limit_notice_is_english(self, english: Catalog) -> None:
        # 壊れると、上限で止めた知らせが「1 回の指示で送る絵が上限（30 枚）に達しました」のまま
        # 英語の文頭に残る（PR #615 のレビュー） AI へ返す文と上限の数は変わらない
        del english
        overrun = Overrun(LimitKind.TURN_IMAGES, used=31, limit=30, step=30)
        assert overrun.text() == "1 回の指示で送る絵が上限（30 枚）に達しました（今 31 枚）"
        assert tr_filled(overrun.text()) == (
            "Images sent per instruction reached the limit (30 image(s)) (now 31 image(s))"
        )
        tokens = Overrun(LimitKind.DAY_TOKENS, used=1_234_567, limit=1_000_000, step=1)
        assert tr_filled(tokens.text()) == (
            "Tokens per day reached the limit (100×10k tokens) (now 123×10k tokens)"
        )

    def test_a_filled_value_is_translated_but_a_plain_name_is_not(self, english: Catalog) -> None:
        # 壊れると、別の所で作った文を埋めた所だけ日本語に残るか、本人が付けた名前
        # （たまたま表の文と同じ「中断されました」）まで訳される
        del english
        inner = fill_later("{count} 枚", count=3)
        named = fill_later("素材を付け替える: {name}", name="中断されました")
        assert tr_filled(named) == "Relink media: 中断されました"
        filled = fill_later("クリップが見つかりません: {clip_id}", clip_id=inner)
        assert tr_filled(filled) == "Clip not found: 3 image(s)"

    def test_a_hidden_reason_keeps_its_form(self, english: Catalog) -> None:
        # 壊れると、名前と場所を送らない人の断りが伏せた後に形を落とし、英語の画面に日本語で
        # 出る あるいは伏せる前の名前が訳から戻る（PR #615 のレビュー）
        del english
        secrets = [("秘密の動画.mp4", "〔素材 1〕")]
        error = ToolError(fill_later("ファイルがありません: {resolved}", resolved="秘密の動画.mp4"))
        hidden = _hidden_reason(error, lambda text: str(redact(text, secrets)))
        assert hidden == "ファイルがありません: 〔素材 1〕"
        assert tr_filled(hidden) == "File not found: 〔素材 1〕"

    def test_a_reason_with_hidden_subtitle_words_keeps_its_form(self, english: Catalog) -> None:
        # 壊れると、字幕の文だけを送らない人の断りが、字幕と同じ文字を伏せた所で形を落とし、
        # 英語の画面に日本語で出る（PR #615 のレビュー）
        del english
        error = ToolError(
            fill_later(
                "素材が見つかりません: {media_id}（list_media で一覧を取れます）",
                media_id="missing-media",
            )
        )
        hidden = _hidden_reason(error, lambda text: text.replace("missing-media", "〔字幕 1〕"))
        assert hidden == "素材が見つかりません: 〔字幕 1〕（list_media で一覧を取れます）"
        assert tr_filled(hidden) == "Media not found: 〔字幕 1〕 (list_media lists them)"

    def test_a_hidden_reason_keeps_its_nested_form(self, english: Catalog) -> None:
        # 壊れると、確かめの後に書き込み先が変わった断りを伏せたときに中の理由が文字になり、
        # 外の文だけ英語で、変わった理由が日本語のまま出る（PR #615 のレビュー）
        del english
        secrets = [("秘密.sme", "〔作品 1〕")]
        what = fill_later(
            "書き込み先が変わりました（許した場所: {before} 今の場所: {after}）",
            before="C:/秘密.sme",
            after="D:/x.sme",
        )
        error = ToolError(
            fill_later(
                "確かめた後に{label} 何も書いていません 今の中身でもう 1 度頼み直してください",
                label=what,
            )
        )
        hidden = _hidden_reason(error, lambda text: str(redact(text, secrets)))
        assert "秘密" not in hidden
        shown = tr_filled(hidden)
        # 場所は形でも伏せる（〔ファイルの場所 n〕） 伏せた後も外と中の両方が英語になる
        assert shown.startswith("After the confirmation, the write target changed (allowed: ")
        assert shown.endswith("). Nothing was written. Ask again with the current contents")
        assert "秘密" not in shown and "許した" not in shown

    def test_a_direct_match_is_cut_to_one_line(self, english: Catalog) -> None:
        # 壊れると、控えから押し出された長い断りの英訳が 1 行の長さを超えて出る
        del english
        message = tr_later(
            "開ける場所がありません AI が開けるのは、作品のフォルダと書き出しの窓で選んだ"
            "フォルダの中の作品だけです ほかの作品は人が〔開く…〕の窓で開いてください"
        )
        shown = shown_failure(message)
        assert shown.startswith("There is nowhere to open from.")
        assert len(shown) <= FAILURE_LIMIT

    def test_an_export_failure_in_the_status_is_shown_in_english(self, english: Catalog) -> None:
        # 壊れると、AI が始めた書き出しやパッケージの失敗の知らせが、状態の文を文字にした所で
        # 形を落とし、英語の画面のステータスバーに日本語で出る（PR #615 のレビュー）
        del english
        from sashimono.ui.main_window import _shown_message

        failure = fill_later("書き出しに失敗しました: {exc}", exc=OSError("disk full"))
        assert str(failure) == "書き出しに失敗しました: disk full"
        assert _shown_message(failure) == "Export failed: disk full"
        assert _shown_message(None) == "None"
