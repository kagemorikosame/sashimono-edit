"""設定「外の AI からの接続を受け付ける」（#559 ``Preferences.ai_external_access``）"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from sashimono.ai.bridge import Approval
from sashimono.ai.host import ToolError
from sashimono.ai.operations import find_operation
from sashimono.ai.outbound import Outbound, SendAnswer, SendChoice, SendRequest
from sashimono.ai.remote_clients import ConnectAnswer
from sashimono.core.model import MediaItem, Transcript
from sashimono.external import pipe
from sashimono.external.limits import WAIT_CHOICES
from sashimono.ui.chat import ChatPanel
from sashimono.ui.workspace import Preferences
from tests.ai.conftest import FakeHost, make_loaded
from tests.ai.remote_clients_helpers import session_token
from tests.ipc_names import fresh_endpoint
from tests.ui.test_chat_panel import _ready
from tests.waiting import wait_until


def test_it_is_off_from_the_start() -> None:
    """既定が入だと、知らない人の保存していない作品まで、頼んでいないプログラムに読まれる"""
    assert Preferences().ai_external_access is False


def test_the_choice_survives_a_restart(tmp_path: Path) -> None:
    """保存し忘れると、入れたはずの受け口が次の起動で開かない"""
    from sashimono.ui.workspace import PreferenceStore

    store = PreferenceStore(tmp_path / "preferences.json")
    store.save(Preferences(ai_external_access=True))
    assert store.load().ai_external_access is True


@pytest.mark.parametrize("value", [True, False])
def test_the_settings_dialog_keeps_it(qt_application: QApplication, value: bool) -> None:
    """設定の窓に出し忘れると、開いて OK を押しただけで既定に戻る"""
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    dialog = PreferencesDialog(Preferences(ai_external_access=value))
    try:
        assert dialog.preferences().ai_external_access is value
    finally:
        dialog.deleteLater()


@pytest.fixture
def panel(
    qt_application: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    video_media: MediaItem,
    transcript: Transcript,
) -> Iterator[tuple[ChatPanel, str]]:
    del qt_application
    if not pipe.supported():
        pytest.skip("この OS には外の AI の通り道が無い")
    _ready(monkeypatch)
    # 本人が起こしているアプリの受け口とぶつからない名前にする
    name = fresh_endpoint()
    monkeypatch.setattr(pipe, "pipe_name", lambda sid=None: name)
    monkeypatch.setattr(pipe, "_targets", lambda: [name])
    widget = ChatPanel(FakeHost(make_loaded(video_media, transcript)))
    # 接続を許すかの窓（#561）は確かめる試験だけが答えを変える ほかは「この接続の間だけ」
    widget.ask_connect = lambda _parent, _request: ConnectAnswer.ONCE
    try:
        yield widget, name
    finally:
        widget.close_session()
        widget.deleteLater()


def test_the_panel_opens_and_closes_the_pipe(panel: tuple[ChatPanel, str]) -> None:
    """切っても受け口が残ると、断ったつもりの人の作品が外から読める 入れても開かないと繋がらない"""
    widget, name = panel
    widget.apply_preferences(Preferences())
    assert not widget.external_listening
    with pytest.raises(pipe.NotRunningError):
        pipe.request({"method": "hello"}, name=name)
    widget.apply_preferences(Preferences(ai_external_access=True))
    assert widget.external_listening
    assert pipe.request({"method": "hello"}, name=name)["ok"] is True
    widget.apply_preferences(Preferences(ai_external_access=False))
    assert not widget.external_listening
    with pytest.raises(pipe.NotRunningError):
        pipe.request({"method": "hello"}, name=name)


def test_closing_the_panel_closes_the_pipe(panel: tuple[ChatPanel, str]) -> None:
    """窓を閉じても受け口が残ると、閉じたアプリへ繋いだ外の AI が答えを待ち続ける"""
    widget, name = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    widget.close_session()
    with pytest.raises(pipe.NotRunningError):
        pipe.request({"method": "hello"}, name=name)


def test_a_taken_name_is_shown(panel: tuple[ChatPanel, str]) -> None:
    """開けなかった訳を出さないと、設定を入れたのに繋がらない訳が分からない"""
    widget, name = panel
    holder = pipe.PipeServer(lambda message: pipe.reply_ok({}), name=name)
    holder.start()
    shown: list[str] = []
    widget.status_message.connect(shown.append)
    try:
        widget.apply_preferences(Preferences(ai_external_access=True))
    finally:
        holder.stop()
    assert not widget.external_listening
    assert any("先にあります" in message for message in shown)


def test_an_outside_call_is_read_on_the_ui_thread_and_asks_before_sending(
    panel: tuple[ChatPanel, str],
) -> None:
    """外の AI の呼び出しが送る前の確かめを飛ばすと、断った名前や本文が別の AI へ渡る
    確かめはアプリの中の会話のブリッジと分ける Claude へ送ると答えた物を黙って別の AI へ送らない
    """
    widget, name = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    asked: list[SendRequest] = []

    def answer(_parent: object, request: SendRequest) -> SendAnswer:
        asked.append(request)
        return SendAnswer.UNTIL_CLOSE

    widget.ask_send = answer
    answer_box = _read_project(widget, name)
    assert answer_box["result"]["isError"] is False, answer_box
    assert [request.tool for request in asked] == ["get_project"]
    assert any("外の AI" in text for _, text in widget._log)
    # アプリの中の会話の答えには混ぜない
    assert widget._bridge.may_send(Outbound.FILES) is False
    assert widget._external_bridge.may_send(Outbound.FILES) is True


def test_the_send_settings_reach_the_outside_bridge(panel: tuple[ChatPanel, str]) -> None:
    """当て忘れると、設定で「尋ねずに送る」にした物も外の AI の分だけ毎回尋ねる"""
    widget, _ = panel
    preferences = Preferences(ai_send_files=SendChoice.ALLOW.value)
    widget.apply_preferences(preferences)
    assert widget._external_bridge.send_choices == preferences.send_choices()


def test_turning_it_off_folds_waiting_calls_and_on_again_works(
    panel: tuple[ChatPanel, str],
) -> None:
    """切っても受け付けた呼び出しが残ると、切った後に作品を読んで答えたり、送ってよいかの窓が出たりする
    入れ直したときに畳みを解かないと、以後の外の呼び出しがすべて断られる
    """
    widget, name = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    before = widget._external_bridge
    widget.apply_preferences(Preferences(ai_external_access=False))
    # 切ったら前のブリッジは中断したまま捨て、新しい物へ取り替える
    assert widget._external_bridge is not before
    asked: list[SendRequest] = []

    def answer(_parent: object, request: SendRequest) -> SendAnswer:
        asked.append(request)
        return SendAnswer.UNTIL_CLOSE

    widget.ask_send = answer
    operation = find_operation("get_project")
    assert operation is not None
    with pytest.raises(ToolError, match="中断"):
        before.invoke(operation, {})
    widget._poll()
    assert asked == []

    widget.apply_preferences(Preferences(ai_external_access=True, ai_send_files="allow"))
    reply = _read_project(widget, name)
    assert reply["result"]["isError"] is False, reply


def test_a_call_queued_before_turning_off_never_runs(panel: tuple[ChatPanel, str]) -> None:
    """切る前に積まれた呼び出しが、画面の仕事を拾う前に入れ直したときに動くと、切ったはずの
    問いに作品の中身で答える
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True, ai_send_files="allow"))
    operation = find_operation("get_project")
    assert operation is not None
    bridge = widget._external_bridge
    box: dict[str, object] = {}
    done = threading.Event()

    def call() -> None:
        try:
            box["value"] = bridge.invoke(operation, {})
        except ToolError as exc:
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=call, daemon=True).start()
    # 画面の仕事として積まれるまで待つ（ここでは拾わない）
    wait_until(lambda: not bridge._work.empty(), "外の呼び出しが積まれる")
    widget.apply_preferences(Preferences(ai_external_access=False))
    widget.apply_preferences(Preferences(ai_external_access=True, ai_send_files="allow"))
    wait_until(done.is_set, "積まれた呼び出しの終わり", step=widget._poll)
    assert "value" not in box
    assert "中断" in str(box["error"])


