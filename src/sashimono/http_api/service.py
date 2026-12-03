"""HTTP の API の呼び出しとジョブの帳面（#507） FastAPI を読まない

操作は契約（:mod:`sashimono.ai.contract`）の名前で呼ぶ 承認・送る前の同意・取り消しの段・
UI スレッドの順番はブリッジ（:class:`~sashimono.ai.remote.ExternalBridge`）が持ち、ここには
書かない 書くと MCP・CLI・HTTP で確かめが食い違う

呼び方は 2 つ

- その場で待つ（:meth:`ApiService.call`） 答えが出るまで要求を開けておく
- ジョブ（:meth:`ApiService.submit`） すぐ番号を返し、状態を後から読む・取り消す
  許可の窓に本人が答えるまで待つ編集を、HTTP の待ちの上限を気にせずに頼めるようにする
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sashimono.ai.contract import ImageResult, Invoke, Operation, Registry, Reply, Status
from sashimono.ai.operations import REGISTRY
from sashimono.ai.remote import EXPOSED, Caller, call_as
from sashimono.ai.remote_clients import clean_name
from sashimono.core.io.serialize import json_text

__all__ = [
    "API_VERSION",
    "CLOSED_REFUSAL",
    "JOB_KEEP_SECONDS",
    "MAX_FINISHED_JOBS",
    "MAX_RUNNING_JOBS",
    "ApiService",
    "Busy",
    "Job",
    "JobState",
    "caller_for",
    "error_body",
    "result_body",
]

_log = logging.getLogger(__name__)

#: 契約の版 頭の数（major）が変わったら、古い SDK は呼ぶ前に断る（TypeScript の ``checkVersion``）
#: 足すだけ（操作・欄を増やす）なら後ろの数を上げる 名前を変える・欄を消す・意味を変えるなら
#: 頭を上げる 上げないと、古い SDK が型の上では通る要求を送り、受け口が断る
API_VERSION = "1.0"

#: 同時に走らせるジョブの数 1 つごとにスレッドを 1 本持ち、どれも UI スレッドの順番を待つ
#: 上限が無いと、外のプログラムが投げ続けただけでスレッドと記憶を使い切る
MAX_RUNNING_JOBS = 8
#: 終えたジョブを残す数と長さ 結果を読みに来る前に消すと、頼んだ側は結果を失う
#: 残し過ぎると、作品の中身（読んだ結果）を記憶に持ち続ける
MAX_FINISHED_JOBS = 64
JOB_KEEP_SECONDS = 600.0

#: 名乗りの頭 窓と取り消しの名前に「外の AI HTTP …」と出る 名乗りは相手が好きに書けるので、
#: 受け口の種類はこちらで付ける（相手の文字だけだと、パイプの外の AI と見分けられない）
_CALLER_PREFIX = "HTTP"


class Busy(Exception):  # noqa: N818  断りの文を運ぶだけ
    """走っているジョブが上限に達した 受け口は 429 で返す"""


def caller_for(client: str | None, *, started: float | None = None) -> Caller:
    """HTTP の要求 1 つの出し所 名乗りは ``X-Sashimono-Client`` の値（省けば受け口の種類だけ）"""
    name = clean_name(f"{_CALLER_PREFIX} {client}" if client else _CALLER_PREFIX)
    return Caller(name=name, started=started if started is not None else time.monotonic())


def result_body(value: object) -> dict[str, Any]:
    """動いた結果を本文の形にする 絵は base64 で ``image`` に入れ、``value`` は空にする

    値は JSON にできる形へ一度通す 効果の値には UTF-8 で読めないバイトを持つ文字が入り
    うるので、読み直せる形（:func:`json_text` の逃がし方）にそろえる
    """
    if isinstance(value, ImageResult):
        return {
            "status": str(Status.OK),
            "value": None,
            "image": {
                "mime_type": "image/png",
                "data_base64": base64.b64encode(value.png).decode("ascii"),
                "caption": value.caption,
            },
        }
    return {
        "status": str(Status.OK),
        "value": json.loads(json_text(value, indent=None, default=str)),
        "image": None,
    }


def error_body(status: str, message: str) -> dict[str, Any]:
    """断ったときの本文 ``status`` は契約の終わり方か、受け口の守りの名前"""
    return {"status": status, "message": message}


class JobState(StrEnum):
    """ジョブの様子 ``running`` のほかは終わった形で、もう変わらない"""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class Job:
    """ジョブ 1 つ 番号は推し量れない乱数（ほかの番号を順に試して結果を読まれないように）"""

    id: str
    operation: str
    caller: Caller
    state: JobState = JobState.RUNNING
    reply: Reply | None = None
    #: 取り消しを頼まれたか 頼まれても、UI スレッドで動き始めた編集は止められない
    #: 終わった様子で、断れたか（``cancelled``）間に合わなかったか（``succeeded``）が分かる
    cancel_requested: bool = False
    finished_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def as_json(self) -> dict[str, Any]:
        with self._lock:
            reply = self.reply
            state = self.state
            cancel_requested = self.cancel_requested
        result = result_body(reply.value) if reply is not None and reply.ok else None
        error = (
            error_body(str(reply.status), reply.message)
            if reply is not None and not reply.ok
            else None
        )
        return {
            "id": self.id,
            "operation": self.operation,
            "state": str(state),
            "cancel_requested": cancel_requested,
            "result": result,
            "error": error,
        }

    def finish(self, reply: Reply) -> None:
        with self._lock:
            self.reply = reply
            if reply.ok:
                self.state = JobState.SUCCEEDED
            elif self.cancel_requested:
                self.state = JobState.CANCELLED
            else:
                self.state = JobState.FAILED
            self.finished_at = time.monotonic()

    def request_cancel(self) -> None:
        with self._lock:
            if self.state is JobState.RUNNING:
                self.cancel_requested = True
                # 切れた合図を立てる ブリッジは許可の窓・送ってよいかの窓・アプリの中の AI を
                # 待つ所・動かす直前のどこでも、作品を変えずに断る
                self.caller.gone.set()


class ApiService:
    """HTTP の要求を契約の呼び出しへ渡す 受け口のスレッドから呼ばれる（UI スレッドではない）

    ``invoke`` はブリッジの :meth:`~sashimono.ai.remote.ExternalBridge.invoke` 出す操作は
    名前付きパイプの外の AI と同じ（:data:`~sashimono.ai.remote.EXPOSED` 読み取りの 12 個と
    取り消せる編集） 受け口ごとに出す物を変えると、どの道から何ができるかを本人が追えない
    """

    def __init__(
        self,
        invoke: Invoke,
        *,
        registry: Registry = REGISTRY,
        exposed: Callable[[Operation], bool] = EXPOSED,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._invoke = invoke
        self.registry = registry
        self.exposed = exposed
        self._clock = clock
        self._lock = threading.Lock()
        #: その場で待っている呼び出しの切れた合図 受け口を閉じるときに全部立てる
        self._calling: set[threading.Event] = set()
        self._jobs: dict[str, Job] = {}
        self._closed = False

    # --- その場で待つ ---

    def known(self, name: str) -> bool:
        """この受け口から呼べる名前か 出していない操作も知らない名前と同じに扱う"""
        operation = self.registry.find(name)
        return operation is not None and self.exposed(operation)

    def call(self, name: str, arguments: object, caller: Caller) -> Reply:
        """1 つ呼んで答えを返す 受け口を閉じた後に来た呼び出しは動かさずに断る"""
        with self._watching(caller):
            if caller.gone.is_set():
                return Reply(Status.REFUSED, message=CLOSED_REFUSAL)
            return call_as(
                caller,
                name,
                arguments,
                self._invoke,
                registry=self.registry,
                exposed=self.exposed,
            )

    @contextmanager
    def _watching(self, caller: Caller) -> Iterator[None]:
        with self._lock:
            if self._closed:
                caller.gone.set()
            self._calling.add(caller.gone)
        try:
            yield
        finally:
            with self._lock:
                self._calling.discard(caller.gone)

    # --- ジョブ ---

    def submit(self, name: str, arguments: object, caller: Caller) -> Job | Reply:
        """ジョブを始めて返す 知らない名前は始めずに :class:`Reply` で断る

        走っているジョブが上限なら :class:`Busy` を投げる 始める前に断れば、頼んだ側は
        少し待って頼み直せる 始めてから待たせると、待つ長さ（許可の窓）を使い切る
        """
        if not self.known(name):
            return Reply(Status.UNKNOWN, message=f"そんな操作はありません: {name}")
        with self._lock:
            self._prune()
            running = sum(job.state is JobState.RUNNING for job in self._jobs.values())
            if running >= MAX_RUNNING_JOBS:
                raise Busy(
                    f"走っているジョブが {MAX_RUNNING_JOBS} 個あります 終わるのを待つか、"
                    "取り消してから頼み直してください"
                )
            job = Job(id=secrets.token_urlsafe(12), operation=name, caller=caller)
            self._jobs[job.id] = job
        threading.Thread(
            target=self._run_job, args=(job, arguments), name=f"http-job-{job.id}", daemon=True
        ).start()
        return job

    def _run_job(self, job: Job, arguments: object) -> None:
        try:
            reply = self.call(job.operation, arguments, job.caller)
        except Exception as exc:
            # 契約が包まない例外は作りの誤り 帳面には失敗として残し（残さないと、頼んだ側は
            # 走り続けるジョブを読み続ける）、跡は記録へ書く 投げ直すとスレッドの外の
            # excepthook へ回り、落ちたように見える書き出しが標準エラーに出るだけで誰も読まない
            _log.exception(
                "HTTP の API のジョブ %s（%s）が内部の誤りで止まりました", job.id, job.operation
            )
            reply = Reply(Status.REFUSED, message=f"内部の誤りで止まりました: {exc}")
        job.finish(reply)

    def job(self, job_id: str) -> Job | None:
        with self._lock:
            self._prune()
            return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> Job | None:
        job = self.job(job_id)
        if job is not None:
            job.request_cancel()
        return job

    def _prune(self) -> None:
        """古い終えたジョブを捨てる 鍵を持って呼ぶ"""
        now = self._clock()
        finished = sorted(
            (job for job in self._jobs.values() if job.finished_at is not None),
            key=lambda job: job.finished_at or 0.0,
        )
        overflow = len(finished) - MAX_FINISHED_JOBS
        for index, job in enumerate(finished):
            assert job.finished_at is not None
            if index < overflow or now - job.finished_at > JOB_KEEP_SECONDS:
                del self._jobs[job.id]

    # --- 閉じる ---

    def close(self) -> None:
        """受け口を閉じる 待っている呼び出しとジョブの切れた合図を全部立てる

        立てないと、設定を切った後も許可の窓が出て、許すと閉じた受け口からの編集が入る
        """
        with self._lock:
            self._closed = True
            calling = list(self._calling)
            jobs = list(self._jobs.values())
        for gone in calling:
            gone.set()
        for job in jobs:
            job.request_cancel()


CLOSED_REFUSAL = "取り消されたか、HTTP の API の受け付けを止めたので、動かしていません"
