"""外の AI の接続の許し・状態の表示・設定画面（#561）

本物のパイプと本物の ``--mcp`` の側（:class:`~sashimono.external.relay.PipeBackend`）を、この
プロセスの中で動かす 画面のスレッドの代わりに、試験が ``ChatPanel._poll`` を回す
パイプの名前は試験ごとに変える（既定の名前を使うと、本人が起こしているアプリや、並べて走る
ほかの試験とぶつかる #564）
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.ai.remote_clients import ConnectAnswer, ConnectRequest
from sashimono.core.model import MediaItem, Transcript
from sashimono.external import pipe
from sashimono.external.relay import PipeBackend
from sashimono.external.setup_text import (
    claude_code_command,
    codex_config,
    codex_tool_timeout,
    mcp_command,
)
from sashimono.ui.chat import ChatPanel
from sashimono.ui.workspace import Preferences
from tests.ai.conftest import FakeHost, make_loaded
from tests.ipc_names import fresh_endpoint
from tests.ui.test_chat_panel import _ready
from tests.waiting import wait_until

ON = Preferences(ai_external_access=True, ai_send_text="allow", ai_send_files="allow")


class Asked:
    """接続を許すかの窓の代わり 答えを決めておき、尋ねられた問いを残す"""

    def __init__(self, answer: ConnectAnswer | bool | None = ConnectAnswer.ONCE) -> None:
        self.answer = answer
        self.requests: list[ConnectRequest] = []

    def __call__(self, _parent: object, request: ConnectRequest) -> ConnectAnswer | bool | None:
        self.requests.append(request)
        return self.answer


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
    name = fresh_endpoint()
    monkeypatch.setattr(pipe, "pipe_name", lambda sid=None: name)
    monkeypatch.setattr(pipe, "_targets", lambda: [name])
    widget = ChatPanel(FakeHost(make_loaded(video_media, transcript)))
    try:
        yield widget, name
    finally:
        widget.close_session()
        widget.deleteLater()


def _connect(name: str, client_name: str = "codex-mcp-client") -> PipeBackend:
    """``--mcp`` の子と同じく名乗り、開けたままの 1 本を張る"""
    backend = PipeBackend(partial(pipe.request, name=name))
    backend.hello({"name": client_name, "version": "0.162.0"})
    return backend


def _call(widget: ChatPanel, backend: PipeBackend, tool: str = "get_project") -> dict[str, Any]:
    """道具を 1 つ呼び、画面のスレッドの代わりに _poll を回して答えを待つ"""
    box: dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        try:
            box["result"] = backend.call_tool(tool, {})
        finally:
            done.set()

    threading.Thread(target=run, daemon=True).start()
    wait_until(done.is_set, "外の AI の道具の呼び出し", step=widget._poll)
    result: dict[str, Any] = box["result"]
    return result


def _connected(widget: ChatPanel, count: int) -> None:
    wait_until(
        lambda: len(widget.external_clients.connected()) == count,
        f"繋がっている接続が {count} つになるの",
        step=widget._poll,
    )


def test_the_first_call_asks_and_the_answer_is_kept_for_the_connection(
    panel: tuple[ChatPanel, str],
) -> None:
    """尋ねずに通すと、本人が知らないプログラムに保存していない作品まで読まれる
    呼ぶたびに尋ねると、外の AI に任せた作業の間ずっと窓が出る
    """
    widget, name = panel
    widget.apply_preferences(ON)
    asked = Asked()
    widget.ask_connect = asked
    backend = _connect(name)
    try:
        # 名乗った（initialize）だけでは尋ねない 外の AI の起動の待ち（Codex は既定 10 秒）が切れる
        _connected(widget, 1)
        assert asked.requests == []
        assert _call(widget, backend)["isError"] is False
        assert _call(widget, backend, "list_clips")["isError"] is False
        (request,) = asked.requests
        assert request.name == "codex-mcp-client"
        assert "プロセス" in request.label
    finally:
        backend.close()


def test_a_refused_connection_reads_nothing_and_is_not_asked_again(
    panel: tuple[ChatPanel, str],
) -> None:
    """断ったのに読めると、断った意味が無い 断った接続に何度も尋ねると、窓が出続ける"""
    widget, name = panel
    widget.apply_preferences(ON)
    asked = Asked(False)
    widget.ask_connect = asked
    backend = _connect(name)
    try:
        first = _call(widget, backend)
        assert first["isError"] is True
        assert "断りました" in first["content"][0]["text"]
        assert "fps" not in first["content"][0]["text"]
        second = _call(widget, backend)
        assert second["isError"] is True
        assert len(asked.requests) == 1
    finally:
        backend.close()


def test_a_closed_window_is_asked_again_next_time(panel: tuple[ChatPanel, str]) -> None:
    """窓を閉じた（時間切れも）のを断ったのと同じにすると、うっかり閉じた接続が二度と使えない"""
    widget, name = panel
    widget.apply_preferences(ON)
    asked = Asked(None)
    widget.ask_connect = asked
    backend = _connect(name)
    try:
        assert _call(widget, backend)["isError"] is True
        asked.answer = ConnectAnswer.ONCE
        assert _call(widget, backend)["isError"] is False
        assert len(asked.requests) == 2
    finally:
        backend.close()


def test_once_is_asked_again_on_the_next_connection(panel: tuple[ChatPanel, str]) -> None:
    """「この接続の間だけ」を覚えると、本人が 1 回だけのつもりで許した外の AI が次も黙って読む"""
    widget, name = panel
    widget.apply_preferences(ON)
    asked = Asked(ConnectAnswer.ONCE)
    widget.ask_connect = asked
    remembered: list[tuple[str, str]] = []
    widget.external_client_remembered.connect(lambda n, s: remembered.append((n, s)))
    first = _connect(name)
    try:
        assert _call(widget, first)["isError"] is False
    finally:
        first.close()
    _connected(widget, 0)
    second = _connect(name)
    try:
        assert _call(widget, second)["isError"] is False
    finally:
        second.close()
    assert len(asked.requests) == 2
    assert remembered == []


def test_always_is_remembered_and_not_asked_again(panel: tuple[ChatPanel, str]) -> None:
    """「次からも」を設定へ書かないと、起動し直すたびに尋ねる
    覚えた名乗りに尋ねると、選んだ意味が無い
    """
    widget, name = panel
    widget.apply_preferences(ON)
    asked = Asked(ConnectAnswer.ALWAYS)
    widget.ask_connect = asked
    remembered: list[tuple[str, str]] = []
    widget.external_client_remembered.connect(lambda n, s: remembered.append((n, s)))
    first = _connect(name)
    try:
        assert _call(widget, first)["isError"] is False
    finally:
        first.close()
    ((client, stamp),) = remembered
    assert client == "codex-mcp-client"
    assert stamp[:4].isdigit()
    second = _connect(name)
    try:
        assert _call(widget, second)["isError"] is False
    finally:
        second.close()
    assert len(asked.requests) == 1
    # 別の名乗りは覚えた物に当たらない
    other = _connect(name, "claude-code")
    try:
        assert _call(widget, other)["isError"] is False
    finally:
        other.close()
    assert [request.name for request in asked.requests] == ["codex-mcp-client", "claude-code"]


def test_revoking_cuts_the_connection_and_asks_again(panel: tuple[ChatPanel, str]) -> None:
    """取り消しても繋がっている接続が残ると、取り消した後も今の外の AI に作品を読まれ続ける
    次の接続に尋ねずに通すと、取り消しが効いていない
    """
    widget, name = panel
    known = (("codex-mcp-client", "2026-11-30T10:00:00"),)
    widget.apply_preferences(replace_clients(ON, known))
    asked = Asked(False)
    widget.ask_connect = asked
    backend = _connect(name)
    try:
        assert _call(widget, backend)["isError"] is False
        assert asked.requests == []
        _connected(widget, 1)
        widget.apply_preferences(replace_clients(ON, ()))
        _connected(widget, 0)
        # 子は札を捨てて名乗り直す 取り消したので尋ね、断ったので読めない
        refused = _call(widget, backend)
        assert refused["isError"] is True
        assert len(asked.requests) == 1
    finally:
        backend.close()


def test_turning_access_off_cuts_live_connections(panel: tuple[ChatPanel, str]) -> None:
    """切っても繋がっている接続が残ると、切ったつもりの人の作品を外の AI が読み続ける
    状態の表示に「接続中」が残ると、切れたかどうかが分からない
    """
    widget, name = panel
    widget.apply_preferences(ON)
    widget.ask_connect = Asked()
    backend = _connect(name)
    try:
        assert _call(widget, backend)["isError"] is False
        _connected(widget, 1)
        widget._poll()
        assert not widget.external_indicator.isHidden()
        widget.apply_preferences(Preferences())
        widget._poll()
        assert widget.external_clients.connected() == []
        assert widget.external_indicator.isHidden()
        off = _call(widget, backend)
        assert off["isError"] is True
        assert "起動していない" in off["content"][0]["text"]
    finally:
        backend.close()


def test_the_status_shows_who_is_connected(panel: tuple[ChatPanel, str]) -> None:
    """接続中を出さないと、外の AI が作品を読める状態だと本人が気付かない
    終わった後も残ると、繋がっていないのに繋がっているように見える
    """
    widget, name = panel
    widget.apply_preferences(ON)
    indicator = widget.external_indicator
    widget._poll()
    assert indicator.isHidden()
    backend = _connect(name)
    try:
        _connected(widget, 1)
        widget._poll()
        assert not indicator.isHidden()
        assert indicator.text() == "外の AI と接続中（codex-mcp-client）"
        assert "確かな見分けにはなりません" in indicator.toolTip()
    finally:
        backend.close()
    _connected(widget, 0)
    widget._poll()
    assert indicator.isHidden()


def replace_clients(preferences: Preferences, clients: tuple[tuple[str, str], ...]) -> Preferences:
    from dataclasses import replace

    return replace(preferences, ai_external_clients=clients)


# --- 設定と設定画面 ---


def test_remembered_clients_survive_a_restart(tmp_path: Path) -> None:
    """保存し忘れると「次からも」が次の起動で消え、毎回尋ねる 壊れた組で起動が止まらない"""
    import json

    from sashimono.ui.workspace import PreferenceStore

    store = PreferenceStore(tmp_path / "preferences.json")
    known = (("codex-mcp-client", "2026-11-30T10:00:00"), ("claude-code", "2026-11-30T11:00:00"))
    store.save(Preferences(ai_external_clients=known))
    assert store.load().ai_external_clients == known
    data = json.loads((tmp_path / "preferences.json").read_text(encoding="utf-8"))
    data["ai_external_clients"] = [["a", "t"], ["a", "u"], "壊れた", [1, 2], ["b"]]
    (tmp_path / "preferences.json").write_text(json.dumps(data), encoding="utf-8")
    assert store.load().ai_external_clients == (("a", "t"),)
    assert Preferences().ai_external_clients == ()


def test_the_dialog_lists_and_revokes_clients(qt_application: QApplication) -> None:
    """一覧に出さないと取り消せない 開いて OK を押しただけで消えると、許した物が黙って消える"""
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    known = (("codex-mcp-client", "2026-11-30T10:00:00"), ("claude-code", "2026-11-30T11:00:00"))
    dialog = PreferencesDialog(Preferences(ai_external_clients=known))
    try:
        assert dialog.preferences().ai_external_clients == known
        texts = [dialog.external_clients.item(row).text() for row in range(2)]
        assert texts[0].startswith("codex-mcp-client（初めて繋いだ時刻 2026-11-30 10:00")
        assert not dialog.revoke_external.isEnabled()
        dialog.external_clients.setCurrentRow(0)
        assert dialog.revoke_external.isEnabled()
        dialog.revoke_external.click()
        assert dialog.preferences().ai_external_clients == known[1:]
    finally:
        dialog.deleteLater()


def test_the_dialog_shows_setup_text_for_this_install(qt_application: QApplication) -> None:
    """場所を決め打ちで書くと、別の所へ展開した人の設定がそのままでは繋がらない
    Codex の待ちがアプリの待ちより短いと、窓に答える前に Codex が諦める
    """
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    dialog = PreferencesDialog(Preferences(ai_external_wait_seconds=180))
    try:
        import tomllib

        assert dialog.claude_setup.text() == claude_code_command(mcp_command())
        assert dialog.claude_setup.text().endswith("-m sashimono --mcp")
        codex = dialog.codex_setup.toPlainText()
        # 書き方（'…' か "…"）は場所しだいなので、TOML として読んで比べる（PR #568 の指摘）
        assert tomllib.loads(codex)["mcp_servers"]["sashimono"]["command"] == sys.executable
        assert "tool_timeout_sec = 195" in codex
        dialog._ai_external_wait.setCurrentIndex(dialog._ai_external_wait.findData(45))
        assert "tool_timeout_sec = 60" in dialog.codex_setup.toPlainText()
    finally:
        dialog.deleteLater()


def test_the_setup_text_for_the_distributed_exe() -> None:
    """配る版で python の入口を書くと、python の無い人の所で起動できない
    空白のある場所を包まないと、Program Files の下で起動できない
    PowerShell は台本へ渡す素の -- を落とす（npm で入れた claude.ps1 では登録に失敗する）
    """
    exe = r"C:\Program Files\Sashimono Edit\Sashimono.exe"
    command = mcp_command(frozen=True, executable=exe)
    assert command == [exe, "--mcp"]
    assert claude_code_command(command) == (
        "claude mcp add --scope user sashimono '--' "
        "'C:\\Program Files\\Sashimono Edit\\Sashimono.exe' --mcp"
    )
    text = codex_config(command, 45)
    assert "[mcp_servers.sashimono]" in text
    assert "command = 'C:\\Program Files\\Sashimono Edit\\Sashimono.exe'" in text
    assert 'args = ["--mcp"]' not in text
    assert "args = ['--mcp']" in text
    # 編集の確かめを Codex の側で省く行は、外せるよう注釈で添えるだけ
    assert '# default_tools_approval_mode = "approve"' in text
    assert codex_tool_timeout(45) == 60
    assert codex_tool_timeout(600) == 615


def test_the_codex_text_reads_as_toml() -> None:
    """TOML として読めないと、Codex が設定を読めず、ほかの MCP の設定まで効かなくなる
    引用符を含む場所も壊さない
    """
    import tomllib

    for exe in (
        r"C:\Program Files\Sashimono Edit\Sashimono.exe",
        r"D:\it's\Sashimono.exe",
        # TOML が許さない制御の文字 Windows のフォルダの名前には入れられる（PR #568 の指摘）
        "D:\\del\x7fname\\Sashimono.exe",
    ):
        parsed = tomllib.loads(codex_config([exe, "--mcp"], 90))
        server = parsed["mcp_servers"]["sashimono"]
        assert server["command"] == exe
        assert server["args"] == ["--mcp"]
        assert server["tool_timeout_sec"] == 105
        assert "default_tools_approval_mode" not in server


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell の読み方を確かめる")
def test_the_claude_line_reaches_claude_as_written_from_powershell() -> None:
    """PowerShell で ; と $ と ' を含む場所が別の文や展開になると、Claude Code に違う場所が
    登録される 素の -- を台本（claude.ps1）が落とすと --mcp を Claude Code が自分の引数と読む
    （PR #568 の指摘） 台本と同じ受け方の関数で、届いた引数を確かめる
    """
    import base64
    import subprocess

    # ‘ ’ も PowerShell は単一引用符と読む（PR #568 の 2 回目の指摘） 文字の番号で受け取り、
    # 端末の文字コードに左右されずに比べる
    exe = "C:\\Edit;Portable $HOME\\it's O\u2019Brien\u2018\\Sashimono.exe"
    line = claude_code_command([exe, "--mcp"])
    script = (
        "function claude { [Console]::Out.Write((($args -join '|').ToCharArray() | "
        "ForEach-Object { [int]$_ }) -join ',') }\n" + line + "\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    expected = "|".join(["mcp", "add", "--scope", "user", "sashimono", "--", exe, "--mcp"])
    received = "".join(chr(int(code)) for code in completed.stdout.strip().split(",") if code)
    assert received == expected, completed.stderr


def test_the_connect_window_defaults_to_refusing(qt_application: QApplication) -> None:
    """既定のボタンが許すだと、Enter を押しただけで知らないプログラムに作品が読まれる
    畳まれた問いの窓が残ると、押しても届かない許しのボタンが残る 名乗りが確かでないことも書く
    """
    import time

    from PySide6.QtWidgets import QLabel

    from sashimono.ui.chat.external_connect import ExternalConnectDialog

    del qt_application
    request = ConnectRequest("codex-mcp-client", "0.162.0", 42, time.monotonic() + 30)
    dialog = ExternalConnectDialog(request)
    try:
        assert dialog.deny.isDefault()
        assert not dialog.once.isDefault() and not dialog.always.isDefault()
        texts = " ".join(label.text() for label in dialog.findChildren(QLabel))
        assert "codex-mcp-client 0.162.0 プロセス 42" in texts
        assert "確かな見分けにはなりません" in texts
        dialog.show()
        request.refuse("外の AI との接続が切れました")
        dialog.tick()
        assert not dialog.isVisible()
        assert dialog.answer is None and not dialog.denied
    finally:
        dialog.deleteLater()


def test_ok_keeps_clients_allowed_while_the_dialog_was_open(qt_application: QApplication) -> None:
    """窓の一覧をそのまま結果にすると、窓を開いている間に「次からも許す」と答えた名乗りが OK で
    消え、その接続も切れる 消すのは窓で〔取り消す〕を押した名乗りだけ（PR #568 の指摘）
    """
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    opened = (("codex-mcp-client", "2026-11-30T10:00:00"), ("claude-code", "2026-11-30T10:05:00"))
    dialog = PreferencesDialog(Preferences(ai_external_clients=opened))
    try:
        dialog.external_clients.setCurrentRow(0)
        dialog.revoke_external.click()
        later = (*opened, ("gemini", "2026-11-30T11:00:00"))
        assert dialog.kept_external_clients(later) == (
            ("claude-code", "2026-11-30T10:05:00"),
            ("gemini", "2026-11-30T11:00:00"),
        )
    finally:
        dialog.deleteLater()