def _read_project(widget: ChatPanel, name: str) -> dict[str, Any]:
    """パイプから get_project を呼び、画面のスレッドの仕事を拾いながら答えを待つ
    繋ぐ所の失敗は答えと分けて持ち、どちらで終わったかを見分けて落とす
    """
    # 札の無い呼び出しは断る（#561） 名乗ってから呼ぶ
    token = session_token(name)
    box: dict[str, Any] = {}
    done = threading.Event()

    def call() -> None:
        try:
            box["answer"] = pipe.request(
                {
                    "method": "tools/call",
                    "params": {"name": "get_project", "arguments": {}, "session": token},
                },
                name=name,
            )
        except pipe.PipeError as exc:
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=call, daemon=True).start()
    # 見張りの時計の代わり ここが画面のスレッド
    wait_until(done.is_set, "外の呼び出しの答え", step=widget._poll)
    assert "error" not in box, box["error"]
    answer = box["answer"]
    assert isinstance(answer, dict)
    return answer


def test_late_work_for_the_old_bridge_never_runs(panel: tuple[ChatPanel, str]) -> None:
    """中断を見た後で積む途中だった古い仕事が、入れ直した後に画面のスレッドで動くと、切った後の
    問いに作品の中身で答える 切ったら古いブリッジは捨て、画面は新しい物だけを拾う
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    before = widget._external_bridge
    widget.apply_preferences(Preferences(ai_external_access=False))
    widget.apply_preferences(Preferences(ai_external_access=True))
    ran: list[bool] = []
    # 中断を見て通り過ぎた後に積む所を真似る（中断の印を戻してから積む）
    before._cancel.clear()
    done = threading.Event()

    def late() -> None:
        with contextlib.suppress(ToolError):
            before.call(lambda: ran.append(True))
        done.set()

    before.call_timeout = 0.5
    threading.Thread(target=late, daemon=True).start()
    wait_until(lambda: not before._work.empty() or done.is_set(), "古い仕事が積まれる")
    for _ in range(5):
        widget._poll()
    wait_until(done.is_set, "古い仕事を待つ側が諦める")
    assert ran == []
    before.cancel()


def test_turning_it_off_folds_calls_even_after_the_listener_ended(
    panel: tuple[ChatPanel, str],
) -> None:
    """受け付けのスレッドが先に終わっていても、切ったら受け付けた呼び出しを畳む 受け付けの様子で
    見ると、残った呼び出しが切った後に画面のスレッドで動き、送ってよいかの窓が出る
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    before = widget._external_bridge
    server = widget._remote._server
    assert server is not None
    server.stop()
    assert not widget.external_listening
    widget.apply_preferences(Preferences(ai_external_access=False))
    assert widget._external_bridge is not before
    operation = find_operation("get_project")
    assert operation is not None
    with pytest.raises(ToolError, match="中断"):
        before.invoke(operation, {})


