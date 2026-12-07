"""外の AI の接続の許しと、いま繋がっている接続の帳面（#561）

外の AI（``--mcp`` の子）は起動すると ``hello`` で名乗り、アプリはその接続に札（``session``）を
渡す 子は札を持ったまま 1 本のパイプ（``attach``）を開けたままにし、アプリはそれが閉じたら
接続が終わったと見る パイプの 1 通は 1 往復で閉じるので、閉じっぱなしの 1 本が無いと、
外の AI が居なくなったことも「接続中」かどうかも分からない

許すかは、その接続が初めて道具を呼んだときにアプリの窓で尋ねる（:class:`ConnectRequest`）
``initialize`` で尋ねないのは、外の AI の起動の待ちが短いため（Codex の ``startup_timeout_sec`` は
既定 10 秒） 窓に答える前に外の AI が諦め、繋がらなかったことになる 道具の呼び出しの待ちは
長く（既定 60 秒）、設定「外の AI の頼みを待つ長さ」にも収まる

許し方は 2 つ

- この接続の間だけ（:attr:`ConnectAnswer.ONCE`） 外の AI を起動し直すと、もう 1 度尋ねる
- 次からも（:attr:`ConnectAnswer.ALWAYS`） 名乗りと初めて繋いだ時刻を設定に覚え、同じ名乗りは
  尋ねない 設定画面の一覧から取り消せる 取り消すと、その名乗りの繋がっている接続も切る

名乗り（MCP の ``clientInfo`` の名前）は外の AI が好きに書ける物で、確かな見分けにはならない
同じ PC の今のユーザーのプログラムなら、同じ名前を名乗れる 窓と設定画面と手順書にそう書く

この帳面は Qt を読まない 尋ねる窓は画面のスレッドが :meth:`ClientBook.take_request` で取り出す
"""

from __future__ import annotations

import secrets
import threading
import time
import unicodedata
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sashimono.core.i18n import tr_later

__all__ = [
    "CLOSED_MESSAGE",
    "DENIED_MESSAGE",
    "MAX_SESSIONS",
    "SESSION_MESSAGE",
    "ClientBook",
    "ConnectAnswer",
    "ConnectRequest",
    "Refusal",
    "Session",
    "clean_name",
    "time_text",
]

#: 同時に持つ接続の数 パイプの受け口は 1 つの接続につき 1 本を開けたままにするので、
#: 際限なく許すと、ほかの問いが受け口の空きを待つ（:data:`~sashimono.external.pipe.MAX_CLIENTS`）
MAX_SESSIONS = 8
#: ``hello`` の後に ``attach`` が来ないまま残った接続を捨てるまでの秒 子が名乗った直後に
#: 落ちると ``attach`` は来ない 残すと接続の数の上限を埋め続ける
_UNATTACHED_SECONDS = 60.0
#: 待つ間に、相手が切れたか・接続が切られたかを見る間隔（秒）
_SLICE = 0.1

SESSION_MESSAGE = (
    "Sashimono Edit との接続が切れています（アプリを起動し直したか、設定「外の AI からの接続を"
    "受け付ける」を切ったか、許しを取り消しました） 繋ぎ直してから呼び直してください"
)
DENIED_MESSAGE = (
    "本人がアプリの窓でこの接続を断りました 作品は読めず、変えていません 繋ぎ直すときは"
    "外の AI を起動し直してください（もう 1 度許すかを尋ねます）"
)
CLOSED_MESSAGE = "Sashimono Edit がこの接続を切りました（許しを取り消したか、設定を切りました）"


class ConnectAnswer(StrEnum):
    """接続の許し方"""

    #: この接続の間だけ 外の AI を起動し直すと、もう 1 度尋ねる
    ONCE = "once"
    #: 次からも 名乗りを設定に覚えて、同じ名乗りは尋ねない
    ALWAYS = "always"


def time_text(stamp: str) -> str:
    """覚えた時刻（ISO の形）を画面に出す形にする 読めなければそのまま"""
    try:
        return datetime.fromisoformat(stamp).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return stamp


