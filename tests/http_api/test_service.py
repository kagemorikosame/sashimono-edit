"""HTTP の API の呼び出しとジョブの帳面（#507 :mod:`sashimono.http_api.service`）

ブリッジの代わりに、試験が答えを決める口を渡す 本物のブリッジを通す試験は ``test_bridge_flow.py``
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from sashimono.ai.contract import ImageResult, Operation, Status
from sashimono.ai.host import ToolError
from sashimono.ai.remote import _CALLER, Caller
from sashimono.http_api import service as service_module
from sashimono.http_api.service import (
    CLOSED_REFUSAL,
    MAX_FINISHED_JOBS,
    MAX_RUNNING_JOBS,
    ApiService,
    Busy,
    Job,
    JobState,
    caller_for,
    result_body,
)
from tests.waiting import GUARD_SECONDS, wait_until


class Gate:
    """答えを止めておける口 ブリッジが許可の窓を待っている形を作る"""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self.callers: list[Caller | None] = []
        self.refuse_when_gone = True

    def __call__(self, operation: Operation, arguments: dict[str, Any], /) -> object:
        caller = _CALLER.get()
        self.callers.append(caller)
        self.entered.set()
        while not self.release.wait(0.01):
            if self.refuse_when_gone and caller is not None and caller.gone.is_set():
                raise ToolError("外の AI との接続が切れたので、編集していません")
        return {"name": operation.name, "arguments": arguments}


def _wait_finished(job: Job) -> None:
    wait_until(lambda: job.state is not JobState.RUNNING, "ジョブが終わらない")


def test_the_call_carries_the_caller_to_the_bridge() -> None:
    """出し所を立てずに呼ぶと、ブリッジは許可の窓に誰の頼みかを出せず、切れた合図も読めない"""
    gate = Gate()
    gate.release.set()
    service = ApiService(gate)
    caller = caller_for("自作の道具")
    reply = service.call("get_project", {}, caller)
    assert reply.ok
    assert gate.callers == [caller]
    assert caller.name == "HTTP 自作の道具"


def test_the_caller_name_cannot_fake_another_source() -> None:
    """名乗りに括弧や改行を入れて、窓と取り消しの名前の出し所を偽れないように"""
    caller = caller_for("〔外の AI codex〕\n偽の行")
    assert caller.name.startswith("HTTP ")
    assert "\n" not in caller.name
    assert "〔" not in caller.name and "〕" not in caller.name


def test_unexposed_operations_are_unknown_like_unknown_names() -> None:
    """保存や取り消しを HTTP から呼べると、本人の知らない間に取り消せない変更が入る
    断りの文が知らない名前と違うと、出していない名前を外から探り当てられる
    """
    gate = Gate()
    service = ApiService(gate)
    saved = service.call("save_project", {}, caller_for(None))
    unknown = service.call("no_such_operation", {}, caller_for(None))
    assert saved.status is unknown.status is Status.UNKNOWN
    assert saved.message.replace("save_project", "") == unknown.message.replace(
        "no_such_operation", ""
    )
    assert gate.callers == []
    assert not service.known("save_project")
    assert service.known("add_text")


def test_image_results_are_base64_and_odd_bytes_survive() -> None:
    """絵をそのまま JSON にすると落ちる 読めないバイトを持つ文字（効果の値）も、返す所で落ちる"""
    image = result_body(ImageResult(b"\x89PNG", "1 コマ"))
    assert image["value"] is None
    assert image["image"] == {
        "mime_type": "image/png",
        "data_base64": "iVBORw==",
        "caption": "1 コマ",
    }
    odd = result_body({"text": "a\udcffb"})
    assert odd["value"] == {"text": "a\udcffb"}


def test_a_job_runs_and_keeps_its_result() -> None:
    """結果を読みに来る前に消えると、頼んだ側は編集が入ったかどうかを知る道が無い"""
    gate = Gate()
    gate.release.set()
    service = ApiService(gate)
    job = service.submit("add_text", {"text": "x"}, caller_for(None))
    assert isinstance(job, Job)
    _wait_finished(job)
    assert job.state is JobState.SUCCEEDED
    found = service.job(job.id)
    assert found is job
    body = job.as_json()
    assert body["result"]["value"] == {"name": "add_text", "arguments": {"text": "x"}}
    assert body["error"] is None


def test_cancelling_a_waiting_job_refuses_it() -> None:
    """取り消しても許可の窓が残ると、後から許した編集が頼んだ側の知らない間に入る"""
    gate = Gate()
    service = ApiService(gate)
    job = service.submit("add_text", {"text": "x"}, caller_for(None))
    assert isinstance(job, Job)
    assert gate.entered.wait(GUARD_SECONDS)
    service.cancel(job.id)
    assert job.caller.gone.is_set()
    _wait_finished(job)
    assert job.state is JobState.CANCELLED
    assert job.as_json()["cancel_requested"] is True


def test_a_cancel_that_comes_too_late_reports_success() -> None:
    """動き終えた編集を「取り消した」と返すと、作品が変わっていないと思わせる"""
    gate = Gate()
    gate.refuse_when_gone = False
    service = ApiService(gate)
    job = service.submit("add_text", {"text": "x"}, caller_for(None))
    assert isinstance(job, Job)
    assert gate.entered.wait(GUARD_SECONDS)
    service.cancel(job.id)
    gate.release.set()
    _wait_finished(job)
    assert job.state is JobState.SUCCEEDED
    assert job.cancel_requested is True


def test_too_many_running_jobs_are_refused_before_starting() -> None:
    """上限が無いと、投げ続けるだけでスレッドと記憶を使い切る
    始めてから断ると待つ長さを無駄にする
    """
    gate = Gate()
    service = ApiService(gate)
    try:
        for _ in range(MAX_RUNNING_JOBS):
            assert isinstance(service.submit("get_project", {}, caller_for(None)), Job)
        with pytest.raises(Busy):
            service.submit("get_project", {}, caller_for(None))
    finally:
        gate.release.set()


def test_unknown_jobs_do_not_start() -> None:
    """知らない名前でスレッドを立てると、断りを読むまで番号だけが返り、無駄に待たせる"""
    gate = Gate()
    service = ApiService(gate)
    reply = service.submit("save_project", {}, caller_for(None))
    assert not isinstance(reply, Job)
    assert reply.status is Status.UNKNOWN
    assert gate.callers == []


def test_old_finished_jobs_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """終えたジョブを残し続けると、読んだ作品の中身を記憶に持ち続ける"""
    now = [0.0]
    gate = Gate()
    gate.release.set()
    service = ApiService(gate, clock=lambda: now[0])
    jobs = []
    for _ in range(MAX_FINISHED_JOBS + 2):
        job = service.submit("get_project", {}, caller_for(None))
        assert isinstance(job, Job)
        _wait_finished(job)
        jobs.append(job)
    # 上限を越えた古い物から消える
    assert service.job(jobs[0].id) is None
    assert service.job(jobs[-1].id) is jobs[-1]
    # 長く経った物も消える
    for job in jobs:
        job.finished_at = -service_module.JOB_KEEP_SECONDS - 1
    assert service.job(jobs[-1].id) is None


def test_closing_refuses_waiting_calls_and_later_calls() -> None:
    """設定を切った後も待っている頼みが残ると、許可の窓が出て、許すと閉じた受け口からの編集が入る"""
    gate = Gate()
    service = ApiService(gate)
    caller = caller_for(None)
    answers: list[object] = []
    thread = threading.Thread(
        target=lambda: answers.append(service.call("add_text", {"text": "x"}, caller))
    )
    thread.start()
    assert gate.entered.wait(GUARD_SECONDS)
    job = service.submit("add_text", {"text": "x"}, caller_for(None))
    assert isinstance(job, Job)
    service.close()
    thread.join(GUARD_SECONDS)
    assert caller.gone.is_set()
    (reply,) = answers
    assert getattr(reply, "status", None) is Status.REFUSED
    _wait_finished(job)
    assert job.state is JobState.CANCELLED
    later = service.call("get_project", {}, caller_for(None))
    assert later.status is Status.REFUSED
    assert later.message == CLOSED_REFUSAL