def test_answers_until_close_survive_turning_it_off_and_on(panel: tuple[ChatPanel, str]) -> None:
    """切って入れ直しただけで「アプリを閉じるまで」の答えが消えると、閉じていないのにまた尋ねる
    アプリの中の AI の答えとは混ぜない
    """
    widget, name = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    asked: list[SendRequest] = []

    def answer(_parent: object, request: SendRequest) -> SendAnswer:
        asked.append(request)
        return SendAnswer.UNTIL_CLOSE

    widget.ask_send = answer
    assert _read_project(widget, name)["result"]["isError"] is False
    assert len(asked) == 1
    widget.apply_preferences(Preferences(ai_external_access=False))
    widget.apply_preferences(Preferences(ai_external_access=True))
    # 前の接続のスレッドが残っている間は受け口を開き直せず、見張りの時計が後で開く 開くのを
    # 待たずに繋ぐと、受け口の無い所へ繋いで NotRunningError で落ちる（3 OS の CI で時々）
    wait_until(lambda: widget.external_listening, "受け口の開き直し", step=widget._poll)
    assert _read_project(widget, name)["result"]["isError"] is False
    assert len(asked) == 1
    assert widget._external_bridge.may_send(Outbound.FILES) is True
    assert widget._bridge.may_send(Outbound.FILES) is False