@dataclass(slots=True)
class ConnectRequest:
    """接続を許すかの問い 1 件

    答えるのは画面のスレッド、時間切れと切れたことで畳むのはパイプのスレッド 先に決まった方
    だけを残す 畳んだ後に押された許しを通すと、外の AI が諦めた後に「次からも」が覚えられる
    """

    name: str
    version: str
    pid: int | None
    #: 返事を待つ締め切り（``time.monotonic`` の値） 窓は残りの秒を出し、過ぎたら自分で閉じる
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    answer: ConnectAnswer | None = None
    reason: str = ""
    #: 本人が窓で断った（時間切れや切れたのとは分ける 同じ接続からはもう尋ねない）
    denied: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def label(self) -> str:
        """窓に書く出し所 名乗りと版と、子のプロセスの番号"""
        parts = [self.name or "名乗り無し"]
        if self.version:
            parts.append(self.version)
        if self.pid is not None:
            parts.append(f"プロセス {self.pid}")
        return " ".join(parts)

    def allow(self, answer: ConnectAnswer) -> bool:
        """許す すでに畳まれていたら何もせず偽を返す"""
        with self._lock:
            if self.done.is_set():
                return False
            self.answer = answer
            self.done.set()
            return True

    def refuse(self, reason: str, *, by_user: bool = False) -> bool:
        """断る すでに決まっていたら何もせず偽を返す（先に押された許しを消さない）

        ``by_user`` は本人が窓で断ったとき 時間切れ・切れた・設定を切ったときは偽
        """
        with self._lock:
            if self.done.is_set():
                return False
            self.answer = None
            self.reason = reason
            self.denied = by_user
            self.done.set()
            return True


@dataclass(slots=True)
class Session:
    """外の AI の接続 1 つ（``--mcp`` の子 1 つ）"""

    token: str
    name: str
    version: str
    pid: int | None
    #: 名乗った時刻（ISO の形 秒まで） 「次からも」と許したら、これを初めて繋いだ時刻として覚える
    started: str
    #: 許し方 まだ尋ねていない・答えを待っているなら ``None``
    permission: ConnectAnswer | None = None
    denied: bool = False
    #: ``attach`` のパイプを開けている 閉じたら帳面から外す
    attached: bool = False
    #: アプリの側から切った（許しを取り消した・設定を切った） ``attach`` の待ちがこれを見て返す
    ended: threading.Event = field(default_factory=threading.Event)
    #: 答えを待っている問い 同じ接続から並べて呼ばれても、窓は 1 つにする
    asking: ConnectRequest | None = None
    #: 名乗った時の ``time.monotonic`` の値 ``attach`` が来ないまま残った物を捨てるのに使う
    born: float = field(default_factory=time.monotonic)
    #: 通した後に動いている呼び出しの、相手が切れた合図 接続を切ったら（許しを取り消した・設定を
    #: 切った）これも立てる 立てないと、通した後に待っている編集が、取り消した後に動く
    #: （PR #568 の Codex と CodeRabbit の指摘） 外の AI のブリッジは待つ間も動かす直前も
    #: この合図を見て、作品を変えずに断る
    #: 弱い参照で持つ 呼び出しが答えを送り終えて合図を手放したら、ここからも消える 呼び出しの
    #: 終わりで外すと、答えを作った後・送る前に取り消したときに知らせが届かない（PR #568 の指摘）
    calls: weakref.WeakSet[threading.Event] = field(default_factory=weakref.WeakSet)

    @property
    def label(self) -> str:
        parts = [self.name or "名乗り無し"]
        if self.version:
            parts.append(self.version)
        if self.pid is not None:
            parts.append(f"プロセス {self.pid}")
        return " ".join(parts)

    @property
    def permission_text(self) -> str:
        # 印を付けた日本語で返す 出す所（AI の窓の印の補足）で訳す（#583）
        if self.denied:
            return tr_later("断った")
        if self.permission is ConnectAnswer.ALWAYS:
            return tr_later("次からも許した")
        if self.permission is ConnectAnswer.ONCE:
            return tr_later("この接続の間だけ許した")
        return tr_later("まだ許していない")


