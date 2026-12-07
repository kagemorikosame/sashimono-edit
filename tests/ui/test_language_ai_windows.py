"""英語に切り替えた AI の窓まわりの小さな窓（#583 の 3 段目）

外の AI の変更と接続の確かめ・AI へ送る物の確かめ・送った物の記録を英語で開き、窓に日本語が
残らないことを見る 断りの理由（締め切りなど）は AI へ返す文なので日本語のまま持つ
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtWidgets import QApplication, QWidget

from sashimono.ai.bridge import Approval
from sashimono.ai.outbound import Outbound, SendRequest
from sashimono.ai.plan import PlanStep, PlanView, StepState, Stopped
from sashimono.ai.remote_clients import ConnectRequest
from sashimono.core.i18n import Shelf, scan, tr_later, using
from sashimono.core.model import Project
from sashimono.ui.chat.external_approval import ExternalApprovalDialog
from sashimono.ui.chat.external_connect import ExternalConnectDialog
from sashimono.ui.chat.plan_box import PlanBox
from sashimono.ui.chat.send_consent import SendConsentDialog
from sashimono.ui.translation import install_qt_translation
from tests.ui.test_language_settings import JAPANESE, _texts


@pytest.fixture
def english(qt_application: QApplication, tmp_path: Path) -> Iterator[Shelf]:
    shelf = scan(placed=tmp_path / "no-packs")
    install_qt_translation(qt_application, "en")
    try:
        with using(shelf.catalog("en")):
            yield shelf
    finally:
        install_qt_translation(qt_application, "ja")


def _shown(window: QWidget) -> list[str]:
    """窓に出た文字 見終えたら窓を閉じる"""
    try:
        return [text for text in _texts(window) if text]
    finally:
        window.close()
        shiboken6.delete(window)


def _check(window: QWidget, *expected: str) -> None:
    """日本語が残らず、代表の英語の文言が出ていること 文字を消しただけの窓でも通らないよう、
    出るはずの英語も見る（PR #617 のレビュー）"""
    texts = _shown(window)
    assert sorted({text for text in texts if JAPANESE.search(text)}) == []
    for wanted in expected:
        assert any(wanted in text for text in texts), wanted


class TestEnglishAiWindows:
    def test_the_external_approval_is_english(self, english: Shelf) -> None:
        # 壊れると、英語を選んだ人に外の AI の変更の確かめが日本語で出る（#583 の 3 段目）
        del english
        approval = Approval(
            tool="add_text",
            summary="text=Hi",
            arguments={},
            source="codex",
            deadline=time.monotonic() + 30,
        )
        _check(
            ExternalApprovalDialog(approval),
            "Confirm a change from an external AI",
            "Allow (change the project)",
            "Don't allow",
        )

    def test_the_external_connect_is_english(self, english: Shelf) -> None:
        # 壊れると、外の AI の接続の確かめが日本語で出る
        del english
        request = ConnectRequest("codex-mcp-client", "0.162.0", 42, time.monotonic() + 30)
        _check(
            ExternalConnectDialog(request),
            "Confirm a connection from an external AI",
            "codex-mcp-client 0.162.0 process 42",
            "Allow from now on",
        )

    def test_the_send_consent_is_english(self, english: Shelf) -> None:
        # 壊れると、AI へ送る物の確かめが日本語で出る
        del english
        request = SendRequest(
            tool="preview_frame",
            kinds=(Outbound.FRAMES,),
            source="codex",
            deadline=time.monotonic() + 30,
        )
        _check(
            SendConsentDialog(request),
            "Confirm what is sent to AI",
            "An external AI (codex) wants to receive the following",
            "Send until the app closes",
        )

    def test_the_plan_words_are_english_but_kept_japanese(self, english: Shelf) -> None:
        # 壊れると、計画の欄の止まった訳と手順の様子が日本語で出るか、AI へ返す計画（get_plan）
        # の値まで英語になる
        del english
        assert Stopped.PAUSED.value == "区切りで止めました"
        box = PlanBox()
        view = PlanView(
            goal="Make a video",
            steps=(PlanStep("Cut", StepState.DONE), PlanStep("Export")),
            pause_requested=False,
            stopped=Stopped.PAUSED,
            version=1,
        )
        box.show_plan(view, working=False, ready=True)
        _check(
            box,
            "Plan (1/2 done): Make a video",
            "✓ 1. Cut (done)",
            "Paused at a checkpoint. Use Continue to ask to resume from where it stopped",
        )