def test_a_call_paused_after_the_check_never_reaches_the_new_bridge(
    panel: tuple[ChatPanel, str],
) -> None:
    """世代を照らした直後・ブリッジへ渡す前に切って入れ直したとき、前の呼び出しが新しい
    ブリッジへ渡ると、切ったはずの問いで送ってよいかの窓が出て作品を読む 新しい呼び出しは
    いつもどおり動く
    """
    widget, name = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    server = widget._remote._server
    assert server is not None
    paused = threading.Event()
    release = threading.Event()

    def after_check() -> None:
        if not paused.is_set():
            paused.set()
            release.wait()

    # 名乗りは止める口を付ける前に済ませる 後にすると、名乗りの 1 通が止める口で止まる（#561）
    token = session_token(name)
    server._after_check = after_check  # type: ignore[method-assign]  # この間で止める口
    asked: list[SendRequest] = []

    def answer(_parent: object, request: SendRequest) -> SendAnswer:
        asked.append(request)
        return SendAnswer.UNTIL_CLOSE

    widget.ask_send = answer
    # get_project が作品を読んだ回数（下見のために先に動く道も含む）
    operation = find_operation_or_fail("get_project")
    original_handler = operation.handler
    ran: list[bool] = []

    def counted(host: Any, arguments: dict[str, Any]) -> object:
        ran.append(True)
        return original_handler(host, arguments)

    object.__setattr__(operation, "handler", counted)  # 凍った操作の中身を試験の間だけ差し替える
    box: dict[str, Any] = {}
    done = threading.Event()

    def old_call() -> None:
        try:
            box["answer"] = pipe.request(
                {
                    "method": "tools/call",
                    "params": {"name": "get_project", "arguments": {}, "session": token},
                },
                name=name,
            )
        except pipe.PipeError as exc:
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=old_call, daemon=True).start()
    try:
        wait_until(paused.is_set, "前の呼び出しが照らし終える")
        widget.apply_preferences(Preferences(ai_external_access=False))
        widget.apply_preferences(Preferences(ai_external_access=True))
        # 前の接続が残っている間は開き直さない（入れたことは覚え、後で開き直す）
        assert not widget.external_listening
        release.set()
        wait_until(done.is_set, "前の呼び出しの終わり", step=widget._poll)
        for _ in range(5):
            widget._poll()
    except BaseException:
        object.__setattr__(operation, "handler", original_handler)
        raise
    finally:
        release.set()
    try:
        # 前の呼び出しは作品を読んでいない（窓も出ていない）
        assert ran == []
    except BaseException:
        object.__setattr__(operation, "handler", original_handler)
        raise
    assert asked == []
    assert "answer" not in box
    # 答えを受け取らずにパイプが閉じた（別の失敗で終わったのではない）
    assert isinstance(box.get("error"), pipe.PipeError)
    # 前の接続が終われば、見張りの時計が開き直す
    wait_until(lambda: widget.external_listening, "受け口の開き直し", step=widget._poll)
    try:
        reply = _read_project(widget, name)
    finally:
        object.__setattr__(operation, "handler", original_handler)
    assert reply["result"]["isError"] is False, reply
    assert [request.tool for request in asked] == ["get_project"]
    # 新しい呼び出しは作品を読む
    assert ran


@pytest.mark.parametrize("given", [SendAnswer.UNTIL_CLOSE, SendAnswer.DENY])
def test_an_answer_is_kept_even_if_turned_off_before_the_caller_wakes(
    panel: tuple[ChatPanel, str], given: SendAnswer
) -> None:
    """窓で答えた直後、待っている呼び出しが答えを覚える前に切って入れ直すと、答えが受け継がれず
    閉じていないのにまた尋ねる（送らない答えも消える） 窓の答えは画面のスレッドで覚える
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    widget.ask_send = lambda _parent, _request: given
    # 待っている呼び出しは無い（答えを覚えるのは画面だけ） 覚え漏れがそのまま見える
    widget._external_bridge._send_requests.put(
        SendRequest(tool="get_project", kinds=(Outbound.FILES,))
    )
    widget._check_send(external=True)
    widget.apply_preferences(Preferences(ai_external_access=False))
    widget.apply_preferences(Preferences(ai_external_access=True))
    expected = given is not SendAnswer.DENY
    assert widget._external_bridge.may_send(Outbound.FILES) is expected
    assert widget._external_bridge._pending_sends(find_operation_or_fail("get_project")) == []


def find_operation_or_fail(name: str) -> Any:
    operation = find_operation(name)
    assert operation is not None
    return operation


def test_a_waiting_caller_does_not_write_the_answer_back(panel: tuple[ChatPanel, str]) -> None:
    """答えを待っていた呼び出しが後から「アプリを閉じるまで」を覚えると、その間に設定で消した
    許しを書き戻し、送らない設定でも名前を伏せずに返す 覚えるのは画面だけ
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    bridge = widget._external_bridge
    assert bridge.screen_keeps_answers
    operation = find_operation_or_fail("get_project")
    done = threading.Event()

    def call() -> None:
        with contextlib.suppress(ToolError):
            bridge.invoke(operation, {})
        done.set()

    threading.Thread(target=call, daemon=True).start()
    taken: list[SendRequest] = []

    def take() -> bool:
        request = bridge.take_send_request()
        if request is not None:
            taken.append(request)
        return bool(taken)

    wait_until(take, "送ってよいかの問い", step=bridge.pump)
    # 画面を通さずに答える（画面が覚えなかった時の、呼び出しの側の振る舞いだけを見る）
    taken[0].reply(SendAnswer.UNTIL_CLOSE)
    wait_until(done.is_set, "呼び出しの終わり", step=bridge.pump)
    assert bridge.answered(Outbound.FILES) is None