@dataclass(frozen=True, slots=True)
class Refusal:
    """道具の呼び出しを通さない訳

    ``kind`` が ``session`` なら、子は名乗り直して 1 度だけ呼び直す（アプリを起動し直した・
    許しを取り消した後でも、外の AI を起動し直さずに続けられるように） ``denied`` は道具の
    失敗として外の AI へ返す
    """

    kind: str
    message: str


class ClientBook:
    """外の AI の接続の帳面 パイプのスレッドと画面のスレッドの両方から呼ばれる"""

    def __init__(
        self,
        remembered: Iterable[tuple[str, str]] = (),
        *,
        now: Callable[[], datetime] = datetime.now,
        max_sessions: int = MAX_SESSIONS,
        remember_limit: int | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._now = now
        self._max_sessions = max_sessions
        #: 覚える名乗りの数の上限（設定が読み込む数と同じ） 越えた「次からも」は覚えず、この接続の
        #: 間だけ許す 覚えたことにすると、設定には残らず次の起動で黙って忘れる
        self._remember_limit = remember_limit
        #: 画面へ出す知らせ（覚えられなかった訳など） 画面のスレッドが取り出す
        self._notes: list[str] = []
        #: 「次からも」と許した名乗りと、初めて繋いだ時刻（ISO の形） 並びは許した順
        self._remembered: dict[str, str] = dict(remembered)
        self._sessions: dict[str, Session] = {}
        self._requests: list[ConnectRequest] = []
        #: 「次からも」と許した物のうち、まだ設定へ書いていない物 画面のスレッドが取り出して書く
        self._to_remember: list[tuple[str, str]] = []
        #: 接続の様子が変わるたびに増える 画面はこれを見て状態の表示を書き直す
        self._revision = 0
        #: 1 回の呼び出しで、許すかの返事を待つ長さ（秒 設定「外の AI の頼みを待つ長さ」）
        self.wait_seconds: float = 45.0

    # --- 画面のスレッドから ---

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def remembered(self) -> tuple[tuple[str, str], ...]:
        with self._lock:
            return tuple(self._remembered.items())

    def set_remembered(self, entries: Iterable[tuple[str, str]]) -> None:
        """設定の「許した外の AI」を当てる 消えた名乗りは取り消しとして、繋がっている接続も切る

        取り消しだけ覚え直して繋がっている接続を残すと、取り消したのに今の接続から作品が
        読まれ続ける 「この接続の間だけ」の接続も、同じ名乗りなら切る（どれがどれかは名乗り
        でしか見分けられない）
        """
        given = dict(entries)
        with self._lock:
            # まだ設定へ書いていない「次からも」（画面が取り出す前）は取り消しと見ない 見ると、
            # 許した直後に設定の窓の OK を押しただけで、その名乗りを忘れて接続も切る（PR #568）
            for name, stamp in self._to_remember:
                given.setdefault(name, stamp)
            removed = set(self._remembered) - set(given)
            self._remembered = given
            for session in self._sessions.values():
                if session.name in removed:
                    _end(session)
            if removed:
                self._revision += 1

    def end_all(self) -> None:
        """繋がっている接続を全部切る 設定を切った・アプリを閉じるときに呼ぶ"""
        with self._lock:
            sessions = list(self._sessions.values())
            requests = list(self._requests)
            self._sessions.clear()
            self._requests.clear()
            self._revision += 1
        for session in sessions:
            with self._lock:
                _end(session)
            if session.asking is not None:
                session.asking.refuse(CLOSED_MESSAGE)
        for request in requests:
            request.refuse(CLOSED_MESSAGE)

    def take_request(self) -> ConnectRequest | None:
        """許すかの問いが 1 件あれば取り出す 無ければ ``None``"""
        with self._lock:
            if not self._requests:
                return None
            return self._requests.pop(0)

    def take_notes(self) -> list[str]:
        """画面へ出す知らせを取り出す"""
        with self._lock:
            taken, self._notes = self._notes, []
            return taken

    def take_remembered(self) -> list[tuple[str, str]]:
        """「次からも」と許して、まだ設定へ書いていない物を取り出す"""
        with self._lock:
            taken, self._to_remember = self._to_remember, []
            return taken

    def connected(self) -> list[Session]:
        """いま繋がっている接続（``attach`` のパイプを開けている物） 名乗った順"""
        with self._lock:
            return [
                session
                for session in self._sessions.values()
                if session.attached and not session.ended.is_set()
            ]

    # --- パイプのスレッドから ---

    def hello(self, client: object) -> Session | Refusal:
        """名乗りを受けて札を渡す 許すかはまだ尋ねない（最初の道具の呼び出しで尋ねる）"""
        name, version, pid = _client_fields(client)
        with self._lock:
            self._prune()
            if len(self._sessions) >= self._max_sessions:
                return Refusal(
                    "busy",
                    f"外の AI の接続が多すぎます（{self._max_sessions} まで） 使っていない"
                    "外の AI を終えてから繋いでください",
                )
            session = Session(
                token=secrets.token_hex(16),
                name=name,
                version=version,
                pid=pid,
                started=self._now().isoformat(timespec="seconds"),
            )
            self._sessions[session.token] = session
            self._revision += 1
        return session

    def attach(self, token: object, gone: threading.Event | None) -> Refusal:
        """接続の間ずっと待つ 相手が切れたか、アプリの側から切ったら返す

        返したら帳面から外す 外した札で呼ばれたら :data:`SESSION_MESSAGE` で断り、子が名乗り直す
        """
        session = self._session(token)
        if session is None:
            return Refusal("session", SESSION_MESSAGE)
        with self._lock:
            session.attached = True
            self._revision += 1
        try:
            while not session.ended.wait(_SLICE):
                if gone is not None and gone.is_set():
                    break
        finally:
            with self._lock:
                if self._sessions.get(session.token) is session:
                    del self._sessions[session.token]
                _end(session)
                self._revision += 1
            if session.asking is not None:
                session.asking.refuse("外の AI との接続が切れました")
        return Refusal("closed", CLOSED_MESSAGE)

    def admit(self, token: object, gone: threading.Event, deadline: float) -> Refusal | None:
        """道具を呼んでよいか 初めてならアプリの窓で尋ね、答えを待つ 通すなら ``None``

        通すときは ``gone`` をその接続の呼び出しとして覚える（弱い参照 答えを送り終えて合図を
        手放したら消える） 接続を切ったら ``gone`` も立て、通した後に待っている呼び出しと、
        送る前の答えを止める
        """
        session = self._session(token)
        if session is None:
            return Refusal("session", SESSION_MESSAGE)
        with self._lock:
            if session.denied:
                return Refusal("denied", DENIED_MESSAGE)
            if session.permission is None and session.name in self._remembered:
                # 前の接続で「次からも」と許した名乗り 尋ねない
                session.permission = ConnectAnswer.ALWAYS
                self._revision += 1
            if session.permission is not None:
                self._track(session, gone)
                return None
        answer = self._ask(session, gone, deadline)
        if isinstance(answer, Refusal):
            return answer
        with self._lock:
            if self._sessions.get(session.token) is not session or session.ended.is_set():
                # 答えた直後に切られた（取り消し・設定を切った） 切った接続の許しは覚えない
                # 覚えると、切った後の処理が次の接続を黙って通す記録を作る（PR #568 の指摘）
                return Refusal("session", SESSION_MESSAGE)
            if answer is ConnectAnswer.ALWAYS and session.name not in self._remembered:
                limit = self._remember_limit
                if limit is not None and len(self._remembered) >= limit:
                    session.permission = ConnectAnswer.ONCE
                    self._notes.append(
                        f"許した外の AI が上限の {limit} に達したので、"
                        f"{session.name or '名乗り無し'} はこの接続の間だけ許しました"
                        " 表示 → 設定… の「許した外の AI」で"
                        "使わない物を取り消すと、次からも許せます"
                    )
                else:
                    self._remembered[session.name] = session.started
                    self._to_remember.append((session.name, session.started))
            self._revision += 1
            self._track(session, gone)
            return None

    def _track(self, session: Session, gone: threading.Event) -> None:
        """通す呼び出しを覚える 錠の中で呼ぶ 切った後なら合図をすぐ立てる"""
        session.calls.add(gone)
        if session.ended.is_set():
            gone.set()

    def _ask(
        self, session: Session, gone: threading.Event | None, deadline: float
    ) -> ConnectAnswer | Refusal:
        """窓へ問いを積み、答えを待つ 試験は差し替えて答える"""
        with self._lock:
            if session.permission is not None:
                # 並べて呼んだ別の呼び出しが、先に許しを受け取って決めた
                return session.permission
            request = session.asking
            if request is not None and request.done.is_set() and request.answer is not None:
                # 答えは出たが、その呼び出しがまだ決めていない 同じ答えを使い、問いを作り直さない
                # 作り直すと、許した直後の接続にもう 1 度尋ね、断ると拒んだ状態になる（PR #568）
                session.permission = request.answer
                return request.answer
            if request is None or request.done.is_set():
                request = ConnectRequest(session.name, session.version, session.pid, deadline)
                session.asking = request
                self._requests.append(request)
        while not request.done.wait(min(_SLICE, max(0.0, deadline - time.monotonic()))):
            if gone is not None and gone.is_set():
                request.refuse("外の AI との接続が切れました")
            elif session.ended.is_set():
                request.refuse(CLOSED_MESSAGE)
            elif time.monotonic() >= deadline:
                request.refuse(
                    "接続を許すかの返事がありませんでした（表示 → 設定… の「外の AI の頼みを"
                    "待つ長さ」） 次に呼んだときにもう 1 度尋ねます"
                )
        with self._lock:
            if request.answer is not None:
                if session.permission is None:
                    session.permission = request.answer
                return session.permission
            if session.asking is request:
                session.asking = None
            if request.denied:
                # 本人が窓で断った 同じ接続からはもう尋ねない（尋ね続けると窓が何度も出る）
                session.denied = True
                self._revision += 1
        if session.denied:
            return Refusal("denied", DENIED_MESSAGE)
        if session.ended.is_set():
            return Refusal("session", SESSION_MESSAGE)
        return Refusal("unanswered", f"{request.reason} 作品は読めず、変えていません")

    def _session(self, token: object) -> Session | None:
        if not isinstance(token, str):
            return None
        with self._lock:
            session = self._sessions.get(token)
        if session is None or session.ended.is_set():
            return None
        return session

    def _prune(self) -> None:
        """``attach`` が来ないまま残った接続を捨てる 錠の中で呼ぶ"""
        now = time.monotonic()
        stale = [
            token
            for token, session in self._sessions.items()
            if not session.attached and now - session.born > _UNATTACHED_SECONDS
        ]
        for token in stale:
            _end(self._sessions.pop(token))


def _end(session: Session) -> None:
    """接続を切る 錠の中で呼ぶ ``attach`` の待ちと、通した後に動いている呼び出しの両方に知らせる"""
    session.ended.set()
    for call in session.calls:
        call.set()


#: 名乗りの欄の上限（文字） 窓と取り消しの名前に出すだけなので、長い物は切る
_NAME_LIMIT = 40


def clean_name(value: object) -> str:
    """名乗りの 1 欄を、窓と取り消しの名前と設定の一覧に出せる形にする

    名乗りは相手が好きに書ける 改行や制御の文字で窓の文を崩したり、取り消しの名前の
    括弧を閉じて別の出し所に見せたりしないよう、文字の種類で落とす
    """
    if not isinstance(value, str):
        return ""
    kept = "".join(
        " " if character.isspace() else character
        for character in value
        if unicodedata.category(character)[0] != "C" and character not in "〔〕（）()"
    )
    return " ".join(kept.split())[:_NAME_LIMIT]


def _client_fields(client: object) -> tuple[str, str, int | None]:
    if not isinstance(client, dict):
        return "", "", None
    pid = client.get("pid")
    return (
        clean_name(client.get("name")),
        clean_name(client.get("version")),
        pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
    )
