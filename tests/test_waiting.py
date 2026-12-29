"""終わりを待つ試験の共通の待ち方（:mod:`tests.waiting`）が、止まった所を書き残すこと（#665）"""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest

from tests import waiting


def _stuck_in_the_window(release: threading.Event) -> None:
    """画面のスレッドが 1 つの仕事の中で止まった形"""
    # 秒で返すと、混んだ機械で記録が遅れた時に、書く前に抜けて落ちる 上限は記録が壊れた時の守り
    release.wait(waiting.GUARD_SECONDS)


def _tell_when_recorded(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """居場所を書き終えたら立つ印"""
    recorded = threading.Event()
    original: Callable[[], None] = waiting.dump_threads

    def dump() -> None:
        original()
        recorded.set()

    monkeypatch.setattr(waiting, "dump_threads", dump)
    return recorded


def test_the_place_is_recorded_while_the_step_is_stuck(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """画面の仕事が長く返らない時、返った後に書き残すと、もう抜けた後の居場所しか残らず、どこで
    止まったかが分からない（test_package_ui が 601 秒で落ちた時に原因を追えなかった）"""
    monkeypatch.setattr(waiting, "STALL_SECONDS", 0.05)
    recorded = _tell_when_recorded(monkeypatch)
    steps: list[None] = []

    def step() -> None:
        steps.append(None)
        _stuck_in_the_window(recorded)

    waiting.wait_until(lambda: bool(steps), "止まる仕事", step=step)
    told = capsys.readouterr().err
    assert "止まる仕事" in told
    assert "_stuck_in_the_window" in told


def test_waiting_between_steps_is_not_recorded_as_a_stall(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """返った仕事の時刻を残すと、次の仕事までの待ちを止まったと書く 書くのは 1 度だけなので、
    その後で本当に止まった所が残らない（PR #675 のレビュー）"""
    monkeypatch.setattr(waiting, "STALL_SECONDS", 0.05)
    recorded = _tell_when_recorded(monkeypatch)
    steps: list[bool] = []

    def step() -> None:
        # 1 回目はすぐ返る 2 回目が始まる前に書かれていれば、待ちを数えている
        steps.append(recorded.is_set())
        if len(steps) == 2:
            _stuck_in_the_window(recorded)

    waiting.wait_until(lambda: len(steps) == 2, "2 回目で止まる仕事", step=step, pause=0.5)
    assert steps == [False, False]
    assert "_stuck_in_the_window" in capsys.readouterr().err