def test_a_queued_question_is_not_asked_again_after_a_refusal(
    panel: tuple[ChatPanel, str],
) -> None:
    """先に積まれた問いの後で「送らない」と答えたのに、後の問いでまた窓を出すと、アプリを閉じる
    まで尋ねない約束を破る
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    asked: list[SendRequest] = []

    def answer(_parent: object, request: SendRequest) -> SendAnswer:
        asked.append(request)
        return SendAnswer.DENY

    widget.ask_send = answer
    first = SendRequest(tool="get_project", kinds=(Outbound.FILES,))
    second = SendRequest(tool="list_clips", kinds=(Outbound.FILES,))
    widget._external_bridge._send_requests.put(first)
    widget._external_bridge._send_requests.put(second)
    widget._check_send(external=True)
    widget._check_send(external=True)
    assert asked == [first]
    assert second.answer is SendAnswer.DENY


def test_closing_folds_queued_outside_work(panel: tuple[ChatPanel, str]) -> None:
    """窓を閉じても積まれた外の呼び出しを中断として返さないと、見張りの時計が止まった後、
    呼び出しが待つ上限まで答えを待ち続ける
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True, ai_send_files="allow"))
    bridge = widget._external_bridge
    box: dict[str, object] = {}
    done = threading.Event()

    def call() -> None:
        try:
            box["value"] = bridge.invoke(find_operation_or_fail("get_project"), {})
        except ToolError as exc:
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=call, daemon=True).start()
    wait_until(lambda: not bridge._work.empty(), "外の呼び出しが積まれる")
    widget.close_session()
    wait_until(done.is_set, "積まれた呼び出しの終わり")
    assert "中断" in str(box["error"])


def test_a_refusal_is_kept_before_the_waiting_caller_wakes(panel: tuple[ChatPanel, str]) -> None:
    """答えを渡して待っている呼び出しを起こしてから覚えると、起きた呼び出しが前の答え（呼び出し
    ごとに尋ねる設定へ変える前の「送る」）を読み、今「送らない」と答えた物を送りうる
    """
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    bridge = widget._external_bridge
    earlier = SendRequest(tool="get_subtitles", kinds=(Outbound.TEXT,))
    bridge.note_send_answer(earlier, SendAnswer.UNTIL_CLOSE)
    bridge.ask_each_call = True
    request = SendRequest(tool="get_subtitles", kinds=(Outbound.TEXT,), each_call=True)
    seen: list[bool | None] = []

    def caller() -> None:
        request.done.wait()
        seen.append(bridge.answered(Outbound.TEXT))

    waiter = threading.Thread(target=caller, daemon=True)
    waiter.start()
    assert bridge.answer_send(request, SendAnswer.DENY)
    wait_until(lambda: not waiter.is_alive(), "起きた呼び出しが答えを読む")
    assert seen == [False]


def test_an_answer_to_a_folded_question_is_not_kept(panel: tuple[ChatPanel, str]) -> None:
    """中断か時間切れで畳まれた問いへの答えを覚えると、誰も受け取らなかった答えが残る"""
    widget, _ = panel
    bridge = widget._external_bridge
    request = SendRequest(tool="get_project", kinds=(Outbound.FILES,))
    request.give_up("時間切れ")
    assert not bridge.answer_send(request, SendAnswer.UNTIL_CLOSE)
    assert bridge.answered(Outbound.FILES) is None


def test_the_outside_question_names_the_outside_ai_not_anthropic(
    panel: tuple[ChatPanel, str],
) -> None:
    """外の AI の問いの窓に送り先を Anthropic と書くと、本人は Claude へ送るつもりで、繋いだ別の
    会社の AI へ作品の中身を渡す アプリの中の AI の窓の文は変えない
    """
    from PySide6.QtWidgets import QLabel

    from sashimono.ui.chat.send_consent import SendConsentDialog

    widget, _ = panel
    widget.apply_preferences(Preferences(ai_external_access=True))
    bridge = widget._external_bridge
    operation = find_operation_or_fail("get_project")
    done = threading.Event()

    def call() -> None:
        with contextlib.suppress(ToolError):
            bridge.invoke(operation, {})
        done.set()

    threading.Thread(target=call, daemon=True).start()
    taken: list[SendRequest] = []

    def take() -> bool:
        request = bridge.take_send_request()
        if request is not None:
            taken.append(request)
        return bool(taken)

    try:
        wait_until(take, "送ってよいかの問い", step=bridge.pump)
        outside = taken[0]
        # 受け口を通さずに呼んだので名乗りは無い 名乗りの無い外の AI でも送り先を書き分ける
        assert outside.source == "名乗り無し"
        text = outside.text()
        assert "Anthropic" not in text
        assert f"外の AI（{outside.source}）" in text
        dialog = SendConsentDialog(outside)
        try:
            labels = [label.text() for label in dialog.findChildren(QLabel)]
            assert any(f"外の AI（{outside.source}）へ" in label for label in labels)
            assert not any("Anthropic" in label for label in labels)
        finally:
            dialog.deleteLater()
    finally:
        for request in taken:
            request.give_up("試験の終わり")
        wait_until(done.is_set, "呼び出しの終わり", step=bridge.pump)
    inside = SendRequest(tool="get_project", kinds=(Outbound.FILES,))
    assert "Anthropic" in inside.text()
    assert widget._bridge._origin() == ("", None)


