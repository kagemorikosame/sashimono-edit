"""終わりを待つ試験の共通の待ち方（:mod:`tests.waiting`）が、止まった所を書き残すこと（#665）"""

from __future__ import annotations

import time

import pytest

from tests import waiting


def _stuck_in_the_window(seconds: float) -> None:
    """画面のスレッドが 1 つの仕事の中で止まった形"""
    time.sleep(seconds)


def test_the_place_is_recorded_while_the_step_is_stuck(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """画面の仕事が長く返らない時、返った後に書き残すと、もう抜けた後の居場所しか残らず、どこで
    止まったかが分からない（test_package_ui が 601 秒で落ちた時に原因を追えなかった）"""
    monkeypatch.setattr(waiting, "STALL_SECONDS", 0.05)
    steps: list[None] = []

    def step() -> None:
        steps.append(None)
        _stuck_in_the_window(1.0)

    waiting.wait_until(lambda: bool(steps), "止まる仕事", step=step)
    told = capsys.readouterr().err
    assert "止まる仕事" in told
    assert "_stuck_in_the_window" in told
