"""設定「HTTP の API を受け付ける」とポートと合言葉（#507 ``Preferences.http_api_*``）"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.core.model import MediaItem, Transcript
from sashimono.external.limits import HTTP_API_DEFAULT_PORT
from sashimono.http_api.server import HOST
from sashimono.ui.chat import ChatPanel
from sashimono.ui.workspace import Preferences, PreferenceStore
from tests.ai.conftest import FakeHost, make_loaded
from tests.fake_clipboard import FakeClipboard
from tests.ui.test_chat_panel import _ready
from tests.waiting import GUARD_SECONDS, wait_until


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return int(probe.getsockname()[1])


def _connects(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=1.0):
            return True
    except OSError:
        return False


def test_it_is_off_from_the_start() -> None:
    """既定が入だと、知らない人の PC でポートが開き、合言葉を知るプログラムに作品を読まれる"""
    plain = Preferences()
    assert plain.http_api_enabled is False
    assert plain.http_api_port == HTTP_API_DEFAULT_PORT
    assert plain.http_api_token == ""


def test_the_choices_survive_a_restart(tmp_path: Path) -> None:
    """保存し忘れると、入れたはずの受け口が次の起動で開かず、合言葉も変わって呼ぶ側が繋がらない"""
    store = PreferenceStore(tmp_path / "preferences.json")
    store.save(Preferences(http_api_enabled=True, http_api_port=50123, http_api_token="abc"))
    loaded = store.load()
    assert (loaded.http_api_enabled, loaded.http_api_port, loaded.http_api_token) == (
        True,
        50123,
        "abc",
    )


@pytest.mark.parametrize("port", [80, 70000, "47823", True])
def test_a_broken_port_falls_back(tmp_path: Path, port: object) -> None:
    """手で書き換えた範囲の外のポートで開こうとすると、起動のたびに開けない訳が出続ける"""
    path = tmp_path / "preferences.json"
    path.write_text(json.dumps({"http_api_port": port}), encoding="utf-8")
    assert PreferenceStore(path).load().http_api_port == HTTP_API_DEFAULT_PORT


def test_the_dialog_makes_a_token_and_keeps_the_choices(qt_application: QApplication) -> None:
    """合言葉を作らないと、入れても受け口を開けない 出し忘れた欄は OK を押しただけで既定に戻る"""
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    dialog = PreferencesDialog(Preferences(http_api_enabled=True, http_api_port=50555))
    try:
        chosen = dialog.preferences()
        assert chosen.http_api_enabled is True
        assert chosen.http_api_port == 50555
        assert len(chosen.http_api_token) >= 32
        # 合言葉は伏せて見せる（画面の共有や録画で漏れないように）
        assert dialog.http_api_token.echoMode() == dialog.http_api_token.EchoMode.Password
    finally:
        dialog.deleteLater()


def test_the_token_is_made_when_turned_on_not_when_opened(qt_application: QApplication) -> None:
    """開いただけで作ると、開いて OK を押しただけで設定が書き換わる 入れても作らないと開けない"""
    from sashimono.ui.preferences_dialog import PreferencesDialog

    del qt_application
    dialog = PreferencesDialog(Preferences())
    try:
        assert dialog.preferences() == Preferences()
        dialog.http_api_enabled.setChecked(True)
        token = dialog.preferences().http_api_token
        assert len(token) >= 32
        # 切って入れ直しても作り直さない（写した合言葉が黙って変わらないように）
        dialog.http_api_enabled.setChecked(False)
        dialog.http_api_enabled.setChecked(True)
        assert dialog.preferences().http_api_token == token
    finally:
        dialog.deleteLater()


def _answer(monkeypatch: pytest.MonkeyPatch, answer: object) -> list[str]:
    """作り直しの確かめの窓へ ``answer`` で答える 尋ねた文を返す"""
    from PySide6.QtWidgets import QMessageBox

    asked: list[str] = []

    def question(_parent: object, _title: str, text: str, *_args: object) -> object:
        asked.append(text)
        return answer

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


def test_renewing_the_token_changes_it_and_copy_takes_it(
    qt_application: QApplication,
    fake_clipboard: FakeClipboard,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """作り直しが効かないと、漏れた合言葉を止められない 写せないと、呼ぶ側へ渡す道が無い"""
    from PySide6.QtWidgets import QMessageBox

    from sashimono.ui.preferences_dialog import PreferencesDialog

    asked = _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    dialog = PreferencesDialog(Preferences(http_api_token="old-token"))
    try:
        assert dialog.preferences().http_api_token == "old-token"
        dialog.renew_http_token.click()
        renewed = dialog.preferences().http_api_token
        assert renewed != "old-token" and renewed
        assert len(asked) == 1, "前の合言葉があるのに尋ねずに作り直した"
        dialog.copy_http_token.click()
        assert fake_clipboard.text() == renewed
    finally:
        dialog.deleteLater()


def test_declining_the_renewal_keeps_the_token(
    qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """押し間違えて断ったら、前の合言葉のまま 変わると呼ぶ側が全部断られる"""
    from PySide6.QtWidgets import QMessageBox

    from sashimono.ui.preferences_dialog import PreferencesDialog

    asked = _answer(monkeypatch, QMessageBox.StandardButton.No)
    dialog = PreferencesDialog(Preferences(http_api_token="old-token"))
    try:
        dialog.renew_http_token.click()
        assert asked
        assert dialog.preferences().http_api_token == "old-token"
    finally:
        dialog.deleteLater()


def test_an_empty_token_is_made_without_asking(
    qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """合言葉がまだ無ければ失う物が無いので尋ねない"""
    from PySide6.QtWidgets import QMessageBox

    from sashimono.ui.preferences_dialog import PreferencesDialog

    asked = _answer(monkeypatch, QMessageBox.StandardButton.No)
    dialog = PreferencesDialog(Preferences(http_api_token=""))
    try:
        dialog.renew_http_token.click()
        assert not asked
        assert dialog.preferences().http_api_token
    finally:
        dialog.deleteLater()


def test_the_token_is_hidden_until_shown(qt_application: QApplication) -> None:
    """開いたときは伏せる 見せたまま画面を共有すると漏れる 見せられないと、渡した物と同じか
    目で確かめられない 見せても伏せても合言葉そのものは変わらない"""
    from PySide6.QtWidgets import QLineEdit

    from sashimono.ui.preferences_dialog import PreferencesDialog

    dialog = PreferencesDialog(Preferences(http_api_token="secret-token"))
    try:
        field = dialog.http_api_token
        assert field.echoMode() == QLineEdit.EchoMode.Password
        dialog.reveal_http_token.click()
        assert field.echoMode() == QLineEdit.EchoMode.Normal
        assert dialog.reveal_http_token.text() == "隠す"
        dialog.reveal_http_token.click()
        assert field.echoMode() == QLineEdit.EchoMode.Password
        assert dialog.reveal_http_token.text() == "表示する"
        assert dialog.preferences().http_api_token == "secret-token"
    finally:
        dialog.deleteLater()


@pytest.fixture
def panel(
    qt_application: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    video_media: MediaItem,
    transcript: Transcript,
) -> Iterator[ChatPanel]:
    del qt_application
    _ready(monkeypatch)
    widget = ChatPanel(FakeHost(make_loaded(video_media, transcript)))
    try:
        yield widget
    finally:
        widget.close_session()
        widget.deleteLater()


def _info(port: int, token: str) -> int:
    request = urllib.request.Request(
        f"http://{HOST}:{port}/v1/info", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=GUARD_SECONDS) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def test_the_panel_opens_and_closes_the_port(panel: ChatPanel) -> None:
    """切っても受け口が残ると、断ったつもりの人の作品が外から読める 入れても開かないと繋がらない"""
    port = _free_port()
    on = Preferences(http_api_enabled=True, http_api_port=port, http_api_token="panel-token")
    panel.apply_preferences(replace(on, http_api_enabled=False))
    assert not panel.http_listening
    assert not _connects(port)
    panel.apply_preferences(on)
    wait_until(lambda: panel.http_listening, "受け口が開かない")
    assert _info(port, "panel-token") == 200
    panel.apply_preferences(replace(on, http_api_enabled=False))
    assert not panel.http_listening
    wait_until(lambda: not _connects(port), "ポートが閉じない")


def test_closing_the_panel_closes_the_port(panel: ChatPanel) -> None:
    """窓を閉じてもポートが残ると、閉じたアプリへの呼び出しが答えを待ち続ける"""
    port = _free_port()
    panel.apply_preferences(
        Preferences(http_api_enabled=True, http_api_port=port, http_api_token="panel-token")
    )
    wait_until(lambda: panel.http_listening, "受け口が開かない")
    panel.close_session()
    wait_until(lambda: not _connects(port), "ポートが閉じない")


def test_a_busy_port_is_shown(panel: ChatPanel) -> None:
    """開けなかった訳を出さないと、設定を入れたのに繋がらない訳が分からない"""
    shown: list[str] = []
    panel.status_message.connect(shown.append)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
        other.bind((HOST, 0))
        other.listen(1)
        port = int(other.getsockname()[1])
        panel.apply_preferences(
            Preferences(http_api_enabled=True, http_api_port=port, http_api_token="panel-token")
        )
    assert any(str(port) in message for message in shown)


def test_http_has_its_own_bridge_and_approval(panel: ChatPanel) -> None:
    """外の AI と同じブリッジだと、外の AI の接続を切ったときの中断で HTTP の頼みまで断られる
    自動の承認を外の AI と分けないと、外の AI に任せた人が HTTP を入れただけで、合言葉を持つ
    どのプログラムも窓無しで作品を変えられる
    """
    port = _free_port()
    both = Preferences(
        ai_external_access=True,
        ai_external_auto_approve=True,
        http_api_enabled=True,
        http_api_port=port,
        http_api_token="panel-token",
    )
    panel.apply_preferences(both)
    http = panel._http_bridge
    assert http is not panel._external_bridge
    assert http.auto_approve is False
    assert panel._external_bridge.auto_approve is True
    panel.apply_preferences(replace(both, ai_external_access=False))
    # 外の AI を切っても HTTP のブリッジは中断されず、取り替わらない
    assert panel._http_bridge is http
    assert not http._cancel.is_set()
    panel.apply_preferences(replace(both, http_api_auto_approve=True))
    assert panel._http_bridge.auto_approve is True


def test_the_status_bar_shows_while_listening(panel: ChatPanel) -> None:
    """受け口が開いていることが見えないと、入れたまま忘れて、合言葉を知るプログラムに読まれ続ける"""
    port = _free_port()
    on = Preferences(http_api_enabled=True, http_api_port=port, http_api_token="panel-token")
    panel.apply_preferences(on)
    wait_until(
        lambda: not panel.http_indicator.isHidden(),
        "受付中の表示が出ない",
        step=panel._refresh_http_indicator,
    )
    assert str(port) in panel.http_indicator.text()
    panel.apply_preferences(replace(on, http_api_enabled=False))
    assert panel.http_indicator.isHidden()


def test_the_token_is_not_in_the_settings_the_ai_reads(
    qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """設定の写し（get_app_settings）は道具の結果として AI へ送られる 合言葉が載ると、AI の会話を
    読める物が作品を読み、編集を頼める 入切とポートは秘密ではないので残す
    """
    from sashimono.core.model import Project
    from sashimono.ui.main_window import MainWindow

    del qt_application
    monkeypatch.setattr(PreferenceStore, "save", lambda _self, _prefs: None)
    window = MainWindow(Project.create(), confirm_unsaved=False)
    try:
        window._apply_preferences(
            Preferences(http_api_enabled=False, http_api_port=50321, http_api_token="secret-x")
        )
        copied = window.app_settings()["preferences"]
        assert isinstance(copied, dict)
        assert "http_api_token" not in copied
        assert "secret-x" not in json.dumps(window.app_settings(), ensure_ascii=False, default=str)
        assert copied["http_api_port"] == 50321
        assert copied["http_api_enabled"] is False
    finally:
        window.close()
        window.deleteLater()


def test_a_renewed_token_that_cannot_be_saved_is_not_used(
    qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保存できない新しい合言葉を受け口へ渡すと、再起動で保存してある古い合言葉へ黙って戻る
    漏れたから作り直した合言葉が生き返るので、保存できなければ前のまま動かして知らせる
    """
    from PySide6.QtWidgets import QMessageBox

    from sashimono.core.model import Project
    from sashimono.ui.main_window import MainWindow

    del qt_application
    saved: list[Preferences] = []
    monkeypatch.setattr(PreferenceStore, "save", lambda _self, prefs: saved.append(prefs))
    warned: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *_a: warned.append(text))
    window = MainWindow(Project.create(), confirm_unsaved=False)
    try:
        window._apply_preferences(Preferences(http_api_token="old-token"))

        def refuse(_self: object, _prefs: Preferences) -> None:
            raise OSError("書けない")

        monkeypatch.setattr(PreferenceStore, "save", refuse)
        # 書けなかったので、書いてあるのは前の合言葉のまま
        monkeypatch.setattr(
            PreferenceStore, "stored", lambda _self: Preferences(http_api_token="old-token")
        )
        window._apply_preferences(Preferences(http_api_token="new-token"))
        assert window._preferences.http_api_token == "old-token"
        assert warned and "書けない" in warned[0]
    finally:
        window.close()
        window.deleteLater()


def test_a_renewed_token_that_was_written_is_kept(
    qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """書き終えた後の錠の片付けで失敗しても、新しい合言葉はもう書いてある
    前へ戻すと再起動で新しい合言葉に替わり、それまで画面と受け口が保存した物と食い違う
    """
    from PySide6.QtWidgets import QMessageBox

    from sashimono.core.model import Project
    from sashimono.ui.main_window import MainWindow

    del qt_application
    monkeypatch.setattr(PreferenceStore, "save", lambda _self, _prefs: None)
    warned: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *_a: warned.append(text))
    window = MainWindow(Project.create(), confirm_unsaved=False)
    try:
        window._apply_preferences(Preferences(http_api_token="old-token"))

        def written_then_failed(_self: object, _prefs: Preferences) -> None:
            raise OSError("錠を片付けられない")

        monkeypatch.setattr(PreferenceStore, "save", written_then_failed)
        monkeypatch.setattr(
            PreferenceStore, "stored", lambda _self: Preferences(http_api_token="new-token")
        )
        window._apply_preferences(Preferences(http_api_token="new-token"))
        assert window._preferences.http_api_token == "new-token"
        assert not warned
    finally:
        window.close()
        window.deleteLater()