# --- 外の AI の編集（#560） ---


def test_outside_auto_approval_is_off_and_the_wait_fits_codex() -> None:
    """自動で承認が入のままだと、知らない間に外から作品が変わる 待つ長さが外の AI の待ち
    （Codex の既定は約 60 秒）より長いと、窓に答えた結果が届かない
    """
    plain = Preferences()
    assert plain.ai_external_auto_approve is False
    assert plain.ai_external_wait_seconds < 60
    assert plain.ai_external_wait_seconds in WAIT_CHOICES


def test_the_outside_choices_survive_a_restart(tmp_path: Path) -> None:
    """保存し忘れると、選んだ自動の承認と待つ長さが次の起動で戻る 知らない値は既定へ戻す"""
    from sashimono.ui.workspace import PreferenceStore

    store = PreferenceStore(tmp_path / "preferences.json")
    store.save(Preferences(ai_external_auto_approve=True, ai_external_wait_seconds=180))
    loaded = store.load()
    assert loaded.ai_external_auto_approve is True
    assert loaded.ai_external_wait_seconds == 180
    store.save(Preferences(ai_external_wait_seconds=7))
    assert store.load().ai_external_wait_seconds == Preferences().ai_external_wait_seconds


@pytest.mark.parametrize(("approve", "wait"), [(True, 90), (False, 600)])
def test_the_settings_dialog_keeps_the_outside_choices(
    qt_application: QApplication, approve: bool, wait: int
) -> None:
    """設定の窓に出し忘れると、開いて OK を押しただけで既定に戻る"""
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    dialog = PreferencesDialog(
        Preferences(ai_external_auto_approve=approve, ai_external_wait_seconds=wait)
    )
    try:
        chosen = dialog.preferences()
        assert chosen.ai_external_auto_approve is approve
        assert chosen.ai_external_wait_seconds == wait
    finally:
        dialog.deleteLater()


def test_outside_auto_approval_is_apart_from_the_app_ai(panel: tuple[ChatPanel, str]) -> None:
    """同じ値にすると、アプリの中の AI に任せた人の作品を、外の AI が黙って変えられる"""
    widget, _ = panel
    widget.apply_preferences(Preferences(ai_auto_approve=True, ai_external_wait_seconds=90))
    assert widget._external_bridge.auto_approve is False
    assert widget._external_bridge.wait_seconds == 90
    widget.apply_preferences(Preferences(ai_external_auto_approve=True))
    assert widget._external_bridge.auto_approve is True


def test_the_app_ai_working_holds_outside_edits(panel: tuple[ChatPanel, str]) -> None:
    """応えている印を当てないと、アプリの中の AI の指示の途中に外の編集が割り込む"""
    widget, _ = panel
    widget._queued.append("指示")
    widget._poll()
    assert widget._edit_order.inside_working
    widget._queued.clear()
    widget._poll()
    assert not widget._edit_order.inside_working


def _call_from_outside(
    widget: ChatPanel, name: str, tool: str, arguments: dict[str, object]
) -> dict[str, object]:
    """外の AI と同じ道で 1 つ呼び、見張りの時計の代わりに _poll を回して答えを待つ"""
    box: dict[str, object] = {}
    done = threading.Event()
    client: dict[str, object] = {"name": "codex-test", "version": "1", "pid": 5}
    token = session_token(name, client)

    def call() -> None:
        try:
            box["answer"] = pipe.request(
                {
                    "method": "tools/call",
                    "params": {
                        "name": tool,
                        "arguments": arguments,
                        "client": client,
                        "session": token,
                    },
                },
                name=name,
            )
        finally:
            done.set()

    threading.Thread(target=call, daemon=True).start()
    wait_until(done.is_set, "外の呼び出しの答え", step=widget._poll)
    answer = box["answer"]
    assert isinstance(answer, dict)
    return answer


