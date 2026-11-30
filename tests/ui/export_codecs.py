"""書き出しの窓の「コーデック」の欄が埋まるまで待つ（#464）

窓は、エンコーダの答えをまだ覚えていなければ裏で確かめ、終わってから欄を並べる
覚えた答えを試験の前に忘れる試験（probe_here）では、窓を作った直後の欄は「確かめています」
"""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.engine import encoders
from sashimono.ui import export_dialog
from sashimono.ui.export_dialog import ExportDialog
from tests.waiting import wait_until


def settled(dialog: ExportDialog) -> ExportDialog:
    """裏の確かめが終わって欄が埋まるまで画面の手を回し、同じ窓を返す"""
    wait_until(
        lambda: not dialog.checking_codecs, "書き出しの窓の候補", step=QApplication.processEvents
    )
    return dialog


def pin_codecs(monkeypatch: pytest.MonkeyPatch, codecs: tuple[str, ...] = ("libx264",)) -> None:
    """機械のエンコーダを確かめずに、窓の候補を ``codecs`` に決める

    エンコーダの答えはプロセスの中で覚え続ける 混んだ CI で前の試験の確かめの子が時間切れに
    なると、libx264 まで使えない物として覚え、同じ worker の後の試験の窓は「利用できる
    コーデックが無い」になって設定を読めない（#564 の CI で揺れた） 先読みの深さや本数のように
    コーデックと関係の無い値を見る試験は、機械の答えに頼らない
    """
    monkeypatch.setattr(export_dialog, "available_video_codecs_now", lambda _priority: [*codecs])
    monkeypatch.setattr(export_dialog, "available_video_codecs", lambda _priority: [*codecs])


def readable(dialog: ExportDialog) -> ExportDialog:
    """窓が書き出しの設定を作れる（コーデックを 1 つ選べている）まで待って、同じ窓を返す

    確かめが終わっても使えるコーデックが無ければ、待っても設定は読めない そのときは何を覚えて
    いたかを添えて落とす 添えないと ``settings is not None`` の 1 行だけが残り、揺れの訳を追えない
    """
    settled(dialog)
    if dialog._codec.currentData() is None:
        shown = [dialog._codec.itemText(index) for index in range(dialog._codec.count())]
        pytest.fail(
            f"書き出しの窓でコーデックを選べない 欄: {shown} 覚えた答え: {encoders.remembered()}"
        )
    return dialog
