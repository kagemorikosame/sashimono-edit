r"""同梱した部品が、この機械で本当に動くかを確かめる

    Sashimono.exe --self-check
    .venv\Scripts\python.exe -m sashimono --self-check

編集画面は出さない 1 項目 1 行で結果を出し、どれか 1 つでも動かなければ終了コード 1
結果は標準出力へ書く 標準出力が無いとき（窓だけの exe をパイプを付けずに起動した）は、
OS のメッセージ窓で見せる（#612 で Windows のほかに macOS と Linux も）

配った zip で一番起きやすい失敗は「組み立てたときに部品を積み忘れた」
（動的に読み込む Lua の実体、FFmpeg の DLL、Qt の GL プラグイン）
起動しただけでは分からない 描いて・書き出して・走らせて、初めて分かる
使う人の機械で確かめてもらうときも、この 1 行を打ってもらえば足りる

どの項目も**実際の道を通す** 読み込めるかだけを見ると、DLL が足りないのに
「読み込めた」と通ってしまう（読み込みは遅延で、呼んだ時点で初めて探しに行く）
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

__all__ = ["CheckResult", "format_results", "run_self_check"]

#: 書き出しを確かめる符号化器 どの機械にもある CPU のもの
CPU_CODEC = "libx264"

#: 見本を描く大きさ 小さくてよい 動くかどうかだけを見る
#: 偶数にする h.264 は幅も高さも偶数でないと符号化できない
SAMPLE_SIZE = 64

#: 書き出す先のフォルダの名前 日本語と空白を含める
#: 使う人の置き場（ユーザー名が日本語の人の一時フォルダ・書き出し先）はこういう名前になる
#: ASCII の名前でだけ確かめると、パスを狭い文字コードで渡す部品の積み違えを見逃す
JAPANESE_FOLDER = "確かめる 日本語"

#: GL を使わずに符号化する項目の名前 配る zip をまっさらな Windows で確かめる道具
#: （tools/check_clean_machine.ps1）が、GPU の無い機械でもこの項目は通ることを見る
ENCODE_CHECK_NAME = "FFmpeg で符号化（日本語のパス）"

#: GL を使う 2 項目の名前 GPU の無い機械では、この 2 つだけが GL の理由で落ちる
#: まっさらな Windows で確かめる道具は、この 2 つが GL の理由で落ちたことを見分けて通す
RENDER_CHECK_NAME = "GL で描く"
EXPORT_CHECK_NAME = "書き出す（FFmpeg）"

#: Rust で書いた部品（拡張 sashimono.native._ext #607）を動かす項目の名前 GPU に依らないので、
#: まっさらな Windows でも通らなければならない
NATIVE_CHECK_NAME = "Rust の部品"

#: 符号化して読み戻すコマ数
ENCODE_FRAMES = 3

#: Qt の日本語訳を読めたときの、取り消しのボタンの文言
JAPANESE_CANCEL = "キャンセル"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """1 項目の結果"""

    name: str
    ok: bool
    detail: str = ""
    #: 動かなくても困らない項目（音の出口が無い機械など） 合否に混ぜない
    optional: bool = False


def run_self_check() -> list[CheckResult]:
    """全項目を順に確かめる 途中で落ちても、残りは続ける

    1 つの失敗で止めると、ほかに何が足りないのかが分からないまま
    組み立て直しを繰り返すことになる
    """
    checks: list[tuple[str, Callable[[], str], bool]] = [
        ("版", _version, False),
        ("Qt", _qt, False),
        ("Qt の日本語訳", _qt_translation, False),
        (LANGUAGE_CHECK_NAME, _language_tables, False),
        ("編集画面を組み立てる", _editor, False),
        (RENDER_CHECK_NAME, _render, False),
        (ENCODE_CHECK_NAME, _encode, False),
        (EXPORT_CHECK_NAME, _export, False),
        ("AviUtl スクリプト（Lua）", _lua, False),
        # Rust で書いた部品（#607） 呼んだ時に初めて読むので、起動しただけでは積み忘れが分からない
        (NATIVE_CHECK_NAME, _native, False),
        ("音の出口", _sound, True),
        ("スクリプト置き場", _script_roots, False),
        ("同梱の絵（アイコン・ボタンの印）", _bundled_files, False),
        ("追加機能の導入（pip）", _pip, False),
        (WORKER_CHECK_NAME, _worker, False),
        (ENCODER_PROBE_CHECK_NAME, _encoder_probe, False),
        # 合否に混ぜない 子で GL を作れない機械（リモート接続・仮想の画面）では、書き出しは
        # 自分でスレッドへ戻って書ける ここで分かるのは、戻る道を通る機械かどうか
        (WORKER_EXPORT_CHECK_NAME, _worker_export, True),
        (UPDATE_CHECK_NAME, _update, False),
        # 最後に置く ほかの項目が Qt・FFmpeg・Lua の DLL を読み終えてから数えないと、
        # まだ読んでいない部品の分を見逃す
        (VC_RUNTIME_CHECK_NAME, _vc_runtime, False),
    ]
    results = []
    for name, check, optional in checks:
        try:
            detail = check()
        except Exception as exc:
            last = traceback.extract_tb(exc.__traceback__)[-1:]
            where = f"（{Path(last[0].filename).name}:{last[0].lineno}）" if last else ""
            results.append(
                CheckResult(name, False, f"{type(exc).__name__}: {exc}{where}", optional)
            )
            continue
        results.append(CheckResult(name, True, detail, optional))
    return results


def _bundled_files() -> str:
    """同梱の絵が揃っているか 積み忘れた物があれば名前を挙げて落とす"""
    from sashimono.resources import BUNDLED_FILES, path_to

    missing = [name for name in BUNDLED_FILES if not path_to(name).is_file()]
    if missing:
        raise FileNotFoundError("見つからない: " + "、".join(missing))
    return f"{len(BUNDLED_FILES)} 個"


def format_results(results: list[CheckResult]) -> str:
    """結果を人が読める形に"""
    lines = []
    for result in results:
        mark = "ok" if result.ok else ("--" if result.optional else "NG")
        lines.append(f"[{mark}] {result.name}: {result.detail}")
    failed = [result for result in results if not result.ok and not result.optional]
    lines.append("すべて動いた" if not failed else f"動かない項目が {len(failed)} 個")
    return "\n".join(lines)


def main() -> int:
    results = run_self_check()
    text = format_results(results)
    passed = all(result.ok or result.optional for result in results)
    if sys.stdout is None:
        # 窓だけの exe を、パイプを付けずに起動した（ダブルクリックや、コマンドで
        # そのまま打った） 標準出力が無いので、書いても誰にも届かない
        # 結果を窓で見せる パイプを付けたとき（``| more`` や組み立ての確認）は
        # 標準出力がある
        _show(text, passed)
    else:
        _make_writable(sys.stdout, text)
        print(text, flush=True)
    return 0 if passed else 1


def _make_writable(stream: TextIO, text: str) -> None:
    """``text`` を書けない文字コードの出口なら UTF-8 へ切り替える

    パイプへ書くときの文字コードは Windows の既定（日本語の Windows なら cp932）
    英語の Windows（cp1252 CI の Windows も同じ）では日本語を 1 文字も書けず、結果を
    出す前に ``UnicodeEncodeError`` で落ちる 結果は何も出ないまま終了コードだけが 1 になり、
    どの部品が動かないのかを知る手段が無くなる UTF-8 ならファイルへ受けて読める
    書ける出口（日本語の Windows）は変えない ``| more`` で読む人の画面が化ける
    """
    encoding = stream.encoding or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")


#: メッセージ窓の題
MESSAGE_TITLE = "Sashimono Edit の自己診断"


def _show(text: str, passed: bool) -> None:
    """結果を窓で見せる

    **確かめる部品には頼らない** Qt も Rust の部品（#607）も自己診断が確かめる項目で、
    落ちたとき（DLL や拡張を積み忘れた）こそ結果を見せたいのに、それらで窓を出そうとすると
    何も出ない OS 自身が持つ窓の道（:func:`_native_message`）から出す
    """
    _native_message(text, MESSAGE_TITLE, warning=not passed)


def _native_message(
    text: str,
    title: str,
    *,
    warning: bool,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> bool:
    """OS のメッセージ窓で見せる 出せたら真

    Windows は user32 の MessageBoxW macOS は OS に入っている ``osascript`` Linux は
    デスクトップの道具（GNOME の ``zenity``・KDE の ``kdialog``） どれも配る zip の外の物なので、
    積み忘れに巻き込まれない Rust の側に置かないのは、拡張が読めないときに窓まで消えるため

    Linux は道具が入っていない機械がある そのときだけ Qt の窓へ落とす Qt の項目が通って
    アプリケーションがあるときに限る 無いまま作ると、画面の土台の部品が無い機械では
    プロセスごと落ちる（Qt は例外ではなく強制終了で止まる）
    """
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return _windows_message(text, title, warning=warning)
    if platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        # 画面の無い機械（SSH の先・CI） 窓はどの道でも出せない 標準出力も無いので
        # 結果は終了コードだけになる
        return False
    command = _dialog_command(text, title, warning=warning, platform=platform, which=which)
    if command is not None and _run_dialog(command):
        return True
    return _qt_message(text, title, warning=warning)


def _windows_message(text: str, title: str, *, warning: bool) -> bool:
    import ctypes

    # ほかの OS の型の検査で windll が無いと言われないよう、属性として引く
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    # 0x40 は情報、0x30 は警告の印 落ちた項目があるときは目立つ方で出す
    icon = 0x30 if warning else 0x40
    return bool(windll.user32.MessageBoxW(None, text, title, icon))


def _dialog_command(
    text: str,
    title: str,
    *,
    warning: bool,
    platform: str,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str] | None:
    """窓を出す道具の命令 道具が無ければ ``None``

    結果の文は引数で渡し、命令の文字の中へ埋めない 結果には例外の文（利用者の置き場や
    引用符を含みうる）が入り、AppleScript の文へ埋めると文が壊れて窓が出ない
    """
    if platform == "darwin":
        osascript = which("osascript")
        if osascript is None:
            return None
        icon = "caution" if warning else "note"
        return [
            osascript,
            "-e",
            "on run argv",
            "-e",
            "display dialog (item 1 of argv) with title (item 2 of argv)"
            f' buttons {{"OK"}} default button 1 with icon {icon}',
            "-e",
            "end run",
            text,
            title,
        ]
    zenity = which("zenity")
    if zenity is not None:
        # 結果の文に < や & が入っても飾りの書式として読ませない
        kind = "--warning" if warning else "--info"
        return [zenity, kind, "--no-markup", f"--title={title}", f"--text={text}"]
    kdialog = which("kdialog")
    if kdialog is not None:
        return [kdialog, "--title", title, "--sorry" if warning else "--msgbox", text]
    return None


#: zenity が窓を閉じた（取り消し・Esc）ときに返させる終了コード
#: 既定の 1 は GTK が画面に繋げなかったときと同じ値で、出なかったのに出たと読んで Qt へ落ちない
#: 環境変数で別の値へ変え、1 を「出なかった」の側に残す
_ZENITY_CLOSED = 5


def _dialog_shown_codes(tool: str) -> frozenset[int]:
    """窓が出て読まれたと読む終了コード それ以外（画面に繋げない・引数の誤り）は出なかったと読む

    道具ごとに分ける osascript は OK の 1 つだけの窓で Esc でも閉じず、失敗はすべて 1 なので 0 だけ
    kdialog は閉じると 1 を返し、画面に繋げないときは Qt が強制終了で止まる（負の値）
    """
    if tool == "zenity":
        return frozenset({0, _ZENITY_CLOSED})
    if tool == "kdialog":
        return frozenset({0, 1})
    return frozenset({0})


def _run_dialog(command: list[str]) -> bool:
    tool = Path(command[0]).stem.lower()
    env = None
    if tool == "zenity":
        closed = str(_ZENITY_CLOSED)
        env = {**os.environ, "ZENITY_CANCEL": closed, "ZENITY_ESC": closed}
    try:
        completed = subprocess.run(command, check=False, capture_output=True, env=env)
    except OSError:
        return False
    return completed.returncode in _dialog_shown_codes(tool)


def _qt_message(text: str, title: str, *, warning: bool) -> bool:
    """Qt の窓 Qt の項目が通ってアプリケーションがあるときだけ出す"""
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
    except ImportError:
        return False
    if QApplication.instance() is None:
        return False
    icon = QMessageBox.Icon.Warning if warning else QMessageBox.Icon.Information
    QMessageBox(icon, title, text).exec()
    return True


def _version() -> str:
    from sashimono import __version__

    frozen = "配布版" if getattr(sys, "frozen", False) else "開発環境"
    return f"{__version__}（{frozen} Python {sys.version.split()[0]}）"


#: 自己診断のあいだ生かしておく Qt のアプリケーション
#: 作っただけで持っておかないと、Python の側の参照が切れた時点で壊され、
#: 後の項目（編集画面・GL）がアプリケーション無しで動くことになる
_application: object = None


def _qt() -> str:
    from PySide6.QtCore import qVersion
    from PySide6.QtWidgets import QApplication

    global _application
    # 画面は出さないが、GL のコンテキストは QGuiApplication が無いと作れない
    if QApplication.instance() is None:
        _application = QApplication([sys.argv[0] if sys.argv else "sashimono"])
    return f"Qt {qVersion()}"


def _qt_translation() -> str:
    """Qt 標準の文言の日本語訳を積んだか

    積み忘れても起動はするが、確認の窓のボタンが Save / Discard / Cancel と英語で出る
    起動しただけでは気付きにくいので、ここで落とす
    """
    from PySide6.QtWidgets import QApplication, QMessageBox

    from sashimono.ui.translation import QT_TRANSLATION, install_qt_translation

    application = QApplication.instance()
    if application is None:
        raise RuntimeError("Qt のアプリケーションが無い（Qt の項目が落ちている）")
    folder = install_qt_translation(application)
    if folder is None:
        raise RuntimeError(f"{QT_TRANSLATION}.qm が見つからない")
    box = QMessageBox()
    box.setStandardButtons(QMessageBox.StandardButton.Cancel)
    # Linux の GNOME では「キャンセル(&C)」のように、キーの印が付いて返る 付いたまま比べると、
    # 訳せているのに自己診断が落ちる
    label = re.sub(r"\(&.\)$", "", box.button(QMessageBox.StandardButton.Cancel).text())
    # 英語でないことではなく日本語であることを見る 別の言語の翻訳を積み違えても
    # 「英語ではない」で通ってしまう
    if label != JAPANESE_CANCEL:
        raise RuntimeError(f"{folder} の翻訳を読んだが、ボタンが日本語にならない（{label}）")
    return label


#: 本体の言語の表の項目の名前（#577）
LANGUAGE_CHECK_NAME = "言語の表"


def _language_tables() -> str:
    """本体に入れた言語の表と、その言語の Qt の訳を積んだか

    表を積み忘れると英語を選んでも日本語のまま出る Qt の訳（``qtbase_en``）を積み忘れると、
    英語の画面の確認のボタンだけが別の言語で出る どちらも起動はするので、ここで落とす
    置いた言語パックは見ない（本人の置き場は確かめる間は空の一時フォルダ）
    今の Qt の訳を入れ替えると後の項目が変わるので、ファイルが在るかだけを見る
    """
    from sashimono.core.i18n import bundled_root, scan
    from sashimono.ui.translation import find_qt_translation

    # 置き場は毎回空の一時フォルダを作る 決まった名前のフォルダだと、前に何かが残っていれば
    # それを読み、本体の表が正しくても確かめが落ちる
    with tempfile.TemporaryDirectory(prefix="sashimono-no-language-packs-") as folder:
        shelf = scan(placed=Path(folder))
    if shelf.skipped:
        raise RuntimeError(
            "読めない表: " + "、".join(f"{s.path.name} {s.reason}" for s in shelf.skipped)
        )
    if not shelf.bundled:
        raise FileNotFoundError(f"{bundled_root()} に言語の表が無い")
    missing = [code for code in shelf.bundled if find_qt_translation(code) is None]
    if missing:
        raise FileNotFoundError("Qt の訳が無い: " + "、".join(f"qtbase_{code}" for code in missing))
    return "、".join(f"{code} {len(pack.messages)} 件" for code, pack in shelf.bundled.items())


#: 編集画面が読み書きする、本人の置き場 確かめる間だけ一時フォルダへ向ける
USER_FOLDER_VARIABLES = ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_STATE_HOME")


@contextmanager
def _isolated_user_folders() -> Iterator[Path]:
    """本人の設定・退避・キャッシュの置き場を、確かめる間だけ一時フォルダへ向ける

    編集画面は閉じるときに**画面の並びを保存する** 見せていない窓を閉じると、
    本人が整えた並びを既定の並びで上書きしてしまう 退避と二重起動の印も同じ
    """
    saved = {name: os.environ.get(name) for name in USER_FOLDER_VARIABLES}
    with tempfile.TemporaryDirectory(prefix="sashimono-check-home-") as folder:
        for name in USER_FOLDER_VARIABLES:
            os.environ[name] = str(Path(folder) / name.lower())
        try:
            yield Path(folder)
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def _editor() -> str:
    """編集画面を、見せずに組み立てて閉じる

    部品を 1 つずつ動かす項目だけでは、**画面の側だけが読み込む部品**の
    積み忘れを見逃す（自己診断は通るのに、起動すると落ちる）
    """
    from PySide6.QtWidgets import QWidget

    from sashimono.core.model import Project
    from sashimono.ui.main_window import MainWindow

    with _isolated_user_folders():
        window = MainWindow(Project.create(), confirm_unsaved=False)
        try:
            parts = len(window.findChildren(QWidget))
        finally:
            window.close()
    return f"部品 {parts} 個"


def _sample_project() -> object:
    """文字と図形を 1 つずつ置いた見本 2 コマ

    文字を入れるのは、書体の読み込み（Qt のフォントの仕組み）まで通すため
    図形だけだとシェーダしか通らない
    """
    from sashimono.core.commands import AddClip, AddTrack
    from sashimono.core.model import (
        Clip,
        GeneratedSource,
        Project,
        ProjectSettings,
        Track,
        TrackKind,
    )
    from sashimono.core.timebase import FrameRate
    from sashimono.effects.sources import TEXT

    settings = ProjectSettings(width=SAMPLE_SIZE, height=SAMPLE_SIZE, frame_rate=FrameRate(30))
    project = Project.create(settings)
    below, above = Track(TrackKind.VIDEO, "V1"), Track(TrackKind.VIDEO, "V2")
    project = AddTrack(below).apply(project)
    project = AddTrack(above).apply(project)
    shape = GeneratedSource(
        kind="shape", params={"shape": "background", "color": (0.2, 0.4, 0.8, 1.0)}
    )
    project = AddClip(below.id, Clip(timeline_start=0, duration=2, source=shape)).apply(project)
    text = TEXT.create(text="木", size=32)
    return AddClip(above.id, Clip(timeline_start=0, duration=2, source=text)).apply(project)


def _render() -> str:
    import numpy as np

    from sashimono.core.model import Project
    from sashimono.engine.render import FrameRenderer

    project = _sample_project()
    assert isinstance(project, Project)
    renderer = FrameRenderer(project)
    try:
        image = renderer.render(0)
    finally:
        renderer.close()
    # 背景の青が出ていること 真っ黒なら、GL は動いたふりをして何も描いていない
    blue = int(np.median(image[..., 2]))
    if blue < 100:
        raise RuntimeError(f"描いた絵が暗すぎる（青 {blue}） シェーダが動いていない")
    return f"{image.shape[1]}x{image.shape[0]} を描けた"


def _encode() -> str:
    """GL を通さずに FFmpeg で符号化し、読み戻す 置き場は日本語と空白を含むフォルダ

    書き出す項目は合成に GL を使うので、GPU の無い機械では FFmpeg まで届かずに落ちる
    それでは FFmpeg の DLL を積み忘れたのか GL が無いだけなのかを分けられない
    FFmpeg だけをここで通しておけば、GL の無い機械でも符号化の部品は確かめられる
    """
    import av
    import numpy as np

    with tempfile.TemporaryDirectory(prefix="sashimono-check-") as folder:
        target = Path(folder) / JAPANESE_FOLDER / "符号化.mp4"
        target.parent.mkdir()
        with av.open(str(target), mode="w") as container:
            # add_stream は種類の union を返す 映像として扱うので型を確定させる
            stream = cast("av.video.stream.VideoStream", container.add_stream(CPU_CODEC, rate=30))
            stream.width = SAMPLE_SIZE
            stream.height = SAMPLE_SIZE
            stream.pix_fmt = "yuv420p"
            for index in range(ENCODE_FRAMES):
                # コマごとに明るさを変える 同じ絵が続くと符号化器が中身を省き、
                # 読み戻す側の確かめが緩くなる
                image = np.full((SAMPLE_SIZE, SAMPLE_SIZE, 3), 60 * index, dtype=np.uint8)
                frame = av.video.frame.VideoFrame.from_ndarray(image, format="rgb24")
                container.mux(stream.encode(frame))
            container.mux(stream.encode(None))
        with av.open(str(target)) as container:
            frames = sum(1 for _ in container.decode(video=0))
    if frames != ENCODE_FRAMES:
        raise RuntimeError(f"符号化した動画が {frames} コマ（{ENCODE_FRAMES} コマのはず）")
    return f"{CPU_CODEC} で {frames} コマ書いて読み戻せた（{JAPANESE_FOLDER}）"


def _export() -> str:
    import av

    from sashimono.core.model import Project
    from sashimono.engine.encode import ExportSettings, available_video_codecs, export_project

    codecs = available_video_codecs()
    if not codecs:
        raise RuntimeError("使える映像コーデックが 1 つも無い（FFmpeg を積み忘れている）")
    project = _sample_project()
    assert isinstance(project, Project)
    with tempfile.TemporaryDirectory(prefix="sashimono-check-") as folder:
        target = Path(folder) / JAPANESE_FOLDER / "書き出し.mp4"
        target.parent.mkdir()
        # 実際の書き出しと同じ道を通す 符号化だけを試すと、書き出しが使う
        # 合成・音の混ぜ・mux のどこかで足りないものを見逃す
        # 符号化器は CPU のものを使う 機械ごとに有無が違う GPU の符号化器で
        # 確かめると、同じ zip が機械によって通ったり落ちたりする
        # CPU の符号化器は libx264 しかない（VIDEO_CODEC_PREFERENCE） 無ければ、
        # GPU の符号化器が無い機械で書き出せないということなので、落とす
        if CPU_CODEC not in codecs:
            raise RuntimeError(
                f"CPU の符号化器 {CPU_CODEC} が無い（GPU の符号化器が無い機械で書き出せない）"
            )
        export_project(project, ExportSettings(path=target, video_codec=CPU_CODEC))
        with av.open(str(target)) as container:
            frames = sum(1 for _ in container.decode(video=0))
    # 見本の長さと同じだけ読めること 1 コマでも読めれば通す形だと、
    # 書き出しが黙って途中で切れても気づけない
    if frames != project.duration:
        raise RuntimeError(f"書き出した動画が {frames} コマ（{project.duration} コマのはず）")
    return (
        f"{CPU_CODEC} で書き出して {frames} コマ読み戻せた（使える符号化器: {', '.join(codecs)}）"
    )


def _lua() -> str:
    from sashimono.compat.aviutl.objapi import ObjectState
    from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

    runtime = LuaScriptRuntime()
    state = ObjectState(image=blank_image(8, 8))
    # 値を書き換えるだけの 1 行 Lua の実体（lupa の中の DLL）が無いと、
    # ランタイムを作る所か、ここで落ちる
    result = runtime.run("obj.ox = 1 + 2", state, script="動作確認")
    if result.failed:
        raise RuntimeError(result.message)
    if state.ox != 3:
        raise RuntimeError(f"計算が合わない（{state.ox}）")
    return "スクリプトを走らせられた"


def _native() -> str:
    import numpy as np

    from sashimono import native

    samples = np.array([[0.5, -0.5], [2.0, -2.0], [0.5, 0.5]], dtype=np.float32)
    out = np.empty_like(samples)
    # 上限 1.0 を越えた 2 つ目の標本だけが上限まで絞られる 拡張（_ext.pyd）が無ければ、ここで
    # 組み立ての誤りを言う例外になる
    if not native.limiter_limit(samples, out, 1.0, 0.0, 0):
        raise RuntimeError("越えた山を見つけられない")
    if abs(float(out[1, 0]) - 1.0) > 1e-6 or float(out[2, 0]) != 0.5:
        raise RuntimeError(f"絞った値が合わない（{out.tolist()}）")
    return "リミッターを Rust で動かせた"


def _sound() -> str:
    import sounddevice

    # 出口が無い機械（音の装置を外した PC、リモート接続）でも編集はできる
    # 合否には混ぜないが、PortAudio の DLL が無いのは import の時点で分かる
    device = sounddevice.query_devices(kind="output")
    return f"{device['name']}"


def _script_roots() -> str:
    """見に行く場所と、**実際に読めた本数**

    場所を並べるだけでは、置いたのに読まれない（拡張子の見落とし・文字コード）を
    見逃す 置き場ごとに走査して数える
    """
    from sashimono.compat.aviutl.catalog import ScriptCatalog, default_script_roots
    from sashimono.compat.aviutl.report import CompatibilityReport

    roots = default_script_roots()
    if not roots:
        return "（見に行く場所が無い）"
    parts = []
    for root in roots:
        if not root.exists():
            parts.append(f"{root}（無い）")
            continue
        # 読めなかった記録を本体の記録へ混ぜない 自己診断で動いた跡が残ると、
        # 互換の穴の数え方が狂う
        found = ScriptCatalog((root,), report=CompatibilityReport()).scan()
        parts.append(f"{root}（{len(found)} 本）")
    return " / ".join(parts)


def _pip() -> str:
    """導入ボタンが使う pip が、この実行環境の中にあるか

    配布版には Python の本体が無いので、pip を積み忘れると導入ボタンが黙って動かない
    """
    from pip import __version__ as pip_version

    return f"pip {pip_version}"


#: 別のプロセスの項目の名前（#440）
WORKER_CHECK_NAME = "別のプロセスで走らせる（控えの作成）"


def _worker() -> str:
    """裏の処理を走らせる子のプロセスを、この exe で起こせるか

    配布版では子も同じ exe で、``app.main`` の頭の ``freeze_support`` が子の役へ回す
    組み立てでそこが抜けると、控えを作るたびに編集画面がもう 1 つ立ち上がる 起動の途中で
    Defender に止められる機械も、ここで分かる（控えはスレッドへ戻して作れるが遅い）
    """
    from sashimono.engine.worker import probe_job, run_in_process

    seen: list[float] = []
    answer = run_in_process(probe_job, {"value": "子が答えた"}, progress=seen.append)
    if answer != "子が答えた" or not seen:
        raise RuntimeError(f"子から答えが返らなかった（{answer!r} 進み具合 {len(seen)} 回）")
    return f"{answer}（進み具合 {len(seen)} 回）"


#: エンコーダを別のプロセスで確かめる項目の名前（#464）
ENCODER_PROBE_CHECK_NAME = "別のプロセスでエンコーダを確かめる"


def _encoder_probe() -> str:
    """エンコーダの確かめの子を、この exe で起こして答えを受けられるか

    子を起こせないと、エンコーダの確かめはこのプロセスの中へ戻り、書き出しの項目は
    それでも通る 戻った配布版は、駆動の壊れた機械で書き出しを押すとアプリごと落ちる
    （#464 の前と同じ）ので、子の道そのものをここで別に確かめる
    CPU の物で確かめる GPU の物は機械ごとに有無が違い、同じ zip が機械で通ったり落ちたりする
    """
    from sashimono.engine.encoders import _probe_in_child

    answers = _probe_in_child([CPU_CODEC])
    if answers != {CPU_CODEC: True}:
        raise RuntimeError(f"子が {CPU_CODEC} で書けると答えなかった（{answers!r}）")
    return f"子が {CPU_CODEC} で書けると答えた"


#: 別のプロセスで書き出す項目の名前（#453）
WORKER_EXPORT_CHECK_NAME = "別のプロセスで書き出す"


def _worker_export() -> str:
    """書き出しの子が、この exe の中で GL を作って書き出せるか

    子は自分で ``QGuiApplication`` と GL を作る 配る zip で Qt の画面の部品（platforms の
    プラグイン）を子が見つけられないと、書き出しのたびにスレッドへ戻る（遅いが書ける）
    """
    import av

    from sashimono.core.model import Project
    from sashimono.engine.encode import ExportSettings
    from sashimono.engine.encode.export_job import AviUtlRuntime, ExportOutcome, export_job
    from sashimono.engine.worker import run_in_process

    project = _sample_project()
    assert isinstance(project, Project)
    with tempfile.TemporaryDirectory(prefix="sashimono-check-") as folder:
        target = Path(folder) / JAPANESE_FOLDER / "子の書き出し.mp4"
        target.parent.mkdir()
        outcome = run_in_process(
            export_job,
            {
                "project": project,
                "settings": ExportSettings(path=target, video_codec=CPU_CODEC),
                "runtime": AviUtlRuntime.capture(),
            },
        )
        if not isinstance(outcome, ExportOutcome):
            raise RuntimeError(f"子から結果が返らなかった（{outcome!r}）")
        # 子は書き出しの失敗を例外にせず結果で返す（互換性の記録を一緒に返すため）
        # 見ないと、書けなかった子を通ったと数え、無いファイルを開いて訳の分からない文で落ちる
        if outcome.error is not None:
            raise RuntimeError(f"子が書き出せなかった: {outcome.error}")
        with av.open(outcome.path) as container:
            frames = sum(1 for _ in container.decode(video=0))
    if frames != project.duration:
        raise RuntimeError(f"子が書き出した動画が {frames} コマ（{project.duration} コマのはず）")
    return f"子が {CPU_CODEC} で書き出して {frames} コマ読み戻せた"


#: 自動更新の項目の名前 配る zip を組み立てる道具が、この項目が通ったかを見る
UPDATE_CHECK_NAME = "自動更新"


def _update() -> str:
    """更新の部品（署名・照合・展開・入れ替え係）が、この実行環境で動くか

    ネットワークには出ない その場で作った使い捨ての鍵と見本のリリースで通す
    埋め込んだ公開鍵の数も出す 0 本の版は更新を確かめない（配る前に気付けるように）
    """
    from sashimono.update.rehearsal import rehearse
    from sashimono.update.signing import TRUSTED_PUBLIC_KEYS, trusted_keys

    with tempfile.TemporaryDirectory(prefix="sashimono-check-update-") as folder:
        detail = rehearse(Path(folder))
    keys = len(trusted_keys())
    if keys != len(TRUSTED_PUBLIC_KEYS):
        raise RuntimeError("埋め込んだ公開鍵に読めない物がある（貼り間違い）")
    suffix = f"公開鍵 {keys} 本" if keys else "公開鍵が入っていない（この版は更新を確かめない）"
    return f"{detail} {suffix}"


#: Visual C++ の実行時の部品の項目の名前
VC_RUNTIME_CHECK_NAME = "Visual C++ の実行時の部品"

#: Visual C++ の実行時の部品の名前の頭（小文字） 再頒布可能パッケージが System32 へ入れる物
#: ucrtbase と api-ms-win-crt-* は Windows 10 から Windows の一部なので数えない
VC_RUNTIME_PREFIXES = ("vcruntime140", "msvcp140", "concrt140", "vcomp140")


def _vc_runtime() -> str:
    """読み込んだ Visual C++ の実行時の部品が、配布版の中から来ているか

    開発機にも CI の Windows にも再頒布可能パッケージが入っていて、System32 に同じ名前の
    DLL がある zip に積み忘れていても、そちらを読んで動いてしまう 入っていない機械では
    起動の時点で「VCRUNTIME140.dll が見つからない」と出て、自己診断にすらたどり着かない
    読み込んだ部品の場所を 1 つずつ見て、配布版に無い物を Windows 側から借りていれば落とす
    """
    if not getattr(sys, "frozen", False):
        return "開発環境では見ない（配布版で確かめる）"
    if sys.platform != "win32":
        # Windows の部品なので、ほかの OS の配布版（Linux の試験版 #688）には無い 数えに行くと
        # 「数えられない」で必ず落ち、動いている版を壊れていると伝える
        return "Windows だけの部品なので見ない"
    return vc_runtime_report(loaded_modules(), Path(sys.executable).parent)


def vc_runtime_report(loaded: Iterable[Path], bundle: Path) -> str:
    """``loaded``（読み込んだ DLL）のうち Visual C++ の実行時の部品を、``bundle`` と照らす

    配布版の中から読んだ物は良し Windows 側から読んでいても、同じ名前の物を配布版が
    持っていれば、入っていない機械ではそちらが読まれるので良し どちらでもない物があれば落とす
    """
    runtime = [path for path in loaded if path.name.lower().startswith(VC_RUNTIME_PREFIXES)]
    if not runtime:
        # 配布版の Python 自身が vcruntime140.dll を読む 1 つも無いのは数え方が壊れている
        raise RuntimeError("読み込んだ部品を数えられない")
    root = _normalized(bundle)
    own = {path.name.lower() for path in bundle.rglob("*.dll")}
    inside = [path for path in runtime if _normalized(path).startswith(root + os.sep)]
    borrowed = [path for path in runtime if path not in inside]
    missing = [path for path in borrowed if path.name.lower() not in own]
    if missing:
        raise RuntimeError(
            "配布版に無い部品を外（Windows や開発の道具の置き場）から読んでいる"
            "（再頒布可能パッケージの無い機械では起動しない）: "
            + "、".join(str(path) for path in missing)
        )
    detail = f"配布版の中の {len(inside)} 個を読んだ"
    if borrowed:
        names = "、".join(sorted({path.name for path in borrowed}))
        detail += f" 外の物を先に読んだ（配布版にも同じ名前がある）: {names}"
    return detail


def _normalized(path: Path) -> str:
    # 大文字小文字と区切りを揃える Windows が返す綴りと sys.executable の綴りは揺れる
    return os.path.normcase(os.path.normpath(str(path)))


def loaded_modules() -> list[Path]:
    """このプロセスが読み込んでいる DLL の場所 Windows 以外では空"""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.K32EnumProcessModules.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HMODULE),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.K32EnumProcessModules.restype = wintypes.BOOL
    kernel.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetModuleFileNameW.restype = wintypes.DWORD

    process = kernel.GetCurrentProcess()
    count = 1024
    while True:
        handles = (wintypes.HMODULE * count)()
        needed = wintypes.DWORD()
        if not kernel.K32EnumProcessModules(
            process, handles, ctypes.sizeof(handles), ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        # 読み込んだ数が枠を超えたら、枠を広げて数え直す 切れた所までで返すと、
        # 後ろに並んだ部品を見ないまま「良し」と言う
        if needed.value <= ctypes.sizeof(handles):
            break
        count = needed.value // ctypes.sizeof(wintypes.HMODULE) + 64
    paths = []
    buffer = ctypes.create_unicode_buffer(32768)
    for handle in handles[: needed.value // ctypes.sizeof(wintypes.HMODULE)]:
        if kernel.GetModuleFileNameW(handle, buffer, len(buffer)):
            paths.append(Path(buffer.value))
    return paths


if __name__ == "__main__":  # pragma: no cover - 入口は sashimono.app
    raise SystemExit(main())