@pytest.mark.parametrize("answer", [True, False, None])
def test_an_outside_edit_asks_in_a_window_of_its_own(
    panel: tuple[ChatPanel, str], answer: bool | None
) -> None:
    """アプリの中の AI の箱で尋ねると、AI のパネルを畳んだ人には見えず、外の頼みに当たらない
    「以降は確認しない」も出る 許さなかった・閉じたなら作品は変えない
    """
    widget, name = panel
    widget.apply_preferences(
        Preferences(ai_external_access=True, ai_send_text=SendChoice.ALLOW.value)
    )
    asked: list[Approval] = []

    def ask(_parent: object, approval: Approval) -> bool | None:
        asked.append(approval)
        return answer

    widget.ask_external = ask
    host = widget._host
    labels = host.document.history_labels
    reply = _call_from_outside(widget, name, "add_text", {"text": "外から", "at_frame": 0})
    result = reply["result"]
    assert isinstance(result, dict)
    (approval,) = asked
    assert approval.source.startswith("codex-test")
    assert widget._approval is None, "アプリの中の AI の箱に出した"
    assert any("外の AI（codex-test" in text for _, text in widget._log)
    if answer:
        assert result["isError"] is False, result
        assert host.document.history_labels[-1].startswith("〔外の AI codex-test〕")
    else:
        assert result["isError"] is True
        assert host.document.history_labels == labels


def test_turning_it_off_while_the_window_is_open_changes_nothing(
    panel: tuple[ChatPanel, str],
) -> None:
    """窓を出している間に設定を切ってブリッジを取り替えても、古いブリッジの頼みを許して通すと、
    切った後に外から作品が変わる 取り替えるときの中断で、窓の頼みは畳まれていること
    """
    widget, name = panel
    widget.apply_preferences(
        Preferences(ai_external_access=True, ai_send_text=SendChoice.ALLOW.value)
    )
    asked: list[Approval] = []

    def turn_off_then_allow(_parent: object, approval: Approval) -> bool:
        asked.append(approval)
        old = widget._external_bridge
        widget.apply_preferences(Preferences(ai_external_access=False))
        assert widget._external_bridge is not old
        # 窓の中から本人が押した形 中断で畳まれているので通らない
        return True

    widget.ask_external = turn_off_then_allow
    host = widget._host
    labels = host.document.history_labels
    token = session_token(name, {"name": "codex-test", "version": "1", "pid": 5})
    done = threading.Event()

    def call() -> None:
        # 切った後の答えは届かない（受け口が答えずに閉じる） 届かなかった訳は見ない
        with contextlib.suppress(pipe.PipeError):
            pipe.request(
                {
                    "method": "tools/call",
                    "params": {
                        "name": "add_text",
                        "arguments": {"text": "切った後", "at_frame": 0},
                        "client": {"name": "codex-test", "version": "1", "pid": 5},
                        "session": token,
                    },
                },
                name=name,
            )
        done.set()

    threading.Thread(target=call, daemon=True).start()
    wait_until(done.is_set, "外の呼び出しの終わり", step=widget._poll)
    (approval,) = asked
    assert approval.done.is_set()
    assert approval.allowed is False
    assert "中断" in approval.reason
    assert host.document.history_labels == labels


def test_the_outside_windows_show_names_as_plain_text(qt_application: QApplication) -> None:
    """名乗りや引数を Qt が HTML として読むと、外の AI がタグで見た目を変えて窓の文面を偽れる
    締め切りの後に押した許しを窓が通すと、外の AI が諦めた後に作品が変わる（PR #566）
    """
    from PySide6.QtCore import Qt

    from sashimono.ui.chat.external_approval import ExternalApprovalDialog
    from sashimono.ui.chat.send_consent import SendConsentDialog

    del qt_application
    now = [100.0]
    approval = Approval(
        tool="add_text",
        summary="text=<b>太字</b>",
        arguments={},
        source="<i>codex</i>",
        deadline=110.0,
    )
    dialog = ExternalApprovalDialog(approval, clock=lambda: now[0])
    request = SendRequest(
        tool="get_project",
        kinds=(Outbound.FILES,),
        source="<i>codex</i>",
        deadline=time.monotonic() + 30,
    )
    consent = SendConsentDialog(request)
    try:
        for window in (dialog, consent):
            for label in window.findChildren(QLabel):
                if "codex" in label.text() or "太字" in label.text():
                    assert label.textFormat() is Qt.TextFormat.PlainText, label.text()
        now[0] = 111.0
        dialog.allow.click()
        assert dialog.allowed is None
    finally:
        dialog.deleteLater()
        consent.deleteLater()


