"""未導入の機能を、その場で用意するための部品

字幕起こしと AI 連携で同じものを使う 導入の見せ方は機能が変わっても同じ
（何が入るかを出す → 実行する → ログを流す → 状態を出し直す）なので、
1 か所にまとめてある

導入は子プロセスなので、ログはキューで受けてタイマーで拾う ワーカースレッドから
ウィジェットを触ると Qt が落ちる
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable, Mapping, Sequence
from urllib.parse import urlsplit

from packaging.requirements import Requirement
from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.core.i18n import tr, tr_filled
from sashimono.model_files import missing_files
from sashimono.package_index import Latest, latest_release
from sashimono.runtime import (
    LEFT_RUNNING_NOTE,
    FeaturePack,
    PackageStatus,
    PackStatus,
    install_command,
    install_result_text,
    install_runtime,
    is_newer_version,
    pip_left_running,
    refresh_runtime,
    restart_note,
    snapshot_runtime_modules,
    stale_runtime,
)
from sashimono.ui.theme import Colors, themed_style

__all__ = ["SetupSection", "describe_updates"]

#: 導入ログを拾う間隔（ミリ秒）
POLL_MS = 120
#: 戻らずに残った pip が戻ったかを見る間隔（ミリ秒）
LEFTOVER_POLL_MS = 500


class SetupSection(QWidget):
    """機能の導入状況を出し、その場で入れられるようにする"""

    #: 導入が終わった 引数は成功したか
    finished = Signal(bool)
    #: 状態を見直した 引数は「いま使えるか」
    changed = Signal(bool)

    def __init__(self, pack: FeaturePack, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pack = pack
        self._log_queue: queue.Queue[str] = queue.Queue()
        self._done: threading.Event | None = None
        #: 導入の中断の頼み 終わった知らせ（_done）とは分けて持つ
        self._cancel = threading.Event()
        self._code = 0
        #: 最後の導入のあとに出した案内 使える状態になると導入欄ごと隠す画面
        #: （アシスタント）があるので、そちらが自分の見える所へ写せるように持つ
        self.note = ""
        #: この導入を始める前に、専用フォルダから読み込み済みだった物
        #: 導入ごとに持つ 字幕起こしの導入と重なっても、控えが混ざらない
        self._before: dict[str, int] = {}
        #: 入っている版のままでも入れ替える 更新を頼まれたときに立てる
        #: pip は ``--target`` に同じ名前が在ると ``--upgrade`` 無しでは入れ替えないので、
        #: 立てないと〔環境を更新〕を押しても何も変わらない
        self._force_upgrade = False
        #: 最新の版を尋ねている最中の知らせと、その答え（部品ごとの版 尋ねられなければ None）
        self._checking: threading.Event | None = None
        self._latest: dict[str, Latest | None] = {}
        #: 尋ねた結果を言う文 状態を出し直しても消えないように持つ
        self._update_note = ""
        #: ほかが導入先へ書いている間は導入を始めさせない（:meth:`hold`）
        self._held = False
        #: 導入を始める直前に画面のスレッドで呼ぶ 入れる物を使っている所を畳み、畳み終わる
        #: のを待つ物を返す（裏のスレッドで pip より先に呼ぶ） 使う側が無ければ ``None``
        self.prepare: Callable[[], Callable[[], None]] | None = None

        self._status = QLabel(self)
        self._status.setWordWrap(True)
        themed_style(self._status, lambda: f"color: {Colors.TEXT_MUTED.name()};")

        self._extra = QCheckBox(
            tr(pack.extra_label) if pack.extra_label else tr("追加分も入れる"), self
        )
        self._extra.setChecked(True)
        self._extra.setVisible(bool(pack.extra))
        self._extra.toggled.connect(self.refresh)

        self._button = QPushButton(tr("環境を導入"), self)
        # clicked は押した状態（bool）を渡してくるので、そのまま start へ繋がない
        self._button.clicked.connect(lambda: self.start())

        # 尋ねるのは押したときだけ 開くたびに尋ねると、繋がっていない機械で待たされる
        self._check_button = QPushButton(tr("更新を確かめる"), self)
        self._check_button.setToolTip(
            tr("PyPI に新しい版があるかを尋ねる（押したときだけ通信する）")
        )
        self._check_button.clicked.connect(self.check_updates)

        self._progress = QProgressBar(self)
        self._progress.setRange(0, 0)
        self._progress.setVisible(False)

        self._log = QPlainTextEdit(self)
        self._log.setReadOnly(True)
        self._log.setVisible(False)
        self._log.setMaximumBlockCount(2000)
        self._log.setMaximumHeight(160)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self._extra)
        row.addStretch(1)
        row.addWidget(self._check_button)
        row.addWidget(self._button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self._status)
        layout.addLayout(row)
        layout.addWidget(self._progress)
        layout.addWidget(self._log)

        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self._poll)
        #: 前の導入の pip が残っている間だけ回し、戻ったら導入のボタンを押せるように戻す
        self._leftover_timer = QTimer(self)
        self._leftover_timer.setInterval(LEFTOVER_POLL_MS)
        self._leftover_timer.timeout.connect(self._check_leftover)
        self.refresh()

    # --- 状態 ---

    @property
    def status(self) -> PackStatus:
        return self._pack.status()

    @property
    def extra(self) -> bool:
        """追加分（CUDA など）を入れる／使う選択"""
        return self._extra.isChecked()

    @property
    def busy(self) -> bool:
        return self._done is not None

    def refresh(self) -> None:
        """導入状況を見直して表示を作り直す"""
        status = self.status
        self._button.setText(tr("環境を更新") if status.installed else tr("環境を導入"))
        companion = self._pack.extra_pack
        # 追加分の包みが入っていても、その機能の落とす物（モデル）が無ければまだ選べる
        # 選べないまま印が付いていると、本人が選ばずに落とし始める（PR #451 の CodeRabbit の指摘）
        # 見るのは包みが入った後か、印を付けて一緒に入れるときだけ 初めて入れるときも落とす物の
        # 取得元と大きさを先に見せる（PR #451 の CodeRabbit の指摘） どちらでもないときは見ず、
        # 窓を開くたびのファイルの確かめを増やさない
        extra_files = (
            missing_files(companion.files)
            if companion is not None and (status.extra_installed or self.extra)
            else ()
        )
        self._extra.setEnabled((not status.extra_installed or bool(extra_files)) and not self.busy)

        lines = [tr_filled(status.summary())]
        if not status.installed:
            packages = tr("、").join(status.missing(extra=self.extra))
            lines.append(tr("入れるもの: {packages}", packages=packages))
            size = status.download_mb(extra=self.extra)
            if size:
                lines.append(tr("ダウンロードは {readable} ほどです", readable=_readable(size)))
        if status.missing_files:
            # pip の外で落とす物は、取得元まで見せる 何がどこから来るのか分からないまま
            # 落とし始めるのは不安が大きい（コマンドを先に見せるのと同じ理由）
            for file in status.missing_files:
                host = urlsplit(file.url).hostname or file.url
                lines.append(
                    tr(
                        "pip の後に落とすもの: {value}（{max} KB {host} から 中身を "
                        "sha256 で確かめる）",
                        value=tr(file.label) if file.label else file.name,
                        max=max(1, file.size // 1024),
                        host=host,
                    )
                )
        if self.extra:
            # 一緒に入れる機能の落とす物も、落とす前に取得元と大きさを見せる
            for file in extra_files:
                host = urlsplit(file.url).hostname or file.url
                lines.append(
                    tr(
                        "pip の後に落とすもの: {value}（{max} KB {host} から 中身を "
                        "sha256 で確かめる）",
                        value=tr(file.label) if file.label else file.name,
                        max=max(1, file.size // 1024),
                        host=host,
                    )
                )
        if self._update_note:
            lines.append(self._update_note)
        self._status.setText("\n".join(lines))
        # 入っていない物の新しい版を尋ねても仕方がない 入れればいちばん新しい版が入る
        self._check_button.setVisible(status.installed)
        self._check_button.setEnabled(self._checking is None and not self.busy)
        self._block_while_pip_is_left()
        self.changed.emit(status.ready)

    def _block_while_pip_is_left(self) -> bool:
        """前の導入の pip が残っていれば、導入のボタンを押せなくして再起動を頼む

        押せると、錠を待つだけの導入が始まり、pip が書き換えたままの標準出力やログの上で
        次の pip が走る 戻れば :meth:`_check_leftover` が押せる状態へ戻す
        """
        if not pip_left_running():
            return False
        self._button.setEnabled(False)
        self._extra.setEnabled(False)
        left = tr(LEFT_RUNNING_NOTE)
        if left not in self._status.text():
            self._status.setText(f"{self._status.text()}\n{left}".strip())
        self._leftover_timer.start()
        return True

    def _check_leftover(self) -> None:
        if pip_left_running() or self.busy:
            return
        self._leftover_timer.stop()
        self._button.setEnabled(not self._held)
        self.refresh()

    def command_text(self) -> str:
        """これから実行するコマンド 画面に見せるため"""
        return " ".join(self._command())

    # --- 導入 ---

    def check_updates(self) -> None:
        """入れてある部品に新しい版があるかを PyPI に尋ねる 答えは見張りの時計で拾う

        尋ねるのは裏のスレッド 繋がらない機械では最長で数十秒待つので、その間に
        画面が固まらないようにする
        """
        if self._checking is not None:
            return
        done = threading.Event()
        requirements = self._pack.required
        found: dict[str, Latest | None] = {}
        self._checking = done
        self._latest = found
        self._check_button.setEnabled(False)
        self._update_note = tr("新しい版を確かめています…")
        self.refresh()

        def run() -> None:
            # 終わった印は finally で立てる 尋ねる所が思わぬ例外で落ちると、印が立たず
            # 「確かめています…」とボタンの押せない状態と時計がいつまでも残る
            # 落ちた部品は答えが無いまま（確かめられなかった）として出す
            try:
                for requirement in requirements:
                    found[requirement] = latest_release(requirement)
            except Exception:  # 裏のスレッドの例外は画面へ出さない
                return
            finally:
                done.set()

        threading.Thread(target=run, name=f"sashimono-check-{self._pack.key}", daemon=True).start()
        self._timer.start()

    def _finish_check(self) -> None:
        self._checking = None
        note, upgradable = describe_updates(self.status.packages, self._latest)
        self._update_note = note
        if upgradable:
            # 次に押す〔環境を更新〕で入れ替える 立てないと、名前が在るだけで飛ばされる
            self._force_upgrade = True
        self.refresh()

    def hold(self, reason: str) -> None:
        """今は導入を始めさせない ``reason`` はそのわけ（ボタンのツールチップに出す） 空なら許す

        使う所: AI の部品の自動の入れ替えの最中（同じ導入先へ同時に書くと新旧が混ざる
        錠 runtime.writing_runtime でも並べてある）と、AI が応えている最中（動いている
        Claude Code を置き換えられず失敗する） 押せたのに待たされるより、押せない方が
        何が起きているか分かる
        """
        held = bool(reason)
        if held == self._held and reason == self._button.toolTip():
            return
        self._held = held
        self._button.setToolTip(reason)
        self._button.setEnabled(not held and not self.busy and not pip_left_running())

    def start(self, *, upgrade: bool = False, before: Callable[[], None] | None = None) -> None:
        """導入を始める ``upgrade`` を立てると、入っている版も新しい版へ入れ替える

        ``before`` は pip より先に裏のスレッドで走らせる 畳んだ会話の Claude Code が
        終わるのを待つのに使う（画面のスレッドで待つと固まる）
        """
        if self.busy or self._held or self._block_while_pip_is_left():
            return
        if before is None and self.prepare is not None:
            # 入れる物を使っている所（AI の会話）を先に畳ませ、畳み終わるのを裏で待つ
            # 導入ボタンを直に押したときも〔AI の部品を更新〕と同じにする
            before = self.prepare()
        if upgrade:
            self._force_upgrade = True
        argv = self._command()
        extra = self.extra
        # pip が上書きする前の読み込み済みの物を、この導入の分として控える
        self._before = snapshot_runtime_modules()
        self._log.setVisible(True)
        self._log.clear()
        self._progress.setVisible(True)
        self._button.setEnabled(False)
        self._check_button.setEnabled(False)
        self._extra.setEnabled(False)
        self._status.setText(tr("導入しています 数分かかることがあります"))

        # 中断の頼みと、終わった知らせを分ける 同じ旗にすると、中断した瞬間に
        # 「終わった」と読まれ、pip が走っている最中に成功の案内が出る
        done = threading.Event()
        cancel = threading.Event()
        self._done = done
        self._cancel = cancel
        # 終わるまでは成功ではない 前の導入の 0 が残っていると成功に見える
        self._code = -1

        def run() -> None:
            """導入を別のスレッドで走らせる 窓のスレッドで pip を待つと、終わるまで画面が固まる"""
            # 同じく終わった印は finally で立てる 立たないと導入中のまま押せなくなる
            code = 1
            try:
                if before is not None:
                    before()
                code = install_runtime(
                    pack=self._pack,
                    # 追加分と一緒に入れる機能（AI 連携の画面の解析 #414）の後始末に要る
                    extra=extra,
                    command=argv,
                    on_output=self._log_queue.put,
                    should_cancel=cancel.is_set,
                )
            except Exception as exc:  # 失敗として出す 画面のスレッドへは出さない
                self._log_queue.put(
                    tr(
                        "導入の途中で落ちました: {type_name}: {exc}",
                        type_name=type(exc).__name__,
                        exc=exc,
                    )
                )
            finally:
                self._code = code
                self._log_queue.put(tr_filled(install_result_text(code)))
                done.set()

        threading.Thread(
            target=run, name=f"sashimono-install-{self._pack.key}", daemon=True
        ).start()
        self._timer.start()

    def cancel(self) -> None:
        """導入を止めるよう頼む 終わったかどうかはワーカーが知らせる"""
        if self._done is not None:
            self._cancel.set()

    def _poll(self) -> None:
        while True:
            try:
                self._log.appendPlainText(self._log_queue.get_nowait())
            except queue.Empty:
                break

        checking = self._checking
        if checking is not None and checking.is_set():
            self._finish_check()

        done = self._done
        if done is None or not done.is_set():
            if done is None and self._checking is None:
                self._timer.stop()
            return
        self._done = None
        if self._checking is None:
            self._timer.stop()
        self._progress.setVisible(False)
        self._button.setEnabled(not self._held)
        succeeded = self._code == 0
        if succeeded:
            # 入れ替え終えた 前に尋ねた「更新があります」は古い話になる
            self._force_upgrade = False
            self._update_note = ""
        # 状態を見直す前に import の道を作り直す 先に見直すと、配布版では
        # 入れたばかりのものが見えず「未導入」のまま止まる
        loaded = refresh_runtime(self._before) if succeeded else ()
        self.refresh()
        self.note = ""
        if succeeded:
            status = self.status
            if status.ready:
                self.note = restart_note(loaded)
            elif not status.installed:
                self.note = restart_note(loaded, visible=False)
            # 入ったが外部コマンドが足りないときは「使えます」と言わない
            # 足りない物は refresh が出した summary に書いてある
            if self.note:
                self._status.setText(f"{self._status.text()}\n{tr_filled(self.note)}")
        self.finished.emit(succeeded)

    def _command(self) -> list[str]:
        """pip に渡す導入の命令 一緒に入れる機能が前の Python 向けなら入れ直しを付ける

        付けないと pip は入っている物を残し、読めない拡張が残ったまま入れたと読む
        """
        companion = self._pack.extra_pack
        # 一緒に入れる機能（AI 連携の画面の解析）だけが前の Python 向けでも入れ直す 入れ直さないと、
        # 読めない拡張が残ったまま文字を読めない
        stale_extra = (
            self.extra and companion is not None and stale_runtime(companion.key) is not None
        )
        upgrade = self.status.needs_upgrade or self._force_upgrade or stale_extra
        return install_command(self._pack, extra=self.extra, upgrade=upgrade)


def describe_updates(
    packages: Sequence[PackageStatus], found: Mapping[str, Latest | None]
) -> tuple[str, bool]:
    """尋ねた答えを 1 行の文にする 戻り値の 2 つ目は、範囲の中に入れ替えられる版があるか

    範囲の外の新しい版（試していない大きな版上げ）は知らせるだけで、入れ替えない
    pip は指定の範囲を守るので、押しても入らない物を「〔環境を更新〕で入れ替えます」と言わない
    """
    newer: list[str] = []
    outside: list[str] = []
    current: list[str] = []
    unknown = False
    for package in packages:
        latest = found.get(package.name)
        if latest is None or latest.allowed is None:
            unknown = True
            continue
        name = Requirement(package.name).name
        installed = package.version
        if installed is None or is_newer_version(latest.allowed, installed):
            newer.append(
                tr(
                    "{name} {value} → {allowed}",
                    name=name,
                    value=installed or tr("未導入"),
                    allowed=latest.allowed,
                )
            )
        else:
            current.append(f"{name} {installed}")
        if latest.newest is not None and is_newer_version(latest.newest, latest.allowed):
            outside.append(f"{name} {latest.newest}")
    parts: list[str] = []
    if newer:
        parts.append(
            tr("更新があります（{names}） 〔環境を更新〕で入れ替えます", names=tr("、").join(newer))
        )
    elif unknown:
        parts.append(tr("新しい版を確かめられませんでした（繋がっていないかもしれません）"))
    else:
        parts.append(tr("いちばん新しい版です（{names}）", names=tr("、").join(current)))
    if outside:
        parts.append(
            tr(
                "さらに新しい版（{names}）もありますが、このソフトの版では試していないた"
                "め入れません ソフトの更新で入るようになります",
                names=tr("、").join(outside),
            )
        )
    return "\n".join(parts), bool(newer)


def _readable(megabytes: int) -> str:
    return f"{megabytes / 1000:.1f} GB" if megabytes >= 1000 else f"{megabytes} MB"
