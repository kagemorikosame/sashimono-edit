"""持ち出し用パッケージの書き出しと展開を、裏で走らせて見守る（#423）

素材ごとまとめるので数十 GB になりうる 画面を固めないよう別のスレッドで回し、進み具合は
ステータスバーと AI の両方へ出す 画面の窓と AI の道具が同じ 1 本を使う（同時に 2 本は
走らせない ディスクを取り合って両方が遅くなり、空きの見積もりも外れる）
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal

from sashimono.ai.host import ToolError, reason_of
from sashimono.core.i18n import tr, tr_later
from sashimono.engine.package.archive import Cancelled, PackageError

__all__ = ["PACKAGE_RUNNING", "PackageJob", "Work"]

#: 走っている様子
PACKAGE_RUNNING = "working"

#: 裏で走らせる仕事 進み具合を知らせる関数と、止めるよう頼まれたかを返す関数を受け取る
Work = Callable[[Callable[[float, str], None], Callable[[], bool]], object]


class _Worker(QObject):
    """裏のスレッドで仕事を 1 つ回し、進み具合と終わりを知らせる"""

    progressed = Signal(float, str)
    finished = Signal(object)
    #: 失敗の理由 印の付いた形（Filled）を運ぶので object で渡す
    failed = Signal(object)
    cancelled = Signal()

    def __init__(self, work: Work) -> None:
        super().__init__()
        self._work = work
        self._cancel = threading.Event()

    def cancel(self) -> None:
        """止めるよう頼む"""
        self._cancel.set()

    def run(self) -> None:
        """仕事を回し、終わり方に合わせて知らせる"""
        try:
            result = self._work(self.progressed.emit, self._cancel.is_set)
        except Cancelled:
            self.cancelled.emit()
            return
        except (PackageError, ToolError, OSError) as exc:
            self.failed.emit(reason_of(exc))
            return
        except Exception as exc:
            # 素材の中の思わぬ形で落ちても、窓ごと落とさず人と AI へ伝える
            self.failed.emit(tr("パッケージの処理に失敗しました: {error}", error=exc))
            return
        self.finished.emit(result)


class PackageJob(QObject):
    """書き出しか展開の 1 本 様子は :meth:`status` で読む"""

    #: 様子が変わった（進んだ・終わった） 編集画面のスレッドで出る
    changed = Signal()
    #: 終わった（``kind``・結果 失敗と中止は ``None``） 編集画面のスレッドで 1 度だけ出る
    ended = Signal(str, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: QThread | None = None
        self._worker: _Worker | None = None
        self._state = "idle"
        self._kind = ""
        self._by_assistant = False
        self._progress = 0.0
        self._text = ""
        self._path: Path | None = None
        self._message = ""
        self._started = 0.0
        self._ended = 0.0
        self.result: object = None
        #: 終わりの扱い（ended の受け手）が済むまで立つ 受け手が窓を出している間に次の仕事を
        #: 始めると、前の仕事の終わりで待つ印（_idle）が立ち、次の仕事を待つ AI が走っている
        #: 最中に起きる（#449 の CodeRabbit の指摘）
        self._finishing = False
        #: 書き出し先・開いたパッケージのほかに覚える名前（展開した先のフォルダなど）
        self._names: list[str] = []
        #: 走っていない間は立っている AI のスレッドが終わりを待つのに使う
        self._idle = threading.Event()
        self._idle.set()

    @property
    def running(self) -> bool:
        """走っているか、終わりの扱いの最中か（どちらの間も次の仕事を始めない）"""
        return self._state == PACKAGE_RUNNING or self._finishing

    @property
    def kind(self) -> str:
        """``export``（書き出し）か ``open``（展開） 走らせる前は空"""
        return self._kind

    @property
    def by_assistant(self) -> bool:
        """AI の道具が始めたか 終わりの知らせを窓で出すか、AI へ返すかを分ける"""
        return self._by_assistant

    def wait(self, seconds: float) -> bool:
        """終わるまで最長 ``seconds`` 秒待つ 走っていなければ真 どのスレッドから呼んでもよい"""
        return self._idle.wait(seconds)

    def start(self, kind: str, path: Path, work: Work, *, by_assistant: bool = False) -> None:
        """仕事を裏で始める 走っていれば断る"""
        if self.running:
            raise ToolError(tr_later("持ち出し用パッケージの書き出しか展開がもう走っています"))
        self._state = PACKAGE_RUNNING
        self._idle.clear()
        self._kind = kind
        self._by_assistant = by_assistant
        self._progress = 0.0
        self._text = ""
        self._path = path
        self._message = ""
        self._started = time.monotonic()
        self._ended = 0.0
        self.result = None
        self._worker = _Worker(work)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progressed.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.cancelled.connect(self._on_cancelled)
        self._thread.start()
        self.changed.emit()

    def cancel(self) -> bool:
        """止めるよう頼む 書いていた物は消え、前のファイルはそのまま残る"""
        if self._worker is None or not self.running:
            return False
        self._worker.cancel()
        self._message = tr("止めています")
        self.changed.emit()
        return True

    def shutdown(self) -> None:
        """窓を閉じるとき 止めるよう頼み、スレッドが抜けるまで待つ"""
        if self._worker is not None:
            self._worker.cancel()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait()
            self._thread.deleteLater()
            self._thread = None
        self._worker = None
        self._idle.set()

    def progress_text(self) -> tuple[str, float]:
        """ステータスバーへ出す文と進み具合"""
        verb = tr("持ち出し用に書き出し中") if self._kind == "export" else tr("パッケージを展開中")
        text = tr("{action}: {step}", action=verb, step=self._text) if self._text else verb
        return text, self._progress

    def remember(self, *names: str) -> None:
        """様子（:meth:`status` の message）に載せる名前を覚える 作品を開き直しても消さない"""
        self._names.extend(name for name in names if name and name not in self._names)

    def remembered_names(self) -> tuple[str, ...]:
        """書き出し先・開いたパッケージ・展開した先の場所（#342 伏せ字の表に入れる）

        開かずに終わった展開の先も残す 様子の文に載るので、名前と場所を送らないと決めた人の
        所で伏せないと、展開したフォルダ（ユーザー名を含む）が外へ出る
        """
        names = [str(self._path)] if self._path is not None else []
        return (*names, *self._names)

    def status(self) -> dict[str, object]:
        """AI へ返す様子"""
        ended = self._ended or time.monotonic()
        return {
            "kind": self._kind or None,
            "state": self._state,
            "progress": round(self._progress, 3),
            "path": str(self._path) if self._path is not None else None,
            "message": self._message,
            "elapsed_seconds": round(ended - self._started, 1) if self._started else 0.0,
        }

    def note(self, message: str) -> None:
        """終わった後の知らせを差し替える（開いた後に足りない書体を添えるなど）"""
        self._message = message
        self.changed.emit()

    def _on_progress(self, value: float, text: str) -> None:
        """進み具合を覚えて知らせる"""
        self._progress = value
        self._text = text
        self.changed.emit()

    def _on_finished(self, result: object) -> None:
        """書き終えた・開き終えた"""
        self.result = result
        self._finish("done", tr("終わりました"), result)

    def _on_failed(self, message: str) -> None:
        """失敗した"""
        self._finish("failed", message, None)

    def _on_cancelled(self) -> None:
        """止めた"""
        self._finish("cancelled", tr("止めました 書き出し先と開いている作品は前のままです"), None)

    def _finish(self, state: str, message: str, result: object) -> None:
        """終わりの扱いをまとめる"""
        self._state = state
        self._message = message
        self._ended = time.monotonic()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait()
            # 終わったスレッドは窓の子として残る 繰り返すと溜まるので片付けを頼む
            self._thread.deleteLater()
            self._thread = None
        self._worker = None
        # 終わりの扱い（開いた作品へ差し替えるなど）を済ませてから待っている AI を起こす
        # 先に起こすと、AI が差し替える前の作品を読む 扱いの最中は次の仕事を始めさせない
        self._finishing = True
        try:
            self.ended.emit(self._kind, result)
        finally:
            self._finishing = False
        self._idle.set()
        self.changed.emit()
