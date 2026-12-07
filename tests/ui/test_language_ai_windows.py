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
from sashimono.ai.plan import StepState, Stopped
from sashimono.ai.remote_clients import ConnectRequest
from sashimono.core.i18n import Shelf, scan, tr, using
from sashimono.ui.chat.external_approval import ExternalApprovalDialog
from sashimono.ui.chat.external_connect import ExternalConnectDialog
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


def _left(window: QWidget) -> list[str]:
    try:
        return sorted({text for text in _texts(window) if JAPANESE.search(text)})
    finally:
        window.close()
        shiboken6.delete(window)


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
        assert _left(ExternalApprovalDialog(approval)) == []

    def test_the_external_connect_is_english(self, english: Shelf) -> None:
        # 壊れると、外の AI の接続の確かめが日本語で出る
        del english
        request = ConnectRequest("codex-mcp-client", "0.162.0", 42, time.monotonic() + 30)
        assert _left(ExternalConnectDialog(request)) == []

    def test_the_send_consent_is_english(self, english: Shelf) -> None:
        # 壊れると、AI へ送る物の確かめが日本語で出る
        del english
        request = SendRequest(
            tool="preview_frame",
            kinds=(Outbound.FRAMES,),
            source="codex",
            deadline=time.monotonic() + 30,
        )
        assert _left(SendConsentDialog(request)) == []

    def test_the_plan_words_are_english_but_kept_japanese(self, english: Shelf) -> None:
        # 壊れると、計画の欄の止まった訳と手順の様子が日本語で出るか、AI へ返す計画（get_plan）
        # の値まで英語になる
        del english
        assert Stopped.PAUSED.value == "区切りで止めました"
        assert tr(Stopped.PAUSED.value) == "Paused at a checkpoint"
        assert tr(StepState.DONE.label) == "done"
