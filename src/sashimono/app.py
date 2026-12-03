r"""アプリケーションの入口

.venv\Scripts\python.exe -m sashimono

**一番上では Qt を読まない** 読むのは、いつもの起動（:func:`_start_editor`）の中
配布版は同じ exe が 3 つの役をする（編集画面・自己診断・導入ボタンの pip）
一番上で Qt と編集画面を読むと、

- Qt の部品が欠けた配布版では、自己診断にたどり着く前に落ちる
  （結果を見せる窓も出ない 欠けたことを知りたいまさにそのときに何も出ない）
- 導入ボタンの pip も、Qt 一式を読み込んでから走ることになる
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

# この 2 つは Qt を読まない（読まないことを試験で押さえている）
from sashimono.asr import activate_runtime
from sashimono.core.userdirs import migrate_legacy_folders
from sashimono.runtime import pip_arguments, recover_runtime_swap, run_pip

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

    from sashimono.ui.main_window import MainWindow
    from sashimono.ui.splash import SplashChoices, StartupSplash

__all__ = [
    "ADD_ON_CHECK_FLAG",
    "CLI_EXECUTABLE",
    "CLI_FLAG",
    "IMPORT_CHECK_FLAG",
    "MCP_FLAG",
    "SELF_CHECK_FLAG",
    "main",
]

#: 画面を出さずに、同梱した部品が動くかだけを確かめる
SELF_CHECK_FLAG = "--self-check"
#: 画面を出さずに、渡した置き場（``;`` 区切り）を足して部品を import してみる
#: 配布版を組み立てる道具が、後から入れる部品に要る標準ライブラリが揃っているかを見る
IMPORT_CHECK_FLAG = "--import-check"
#: 画面を出さずに、後から入れる部品を導入ボタンと同じ入れ方で渡した置き場へ入れ、読んでみる
#: 配る zip の確かめが使う（:mod:`sashimono.addon_check`） ネットにつなぐ
ADD_ON_CHECK_FLAG = "--add-on-check"
#: 画面を出さずに作品を作り編集する（:mod:`sashimono.cli` #505） 後ろの引数は CLI のコマンド
CLI_FLAG = "--cli"
#: 配る zip に付ける端末用の exe の名前（拡張子なし） コンソールのアプリの小さな中継役で、隣の
#: Sashimono.exe へ --cli を付けて渡す（:mod:`sashimono.cli.relay` tools/build_package.py）
#: 端末から打つと終わりを待ち、標準出力と終了コードがそのまま届く 窓の Sashimono.exe は
#: 端末が待たない
CLI_EXECUTABLE = "Sashimono-cli"

#: 画面を出さずに、標準入出力の MCP サーバとして起動中のアプリへ中継する（#559）
#: 外の AI（Claude Code・Codex）が子として起こす（:mod:`sashimono.external.relay`）
MCP_FLAG = "--mcp"


def import_check(places: str, modules: list[str], write: Callable[[str], None] = print) -> int:
    """``places`` を探す道の前へ足して ``modules`` を import する 読めない物があれば 1

    結果の行は ``write`` へ渡す 配る zip の確かめ（``--add-on-check``）は、別の exe を起こさずに
    同じプロセスの中で読み、行を自分の要約へまとめる（:mod:`sashimono.addon_check`）

    前へ足す 配布版は、画面のボタンで入れた部品の置き場を前へ足して読む
    （:func:`~sashimono.runtime.activate_runtime`） 同じ順で読まないと、使う人の手元とは
    違う物を読んで確かめることになる 標準ライブラリは置き場に無いので、配布版の持ち物しか
    見えない
    """
    import importlib
    import os

    from sashimono.runtime import read_path_files

    for place in reversed(places.split(os.pathsep)):
        if place and place not in sys.path:
            sys.path.insert(0, place)
        if place:
            # 配布版が入れた置き場を読むのと同じく .pth も読む（pywin32 が要る）
            read_path_files(place)
    failed = 0
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:
            failed += 1
            write(f"[NG] {name}: {type(exc).__name__}: {exc}")
        else:
            write(f"[ok] {name}")
    return 1 if failed else 0


def _add_on_check(place: str, rest: list[str]) -> int:
    """``--add-on-check <置き場> [<子を 1 つ待つ秒数>]`` 秒数が読めなければ 2 で終わる

    読めない秒数を既定に置き換えて走らせると、CI の待ちに収まらない長さで待ち、要約を
    書く前にジョブが取り消される
    """
    from sashimono.addon_check import main as add_on_check

    if not rest:
        return add_on_check(place)
    try:
        seconds = float(rest[0])
    except ValueError:
        seconds = 0.0
    # nan と inf も断る どちらも比べると外れる
    if not 0 < seconds < float("inf"):
        if sys.stderr is not None:
            print(f"{ADD_ON_CHECK_FLAG} の秒数が読めない: {rest[0]}", file=sys.stderr)
        return 2
    return add_on_check(place, seconds)


def is_python_script_start(arguments: list[str]) -> bool:
    """配布版の exe が ``Sashimono.exe 何か.py ...`` と、Python の台本を渡されて起こされたか

    pip はソースの形（sdist）から組むとき、``sys.executable`` に自分の起動部
    （``__pip-runner__.py``）や組み立ての係（``_in_process.py``）を渡して子を立てる
    配布版の ``sys.executable`` はこの exe なので、受けないと台本の場所をプロジェクトとして
    編集画面が裏で立ち、導入が終わらなくなる（0.1.0 の zip で起きた）
    開発の環境では ``sys.executable`` が本物の Python なので、ここへは来ない
    """
    from sashimono.runtime import is_frozen

    return is_frozen() and len(arguments) >= 2 and arguments[1].lower().endswith(".py")


def refuse_script(script: str) -> int:
    """台本は走らせずに、理由を出して 1 で終わる

    ``python 台本.py`` と同じに走らせることはしない 走らせても、配布版は環境変数の
    ``PYTHONPATH`` を読まない（PyInstaller が切り離している 0.1.0 の exe で確かめた）ので、
    pip が組み立て用に入れた部品を係が見つけられず、組み立ては結局通らない そのうえ
    exe へ落とした .py がそのまま動くことになる 失敗で終われば、pip は組めなかったと言って止まる
    導入ボタンは wheel だけを入れる（``--only-binary :all:``）ので、ふだんはここへ来ない
    """
    message = (
        f"Sashimono.exe は Python の台本を走らせない: {script}\n"
        "配布版はソースの形の部品を組めないので、wheel のある版を入れる（--only-binary :all:）"
    )
    # 窓の無い配布版をコマンドから出力を受けずに起こすと sys.stderr が無い
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    # 別のプロセスの子（控えの作成など #440）として起こされたときは、ここで子の役をして終わる
    # 何より先に行う 配布版は子も同じ exe で、下の引数の読み分けや編集画面の起動に進むと、
    # 子のつもりの exe が窓をもう 1 つ出す 開発の環境では Python が子を起こすので何もしない
    if argv is None:
        import multiprocessing

        multiprocessing.freeze_support()
    arguments = sys.argv if argv is None else argv

    # 配布版は自分自身が pip の代わりになる 導入ボタンと --add-on-check はもう子を起こさず
    # このプロセスの中で pip を走らせる（runtime.run_pip_here） ここは手で
    # ``Sashimono.exe -m pip ...`` と起こされたときのために残す 受けないと
    # pip のつもりで Sashimono がもう 1 つ起動する
    pip_args = pip_arguments(arguments)
    if pip_args is not None:
        return run_pip(pip_args)

    # 自己診断だけを頼まれたときに限る ほかの引数（プロジェクトの場所）と一緒に
    # 渡されたら、開くつもりの起動として扱う 自己診断を優先すると、頼んだ
    # プロジェクトが開かずに黙って終わる
    if len(arguments) >= 3 and arguments[1] == IMPORT_CHECK_FLAG:
        return import_check(arguments[2], arguments[3:])

    if list(arguments[1:2]) == [ADD_ON_CHECK_FLAG] and len(arguments) in (3, 4):
        return _add_on_check(arguments[2], arguments[3:])

    if is_python_script_start(arguments):
        return refuse_script(arguments[1])

    if list(arguments[1:]) == [MCP_FLAG]:
        # 外の AI が子として起こす 編集画面も本人の置き場の引き継ぎも要らない（起動中の
        # アプリへ中継するだけ） 下の起動へ進むと、道具を使うたびに窓がもう 1 つ出る
        from sashimono.external.relay import main as relay

        return relay()

    if list(arguments[1:]) == [SELF_CHECK_FLAG]:
        from sashimono.selfcheck import main as self_check

        return self_check()

    # 画面を出さずに作品を作り編集する（#505） 編集画面の起動（置き場の引き継ぎ・更新の入れ替え・
    # 起動画面）より前に分ける それらは画面の起動のためで、端末から打つたびに走らせない
    # 端末用の Sashimono-cli.exe（中継役 cli/relay.py）もこの道へ渡す パイプや Start-Process で
    # 窓の Sashimono.exe を直に呼ぶ外の道具も、同じくこの道を使える
    if list(arguments[1:2]) == [CLI_FLAG]:
        from sashimono.cli import main as cli

        return cli(arguments[2:])

    return _start_editor(arguments)


def absolute_project_argument(arguments: list[str]) -> list[str]:
    """開くプロジェクト（1 つ目の引数）を絶対の場所にした引数

    起動の頭で作業場所をインストール先の外へ移す（:func:`_start_editor`）ので、移す前に
    直しておく 相対のまま移すと、コマンドの行で ``Sashimono.exe 作品.sme`` と渡された物を
    移した先で探して開けず、更新で起こし直すときにも別の場所を渡す ``-`` で始まる物は
    Qt の引数なので触らない
    """
    if len(arguments) < 2 or not arguments[1] or arguments[1].startswith("-"):
        return list(arguments)
    return [arguments[0], str(Path(arguments[1]).resolve()), *arguments[2:]]


def _start_editor(arguments: list[str]) -> int:
    """いつもの起動 Qt と編集画面はここで初めて読む"""
    from sashimono.runtime import app_dir
    from sashimono.update.swap import leave_install_folder

    # 作業場所をインストール先の外へ移す 何より先に行う Explorer やショートカットから
    # 起こすと作業場所がインストール先になり、この後に起こす子（入れ替え係・pip・AI）が
    # 受け継いで、更新の入れ替えでフォルダの名前を変えるのを断らせる（#279）
    # 配布版だけ（開発の環境ではインストール先が無い）
    arguments = absolute_project_argument(arguments)
    leave_install_folder(app_dir())
    # 改名前の置き場（設定・退避・導入した実行環境）を引き継ぐ 何より先に行う
    # 設定を読んだあとでは、既定の設定で新しい置き場ができてしまい、引き継ぎが
    # 「もう在る」と見て何もしなくなる 実行環境の置き場も、次の行で探す前に移しておく
    # 自己診断と pip の役では行わない どちらも本人の置き場を使わないので、そこで
    # 移すと、画面を 1 度も出さないうちに旧版の置き場が消えることになる
    for note in migrate_legacy_folders():
        # 窓の無い配布版では誰も読まないが、コマンドから起動した人と開発者には手掛かりになる
        print(f"置き場の引き継ぎ: {note.action} {note.source} → {note.target} {note.detail}")

    # 次の起動で入れると決めた新しい版があれば、編集画面を出す前に入れ替え係へ任せて終わる
    # 入れ替え係が新しい版を起こし直す 画面を出してからだと、開いた作品を閉じさせることになる
    # 配布版だけ（開発の環境では置き場が無いので何もしない）
    from sashimono.update.flow import apply_on_start

    if apply_on_start(arguments):
        return 0

    # 前の起動が AI の部品の入れ替えの途中で終わっていたら、道へ足す前に元へ戻す
    # 戻さずに足すと、古い部品を退けたままの導入先から SDK を読もうとして AI 連携が動かない
    recover_runtime_swap()
    # ソフト内から導入した字幕起こしの実行環境を import できるようにする
    # 通常の実行では何もしない（パッケージ版のためだけの手当て）
    activate_runtime()

    # 落ちた起動と拾われなかったエラーを書き残す（#516 診断情報に載せる） 画面を出す前に掛ける
    # 起動の途中（部品が読めない・編集画面を作れない）で落ちた物こそ、本人の手元に残したい
    # 自己診断と pip の役では掛けない どちらも本人の置き場を使わない
    from sashimono import fault_log

    fault_log.install()

    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QIcon, QSurfaceFormat
    from PySide6.QtWidgets import QApplication

    # ここまでは軽い物だけを読む 起動画面（#526）を、編集画面の部品を読む前に出すため
    from sashimono.engine.gl_format import preferred_surface_format
    from sashimono.resources import ICON_FILE, path_to
    from sashimono.ui.splash import showing_splash, splash_choices
    from sashimono.ui.theme import apply_theme

    # サーフェス形式は QApplication を作る前に決めておく必要がある
    # 後から設定しても、ウィジェットのコンテキストには反映されない
    QSurfaceFormat.setDefaultFormat(preferred_surface_format())

    application = QApplication(arguments)
    application.setApplicationName("Sashimono")
    application.setWindowIcon(QIcon(str(path_to(ICON_FILE))))
    # 起動画面より先にテーマを当てる 設定の読み手は重い部品を読むので、テーマと起動画面の
    # 動きだけを直に読む 暗い起動画面から明るい編集画面へ変わると、明るい方を選んだ人の目に光る
    # 部品は作った時点のテーマの色で組み立てられるので、窓を作る前に当てる必要もある
    choices = splash_choices()
    apply_theme(application, choices.theme)
    # 表示の言語は起動画面より先に決める 1 度決めたらこの起動の間は変えない（変えるのは再起動）
    # 使えない言語（言語パックを外した・壊れた）なら日本語のまま出す
    from sashimono.core.i18n import use_language

    use_language(choices.language)

    # 段の数 作品を渡されたときだけ「作品を開いています」の段がある
    steps = 3 if len(arguments) > 1 else 2
    #: 起動の引数の作品を開けなかった訳 窓のアプリは標準エラーを読めないので、窓が出た後に出す
    problems: list[str] = []
    with showing_splash(application, choices, steps=steps) as splash:
        window = _open_editor(application, arguments, splash, choices, problems)
    # 窓が出たことを入れ替え係へ知らせる 知らせないと、入れたばかりの版が起動できなかった
    # ものとして前の版へ戻される（入れ替え係が起こしたときだけ書く）
    from sashimono.ui.updates import STARTUP_DELAY_MS
    from sashimono.update.swap import mark_started

    QTimer.singleShot(0, mark_started)
    # 窓が描かれてから尋ねる 先に尋ねると、何のソフトの話かが分からない 起動画面はもう閉じて
    # いる（確かめの窓を起動画面が隠さない）
    # 初めての起動で OS の言語が日本語でなければ、画面の言語の切り替えを 1 度だけ勧める（#577）
    # 復元を尋ね終えてから勧める 別のタイマーにすると、復元の窓の exec() の入れ子のループの
    # 中で動き、モーダルの窓が 2 枚重なる
    QTimer.singleShot(0, lambda: _offer_after_recovery(window))
    for problem in problems:
        # 起動画面を閉じた後に出す 先に出すと起動画面の後ろに隠れて、閉じるまで編集画面も出ない
        QTimer.singleShot(0, lambda text=problem: window.warn_on_start(text))
    if window.project_path is not None:
        # 渡された作品の素材が見つからなければ知らせる（#447 〔開く…〕と同じ）
        QTimer.singleShot(0, lambda: window.show_missing_media(only_if_missing=True))
    # 新しい版を確かめるのは、起動が落ち着いてから 起動を待たせない
    QTimer.singleShot(STARTUP_DELAY_MS, window.start_updates)
    QTimer.singleShot(STARTUP_DELAY_MS, _probe_encoders_in_background)
    return application.exec()


def _offer_after_recovery(window: MainWindow) -> None:
    """落ちた作業の復元を尋ね終えてから、表示の言語の切り替えを勧める"""
    window.offer_recovery()
    window.offer_language()


def _open_editor(
    application: QApplication,
    arguments: list[str],
    splash: StartupSplash,
    choices: SplashChoices,
    problems: list[str],
) -> MainWindow:
    """起動画面を出したまま編集画面の部品を読み、作品を開き、編集画面を出す

    出したら起動画面を閉じる（:meth:`QSplashScreen.finish` 編集画面が映るまで待ってから閉じる）
    途中で投げたら、呼んだ側（:func:`~sashimono.ui.splash.showing_splash`）が起動画面を閉じる
    """
    from sashimono.ui.splash import STEP_PARTS, STEP_PROJECT, STEP_WINDOW
    from sashimono.ui.theme import apply_theme

    splash.step(STEP_PARTS)
    from sashimono.core.i18n import active_language
    from sashimono.core.io import ProjectFileError, load_project
    from sashimono.core.io.recovery import restore_unplaced
    from sashimono.ui.main_window import MainWindow
    from sashimono.ui.translation import install_qt_translation
    from sashimono.ui.workspace import PreferenceStore

    preferences = PreferenceStore().load()
    # 起動画面の前に直に読んだテーマと、読み手が読んだテーマが違えば当て直す（同じなら何もしない
    # 当て直すとスタイルシートを作り直すので、ふだんの起動を遅らせない）
    if preferences.theme != choices.theme:
        apply_theme(application, preferences.theme)
    # 窓を作る前に読む 後から読むと、先に作った部品の文言は英語のまま残る
    # 言語は起動画面の前に決めた物（表が無くて日本語に戻した物も含む）にそろえる
    install_qt_translation(application, active_language())

    project = None
    path = None
    if len(arguments) > 1:
        splash.step(STEP_PROJECT)
        # 保存の途中で止まって元の名前が空なら、退けた名前から戻してから開く（PR #565）
        # 戻さないと「開けない」と出て、作品が消えたように見える
        try:
            restore_unplaced(Path(arguments[1]))
            project = load_project(
                Path(arguments[1]), relative_first=preferences.media_relative_first
            )
            path = Path(arguments[1])
        except (ProjectFileError, OSError) as exc:
            # 読めない・壊れている（ProjectFileError）も、退けた作品を戻せない
            # （AsideRestoreError）・調べられないも、空の作品で起こして訳を窓でも出す
            # 標準エラーだけだと、配る exe（窓のアプリ）では誰も読めず、空の作品だけが開いて
            # 作品が消えたように見える 別の窓が錠を持っていて戻さなかったときも、読み込みの
            # 失敗としてここへ来る（PR #565 の指摘）
            print(f"プロジェクトを開けない: {exc}", file=sys.stderr)
            problems.append(f"{Path(arguments[1]).name} を開けませんでした\n{exc}")

    splash.step(STEP_WINDOW)
    window = MainWindow(project, path=path)
    window.show()
    splash.finish(window)
    return window


def _probe_encoders_in_background() -> None:
    """使えるエンコーダを裏で確かめておく（#464）

    確かめは別のプロセスで走り、子を起こす分だけ前より遅い 書き出しの窓は画面のスレッドで
    候補を並べるので、初めて開いたときにその待ちと、壊れた駆動なら固まった子を待ち切る
    までの間、窓が固まる 起動が落ち着いた頃に済ませておけば、窓を開く時には覚えた答えを返せる
    子を起こせない機械ではこの中で試さずに止める 書き出しを押してもいないのに、
    壊れた駆動で編集画面ごと落ちる（PR #492 の CodeRabbit の指摘）
    """
    import threading

    from sashimono.engine.encode.exporter import VIDEO_CODEC_PREFERENCE
    from sashimono.engine.encoders import probe_in_children

    threading.Thread(
        target=probe_in_children,
        args=(VIDEO_CODEC_PREFERENCE,),
        name="sashimono-encoder-probe",
        daemon=True,
    ).start()


if __name__ == "__main__":
    raise SystemExit(main())
