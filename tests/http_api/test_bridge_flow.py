"""HTTP の API から本物のブリッジを通す（#507 承認と取り消しは :class:`ExternalBridge` に任せる）

画面のスレッドの代わりに、試験のスレッドがブリッジの仕事を拾い、許可の窓に決めた答えを返す
（``tests/ai/test_remote_edits.py`` の :class:`Screen`）
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sashimono.ai.outbound import ASKED, SendChoice
from sashimono.ai.remote import ExternalBridge
from sashimono.core.commands import AddNotes
from sashimono.core.commands.history import Author
from sashimono.core.model import Note
from sashimono.http_api.app import create_app
from sashimono.http_api.service import ApiService
from tests.ai.conftest import FakeHost
from tests.ai.test_remote_edits import Screen
from tests.waiting import GUARD_SECONDS, wait_until

PORT = 47998
TOKEN = "bridge-flow-token"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Sashimono-Client": "flow-test"}


@dataclass
class Http:
    host: FakeHost
    bridge: ExternalBridge
    screen: Screen
    service: ApiService
    client: TestClient


@pytest.fixture
def http(host: FakeHost) -> Iterator[Http]:
    bridge = ExternalBridge(host)
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    bridge.wait_seconds = 60.0
    service = ApiService(bridge.invoke)
    app = create_app(service, token=TOKEN, port=PORT, wait_seconds=lambda: bridge.wait_seconds)
    screen = Screen(bridge)
    screen.start()
    try:
        with TestClient(
            app, base_url=f"http://127.0.0.1:{PORT}", client=("127.0.0.1", 1)
        ) as client:
            yield Http(host, bridge, screen, service, client)
    finally:
        screen.close()
        service.close()
        bridge.cancel()


def test_an_allowed_edit_lands_as_one_undoable_step(http: Http) -> None:
    """HTTP の層で編集を動かすと、許可の窓も取り消しの段も出し所の名前も付かない"""
    labels = http.host.document.history_labels
    response = http.client.post(
        "/v1/operations/add_text", headers=AUTH, json={"text": "HTTP から", "at_frame": 0}
    )
    assert response.status_code == 200, response.json()
    after = http.host.document.history_labels
    assert len(after) == len(labels) + 1
    assert after[-1].startswith("〔外の AI HTTP flow-test〕")
    assert http.host.document.undo_by is Author.EXTERNAL
    (approval,) = http.screen.approvals
    assert approval.tool == "add_text"
    assert "HTTP flow-test" in approval.source


def test_a_refused_edit_is_409_and_changes_nothing(http: Http) -> None:
    """断ったのに 200 で返ると、呼ぶ側は入ったと思い、作品は変わっていない"""
    http.screen.approve = lambda approval: False
    labels = http.host.document.history_labels
    response = http.client.post(
        "/v1/operations/add_text", headers=AUTH, json={"text": "断る", "at_frame": 0}
    )
    assert response.status_code == 409
    assert "許可しませんでした" in response.json()["message"]
    assert http.host.document.history_labels == labels


def test_reads_do_not_ask_for_approval(http: Http) -> None:
    """読み取りに許可の窓を出すと、HTTP から作品を読むたびに本人の手を止める"""
    response = http.client.post("/v1/operations/get_project", headers=AUTH, json={})
    assert response.status_code == 200
    assert "name" in response.json()["value"]
    assert http.screen.approvals == []


def test_cancelling_a_job_folds_the_approval_window(http: Http) -> None:
    """取り消したジョブの許可の窓が残ると、後から押した許可で、取り消したはずの編集が入る"""
    http.screen.approve = lambda approval: None
    labels = http.host.document.history_labels
    submitted = http.client.post(
        "/v1/jobs",
        headers=AUTH,
        json={"operation": "add_text", "arguments": {"text": "取り消す", "at_frame": 0}},
    )
    assert submitted.status_code == 202
    job_id = submitted.json()["id"]
    wait_until(lambda: len(http.screen.approvals) == 1, "許可の窓が出ない")
    http.client.delete(f"/v1/jobs/{job_id}", headers=AUTH)
    (approval,) = http.screen.approvals
    wait_until(approval.done.is_set, "許可の窓が畳まれない")
    assert approval.allow() is False

    def finished() -> bool:
        state = str(http.client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()["state"])
        return state != "running"

    wait_until(finished, "ジョブが終わらない")
    body = http.client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()
    assert body["state"] == "cancelled"
    assert body["error"]["status"] == "refused"
    assert http.host.document.history_labels == labels


def test_closing_the_api_refuses_a_waiting_edit(http: Http) -> None:
    """設定を切った後も待っている編集が残ると、許すと閉じた受け口からの編集が入る"""
    http.screen.approve = lambda approval: None
    labels = http.host.document.history_labels
    submitted = http.client.post(
        "/v1/jobs",
        headers=AUTH,
        json={"operation": "add_text", "arguments": {"text": "閉じる", "at_frame": 0}},
    )
    job_id = submitted.json()["id"]
    wait_until(lambda: len(http.screen.approvals) == 1, "許可の窓が出ない")
    started = time.monotonic()
    http.service.close()
    job = http.service.job(job_id)
    assert job is not None
    wait_until(lambda: job.state != "running", "ジョブが終わらない")
    assert time.monotonic() - started < GUARD_SECONDS
    assert job.state == "cancelled"
    assert http.host.document.history_labels == labels


def test_an_edit_that_started_but_did_not_finish_says_the_project_may_change(
    http: Http, monkeypatch: pytest.MonkeyPatch
) -> None:
    """画面が編集を始めた後に待ち切れなかった断り（409）の文に、作品が後で変わりうると書かないと、
    呼ぶ側は作品が変わっていないと見て同じ編集を頼み直し、2 回入る 仕様書の 409 の説明は
    この文の言い回しを手掛かりに案内している（tests/http_api/test_openapi.py）
    """
    release = threading.Event()
    started = threading.Event()
    apply = http.host.apply_commands

    def slow_apply(commands: list[Any], label: str) -> None:
        # 画面のスレッドが編集を始めた所で止める（重い処理の最中の形）
        started.set()
        release.wait(GUARD_SECONDS)
        apply(commands, label)

    monkeypatch.setattr(http.host, "apply_commands", slow_apply)
    http.bridge.call_timeout = 0.2
    labels = http.host.document.history_labels
    try:
        response = http.client.post(
            "/v1/operations/add_text", headers=AUTH, json={"text": "遅い", "at_frame": 0}
        )
    finally:
        release.set()
    assert started.is_set()
    assert response.status_code == 409
    body = response.json()
    assert body["status"] == "refused"
    assert "頼んだ操作は動き始めていて" in body["message"]
    # 断った後に、始めていた編集は作品に入る（だから読み直しを案内する）
    wait_until(
        lambda: len(http.host.document.history_labels) == len(labels) + 1,
        "始めていた編集が入らない",
    )


def test_unreadable_notes_are_not_there_over_http(http: Http) -> None:
    """HTTP の口だけ別の道で読ませると、本人が AI に読ませないと決めたメモが外へ出る（#691）"""
    hidden = Note(0, 0, "ZZ自分だけ", ai_readable=False)
    readable = Note(5, 0, "ZZ読める")
    http.host.document.execute(AddNotes((hidden, readable)), by=Author.PERSON)
    listed = http.client.post("/v1/operations/list_notes", headers=AUTH, json={})
    assert listed.status_code == 200, listed.json()
    assert "ZZ読める" in listed.text
    assert "ZZ自分だけ" not in listed.text and str(hidden.id) not in listed.text
    answers = [
        http.client.post("/v1/operations/delete_notes", headers=AUTH, json={"note_ids": [note_id]})
        for note_id in (str(hidden.id), "無いメモ")
    ]
    assert answers[0].status_code == answers[1].status_code != 200
    assert answers[0].text.replace(str(hidden.id), "無いメモ") == answers[1].text
    assert http.host.document.project.timeline.notes == (hidden, readable)