def test_the_app_ai_is_marked_working_before_outside_calls_run(
    panel: tuple[ChatPanel, str],
) -> None:
    """見張りの時計の終わりで当てると、指示を受け付けた直後に来た外の編集が、待たずに動くか
    待たずに断られる（PR #566 の CodeRabbit の指摘） 外の呼び出しを動かす前に当てる
    """
    widget, _ = panel
    seen: list[bool] = []
    original = widget._external_bridge.pump

    def pump() -> None:
        seen.append(widget._edit_order.inside_working)
        original()

    widget._external_bridge.pump = pump  # type: ignore[method-assign]
    widget._queued.append("指示")
    widget._poll()
    assert seen == [True]
    widget._queued.clear()


def test_a_window_that_runs_out_says_so(qt_application: QApplication) -> None:
    """締め切りを窓が先に見て閉じたのに訳を付けないと、画面が本人が閉じたと見て、外の AI へ
    「許可しませんでした」「送らずに窓を閉じました」と返す（PR #566 の CodeRabbit の指摘）
    """
    from sashimono.ui.chat.external_approval import ExternalApprovalDialog
    from sashimono.ui.chat.send_consent import SendConsentDialog

    del qt_application
    now = [100.0]
    approval = Approval(tool="add_text", summary="", arguments={}, deadline=110.0)
    dialog = ExternalApprovalDialog(approval, clock=lambda: now[0])
    request = SendRequest(
        tool="get_project", kinds=(Outbound.FILES,), deadline=time.monotonic() + 30
    )
    consent = SendConsentDialog(request)
    try:
        now[0] = 111.0
        dialog.tick()
        assert approval.done.is_set() and not approval.allowed
        assert "締め切り" in approval.reason
        # 次の時計より前に「許可する」が押されたときも、時間切れの訳を残す
        late = Approval(tool="add_text", summary="", arguments={}, deadline=110.0)
        pressed = ExternalApprovalDialog(late, clock=lambda: now[0])
        try:
            pressed.allow.click()
            assert late.done.is_set() and not late.allowed
            assert "締め切り" in late.reason
        finally:
            pressed.deleteLater()
        request.deadline = time.monotonic() - 1
        consent.tick()
        assert request.done.is_set() and request.answer is None
        assert "締め切り" in request.reason
    finally:
        dialog.deleteLater()
        consent.deleteLater()


def test_the_outside_window_closes_itself_when_folded(qt_application: QApplication) -> None:
    """切れた・時間切れで畳まれた頼みの窓が残ると、押しても届かない許可のボタンが残る
    既定のボタンが許可だと、Enter を押しただけで作品が変わる
    """
    from sashimono.ui.chat.external_approval import ExternalApprovalDialog

    del qt_application
    approval = Approval(
        tool="add_text",
        summary="作品: 例",
        arguments={},
        source="codex-test",
        deadline=time.monotonic() + 30,
    )
    dialog = ExternalApprovalDialog(approval)
    try:
        assert dialog.deny.isDefault()
        assert not dialog.allow.isDefault()
        assert "秒で、許可せずに断ります" in dialog.remaining.text()
        dialog.show()
        approval.deny("外の AI との接続が切れました")
        dialog.tick()
        assert not dialog.isVisible()
        assert dialog.allowed is None
    finally:
        dialog.deleteLater()


def test_the_outside_send_window_says_where_it_goes(qt_application: QApplication) -> None:
    """アプリの中の AI と同じ問いだと、Claude へ送るつもりで別の会社の AI へ送る
    畳まれた後も窓が残ると、押しても届かない答えのボタンが残る
    """
    from sashimono.ui.chat.send_consent import SendConsentDialog

    del qt_application
    request = SendRequest(
        tool="get_project",
        kinds=(Outbound.FILES,),
        source="codex-test",
        deadline=time.monotonic() + 30,
    )
    dialog = SendConsentDialog(request)
    try:
        texts = [label.text() for label in dialog.findChildren(QLabel)]
        assert any(text.startswith("外の AI（codex-test）へ") for text in texts)
        assert dialog.remaining.isVisibleTo(dialog)
        dialog.show()
        request.give_up("外の AI との接続が切れました")
        dialog.tick()
        assert not dialog.isVisible()
        assert dialog.answer is None
    finally:
        dialog.deleteLater()
