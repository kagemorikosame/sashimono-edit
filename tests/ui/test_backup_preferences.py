"""自動の退避と世代バックアップの設定（#271）

既定は前からの動き（30 秒ごとに退避・20 世代・``%LOCALAPPDATA%\\Sashimono``）のまま
置き場を変えた人のところで、書けない置き場のせいで退避が黙って止まらないことと、
世代数を減らしたときにバックアップを黙ってまとめて消さないことを押さえる
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QWidget

from sashimono import native
from sashimono.core.commands import RenameProject
from sashimono.core.io import (
    RecoverySession,
    backup_before_save,
    backup_folder,
    default_state_root,
    folder_pin,
    remember_root,
    remembered_roots,
)
from sashimono.core.io import recovery as recovery_module
from sashimono.core.io.recovery import BACKUP_GENERATIONS
from sashimono.core.model import Project
from sashimono.ui import main_window
from sashimono.ui.backup_settings import (
    STATE_SUBFOLDER,
    StateFolderField,
    confirm_backup_changes,
    folder_caution,
    folder_refusal,
    plan_trim_all,
    state_root_for,
)
from sashimono.ui.main_window import MainWindow, about_text
from sashimono.ui.preferences_dialog import PreferencesDialog
from sashimono.ui.recovery_dialog import RecoveryDialog
from sashimono.ui.theme import current_theme
from sashimono.ui.workspace import (
    AUTOSAVE_SECONDS_RANGE,
    BACKUP_GENERATIONS_RANGE,
    Preferences,
    PreferenceStore,
)


def _inherited_flags(acl: bytes) -> list[bool]:
    """DACL（ACL の頭から）の許しごとに、親から受け継いだ印（``INHERITED_ACE``）があるか"""
    count = int.from_bytes(acl[4:6], "little")
    position = 8
    found: list[bool] = []
    for _ in range(count):
        found.append(bool(acl[position + 1] & 0x10))
        position += int.from_bytes(acl[position + 2 : position + 4], "little")
    return found


def _placed_like_the_app(shelf: Path, name: str, data: bytes) -> None:
    """棚 ``shelf`` に、アプリが新しく置く控えと同じ作り方で ``name`` を置く

    一時の物は棚の許しを受け継がない形で作り、置いた後に Windows は棚の許しを受け継ぎ直す
    （:meth:`~sashimono.core.io.folder_pin.Folder.place_inherited`）
    """
    temporary = f".{name}.copying"
    with folder_pin.folder_of(shelf, steady=True) as held:
        with held.create_unshared(temporary, temporary + ".private") as writer:
            writer.write(data)
        found = held.stat(temporary)
        if sys.platform == "win32":
            held.place_inherited(temporary, name, (found.device, found.inode))
        else:
            held.rename(temporary, name, replace=False)


def _inherit_nothing(folder: Path) -> None:
    """``folder`` の DACL を、持ち主だけに許し中の物へ何も受け継がせない形にする（Windows）

    icacls で受け継ぎを外すだけだと、元から明示で付いていた受け継がせる許し（CI の作業の
    フォルダにある）が残る SDDL で DACL を丸ごと置き換える
    """
    if sys.platform != "win32":
        pytest.skip("Windows の DACL の話")
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    # 持ち主の権利（OW）だけを、受け継がせない印で許し、親からも受け継がない（P）
    assert convert("D:P(A;;FA;;;OW)", 1, ctypes.byref(descriptor), None), ctypes.get_last_error()
    try:
        put = advapi32.SetFileSecurityW
        put.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        # DACL_SECURITY_INFORMATION と PROTECTED_DACL_SECURITY_INFORMATION
        assert put(str(folder), 0x4 | 0x80000000, descriptor), ctypes.get_last_error()
    finally:
        kernel32.LocalFree(descriptor)


#: /proc を覆った中で控えを置く 引数は棚・受け継いだと返るべきか（1 か 0）・umask（省ける）
_PLACE_A_BACKUP = """
import os
import sys
from pathlib import Path

from sashimono.core.io import folder_pin

assert not os.path.exists("/proc/self/fd"), "/proc が見えている"
shelf, inherited = Path(sys.argv[1]), sys.argv[2] == "1"
if len(sys.argv) > 3:
    os.umask(int(sys.argv[3], 8))
temporary, final = ".控え.sme.copying", "控え.sme"
with folder_pin.folder_of(shelf, steady=True) as held:
    with held.create_unshared(temporary, temporary + ".private") as writer:
        writer.write(b"data")
    found = held.stat(temporary)
    placed = held.place_inherited(temporary, final, (found.device, found.inode), 0o640)
    assert placed.inherited is inherited, placed
assert (shelf / final).read_bytes() == b"data"
"""

#: /proc を覆った中で、棚の既定の ACL を読めない棚（0300）へ控えを置く 置く数字は棚の決まりを通す
_PLACE_PRIVATELY = """
import os
import sys
from pathlib import Path

from sashimono.core.io import folder_pin

assert not os.path.exists("/proc/self/fd"), "/proc が見えている"
shelf = Path(sys.argv[1])
temporary, final = ".控え.sme.copying", "控え.sme"
with folder_pin.folder_of(shelf, steady=True) as held:
    wanted = held.inherited_mode(0o644)
    assert wanted == 0o600, oct(wanted)
    with held.create_unshared(temporary, temporary + ".private") as writer:
        writer.write(b"data")
    found = held.stat(temporary)
    placed = held.place_inherited(temporary, final, (found.device, found.inode), 0o644)
    assert placed.private and placed.mode == 0o600, placed
"""

#: /proc を覆った中で、見た後に別のフォルダへ差し替えた仮のフォルダの権限を整えようとする
_NARROW_A_SWAPPED_SHELTER = """
import os
import stat
import sys
from pathlib import Path

from sashimono import native

assert not os.path.exists("/proc/self/fd"), "/proc が見えている"
place = Path(sys.argv[1])
place.mkdir()
shelter, other = place / "作品.sme.0123.private", place / "他の物"
shelter.mkdir()
other.mkdir()
shelter.chmod(0o500)
other.chmod(0o500)
seen = shelter.stat()
handle = os.open(place, os.O_RDONLY)
try:
    native.safe_io_narrow_shelter(handle, str(place), shelter.name, seen.st_dev, seen.st_ino, 0o700)
    assert stat.S_IMODE(shelter.stat().st_mode) == 0o700
    shelter.rename(place / "退けた物")
    other.rename(shelter)
    try:
        native.safe_io_narrow_shelter(
            handle, str(place), shelter.name, seen.st_dev, seen.st_ino, 0o700
        )
    except PermissionError:
        pass
    else:
        raise AssertionError("差し替えた先の権限を変えた")
    assert stat.S_IMODE(shelter.stat().st_mode) == 0o500
finally:
    os.close(handle)
    shelter.chmod(0o700)
