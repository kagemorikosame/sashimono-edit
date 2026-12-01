"""時間切れの確かめを、使えない物と覚えない（#505 の作業で見つけた）

混んだ時（起動の直後・試験を並べて走らせた CI）に、子の確かめが :data:`PROBE_TIMEOUT_S` を
超えただけで libx264 まで使えないと覚えると、アプリを閉じるまで書き出しの窓に候補が 1 つも
出なかった 時間切れは「分からない」として後で確かめ直し、子が落ちた物（#464）だけを覚え続ける

子の時間切れは本物では作りにくい（混み具合しだい）ので、子を 1 つ起こす所（``_probe_batch``）を
作り物に替える 落ちる子は :mod:`tests.engine.test_encoder_probe` と同じ作り物を使う
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from sashimono.engine import encoders
from tests.encoder_probe_jobs import broken_driver_job


@pytest.fixture(autouse=True)
def forget() -> Iterator[None]:
    """作り物の答えを後の試験へ漏らさない 漏れると、本物の libx264 が分からないままになる"""
    encoders.forget_probes()
    yield
    encoders.forget_probes()


class _Batches:
    """子を 1 つ起こすたびの作り物 ``slow`` の物は ``times`` 回まで時間切れにし、ほかは書ける"""

    def __init__(self, slow: set[str], times: int = 1) -> None:
        self.slow = slow
        self.times = times
        self.calls: list[list[str]] = []

    def __call__(
        self, names: list[str], verdicts: dict[str, bool], *, here: bool = True
    ) -> tuple[str | None, list[str]]:
        del here
        self.calls.append(list(names))
        for name in names:
            if name in self.slow and self.times > 0:
                self.times -= 1
                return encoders.TIMED_OUT, [name]
            verdicts[name] = True
        return None, []


@pytest.fixture
def batches(monkeypatch: pytest.MonkeyPatch) -> _Batches:
    created = _Batches({"libx264"})
    monkeypatch.setattr(encoders, "_probe_batch", created)
    return created


def test_a_timeout_is_not_remembered_as_unusable(batches: _Batches) -> None:
    # 使えないと覚えると、混んでいただけなのにアプリを閉じるまで CPU でも書き出せない
    assert encoders.usable_encoders(["libx264"]) == []
    assert encoders.unsettled() == ["libx264"]
    assert "libx264" not in dict(encoders.remembered().verdicts)
    assert encoders.probe_troubles()["libx264"] == encoders.TIMED_OUT


def test_a_timeout_is_checked_again_later_and_becomes_usable(
    batches: _Batches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """時間を置いて問われたら確かめ直し、間に合えば使える物になって理由も消える"""
    encoders.usable_encoders(["libx264"])
    monkeypatch.setattr(encoders, "UNSETTLED_RETRY_AFTER_S", 0.0)
    assert encoders.usable_encoders(["libx264"]) == ["libx264"]
    assert encoders.unsettled() == []
    assert encoders.probe_troubles() == {}


def test_a_timeout_is_not_checked_again_right_away(batches: _Batches) -> None:
    """置く間の内は確かめ直さない 窓は待たずに開く（:func:`usable_encoders_now` が答える）

    すぐに確かめ直すと、本当に固まる駆動の機械では窓を開くたびに 15 秒待たせる
    """
    encoders.usable_encoders(["libx264"])
    assert encoders.usable_encoders(["libx264"]) == []
    assert encoders.usable_encoders_now(["libx264"]) == []
    assert batches.calls == [["libx264"]]


def test_the_rest_are_checked_in_the_same_round(batches: _Batches) -> None:
    # 時間切れの物を残りに入れたままにすると、同じ物で時間切れの子を起こし続けて戻らない
    assert encoders.usable_encoders(["libx264", "h264_nvenc"]) == ["h264_nvenc"]
    assert batches.calls == [["libx264", "h264_nvenc"], ["h264_nvenc"]]


def test_repeated_timeouts_are_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """続けて時間切れになる物は、固まる駆動として使えない物と覚え、もう待たせない"""
    created = _Batches({"h264_nvenc"}, times=encoders.UNSETTLED_ATTEMPTS)
    monkeypatch.setattr(encoders, "_probe_batch", created)
    monkeypatch.setattr(encoders, "UNSETTLED_RETRY_AFTER_S", 0.0)
    for _ in range(encoders.UNSETTLED_ATTEMPTS):
        assert encoders.usable_encoders(["h264_nvenc"]) == []
    assert encoders.unsettled() == []
    assert dict(encoders.remembered().verdicts)["h264_nvenc"] is False
    assert "回続けて" in encoders.probe_troubles()["h264_nvenc"]
    encoders.usable_encoders(["h264_nvenc"])
    assert len(created.calls) == encoders.UNSETTLED_ATTEMPTS


def test_the_button_checks_again_right_away(batches: _Batches) -> None:
    # 窓の〔確かめ直す〕を押しても置く間を待たされると、押しても何も変わらない
    encoders.usable_encoders(["libx264"])
    encoders.retry_unsettled()
    assert encoders.usable_encoders_now(["libx264"]) is None
    assert encoders.usable_encoders(["libx264"]) == ["libx264"]


def test_a_crash_is_still_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    """子が落ちた物は時間を置いても確かめ直さない 確かめ直すと、壊れた駆動を何度も開く（#464）"""
    monkeypatch.setattr(encoders, "_probe_job", broken_driver_job)
    monkeypatch.setattr(encoders, "UNSETTLED_RETRY_AFTER_S", 0.0)
    assert encoders.usable_encoders(["crash_nvenc"]) == []
    assert encoders.unsettled() == []
    assert dict(encoders.remembered().verdicts)["crash_nvenc"] is False


def test_the_export_child_does_not_check_an_unsettled_one_again(batches: _Batches) -> None:
    """書き出しの子へ渡す写しにも分からない物を載せる 子が始めに確かめ直して 15 秒待たせない"""
    encoders.usable_encoders(["libx264"])
    memory = encoders.remembered()
    assert memory.unsettled == ("libx264",)
    encoders.forget_probes()
    encoders.remember(memory)
    assert encoders.usable_encoders_now(["libx264"]) == []
    assert batches.calls == [["libx264"]]


def test_the_window_does_not_wait_for_a_running_check() -> None:
    """書き出しの窓が読む・押す所は、確かめの錠を待たない

    待つと、走っている確かめが終わるまで（候補ごとに 15 秒）画面ごと固まる（PR #565 の指摘）
    """
    import threading

    encoders._unsettled["h264_nvenc"] = (1, 0.0)
    done = threading.Event()

    def from_the_window() -> None:
        encoders.unsettled()
        encoders.retry_unsettled()
        done.set()

    with encoders._probe_lock:
        worker = threading.Thread(target=from_the_window)
        worker.start()
        assert done.wait(5), "確かめの錠を待った"
    worker.join()


def test_the_export_child_never_checks_an_unsettled_one(
    batches: _Batches, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 子は孫を起こせず、確かめ直すと時間の限り無くこの中で開く 置く間がたっても確かめない
    encoders.usable_encoders(["libx264"])
    memory = encoders.remembered()
    encoders.forget_probes()
    encoders.remember(memory)
    monkeypatch.setattr(encoders, "UNSETTLED_RETRY_AFTER_S", 0.0)
    assert encoders.usable_encoders(["libx264"]) == []
    assert batches.calls == [["libx264"]]