def test_a_color_tag_refusal_is_english_without_japanese_names(english: Shelf) -> None:
    # 壊れると、書き出しの色のタグの断りを子のプロセスから文字で受けて訳したときに、
    # 名前の所（「x264-params の colorprim」）に日本語が残る（PR #617 のレビュー）
    del english
    from sashimono.core.i18n import tr_filled
    from sashimono.engine.encode.exporter import _COLOR_TAGS_FIXED, _color_options_in

    names = _color_options_in({"x264-params": "keyint=60:colorprim=bt470bg"})
    assert names == ["x264-params:colorprim"]
    message = _COLOR_TAGS_FIXED.format(names=", ".join(names))
    assert tr_filled(message) == (
        "Color tags are fixed to BT.709 and can't be changed with options: x264-params:colorprim"
    )


class TestEnglishChatPanel:
    def test_the_ai_panel_is_english(self, english: Shelf, loaded: Project) -> None:
        # 壊れると、英語を選んだ人の AI の窓のボタン・欄・状態の文が日本語で並ぶ（#583 の 3 段目）
        del english
        from sashimono.ui.chat.panel import ChatPanel
        from tests.ai.conftest import FakeHost

        widget = ChatPanel(FakeHost(loaded))
        try:
            # 会話の欄（QTextBrowser）の中身は _texts が読まないので足す 足さないと、欄に出た
            # 環境や状態の知らせに日本語が残っても通る（PR #618 のレビュー）
            texts = [text for text in _texts(widget) if text]
            texts += widget._view.toPlainText().splitlines()
            # 本人が付けた作品・素材の名前は訳さないので除く
            names = {media.name for media in loaded.media} | {loaded.name}
            left = sorted(
                {t for t in texts if JAPANESE.search(t) and not any(n and n in t for n in names)}
            )
            assert left == []
            assert any(text == "Send" for text in texts)
        finally:
            widget.close_session()
            widget.deleteLater()

    def test_the_conversation_keeps_speaker_keys_but_shows_english(
        self, english: Shelf, loaded: Project
    ) -> None:
        # 壊れると、言った人の名前（あなた・エラー）が英語の画面で日本語のまま出るか、名前を
        # 訳して持ったせいで色が付かなくなる
        del english
        from sashimono.ui.chat.panel import ChatPanel
        from tests.ai.conftest import FakeHost

        widget = ChatPanel(FakeHost(loaded))
        try:
            widget._say(tr_later("あなた"), "Hi")
            assert widget._log[-1][0] == "あなた"
            assert "You" in widget._view.toPlainText()
            assert "あなた" not in widget._view.toPlainText()
        finally:
            widget.close_session()
            widget.deleteLater()


def test_app_words_in_the_ai_panel_are_english_but_kept_japanese(english: Shelf) -> None:
    # 壊れると、外の AI の出し所の「プロセス」「名乗り無し」、許した様子、引き継ぎの見出し、
    # 導入の結果と再起動の案内が英語の画面に日本語で残る（PR #618 のレビュー）
    # 値（記録や AI へ返す文）は日本語のまま
    del english
    from sashimono.ai.handoff import StopReason
    from sashimono.core.i18n import tr, tr_filled
    from sashimono.runtime import install_result_text, restart_note
    from sashimono.ui.chat.panel import _client_label

    assert _client_label("codex", "1.0", 42) == "codex 1.0 process 42"
    assert _client_label("", "", None) == "Unnamed"
    assert tr(StopReason.INTERRUPTED.label) == "Interrupted"
    assert install_result_text(0) == "導入が完了しました"
    assert tr_filled(install_result_text(0)) == "Installation completed"
    assert tr_filled(install_result_text(3)) == "Installation failed (code 3)"
    assert tr_filled(restart_note(())) == "Installed. You can use it right away without restarting"