"""


def _run_without_proc(tmp_path: Path, script: str, *arguments: str) -> None:
    """別の取り付けの名前空間で /proc を空の物で覆い、元の利用者に戻ってから ``script`` を走らせる
    覆えない所（sudo の無い所など）では飛ばす
    """
    import shlex
    import shutil
    import subprocess

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux の /proc の話")
    written = tmp_path / "走らせる.py"
    written.write_text(script, encoding="utf-8")
    source = str(Path(__file__).resolve().parents[2] / "src")
    # sudo は環境を消すので、読み込む場所は命令の中で渡す
    parts = ("env", f"PYTHONPATH={source}", sys.executable, str(written), *arguments)
    run = " ".join(shlex.quote(part) for part in parts)
    cover = "mount -t tmpfs none /proc"
    if not (shutil.which("unshare") and shutil.which("sudo") and shutil.which("setpriv")):
        pytest.skip("/proc を覆う名前空間を作れない")
    # 名前空間の中の root で覆い、元の利用者に戻ってから走らせる（利用者の名前空間では、棚の許しの
    # nobody が写らない）
    drop = f"setpriv --reuid={os.getuid()} --regid={os.getgid()} --clear-groups"
    command = ["sudo", "-n", "unshare", "--mount", "sh", "-c"]
    probe = subprocess.run(
        [*command, f"{cover} && true"], capture_output=True, text=True, check=False
    )
    if probe.returncode != 0:
        pytest.skip(f"/proc を覆う名前空間を作れない: {probe.stderr}")
    done = subprocess.run(
        [*command, f"{cover} && exec {drop} {run}"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stdout + done.stderr


def _lending_to_nobody(shelf: Path) -> Callable[[Path], bool]:
    """棚 ``shelf`` に、中に作る物を nobody に読ませる受け継がせる許しを付ける（Linux は既定の
    ACL macOS は継承の印の付いた項目） 物がその許しを受け継いだかを見る関数を返す 付けられない
    所では飛ばす
    """
    if sys.platform == "win32":
        pytest.skip("Linux と macOS の ACL の話")
    import pwd
    import struct
    import subprocess

    try:
        nobody = pwd.getpwnam("nobody").pw_uid
    except KeyError:
        pytest.skip("nobody の利用者が無い")
    if sys.platform.startswith("linux"):
        # 版 2 の頭と（種類・許し・番号）の並び 持ち主・名前付きの利用者・グループ・マスク・ほかの人
        undefined = 0xFFFFFFFF
        entries = [(0x01, 6, undefined), (0x02, 4, nobody), (0x04, 4, undefined)]
        entries += [(0x10, 4, undefined), (0x20, 0, undefined)]
        value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        try:
            os.setxattr(shelf, "system.posix_acl_default", value)
        except OSError as exc:
            pytest.skip(f"既定の ACL を付けられない: {exc}")

        def lent(path: Path) -> bool:
            try:
                found = os.getxattr(path, "system.posix_acl_access")
            except OSError:
                return False
            return any(
                struct.unpack_from("<HHI", found, 4 + 8 * index)[0::2] == (0x02, nobody)
                for index in range((len(found) - 4) // 8)
            )

        return lent
    if sys.platform == "darwin":
        done = subprocess.run(
            ["chmod", "+a", "nobody allow read,file_inherit", str(shelf)],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            pytest.skip(f"継承の許しを付けられない: {done.stdout}{done.stderr}")

        def listed(path: Path) -> bool:
            shown = subprocess.run(
                ["ls", "-le", str(path)], capture_output=True, text=True, check=False
            ).stdout
            return any("nobody" in line and "inherited" in line for line in shown.splitlines())

        return listed
    pytest.skip("Linux と macOS の ACL の話")


def _setting(root: Path) -> str:
    """置き場 ``root``（Sashimono 専用のフォルダ）を使う設定の値 選ぶフォルダはその親"""
    assert root.name == STATE_SUBFOLDER
    return str(root.parent)


def _unwritable(tmp_path: Path) -> Path:
    """書けない置き場 親がファイルなので、中にフォルダを作れない（抜いたドライブと同じ）"""
    blocker = tmp_path / "ファイル"
    blocker.write_text("x", encoding="utf-8")
    return blocker / "置き場"


def _window(preferences: Preferences | None = None) -> MainWindow:
    if preferences is not None:
        PreferenceStore().save(preferences)
    return MainWindow(Project.create(), confirm_unsaved=False)


@pytest.fixture(autouse=True)
def no_popups(monkeypatch: pytest.MonkeyPatch) -> None:
    """尋ねる窓・知らせる窓・フォルダを選ぶ窓が開いたらその場で落とす

    開いたまま待つと、試験は誰も押さないボタンを待って止まる 尋ねることを確かめる
    試験は、この後で自分の答えに差し替える
    """

    def popped(*_args: object, **_kwargs: object) -> object:
        pytest.fail("試験の途中で窓が開いた")

    for name in ("question", "warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, name, popped)
    monkeypatch.setattr(QMessageBox, "exec", popped)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", popped)
    monkeypatch.setattr(RecoveryDialog, "exec", popped)


@pytest.fixture(autouse=True)
def same_theme(qt_application: QApplication) -> Iterator[None]:
    """試験の前後でアプリ全体のテーマが変わらないことを見る

    設定を当てる試験が多い テーマはアプリに 1 つだけで、変えたまま終わると同じワーカーの
    後の試験（目盛りの色など）が落ちる
    """
    before = (current_theme(), qt_application.styleSheet())
    yield
    assert (current_theme(), qt_application.styleSheet()) == before, "テーマを変えたまま終えた"


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    del qt_application
    created = _window()
    yield created
    created.close()


class TestTheDefaults:
    def test_they_are_what_it_did_before(self) -> None:
        # 既定を変えると、設定を開いたことのない人の退避とバックアップが黙って変わる
        plain = Preferences()
        assert plain.autosave
        assert plain.autosave_seconds == 30
        assert plain.backup
        assert plain.backup_generations == BACKUP_GENERATIONS == 20
        assert plain.state_folder == ""
        assert state_root_for(plain) == default_state_root()

    def test_an_old_file_reads_with_the_new_defaults(self, tmp_path: Path) -> None:
        # 項目を足す前の版が書いた設定に、新しい項目は無い 無いのを壊れたと見て全部を
        # 既定に戻すと、前に選んだほかの項目まで消える
        path = tmp_path / "preferences.json"
        path.write_text(json.dumps({"theme": "light"}), encoding="utf-8")
        loaded = PreferenceStore(path).load()
        assert loaded.theme == "light"
        assert loaded.autosave_seconds == 30
        assert loaded.backup_generations == 20
        assert loaded.state_folder == ""


class TestSaving:
    def test_it_comes_back(self, tmp_path: Path) -> None:
        # 保存した設定が戻らないと、再起動のたびに退避とバックアップの設定が既定に戻る
        store = PreferenceStore(tmp_path / "preferences.json")
        chosen = Preferences(
            autosave=False,
            autosave_seconds=10,
            backup=False,
            backup_generations=5,
            state_folder=str(tmp_path / "退避"),
        )
        store.save(chosen)
        assert store.load() == chosen

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("autosave_seconds", AUTOSAVE_SECONDS_RANGE[0] - 1),
            ("autosave_seconds", AUTOSAVE_SECONDS_RANGE[1] + 1),
            ("autosave_seconds", True),
            ("autosave_seconds", 30.5),
            ("backup_generations", 0),
            ("backup_generations", BACKUP_GENERATIONS_RANGE[1] + 1),
            ("backup_generations", "20"),
            # True は 1 と等しく範囲の中に入る 数として通すと 1 世代だけになる
            ("backup_generations", True),
        ],
    )
    def test_an_absurd_number_falls_back(self, tmp_path: Path, key: str, value: object) -> None:
        # 0 秒ごとの退避は編集を止め、0 世代は「作らない」と区別が付かない
        path = tmp_path / "preferences.json"
        path.write_text(json.dumps({key: value}), encoding="utf-8")
        assert getattr(PreferenceStore(path).load(), key) == getattr(Preferences(), key)

    def test_a_relative_folder_falls_back(self, tmp_path: Path) -> None:
        # 相対の場所は起動した作業フォルダで行き先が変わり、退避が毎回違う所へ散る
        path = tmp_path / "preferences.json"
        path.write_text(json.dumps({"state_folder": "退避"}), encoding="utf-8")
        assert PreferenceStore(path).load().state_folder == ""


class TestTheDialog:
    def test_it_shows_what_is_set(self, qt_application: QApplication, tmp_path: Path) -> None:
        # 画面が今の設定を映さないと、OK を押しただけで設定が黙って変わる
        del qt_application
        chosen = Preferences(
            autosave=False,
            autosave_seconds=45,
            backup=False,
            backup_generations=7,
            state_folder=str(tmp_path),
        )
        dialog = PreferencesDialog(chosen)
        result = dialog.preferences()
        assert (
            result.autosave,
            result.autosave_seconds,
            result.backup,
            result.backup_generations,
            result.state_folder,
        ) == (False, 45, False, 7, str(tmp_path))
        # 切った物の数は選べない 選べると、変えたのに効かない
        assert not dialog._backups.autosave_seconds.isEnabled()
        assert not dialog._backups.backup_generations.isEnabled()

    def test_choosing_the_default_place_keeps_it_empty(self, qt_application: QApplication) -> None:
        # 既定の場所を文字で持つと、ユーザー名の違う機械へ設定を写したときにそこを指し続ける
        del qt_application
        field = StateFolderField("")
        field.line.setText(str(default_state_root()))
        assert field.folder() == ""

    def test_a_refused_folder_keeps_the_dialog_open(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 書けない置き場で窓を閉じると、OK の後で退避が黙って既定の置き場へ戻り続ける
        del qt_application
        warned: list[str] = []
        monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *_a: warned.append(text))
        dialog = PreferencesDialog(Preferences())
        dialog._backups.state_folder.line.setText(str(_unwritable(tmp_path)))
        dialog.accept()
        assert warned
        assert dialog.result() != PreferencesDialog.DialogCode.Accepted


class TestTheFolderChecks:
    def test_a_writable_folder_is_fine(self, tmp_path: Path) -> None:
        # 書ける置き場を断ると、本人が選びたい置き場を選べない
        assert folder_refusal(tmp_path / "退避", install=tmp_path / "exe") is None

    def test_an_unwritable_folder_is_refused(self, tmp_path: Path) -> None:
        # 書けない置き場を通すと、退避が黙って止まるか既定へ戻り続ける
        assert folder_refusal(_unwritable(tmp_path), install=None) is not None

    def test_the_install_folder_is_refused(self, tmp_path: Path) -> None:
        # exe の隣は zip を展開し直すと丸ごと消える（更新で消えない置き場の決まり）
        install = tmp_path / "Sashimono"
        assert folder_refusal(install / "退避", install=install) is not None

    def test_a_synced_folder_is_questioned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 数十秒おきの退避がそのまま同期され、回線と相手の容量を使う
        monkeypatch.setenv("OneDrive", str(tmp_path / "od"))
        assert folder_caution(tmp_path / "od" / "退避") is not None
        assert folder_caution(tmp_path / "local") is None

    def test_a_network_place_is_questioned(self) -> None:
        # ネットワークの置き場を黙って使うと、回線が切れたときに退避が 2 か所に散る
        assert folder_caution(Path("\\\\server\\share\\退避")) is not None


class TestReducingTheGenerations:
    def _make_backups(self, root: Path, count: int) -> Path:
        target = root.parent / "本編.sme"
        target.parent.mkdir(parents=True, exist_ok=True)
        for number in range(count):
            target.write_text(str(number), encoding="utf-8")
            backup_before_save(target, root)
        return target

    def test_it_asks_with_the_number_that_will_go(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 黙って減らすと、次の保存でそのプロジェクトの控えがまとめて消える
        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        self._make_backups(root, 6)
        asked: list[str] = []

        def say_no(_parent: QWidget, _title: str, text: str, *_args: object) -> object:
            asked.append(text)
            return QMessageBox.StandardButton.No

        monkeypatch.setattr(QMessageBox, "question", say_no)
        before = Preferences(state_folder=_setting(root))
        after = Preferences(state_folder=_setting(root), backup_generations=2)
        assert not confirm_backup_changes(None, before, after)
        assert asked and "4 本" in asked[0]
        # 確かめるだけで、その場では消さない
        assert len(list(backup_folder(root.parent / "本編.sme", root).iterdir())) == 6

    def test_nothing_to_lose_means_no_question(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 消える物が無いのに尋ねると、本人は何かが消えると思って設定をやめる
        root = tmp_path / "退避" / STATE_SUBFOLDER
        self._make_backups(root, 2)
        monkeypatch.setattr(QMessageBox, "question", lambda *_a: pytest.fail("尋ねた"))
        before = Preferences(state_folder=_setting(root))
        assert confirm_backup_changes(
            None, before, Preferences(state_folder=_setting(root), backup_generations=5)
        )

    def test_raising_it_asks_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 増やすだけで尋ねると、本人は控えが消えると思って増やすのをやめる
        monkeypatch.setattr(QMessageBox, "question", lambda *_a: pytest.fail("尋ねた"))
        assert confirm_backup_changes(None, Preferences(), Preferences(backup_generations=50))


class TestTheTimer:
    def test_the_default_is_every_thirty_seconds(self, window: MainWindow) -> None:
        # 既定が変わると、設定を開いたことのない人の退避の間隔が黙って変わる
        assert window._autosave_timer.isActive()
        assert window._autosave_timer.interval() == 30_000

    def test_a_new_interval_works_without_a_restart(self, window: MainWindow) -> None:
        # 間隔がその場で効かないと、短くしても再起動するまで長いまま作業を失いうる
        window._apply_preferences(Preferences(autosave_seconds=10))
        assert window._autosave_timer.interval() == 10_000
        assert window._autosave_timer.isActive()

    def test_turning_it_off_stops_the_timer(self, window: MainWindow) -> None:
        # 書き込みだけ飛ばすのでは、切ったのに起き続ける
        window._apply_preferences(Preferences(autosave=False))
        assert not window._autosave_timer.isActive()
        window._apply_preferences(Preferences(autosave=True))
        assert window._autosave_timer.isActive()

    def test_it_starts_off_when_set_off(self, qt_application: QApplication) -> None:
        # 切った設定で起動しても退避が動くと、切った意味が無い
        del qt_application
        created = _window(Preferences(autosave=False))
        try:
            assert not created._autosave_timer.isActive()
        finally:
            created.close()


class TestTheBackups:
    def test_they_go_to_the_chosen_folder_with_the_chosen_count(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 選んだ置き場と世代数が効かないと、控えが思っていない所に思っていない数だけ溜まる
        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            for number in range(5):
                created.execute(RenameProject(f"{number} 回目"))
                assert created.save_project()
            kept = list(backup_folder(created._path, root).iterdir())
            assert len(kept) == 2
            assert not backup_folder(created._path).exists()
        finally:
            created.close()

    def test_a_save_whose_folder_was_not_synced_is_saved_and_keeps_generations(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、置けたのにフォルダを書き切れないだけで保存の失敗と知らせ、名前が電源断で
        # 消えうる保存のために古い控えまで入れ替える（#666 の CodeRabbit）
        from sashimono.core.io.folder_pin import Folder

        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            for number in range(3):
                created.execute(RenameProject(f"{number} 回目"))
                assert created.save_project()
            before = set(backup_folder(created._path, root).iterdir())

            def refuse(_self: Folder) -> None:
                raise OSError(5, "書き切れない")

            created.execute(RenameProject("書き切れない回"))
            with monkeypatch.context() as patched:
                patched.setattr(Folder, "sync", refuse)
                assert created.save_project()
            assert "書き切れない" in created.statusBar().currentMessage()
            assert created._saved is created._document.project
            assert before <= set(backup_folder(created._path, root).iterdir())
        finally:
            created.close()

    def test_a_leftover_from_a_checked_removal_is_named_when_generations_turn(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 壊れると、世代の入れ替えで見つけた照らして消す途中の残り（中身のある仮のフォルダ）を
        # 本数でしか知らせず、どこにあるかが分からない 容量の上限を切っていても出す
        # （#667 の CodeRabbit の 2 回目の講評）
        import time

        from sashimono.core.io import folder_pin

        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        assert created._preferences.state_limit_mb == 0
        try:
            created._path = tmp_path / "本編.sme"
            for number in range(3):
                created.execute(RenameProject(f"{number} 回目"))
                assert created.save_project()
            shelter = backup_folder(created._path, root) / ".sashimono-5e.withdrawing"
            shelter.mkdir()
            (shelter / "x").write_bytes(b"kept")
            old = time.time() - folder_pin.WITHDRAWING_STALE_SECONDS - 60
            os.utime(shelter, (old, old))
            created.execute(RenameProject("残りのある回"))
            assert created.save_project()
            assert str(shelter) in created.statusBar().currentMessage()
            assert (shelter / "x").read_bytes() == b"kept"
        finally:
            created.close()

    def test_a_recorded_leftover_is_named_on_start(
        self, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、照らして消す途中で止まって元の名前から外れた物が、そのフォルダを次に片付ける
        # まで知らされない 起動のたびに控えから拾って出す（#667 の CodeRabbit の 3 回目の講評）
        import time

        from sashimono.core.io import folder_pin

        folder = tmp_path / "作品のフォルダ"
        shelter = folder / ".sashimono-5e.withdrawing"
        shelter.mkdir(parents=True)
        (shelter / "x").write_bytes(b"kept")
        old = time.time() - folder_pin.WITHDRAWING_STALE_SECONDS - 60
        os.utime(shelter, (old, old))
        with folder_pin.folder_of(shelter) as opened:
            device, inode = opened.identity()
        shelter.with_name(shelter.name + ".json").write_bytes(
            f"{device} {inode}\n写し.sme".encode()
        )
        with folder_pin.folder_of(folder) as held:
            identity = held.identity()
        note = folder_pin._note_in_index(folder, identity, shelter.name)
        assert note is not None
        os.close(note)
        warned: list[str] = []
        monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *_a: warned.append(text))
        window._report_withdrawals()
        assert len(warned) == 1 and str(shelter) in warned[0]
        assert (shelter / "x").read_bytes() == b"kept"

    def test_a_save_not_synced_without_backups_keeps_the_previous_project(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、控えを取らない設定で名前を書き切れたかを確かめられなかった時に、直前の作品を
        # 消し、どこにも残らない 残した場所も知らせる（#666 の CodeRabbit の 2 回目の講評）
        from sashimono.core.io.folder_pin import Folder

        del qt_application
        created = _window(Preferences(backup=False))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("前の回"))
            assert created.save_project()
            before = created._path.read_bytes()

            def refuse(_self: Folder) -> None:
                raise OSError(5, "書き切れない")

            created.execute(RenameProject("書き切れない回"))
            with monkeypatch.context() as patched:
                patched.setattr(Folder, "sync", refuse)
                assert created.save_project()
            others = [path for path in tmp_path.iterdir() if path != created._path]
            kept = [path for path in others if path.is_file() and path.read_bytes() == before]
            assert len(kept) == 1
            # 残した前のファイルの名前の形（``.before-``）で残す 形が違うと世代の片付けに拾われない
            assert kept[0].name.startswith(f"{created._path.stem}.before-")
            assert kept[0].name in created.statusBar().currentMessage()
        finally:
            created.close()

    def test_a_refused_save_keeps_the_old_generations(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、本体を置けなかった画面の保存のために古い世代を消し（入れ替えの 1 本）、
        # 過去の戻り先だけを失う 置けた保存では今まで通り世代を入れ替える
        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            for number in range(3):
                created.execute(RenameProject(f"{number} 回目"))
                assert created.save_project()
            before = sorted(backup_folder(created._path, root).iterdir())
            assert len(before) == 2

            def refused(*_args: object, **_options: object) -> None:
                raise PermissionError("置けない")

            created.execute(RenameProject("断られる回"))
            warned: list[object] = []
            with monkeypatch.context() as patched:
                patched.setattr(main_window, "save_project", refused)
                for name in ("warning", "critical"):
                    patched.setattr(QMessageBox, name, lambda *args, **_k: warned.append(args))
                assert not created.save_project()
            assert warned
            # 古い世代は消さない（置く前に書き切った今の本体の控えは残る）
            refused_left = sorted(backup_folder(created._path, root).iterdir())
            assert set(before) <= set(refused_left) and len(refused_left) == 3
            # 置けた保存は、控えを足した時に、上限を超えた一番古い控えを 1 本だけ入れ替える 断られた
            # 保存と同じ中身のままだと、その時の控えを使い回して足さないので入れ替えない（#652）
            # 控えるのは置き換える前の作品なので、置き場の作品の中身を変えてから保存する
            on_disk = created._path.read_text(encoding="utf-8")
            created._path.write_text(on_disk + "\n", encoding="utf-8")
            assert created.save_project()
            after = sorted(backup_folder(created._path, root).iterdir())
            added = set(after) - set(refused_left)
            assert len(added) == 1
            assert set(after) == {before[1], refused_left[-1], *added}
        finally:
            created.close()

    def test_a_scratch_folder_that_cannot_be_made_does_not_stop_the_backup(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 控えのための使い捨ての所を作れないだけで、保存先も控えの置き場も使えるのに本体を
        # 保存できなかった（#650 の CodeRabbit の講評） その後も控えが取れなかった 控えは
        # 使い捨ての所を通さずに棚へ直に写すので、作れなくても本体を置き、控えも取る（#650 の
        # 承認の講評）
        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()

            def no_scratch(*_args: object, **_options: object) -> object:
                raise PermissionError("使い捨ての所を作れない")

            created.execute(RenameProject("2 回目"))
            with monkeypatch.context() as patched:
                patched.setattr(tempfile, "TemporaryDirectory", no_scratch)
                assert created.save_project()
            assert "2 回目" in created._path.read_text(encoding="utf-8")
            assert "バックアップは作れなかった" not in created.statusBar().currentMessage()
            kept = sorted(backup_folder(created._path, root).iterdir())
            # 控えの中身は置き換える前の作品（1 回目） 写しかけの一時の名前は残らない
            assert len(kept) == 1
            assert "1 回目" in kept[0].read_text(encoding="utf-8")
        finally:
            created.close()

    def test_the_copy_on_the_shelf_stays_private_until_it_is_placed(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚へ直に写す控えの一時の物は、照らして置くまで持ち主だけ（0600） 写した所で元の権限
        # （0640）を付けると、照らしている間と途中で止まって残った物を、棚のグループの人が読める
        # （#653 の CodeRabbit） 置いた控えには元の権限を付ける
        del qt_application
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            created._path.chmod(0o640)
            seen: list[int] = []
            plain = recovery_module._digest_from

            def digest(reader: BinaryIO) -> bytes:
                seen.append(stat.S_IMODE(os.fstat(reader.fileno()).st_mode))
                return plain(reader)

            monkeypatch.setattr(recovery_module, "_digest_from", digest)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            kept = sorted(backup_folder(created._path, root).iterdir())
            assert len(kept) == 1
            # 照らした物（一時の物）は持ち主だけ 置いた控えは元の権限
            assert seen and all(mode == 0o600 for mode in seen)
            assert stat.S_IMODE(kept[0].stat().st_mode) == 0o640
        finally:
            created.close()

    def test_the_copy_is_still_private_when_it_gets_its_final_name(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 一時の控え（.copying）は最後の名前へ置く時もまだ持ち主だけ 権限を付けてから置くと、
        # その間に落ちた時に広い権限の .copying が残る（#653 の CodeRabbit） 置いた後に付ける
        # 棚が受け継がせる許しを持つ時だけは、置く前に許しと権限を当てる（下の試験）
        del qt_application
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            created._path.chmod(0o640)
            shelf = backup_folder(created._path, root)
            plain = recovery_module._place_exclusive
            modes: list[int] = []

            def place(
                held: folder_pin.Folder,
                temporary: str,
                final: str,
                seen: tuple[int, int],
                mode: int | None = None,
            ) -> folder_pin.Placed | None:
                if temporary.endswith(".copying"):
                    modes.append(stat.S_IMODE((shelf / temporary).stat().st_mode))
                return plain(held, temporary, final, seen, mode)

            monkeypatch.setattr(recovery_module, "_place_exclusive", place)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            assert modes == [0o600]
            kept = sorted(shelf.iterdir())
            assert [stat.S_IMODE(found.stat().st_mode) for found in kept] == [0o640]
        finally:
            created.close()

    def test_the_copy_does_not_take_the_acl_of_the_shelf_before_it_is_checked(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚が中に作る物へ許しを受け継がせる（macOS の継承の ACL・Linux の既定の ACL）とき、照らす
        # 前の一時の控えが作った時からそれを持つと、元を読めない人が前の中身を読める（#653 の
        # 承認の講評） 照らし終えて最後の名前へ置く控えは棚の許しを受け継ぐ 受け継がないと、棚の
        # 許しで控えを読んでいた人（戻す人）が読めない（#654 の CodeRabbit の講評）
        import shutil
        import subprocess

        del qt_application
        if sys.platform == "win32":
            pytest.skip("Windows の許しは DACL の話（下の試験）")
        place = tmp_path / "退避"
        place.mkdir()
        if sys.platform == "darwin":
            inherit = "file_inherit,directory_inherit"
            command = ["chmod", "+a", f"everyone allow read,write,execute,{inherit}", str(place)]
        else:
            if shutil.which("setfacl") is None:
                pytest.skip("setfacl が無い")
            command = ["setfacl", "-d", "-m", "u:nobody:rwx", str(place)]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            pytest.skip(f"ACL を付けられない: {done.stderr}")
        probe = place / "試し.txt"
        probe.write_text("", encoding="utf-8")
        with probe.open("rb") as reader:
            if not native.safe_io_has_acl(reader.fileno()):
                pytest.skip("置き場の ACL が受け継がれない")
        probe.unlink()
        root = place / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            seen: list[bool] = []
            plain = recovery_module._digest_from

            def digest(reader: BinaryIO) -> bytes:
                seen.append(native.safe_io_has_acl(reader.fileno()))
                return plain(reader)

            monkeypatch.setattr(recovery_module, "_digest_from", digest)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            monkeypatch.undo()
            shelf = backup_folder(created._path, root)
            kept = sorted(shelf.iterdir())
            assert len(kept) == 1 and kept[0].suffix == ".sme"
            assert seen and not any(seen)
            with kept[0].open("rb") as reader:
                assert native.safe_io_has_acl(reader.fileno())
        finally:
            created.close()

    def test_a_private_folder_left_by_a_crashed_copy_is_swept(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 一時の控えを作る自分だけのフォルダ（.copying.private）は、作る途中で落ちると棚に残る
        # 一時の控え（.copying）と同じく、古い物は次の保存で片付ける 残すと保存のたびに積もる
        del qt_application
        if sys.platform == "win32":
            pytest.skip("自分だけのフォルダは Linux と macOS の物")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            shelf = backup_folder(created._path, root)
            # 1 回目の保存は前の中身が無いので棚を作らない 落ちた残りのある棚を先に置く
            shelf.mkdir(parents=True, exist_ok=True)
            left = shelf / ".20200101-000000-000000-abcdef12.copying.private"
            left.mkdir(mode=0o700)
            (left / "w").write_bytes(b"")
            fresh = shelf / f".{datetime.now():%Y%m%d-%H%M%S-%f}-abcdef12.copying.private"
            fresh.mkdir(mode=0o700)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            assert not left.exists()
            # 今まさにほかの窓が使っているかもしれない新しい物は残す
            assert fresh.is_dir()
        finally:
            created.close()

    def test_a_folder_named_by_someone_else_is_not_swept(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 頭の時刻と尻の .copying.private だけを見ると、同じ人が棚に置いた別の名前のフォルダの中まで
        # 消す 名前全体がアプリの付ける形（16 進 8 桁の印）の時だけ片付ける（#654 の CodeRabbit）
        del qt_application
        if sys.platform == "win32":
            pytest.skip("自分だけのフォルダは Linux と macOS の物")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            shelf = backup_folder(created._path, root)
            shelf.mkdir(parents=True, exist_ok=True)
            other = shelf / ".20200101-000000-000000-メモ.copying.private"
            other.mkdir(mode=0o700)
            (other / "w").write_bytes(b"memo")
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            assert (other / "w").read_bytes() == b"memo"
        finally:
            created.close()

    @pytest.mark.parametrize("made", ["narrow", "explicit"])
    def test_an_old_backup_that_does_not_take_the_shelf_dacl_is_not_reused(
        self, qt_application: QApplication, tmp_path: Path, made: str
    ) -> None:
        # Windows で、前の作り方の控え（受け継がない今の利用者だけの DACL のまま置いた物）や明示の
        # 許しを足した控えを同じ中身だからと使い回すと、戻す人が読めない控えや、元を読めない人が
        # 読める控えが残り続ける 新しく置く控えと同じ、棚から受け継いだ形の物だけ使い回す（#654 の
        # CodeRabbit）
        import subprocess

        del qt_application
        if sys.platform != "win32":
            pytest.skip("Windows の DACL の話")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=5))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            shelf = backup_folder(created._path, root)
            shelf.mkdir(parents=True, exist_ok=True)
            old = shelf / "20200101-000000-000000-000.sme"
            if made == "narrow":
                with (
                    folder_pin.folder_of(shelf) as held,
                    held.create_unshared(old.name, old.name + ".private") as writer,
                ):
                    writer.write(created._path.read_bytes())
            else:
                _placed_like_the_app(shelf, old.name, created._path.read_bytes())
                done = subprocess.run(
                    ["icacls", str(old), "/grant", "*S-1-1-0:R"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if done.returncode != 0:
                    pytest.skip(f"許しを足せない: {done.stdout}{done.stderr}")
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            kept = sorted(found.name for found in shelf.iterdir())
            assert len(kept) == 2 and kept[0] == old.name
        finally:
            created.close()

    def test_a_stop_before_placing_leaves_only_the_temporary_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 完成の名前へ移した後で棚の許しを受け継ぎ直すと、その間に止まった時に戻す人が読めない
        # 控えが世代として残る（#654 の CodeRabbit の講評） 受け継ぎ直してから移すので、止まって
        # 残るのは一時の名前だけ（次の保存が片付ける） 完成の名前の物はいつも棚の許しを持つ
        import subprocess

        from sashimono.core.io import folder_pin

        if sys.platform != "win32":
            pytest.skip("Windows の DACL の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        done = subprocess.run(
            ["icacls", str(shelf), "/grant", "*S-1-1-0:(OI)(CI)R"],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            pytest.skip(f"許しを足せない: {done.stdout}{done.stderr}")

        def inherited_only(path: Path) -> bool:
            with path.open("rb") as reader:
                access = native.safe_io_read_access(reader.fileno())
            assert access is not None
            control = int.from_bytes(access[2:4], "little")
            flags = _inherited_flags(access[int.from_bytes(access[16:20], "little") :])
            return not control & 0x1000 and bool(flags) and all(flags)

        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            monkeypatch.setattr(folder_pin, "STOP_BEFORE_PLACING", True)
            with pytest.raises(OSError, match="interrupted"):
                held.place_inherited(temporary, final, (found.device, found.inode))
            monkeypatch.undo()
            assert not (shelf / final).exists()
            assert (shelf / temporary).read_bytes() == b"data"
            # 止まった所の物はもう棚の許しを持つ 移すだけで完成になる
            assert inherited_only(shelf / temporary)
            held.place_inherited(temporary, final, (found.device, found.inode))
        assert not (shelf / temporary).exists()
        assert inherited_only(shelf / final)

    def test_a_copy_on_a_shelf_that_lends_nothing_is_placed_readable(self, tmp_path: Path) -> None:
        # 棚が中の物へ何も受け継がせないと、受け継ぎ直した物は誰も読めない 空の DACL のまま置くと
        # 戻せない控えが世代になり、断ると前は置けた棚に置けない 前の作り方と同じ、作った人の
        # 既定の許しを明示で付けて置く（#654 の CodeRabbit の講評）
        import ctypes

        from sashimono.core.io import folder_pin

        if sys.platform != "win32":
            pytest.skip("Windows の DACL の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        _inherit_nothing(shelf)
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            assert held.place_inherited(temporary, final, (found.device, found.inode)).inherited
        assert sorted(path.name for path in shelf.iterdir()) == [final]
        assert (shelf / final).read_bytes() == b"data"
        # 許しの数が 0 でない（空の DACL ではない）事を、読めた事と別に確かめる
        dacl, described = ctypes.c_void_p(), ctypes.c_void_p()
        status = ctypes.windll.advapi32.GetNamedSecurityInfoW(
            str(shelf / final), 1, 4, None, None, ctypes.byref(dacl), None, ctypes.byref(described)
        )
        assert status == 0 and dacl.value
        try:
            assert ctypes.c_ushort.from_address(dacl.value + 4).value > 0
        finally:
            ctypes.windll.kernel32.LocalFree(described)

    def test_the_same_backup_is_reused_on_a_shelf_that_lends_nothing(self, tmp_path: Path) -> None:
        # 受け継がせる許しの無い棚では、控えは作った人の既定の DACL を明示で持つ 使い回す側が
        # 受け継いだ許しだけの物しか認めないと、本体の保存が断られて同じ中身でやり直すたびに控えが
        # 増え、棚の容量を食う（#654 の CodeRabbit）
        if sys.platform != "win32":
            pytest.skip("Windows の DACL の話")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        target = tmp_path / "本編.sme"
        target.write_text("1 回目", encoding="utf-8")
        shelf = backup_folder(target, root)
        shelf.mkdir(parents=True)
        _inherit_nothing(shelf)
        first = recovery_module.backup_before_save(target, root, reuse=True)
        again = recovery_module.backup_before_save(target, root, reuse=True)
        assert first is not None and again == first
        assert [found.name for found in shelf.iterdir()] == [first.name]

    def test_a_new_backup_takes_the_shelf_acl_on_linux_and_macos(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 控えは照らし終えるまで ACL の無い場所で作る そのまま置くと、棚の受け継がせる許しで
        # 控えを読んでいた人（戻す人）が、新しい控えを読めない（#654 の CodeRabbit の講評）
        # 照らした後、最後の名前へ移す前に棚の許しを当て直す
        del qt_application
        if sys.platform == "win32":
            pytest.skip("Linux と macOS の ACL の話")
        root = tmp_path / "置き場" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            shelf = backup_folder(created._path, root)
            shelf.mkdir(parents=True, exist_ok=True)
            lent = _lending_to_nobody(shelf)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            kept = sorted(path for path in shelf.iterdir() if path.suffix == ".sme")
            assert len(kept) == 1
            assert lent(kept[0]), "棚の受け継がせる許しを新しい控えが持たない"
        finally:
            created.close()

    def test_a_stop_before_placing_on_linux_and_macos_leaves_only_the_temporary_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚の許しを当ててから最後の名前へ移す 止まって残るのは一時の名前だけ 当てずに置くと
        # 戻す人が読めない控えが世代になる
        from sashimono.core.io import folder_pin

        if sys.platform == "win32":
            pytest.skip("Linux と macOS の ACL の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        lent = _lending_to_nobody(shelf)
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            assert not lent(shelf / temporary)
            found = held.stat(temporary)
            monkeypatch.setattr(folder_pin, "STOP_BEFORE_PLACING", True)
            with pytest.raises(OSError, match="interrupted"):
                held.place_inherited(temporary, final, (found.device, found.inode), 0o640)
            monkeypatch.undo()
            assert not (shelf / final).exists()
            assert lent(shelf / temporary)
            assert held.place_inherited(
                temporary, final, (found.device, found.inode), 0o640
            ).inherited
        assert lent(shelf / final)
        assert stat.S_IMODE((shelf / final).stat().st_mode) == 0o640

    def test_a_backup_is_placed_where_proc_cannot_be_seen_on_linux(self, tmp_path: Path) -> None:
        # 棚の既定の ACL を /proc/self/fd の道だけで読むと、/proc の見えない所（入れ物の中など）では
        # 読めずに控えを置けない（#654 の CodeRabbit の講評） 別の取り付けの名前空間で /proc を
        # 空の物で覆い、その中で棚の許しを受け継いだ控えが置けるかを見る 棚の既定の ACL は持ち主に
        # 辿る権利を渡さないので、仮のフォルダの権限を整える所も /proc 無しで通る
        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の /proc の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        _lending_to_nobody(shelf)
        _run_without_proc(tmp_path, _PLACE_A_BACKUP, str(shelf), "1")
        assert (shelf / "控え.sme").read_bytes() == b"data"

    def test_a_shelter_narrowed_by_the_umask_is_fixed_where_proc_cannot_be_seen_on_linux(
        self, tmp_path: Path
    ) -> None:
        # umask が仮のフォルダの持ち主の書く権利を落とすと、権限を整える所を通る /proc が見えない
        # 時は、読む権利で開き直して同じ実体へ当てる（#654 の CodeRabbit の講評） 壊れると、/proc の
        # 見えない所で umask 0277 の人は控えを置けない
        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の /proc の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        _run_without_proc(tmp_path, _PLACE_A_BACKUP, str(shelf), "0", "0o277")
        assert (shelf / "控え.sme").read_bytes() == b"data"
        assert sorted(path.name for path in shelf.iterdir()) == ["控え.sme"]

    def test_a_shelter_swapped_after_being_seen_is_left_alone_where_proc_cannot_be_seen(
        self, tmp_path: Path
    ) -> None:
        # /proc が見えない所で、見た身元の仮のフォルダは開き直して整え、見た後に名前を自分の別の
        # フォルダへ替えた物は断って権限を変えない 確かめているのは、始めの身元の照らしで断る事と
        # 開き直す道が普通に通る事まで 照らしてから開き直すまでの間の差し替えは外からは決まった
        # 順で作れないので、開き直した後の照らしはここでは見ていない（#654 の CodeRabbit）
        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の /proc の話")
        _run_without_proc(tmp_path, _NARROW_A_SWAPPED_SHELTER, str(tmp_path / "置き場"))

    def test_a_backup_on_a_shelf_whose_access_cannot_be_read_is_kept_private_on_linux(
        self, tmp_path: Path
    ) -> None:
        # /proc が見えず、一覧を読めない棚（0300）では棚の既定の ACL を読めない 置くのは続けるが、
        # 控えは持ち主だけ（0600）にする 元の作品の数字（0644 など）で置くと、棚の既定の ACL が
        # 拒んだ人まで控えを読める（#654 の CodeRabbit の指摘）
        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の /proc の話")
        if os.geteuid() == 0:
            pytest.skip("root は読む権利の無いフォルダも読める")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        _lending_to_nobody(shelf)
        shelf.chmod(0o300)
        try:
            _run_without_proc(tmp_path, _PLACE_PRIVATELY, str(shelf))
            assert (shelf / "控え.sme").read_bytes() == b"data"
            assert stat.S_IMODE((shelf / "控え.sme").stat().st_mode) == 0o600
        finally:
            shelf.chmod(0o700)

    @pytest.mark.parametrize(("other", "expected"), [(0, 0o640), (4, 0o644)])
    def test_a_backup_does_not_pass_the_mask_of_the_shelf_on_linux(
        self, tmp_path: Path, other: int, expected: int
    ) -> None:
        # 棚の既定の ACL のマスクで効いていない名前付きの許しは、控えでも効かせない 元の作品の
        # グループの分をマスクへ置き換えで当てると、棚が r-- に絞った人が控えを書き換えられる
        # （#654 の CodeRabbit の講評） ほかの人の分も棚の other と重ねる 棚が other::--- で
        # 拒むのに元の作品の数字のまま当てると、棚へ辿り着ける人が控えを読める（#654 の
        # CodeRabbit の指摘） 棚が other::r-- で許すなら元の作品の分（r--）のまま
        import struct

        from sashimono.core.io import folder_pin

        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の ACL の話")
        import pwd

        try:
            nobody = pwd.getpwnam("nobody").pw_uid
        except KeyError:
            pytest.skip("nobody の利用者が無い")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        # 持ち主 rwx・nobody rw-・グループ r--・マスク r--・ほかの人 other
        undefined = 0xFFFFFFFF
        entries = [(0x01, 7, undefined), (0x02, 6, nobody), (0x04, 4, undefined)]
        entries += [(0x10, 4, undefined), (0x20, other, undefined)]
        value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        try:
            os.setxattr(shelf, "system.posix_acl_default", value)
        except OSError as exc:
            pytest.skip(f"既定の ACL を付けられない: {exc}")
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            # 元の作品のグループは書ける（0664） 棚のマスクと重ねると r--
            wanted = held.inherited_mode(0o664)
            assert wanted == expected
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            result = held.place_inherited(temporary, final, (found.device, found.inode), 0o664)
            assert result.inherited and result.mode == expected
        placed = os.getxattr(shelf / final, "system.posix_acl_access")
        items = [
            struct.unpack_from("<HHI", placed, 4 + 8 * index)
            for index in range((len(placed) - 4) // 8)
        ]
        mask = next(allowed for tag, allowed, _id in items if tag == 0x10)
        named = next(allowed for tag, allowed, uid in items if tag == 0x02 and uid == nobody)
        # nobody の効く許しは r-- を越えない ほかの人の分は棚の other と重ねた物
        assert named & mask & 0o2 == 0
        assert next(allowed for tag, allowed, _id in items if tag == 0x20) == expected & 0o7
        assert stat.S_IMODE((shelf / final).stat().st_mode) == expected

    @staticmethod
    def _lend_only_to(shelf: Path, user: int) -> None:
        """棚の既定の ACL を、持ち主 rwx・名前付きの利用者 ``user`` r--・持ち主のグループ ---・
        マスク r--・ほかの人 --- にする 付けられなければ飛ばす
        """
        import struct

        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の ACL の話")
        undefined = 0xFFFFFFFF
        entries = [(0x01, 7, undefined), (0x02, 4, user), (0x04, 0, undefined)]
        entries += [(0x10, 4, undefined), (0x20, 0, undefined)]
        value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        try:
            os.setxattr(shelf, "system.posix_acl_default", value)
        except OSError as exc:
            pytest.skip(f"既定の ACL を付けられない: {exc}")

    @staticmethod
    def _nobody() -> int:
        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の ACL の話")
        import pwd

        try:
            return pwd.getpwnam("nobody").pw_uid
        except KeyError:
            pytest.skip("nobody の利用者が無い")

    def test_a_named_user_who_could_not_read_the_project_cannot_read_the_backup_on_linux(
        self, tmp_path: Path
    ) -> None:
        # 元の作品がグループだけに読ませる（0640）時、棚の既定の ACL の名前付きの利用者（グループの
        # 外の人）は控えを読めない 元の作品を読めなかった人が棚を通して控えを読める（#654 の
        # CodeRabbit の講評） 持ち主のほかに誰も読めないので、持ち主だけで置いたと返す
        import struct

        from sashimono.core.io import folder_pin

        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の ACL の話")
        nobody = self._nobody()
        shelf = tmp_path / "棚"
        shelf.mkdir()
        self._lend_only_to(shelf, nobody)
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            result = held.place_inherited(temporary, final, (found.device, found.inode), 0o640)
        assert result.private
        placed = os.getxattr(shelf / final, "system.posix_acl_access")
        items = [
            struct.unpack_from("<HHI", placed, 4 + 8 * index)
            for index in range((len(placed) - 4) // 8)
        ]
        mask = next(allowed for tag, allowed, _id in items if tag == 0x10)
        named = next(allowed for tag, allowed, uid in items if tag == 0x02 and uid == nobody)
        assert named & mask & 0o4 == 0

    def test_a_named_user_keeps_reading_when_the_project_was_readable_by_everyone_on_linux(
        self, tmp_path: Path
    ) -> None:
        # 名前付きの項目は棚で絞る前の元の数字と重ねる 棚の other が --- でも、元の作品を誰でも
        # 読めた（0644）なら、棚が名前で読ませる人は控えを読める 棚で絞った後の数字と重ねると、
        # 名前付きの項目まで --- になり、戻す人が読めない（#654 の CodeRabbit） 使い回す控えの
        # 照らしも同じ元の数字で組み、新しく置いた控えを同じ形と見る
        import struct

        from sashimono.core.io import folder_pin

        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の ACL の話")
        nobody = self._nobody()
        shelf = tmp_path / "棚"
        shelf.mkdir()
        self._lend_only_to(shelf, nobody)
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            result = held.place_inherited(temporary, final, (found.device, found.inode), 0o644)
        assert not result.private
        placed = os.getxattr(shelf / final, "system.posix_acl_access")
        items = [
            struct.unpack_from("<HHI", placed, 4 + 8 * index)
            for index in range((len(placed) - 4) // 8)
        ]
        mask = next(allowed for tag, allowed, _id in items if tag == 0x10)
        named = next(allowed for tag, allowed, uid in items if tag == 0x02 and uid == nobody)
        assert named & mask == 0o4
        assert next(allowed for tag, allowed, _id in items if tag == 0x20) == 0
        with folder_pin.folder_of(shelf, steady=True) as held, held.open_read(final) as reader:
            assert held.access_like_new(reader, 0o644)

    @pytest.mark.parametrize(("mode", "reads"), [(0o640, False), (0o644, True)])
    def test_an_inherited_entry_lends_reading_only_to_who_could_read_the_project_on_macos(
        self, tmp_path: Path, mode: int, reads: bool
    ) -> None:
        # macOS の棚の継承の項目も、元の作品を読めなかった人には読む許しを渡さない 元 0640 なら
        # 継承の項目で読む許しを持つ nobody（グループの外）は控えを読めない 元 0644 なら読める
        # 渡すと、元の作品を読めなかった人が棚を通して控えを読める（#654 の CodeRabbit の講評）
        # 使い回す控えの照らしも同じ形と見る
        import subprocess

        from sashimono.core.io import folder_pin

        if sys.platform != "darwin":
            pytest.skip("macOS の ACL の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        lent = _lending_to_nobody(shelf)
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            held.place_inherited(temporary, final, (found.device, found.inode), mode)
        assert lent(shelf / final)
        shown = subprocess.run(
            ["ls", "-le", str(shelf / final)], capture_output=True, text=True, check=False
        ).stdout
        entries = [line for line in shown.splitlines() if "nobody" in line]
        assert entries
        assert any("read" in line for line in entries) == reads, shown
        with folder_pin.folder_of(shelf, steady=True) as held, held.open_read(final) as reader:
            assert held.access_like_new(reader, mode)

    def test_old_generations_stay_when_the_backup_is_readable_only_by_the_saver_on_linux(
        self, tmp_path: Path
    ) -> None:
        # 棚の既定の ACL を読めても、元の作品の数字との重なりで持ち主のほかに誰も読めない控えに
        # なった時は、その保存で読める古い世代を片付けない 片付けると、戻す人が読める最後の世代を
        # 知らせなしに消す（#654 の CodeRabbit の講評）
        from sashimono.core.io import recovery

        nobody = self._nobody()
        target = tmp_path / "本編.sme"
        target.write_text("中身 0", "utf-8")
        target.chmod(0o640)
        root = tmp_path / "state"
        for number in range(2):
            target.write_text(f"中身 {number}", "utf-8")
            assert recovery.backup_with_shelf(target, root, keep=2) is not None
        folder = recovery.backup_folder(target, root)
        readable = sorted(folder.iterdir())
        assert len(readable) == 2
        self._lend_only_to(folder, nobody)
        target.write_text("中身 2", "utf-8")
        made = recovery.backup_with_shelf(target, root, keep=2)
        assert made is not None and made.private
        assert set(readable) <= set(folder.iterdir())

    def test_a_backup_is_placed_on_a_shelf_that_cannot_be_listed_on_linux(
        self, tmp_path: Path
    ) -> None:
        # 書けて辿れるが一覧を読めない棚（0300）でも、棚の既定の ACL を受け継いだ控えを置く 棚を
        # 読む権利で開き直して ACL を調べると断られ、控えを置けずに既定の棚へ逃げる（#654 の
        # CodeRabbit の指摘）
        from sashimono.core.io import folder_pin

        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の ACL の話")
        if os.geteuid() == 0:
            pytest.skip("root は読む権利の無いフォルダも読める")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        lent = _lending_to_nobody(shelf)
        temporary, final = ".控え.sme.copying", "控え.sme"
        shelf.chmod(0o300)
        try:
            with folder_pin.folder_of(shelf, steady=True) as held:
                with held.create_unshared(temporary, temporary + ".private") as writer:
                    writer.write(b"data")
                found = held.stat(temporary)
                assert held.place_inherited(
                    temporary, final, (found.device, found.inode), 0o640
                ).inherited
            assert (shelf / final).read_bytes() == b"data"
            assert lent(shelf / final)
        finally:
            shelf.chmod(0o700)

    def test_a_backup_whose_owning_group_differs_from_the_shelf_is_not_like_new_on_linux(
        self, tmp_path: Path
    ) -> None:
        # マスクがある ACL の持ち主のグループの許しは権限の数字に出ない 名前付きの項目だけを比べると
        # 棚の既定の ACL がグループに読ませるのに、グループの読めない前の控えを使い回す（#654 の
        # CodeRabbit）
        import struct

        from sashimono.core.io import folder_pin

        if not sys.platform.startswith("linux"):
            pytest.skip("Linux の POSIX ACL の話")
        shelf = tmp_path / "棚"
        shelf.mkdir()
        lent = _lending_to_nobody(shelf)
        temporary, final = ".控え.sme.copying", "控え.sme"
        with folder_pin.folder_of(shelf, steady=True) as held:
            with held.create_unshared(temporary, temporary + ".private") as writer:
                writer.write(b"data")
            found = held.stat(temporary)
            assert held.place_inherited(
                temporary, final, (found.device, found.inode), 0o640
            ).inherited
            assert lent(shelf / final)
            with held.open_read(final) as reader:
                assert held.access_like_new(reader, 0o640)
            # 持ち主のグループだけ読めなくする マスクと名前付きの項目と権限の数字は同じまま
            value = bytearray(os.getxattr(shelf / final, "system.posix_acl_access"))
            for index in range((len(value) - 4) // 8):
                if struct.unpack_from("<H", value, 4 + 8 * index)[0] == 0x04:
                    struct.pack_into("<H", value, 6 + 8 * index, 0)
            os.setxattr(shelf / final, "system.posix_acl_access", bytes(value))
            assert stat.S_IMODE((shelf / final).stat().st_mode) == 0o640
            with held.open_read(final) as reader:
                assert not held.access_like_new(reader, 0o640)

    def test_the_copy_does_not_take_the_dacl_of_the_shelf_before_it_is_checked(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows の棚が中に作る物へ広い読み取り（Everyone）を受け継がせるとき、照らす前の一時の
        # 控えが作った時からそれを持つと、元を読めない人が前の中身を読める 一時の物は親から受け
        # 継がない今の利用者だけの DACL で作る（#653 の承認の講評） 照らし終えて置いた後は棚の
        # 許しを受け継ぎ直す 今の利用者だけのまま置くと、保存した人と違う人が戻す共有の棚で、
        # 新しい控えを戻す人が読めない（#654 の CodeRabbit）
        import subprocess

        from sashimono.core.io import atomic

        del qt_application
        if sys.platform != "win32":
            pytest.skip("Windows の DACL の話")
        place = tmp_path / "退避"
        place.mkdir()
        done = subprocess.run(
            ["icacls", str(place), "/grant", "*S-1-1-0:(OI)(CI)R"],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0:
            pytest.skip(f"許しを足せない: {done.stdout}{done.stderr}")
        root = place / STATE_SUBFOLDER
        owners = set(native.safe_io_current_owners())
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))

        def owner_only(reader: BinaryIO) -> bool:
            access = native.safe_io_read_access(reader.fileno())
            assert access is not None
            control = int.from_bytes(access[2:4], "little")
            entries = atomic._access_entries(access)
            assert entries is not None
            raw = access[int.from_bytes(access[16:20], "little") :]
            # 受け継いだ印の付いた許しが 1 つも無く、許す相手が今の利用者だけ
            inherited = _inherited_flags(raw)
            return (
                bool(control & 0x1000)
                and not any(inherited)
                and all(entry[2][4:] in owners for entry in entries)
            )

        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            seen: list[bool] = []
            plain = recovery_module._digest_from

            def digest(reader: BinaryIO) -> bytes:
                seen.append(owner_only(reader))
                return plain(reader)

            monkeypatch.setattr(recovery_module, "_digest_from", digest)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            monkeypatch.undo()
            kept = sorted(backup_folder(created._path, root).iterdir())
            assert len(kept) == 1 and kept[0].suffix == ".sme"
            assert seen and all(seen)
            with kept[0].open("rb") as reader:
                access = native.safe_io_read_access(reader.fileno())
            assert access is not None
            control = int.from_bytes(access[2:4], "little")
            raw = access[int.from_bytes(access[16:20], "little") :]
            inherited = _inherited_flags(raw)
            # 受け継がない印が無く、許しはどれも棚から受け継いだ物 棚が足した Everyone の読み取りも
            # 受け継ぐ
            assert not control & 0x1000
            assert inherited and all(inherited)
            entries = atomic._access_entries(access)
            assert entries is not None
            everyone = bytes((1, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0))
            assert any(entry[2][4:] == everyone for entry in entries)
        finally:
            created.close()

    def test_a_shelf_that_cannot_be_read_back_still_gets_a_backup(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows で保存する人に作る・置く許しだけがあり、中身を読む許しの無い棚 置いた物を読み
        # 戻せないだけで既定の置き場へ控え直すと、戻す人が見る棚に直前の版が残らない 写した時の
        # 大きさと更新時刻で照らして置く（#653 の CodeRabbit）
        del qt_application
        if sys.platform != "win32":
            pytest.skip("Windows の読む許しの話（POSIX の一時の物は自分の 0600）")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            before = created._path.read_bytes()
            plain = folder_pin.Folder.open_read

            def unreadable(held: folder_pin.Folder, name: str) -> BinaryIO:
                if held.path.is_relative_to(root):
                    raise PermissionError("棚の中身を読む許しが無い")
                return plain(held, name)

            monkeypatch.setattr(folder_pin.Folder, "open_read", unreadable)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            message = created.statusBar().currentMessage()
            assert "既定の置き場" not in message
            assert "バックアップは作れなかった" not in message
            monkeypatch.undo()
            kept = sorted(backup_folder(created._path, root).iterdir())
            assert [found.read_bytes() for found in kept] == [before]
        finally:
            created.close()

    def test_the_copy_goes_into_the_shelf_that_was_held(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚を押さえた後に、棚の場所を別のフォルダへ差し替えられた 写すのを名前で開くと、照らしも
        # 片付けもしない差し替えた先へ作品を書き残す 押さえた棚の手から写す（#653 の CodeRabbit）
        del qt_application
        if sys.platform == "win32":
            pytest.skip("Windows は押さえた棚の改名を断る")
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            shelf = backup_folder(created._path, root)
            moved = tmp_path / "移した棚"
            plain = recovery_module._clear_stale_copies
            swapped: list[Path] = []

            def clear(held: Any) -> None:
                plain(held)
                if held.path == shelf and not swapped:
                    shelf.rename(moved)
                    shelf.mkdir()
                    swapped.append(shelf)

            monkeypatch.setattr(recovery_module, "_clear_stale_copies", clear)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            assert swapped
            # 差し替えた先には何も書かない 押さえた棚（移した先）に書きかけを残さない
            assert list(shelf.iterdir()) == []
            assert not [found for found in moved.iterdir() if found.name.endswith(".copying")]
        finally:
            created.close()

    def test_the_same_backup_is_reused_on_a_shelf_that_cannot_make_new_files(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚の一番新しい控えが今の作品と同じ中身と権限なら、新しく作れない棚でも使い回す
        # 一時の物を作ってから比べると、作れないだけで既定の置き場へ控え直す（#653 の CodeRabbit）
        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root), backup_generations=2))
        try:
            created._path = tmp_path / "本編.sme"
            created.execute(RenameProject("1 回目"))
            assert created.save_project()
            shelf = backup_folder(created._path, root)
            shelf.mkdir(parents=True, exist_ok=True)
            same = shelf / "20990101-000000-000000-000.sme"
            # 控えはアプリと同じ作り方で置く（Windows は置いた後に棚の許しを受け継ぎ直した物
            # 受け継がないまま置いた物は使い回さない）
            _placed_like_the_app(shelf, same.name, created._path.read_bytes())
            same.chmod(stat.S_IMODE(created._path.stat().st_mode))
            # 棚の中に一時の物（.copying）を作れない フォルダの手から作るのも、自分だけのフォルダの
            # 中で作るのも（Linux と macOS の create_unshared）、名前で作るのも断る 自分だけの
            # フォルダの中で作る所を断らないと、一時の物を先に作ってから消して使い回す退行でも通る
            # （#654 の CodeRabbit）
            plain_create = native.safe_io_create
            plain_private = native.safe_io_create_private
            plain_open = os.open

            def create(handle: int, folder: str, name: str, *rest: Any) -> int:
                if name.endswith(".copying"):
                    raise PermissionError("棚に新しく作れない")
                return int(plain_create(handle, folder, name, *rest))

            def create_private(handle: int, folder: str, name: str, shelter: str) -> int:
                if name.endswith(".copying"):
                    raise PermissionError("棚に新しく作れない")
                return int(plain_private(handle, folder, name, shelter))

            def open_named(path: Any, flags: int, *rest: Any, **options: Any) -> int:
                if str(path).endswith(".copying") and Path(path).parent == shelf:
                    raise PermissionError("棚に新しく作れない")
                return plain_open(path, flags, *rest, **options)

            monkeypatch.setattr(native, "safe_io_create", create)
            monkeypatch.setattr(native, "safe_io_create_private", create_private)
            monkeypatch.setattr(os, "open", open_named)
            created.execute(RenameProject("2 回目"))
            assert created.save_project()
            message = created.statusBar().currentMessage()
            assert "既定の置き場" not in message
            assert "バックアップは作れなかった" not in message
            assert not backup_folder(created._path, default_state_root()).exists()
            assert [found.name for found in shelf.iterdir()] == [same.name]
        finally:
            created.close()

    def test_turning_them_off_makes_none(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 切ってもバックアップを作ると、切った意味が無く置き場を使い続ける
        del qt_application
        created = _window(Preferences(backup=False))
        try:
            created._path = tmp_path / "本編.sme"
            for number in range(2):
                created.execute(RenameProject(f"{number} 回目"))
                assert created.save_project()
            assert not backup_folder(created._path).exists()
        finally:
            created.close()

    def test_an_unwritable_folder_backs_up_to_the_default(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 書けないまま黙ると、本人はバックアップがあると思ったまま無い
        del qt_application
        created = _window(Preferences(state_folder=str(_unwritable(tmp_path))))
        try:
            created._path = tmp_path / "本編.sme"
            for number in range(2):
                created.execute(RenameProject(f"{number} 回目"))
                assert created.save_project()
            assert len(list(backup_folder(created._path).iterdir())) == 1
            assert "既定の置き場" in created.statusBar().currentMessage()
        finally:
            created.close()

    def test_the_folder_menu_finds_the_default_copies(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 書けずに既定の側へ控えた物を、設定の置き場だけ見て「無い」と言わない
        del qt_application
        opened: list[QUrl] = []

        def fake_open(url: QUrl) -> bool:
            opened.append(url)
            return True

        monkeypatch.setattr(QDesktopServices, "openUrl", fake_open)
        created = _window(Preferences(state_folder=str(tmp_path / "退避")))
        try:
            created._path = tmp_path / "本編.sme"
            created._path.write_text("x", encoding="utf-8")
            backup_before_save(created._path)
            created.open_backup_folder()
            assert opened == [QUrl.fromLocalFile(str(backup_folder(created._path)))]
            # 選んだ置き場に控えがあれば、そちらを先に開く 既定の側だけ見ると、
            # 設定の置き場へ書いた新しい控えに辿り着けない
            chosen = tmp_path / "退避" / STATE_SUBFOLDER
            backup_before_save(created._path, chosen)
            created.open_backup_folder()
            assert opened[-1] == QUrl.fromLocalFile(str(backup_folder(created._path, chosen)))
        finally:
            created.close()


class TestTheRecoveryFolder:
    def test_it_goes_to_the_chosen_folder(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 選んだ置き場に退避が行かないと、置き場を変えた意味が無い
        del qt_application
        root = tmp_path / "退避" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(root)))
        try:
            created.execute(RenameProject("作業中"))
            created.autosave()
            assert created._recovery.path.parent == root / "recovery"
            assert created._recovery.path.is_file()
        finally:
            created.close()

    def test_an_unwritable_folder_falls_back_and_says_so(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 書けない所を選んだまま起動しても、退避は止めない
        del qt_application
        created = _window(Preferences(state_folder=str(_unwritable(tmp_path))))
        try:
            assert created._recovery.path.parent == default_state_root() / "recovery"
            assert "書けない" in created.statusBar().currentMessage()
            created.execute(RenameProject("作業中"))
            created.autosave()
            assert created._recovery.path.is_file()
        finally:
            created.close()

    def test_losing_the_folder_midway_falls_back(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ドライブを抜いた・回線が切れた 書けない所へ書きに行き続けると退避が黙って止まる
        del qt_application
        created = _window(Preferences(state_folder=str(tmp_path / "退避")))
        try:

            def unplugged(_self: RecoverySession, *_args: object) -> None:
                raise OSError("抜いた")

            monkeypatch.setattr(created._recovery, "save", unplugged.__get__(created._recovery))
            created.execute(RenameProject("作業中"))
            created.autosave()
            assert created._recovery.path.parent == default_state_root() / "recovery"
            assert created._recovery.path.is_file()
            assert "書けない" in created.statusBar().currentMessage()
        finally:
            created.close()

    def test_changing_the_folder_moves_the_unsaved_work(
        self, window: MainWindow, tmp_path: Path
    ) -> None:
        # 前の置き場の退避を先に消すと、新しい方へ書く前に落ちたときに何も残らない
        window.execute(RenameProject("作業中"))
        window.autosave()
        old = window._recovery.path
        assert old.is_file()
        root = tmp_path / "新しい置き場" / STATE_SUBFOLDER
        window._apply_preferences(Preferences(state_folder=_setting(root)))
        assert window._recovery.path.parent == root / "recovery"
        assert window._recovery.path.is_file()
        assert not old.exists()

    def test_a_failed_move_keeps_the_old_unsaved_work(
        self, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 新しい置き場へ書けないまま前の退避を消すと、その間に落ちたときに何も残らない
        window.execute(RenameProject("作業中"))
        window.autosave()
        old = window._recovery.path
        root = tmp_path / "新しい置き場" / STATE_SUBFOLDER
        plain_save = RecoverySession.save

        def refuse_new(self: RecoverySession, project: Project, source: Path | None) -> None:
            if self.path.is_relative_to(root):
                raise OSError("書けない")
            plain_save(self, project, source)

        monkeypatch.setattr(RecoverySession, "save", refuse_new)
        window._apply_preferences(Preferences(state_folder=_setting(root)))
        assert old.is_file()
        assert window._recovery.path == old
        assert "書けない" in window.statusBar().currentMessage()

    def test_an_unreachable_old_folder_does_not_stop_the_move(
        self, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 前の置き場が回線の切れたネットワークだと、閉じるときに退避を消せず OSError が上がる
        # 上げたままだと設定の反映が途中で止まり、後の片付けと知らせが走らない
        window.execute(RenameProject("作業中"))
        window.autosave()
        unreachable = window._recovery
        plain_close = RecoverySession.close

        def cut_off(self: RecoverySession) -> None:
            plain_close(self)
            if self is unreachable:
                raise OSError("回線が切れた")

        monkeypatch.setattr(RecoverySession, "close", cut_off)
        target = tmp_path / "本編.sme"
        oldest = None
        for number in range(5):
            target.write_bytes(bytes([number]) * 400_000)
            copied = backup_before_save(target, tmp_path / "新しい置き場" / STATE_SUBFOLDER)
            oldest = oldest or copied
        assert oldest is not None
        root = tmp_path / "新しい置き場" / STATE_SUBFOLDER
        chosen = Preferences(state_folder=_setting(root), state_limit_mb=1)
        window._apply_preferences(chosen, plan_trim_all(chosen))
        assert window._recovery.path.parent == root / "recovery"
        assert window._recovery.path.is_file()
        # 後の片付けも最後まで走る
        assert not oldest.exists()
        assert "確かめた物を片付けた" in window.statusBar().currentMessage()

    def test_an_unreachable_old_folder_is_told(
        self, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 消せなかった退避が残ることを黙らない
        window.execute(RenameProject("作業中"))
        window.autosave()
        unreachable = window._recovery
        plain_close = RecoverySession.close

        def cut_off(self: RecoverySession) -> None:
            plain_close(self)
            if self is unreachable:
                raise OSError("回線が切れた")

        monkeypatch.setattr(RecoverySession, "close", cut_off)
        window._apply_preferences(Preferences(state_folder=str(tmp_path / "新しい置き場")))
        assert "消せなかった" in window.statusBar().currentMessage()

    def test_a_failed_move_with_an_unclosable_new_folder_keeps_the_old_session(
        self, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 新しい置き場へ書けず、その錠を閉じるのも失敗したとき 前のセッションへ戻す前に
        # 例外が上がると、閉じたセッションを指したまま次の退避が書けない
        window.execute(RenameProject("作業中"))
        window.autosave()
        old = window._recovery
        root = tmp_path / "新しい置き場" / STATE_SUBFOLDER
        plain_save, plain_close = RecoverySession.save, RecoverySession.close

        def refuse_new(self: RecoverySession, project: Project, source: Path | None) -> None:
            if self.path.is_relative_to(root):
                raise OSError("書けない")
            plain_save(self, project, source)

        def cut_off(self: RecoverySession) -> None:
            plain_close(self)
            if self.path.is_relative_to(root):
                raise OSError("回線が切れた")

        monkeypatch.setattr(RecoverySession, "save", refuse_new)
        monkeypatch.setattr(RecoverySession, "close", cut_off)
        window._apply_preferences(Preferences(state_folder=_setting(root)))
        assert window._recovery is old
        assert "書けない" in window.statusBar().currentMessage()
        window.execute(RenameProject("続き"))
        window.autosave()
        assert old.path.is_file()


class TestOfferingRecovery:
    def _crash_in(self, root: Path, name: str) -> None:
        crashed = RecoverySession(root)
        crashed.save(Project.create(name=name), None)
        lock = crashed._lock
        assert lock is not None
        lock.abandon()
        crashed._lock = None

    def test_both_folders_are_searched(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 選んだ置き場へ書けずに既定へ戻した起動が落ちると、退避は既定の側に残る
        # 片方しか見ないと、その作業は復元を勧められずに埋もれる
        del qt_application
        chosen = tmp_path / "退避" / STATE_SUBFOLDER
        self._crash_in(chosen, "選んだ側")
        self._crash_in(default_state_root(), "既定の側")
        offered: list[str] = []

        def look(dialog: RecoveryDialog) -> int:
            offered.extend(entry.name for entry in dialog._entries)
            return QDialog.DialogCode.Rejected

        monkeypatch.setattr(RecoveryDialog, "exec", look)
        created = _window(Preferences(state_folder=_setting(chosen)))
        try:
            created.offer_recovery()
            assert sorted(offered) == ["既定の側", "選んだ側"]
        finally:
            created.close()


class TestRememberingAgain:
    def test_a_folder_that_could_not_be_remembered_is_tried_again(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 覚えられないまま諦めると、この置き場で落ちた作業が次の起動の復元に出ない
        del qt_application
        chosen = tmp_path / "選んだ置き場" / STATE_SUBFOLDER
        plain = remember_root

        def busy(root: Path, registry: Path | None = None) -> None:
            raise TimeoutError("一覧の錠を取れない")

        monkeypatch.setattr(main_window, "remember_root", busy)
        created = _window(Preferences(state_folder=_setting(chosen)))
        try:
            assert chosen not in remembered_roots()
            monkeypatch.setattr(main_window, "remember_root", plain)
            created.execute(RenameProject("作業中"))
            created.autosave()
            assert chosen in remembered_roots()
        finally:
            created.close()


class TestTheAboutBox:
    def test_the_default_place_is_shown_by_default(self) -> None:
        # 既定のままの人に別の場所を出すと、報告に写した置き場が違う
        text = about_text()
        assert f"退避・バックアップ: {default_state_root()}" in text

    def test_the_chosen_place_is_shown(self, tmp_path: Path) -> None:
        # 置き場を変えた人に既定の場所だけを出すと、報告に写した置き場に控えが無い
        chosen = tmp_path / "選んだ置き場"
        text = about_text(str(chosen))
        assert f"退避・バックアップ: {chosen / STATE_SUBFOLDER}（" in text
        # 書けないときに控えが行く既定の置き場も添える
        assert str(default_state_root()) in text

    def test_the_window_shows_its_setting(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 窓が設定を渡さないと、選んだ置き場を設定しても既定の場所が出る
        del qt_application
        shown: list[str] = []
        monkeypatch.setattr(QMessageBox, "about", lambda _p, _t, text: shown.append(text))
        chosen = tmp_path / "選んだ置き場" / STATE_SUBFOLDER
        created = _window(Preferences(state_folder=_setting(chosen)))
        try:
            created.show_about()
            assert shown and f"退避・バックアップ: {chosen}（" in shown[0]
        finally:
            created.close()
