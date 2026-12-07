"""AI スレッドと UI スレッドの橋渡し

Claude Agent SDK は自前の asyncio ループを別スレッドで回す そこからウィジェットや
:class:`~sashimono.core.commands.Document` を直に触ると Qt が落ちるので、**やることを
キューへ積んで UI スレッドに実行させる**

同じ仕組みで確認（承認）も運ぶ 変更系のツールは、UI 側が「許可」を返すまでここで
止まる 止まっている間も UI は動き続けるので、内容を見てから決められる
確かめは二段（2026-10-14 利用者の決定 #350） 取り消せる編集は「変更を自動で承認」で
省けるが、取り消せない操作（:attr:`Operation.irreversible`）は毎回確かめる
AI からの質問（ask_user #296）も同じ形で運び、答えが返るまで止まる
外へ送る物の同意（#342 :mod:`sashimono.ai.outbound`）も同じ形で運ぶ 道具を動かす前に、
結果に入りうる物（:attr:`Operation.sends`）のうちまだ許されていない物を尋ねる
長い作業の計画（#340 :mod:`sashimono.ai.plan`）を人が区切りで止めた後は、計画の道具の
ほかは動かさずに断る
使う量の上限（#344 :mod:`sashimono.ai.budget`）も、道具を動かす前に確かめる 当たったら
設定に従い、続けるかを尋ねるか、尋ねずに断る

:class:`~sashimono.engine.cache.MediaAnalyzer` や字幕起こしと同じ「キューに積んで
タイマーで拾う」形にしてある Qt のシグナルをスレッドまたぎで使うより、いつ実行
されるかが読みやすい
"""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from sashimono.ai.budget import LimitAction, Overrun, UsageMeter
from sashimono.ai.contract import Continue, FirstAsk, ImageResult, Operation, QuestionSpec
from sashimono.ai.fixes import PASSES_AFTER_LIMIT, refuse_after_limit
from sashimono.ai.host import EditorHost, ToolError, reason_of
from sashimono.ai.operations import Pending, find_operation
from sashimono.ai.outbound import (
    ASKED,
    Outbound,
    Preview,
    PreviewSource,
    SendAnswer,
    SendChoice,
    SendRequest,
    build_samples,
    file_secrets,
    from_result,
    hide_text,
    redact,
    secret_pairs,
    sending,
    text_secrets,
)
from sashimono.ai.plan import WorkPlan, plan_for
from sashimono.ai.safety import Consent
from sashimono.ai.send_log import SendLog
from sashimono.core.commands.history import REPLACED_REFUSAL
from sashimono.core.i18n import Filled, fill_later, tr_later

__all__ = ["Approval", "BudgetRequest", "EditorBridge", "Question"]

#: 送る前の同意の返事の待ち時間 確かめと同じく、人が席を外していることもあるので長めに取る
SEND_TIMEOUT = 600.0

#: UI スレッドが 1 件の仕事を拾って返すまで待つ上限（秒）
#: これを超えるのは、書き出しなど UI 側が長く塞がっているとき
CALL_TIMEOUT = 60.0

#: 承認の待ち時間 人が席を外していることもあるので長めに取る
APPROVAL_TIMEOUT = 600.0

#: 質問の返事の待ち時間 承認と同じく、人が席を外していることもあるので長めに取る
#: 待つ間は AI のスレッドが止まるだけで、画面は動き続ける
QUESTION_TIMEOUT = APPROVAL_TIMEOUT

#: 上限に当たったときの「続けますか」の返事の待ち時間 返事が無ければ止める
#: 席を外している間に、上限を越えて使い続けないように
BUDGET_TIMEOUT = APPROVAL_TIMEOUT

#: 止めると決まった後に、道具を何回断ったら会話そのものを止めるか 断った訳は AI へ返して
#: あるので、ふつうは 1 回でまとめに移る それでも道具を呼び続けると、呼ぶたびに API を使う
HALT_AFTER_REFUSALS = 2

#: 用意を待つ道具（:class:`~sashimono.ai.operations.Pending`）が 1 回に待つ長さ（秒）
#: 中断のボタンが効くまでの遅れの上限になる
WAIT_SLICE = 0.2


@dataclass(slots=True)
class _Work:
    """UI スレッドにやってもらう 1 件"""

    run: Callable[[], object]
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: BaseException | None = None
    #: 画面のスレッドが拾ったか、待つ側が諦めたか 先に決まった方だけを残す
    #: 待つ側が時間切れで断った仕事を後で画面が動かすと、断ったと返した編集が作品に入る
    #: （PR #566 の Codex の指摘）
    _state: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def claim(self) -> bool:
        """画面のスレッドが動かす 待つ側がもう諦めていれば偽"""
        with self._lock:
            if self._state:
                return False
            self._state = "running"
            return True

    def abandon(self) -> bool:
        """待つ側が諦める 画面のスレッドがもう動かし始めていれば偽（終わりを待つ）"""
        with self._lock:
            if self._state:
                return False
            self._state = "abandoned"
            return True


@dataclass(frozen=True, slots=True)
class _CallGrant:
    """道具の呼び出し 1 回に限った送る許し（#425）"""

    #: この呼び出しに限って送ってよい物 呼び出しごとに尋ねる人の「今回は送る」と、
    #: 下見のために先に動かす間に使う
    kinds: frozenset[Outbound] = frozenset()
    #: 下見のために先に動かしている間か 送るかが決まるまで、絵を送った数に数えない
    previewing: bool = False


#: 今の呼び出しの許し :meth:`EditorBridge.invoke` が呼び出しの文脈に立て、
#: :meth:`EditorBridge.call` が画面のスレッドの仕事へ持ち込む
#: 立っていなければ ``None``（呼び出しの外 許しは無い）
_CALL: ContextVar[_CallGrant | None] = ContextVar("send_grant", default=None)
#: 呼び出しの外の許し 何も足さない
_NO_GRANT = _CallGrant()


def _current() -> _CallGrant:
    """今の呼び出しの許し 呼び出しの外なら何も足さない許し"""
    return _CALL.get() or _NO_GRANT


def _grant(kinds: frozenset[Outbound], *, previewing: bool = False) -> None:
    """この呼び出しの許しを置き換える :meth:`EditorBridge.invoke` が立てた文脈の中だけで呼ぶ"""
    _CALL.set(_CallGrant(kinds, previewing))


def _under(grant: _CallGrant, work: Callable[[], object]) -> object:
    """画面のスレッドで、呼び出しの許しを立てて仕事をする"""
    token = _CALL.set(grant)
    try:
        return work()
    finally:
        _CALL.reset(token)


@dataclass(slots=True)
class _Held:
    """下見のために先に動かした道具の結果（#425） 送ると答えるまで外へは返さない"""

    value: object = None
    #: 道具が失敗した訳 返すときに投げ直す
    error: ToolError | None = None

    @property
    def shown(self) -> object:
        """下見を作る元 失敗したなら訳の文（AI へ返るのはその文なので）"""
        return str(self.error) if self.error is not None else self.value

    def release(self, usage: UsageMeter) -> object:
        """送ると答えたので返す 絵はここで送った数に数える"""
        if self.error is not None:
            raise self.error
        if isinstance(self.value, ImageResult):
            usage.record_image()
        return self.value


@dataclass(slots=True)
class Approval:
    """確認待ちの 1 件

    答えるのは画面のスレッド、時間切れと中断で畳むのは AI のスレッド 先に決まった方だけを残す
    畳んだ後に押された許可を通すと、次の指示に「この指示の間は許可」が付き、確かめずに編集する
    （PR #451 の CodeRabbit の指摘）
    """

    tool: str
    summary: str
    arguments: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    allowed: bool = False
    reason: str = ""
    #: 取り消せない操作なら、何をどこへするか 画面はこれがあると「以降は確認しない」を出さない
    consent: Consent | None = None
    #: 頼んだのが外の AI（#560）なら、その名乗り アプリの中の AI なら空 画面は出し所を窓に書く
    source: str = ""
    #: 返事を待つ締め切り（``time.monotonic`` の値） 過ぎたら断る ``None`` は締め切りを見せない
    #: 外の AI は自分の時間切れで諦めるので、窓に残りの秒を出して、それより前に断る
    deadline: float | None = None
    #: 頼んだ相手が切れたら立つ合図（外の AI #560） 立っていれば許しても通さない
    #: 待つ側が畳む前に押された許しを通すと、相手の居ない所で作品が変わる
    gone: threading.Event | None = None

    @property
    def irreversible(self) -> bool:
        return self.consent is not None

    _lock: threading.Lock = field(default_factory=threading.Lock)

    def allow(self, granted: Callable[[], None] | None = None) -> bool:
        """許す すでに畳まれていたら何もせず偽を返す

        ``granted`` は AI のスレッドを起こす前に呼ぶ（以降を許す印を付ける所） 起こしてから
        付けると、AI が先に次の編集へ進み、選んだ「この指示の間は許可」が効く前にもう 1 度尋ねる
        （PR #451 の CodeRabbit の指摘） 畳まれていたら呼ばない
        """
        with self._lock:
            if self.done.is_set():
                return False
            if self.deadline is not None and time.monotonic() >= self.deadline:
                # 締め切りを過ぎた後の許し 待っている側が畳む前に押されても通さない（外の AI は
                # もう諦めている PR #566 の CodeRabbit の指摘）
                self.allowed = False
                self.reason = "締め切りを過ぎてから許可が押されました"
                self.done.set()
                return False
            if self.gone is not None and self.gone.is_set():
                self.allowed = False
                self.reason = "外の AI との接続が切れました"
                self.done.set()
                return False
            if granted is not None:
                granted()
            self.allowed = True
            self.done.set()
            return True

    def deny(self, reason: str = "ユーザーが許可しませんでした") -> bool:
        """断る すでに決まっていたら何もせず偽を返す（先に押された許可を消さない）"""
        with self._lock:
            if self.done.is_set():
                return False
            self.allowed = False
            self.reason = reason
            self.done.set()
            return True


@dataclass(slots=True)
class Question:
    """返事待ちの質問 1 件（#296）

    答えるのは画面のスレッド、時間切れと中断で畳むのは AI のスレッドと中断のボタン
    先に決まった方だけを残す 時間切れの直後に押された答えで、畳んだ質問が
    「答えた」に書き換わると、AI には返事が無かったと伝えたのに画面は答えたことになる
    """

    spec: QuestionSpec
    #: 動かす前の問い（:attr:`Operation.asks_first`）なら、その道具の名前 AI の ask_user なら空
    #: 画面は最初の選択肢を選ばなかった答えを、引き継ぎに許されなかった物として残す
    gate: str = ""
    done: threading.Event = field(default_factory=threading.Event)
    answered: bool = False
    #: 選んだ選択肢の名前（選んだ順ではなく、選択肢の並び順）
    selected: tuple[str, ...] = ()
    #: 選択肢に無い答えとして書かれた文
    free_text: str = ""
    #: 答えずに畳んだわけ（時間切れ・中断）
    reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def reply(self, selected: tuple[str, ...] = (), free_text: str = "") -> bool:
        """答える すでに畳まれていたら何もせず偽を返す"""
        with self._lock:
            if self.done.is_set():
                return False
            order = [choice.label for choice in self.spec.choices]
            self.selected = tuple(label for label in order if label in selected)
            self.free_text = free_text.strip()
            self.answered = True
            self.done.set()
            return True

    def give_up(self, reason: str) -> bool:
        """答えずに畳む すでに答えが決まっていたら何もせず偽を返す"""
        with self._lock:
            if self.done.is_set():
                return False
            self.reason = reason
            self.done.set()
            return True

    def answer(self) -> dict[str, object]:
        """AI へ返す答え 選んだ物と書いた物を分けて渡す（混ぜると選択肢の名前と区別できない）"""
        return {"selected": list(self.selected), "free_text": self.free_text}


@dataclass(slots=True)
class BudgetRequest:
    """上限に当たった 続けるかの返事待ち 1 件（#344）

    答えるのは画面のスレッド、時間切れと中断で畳むのは AI のスレッドと中断のボタン
    先に決まった方だけを残す（:class:`Question` と同じ）
    """

    overrun: Overrun
    done: threading.Event = field(default_factory=threading.Event)
    #: 続けると答えたか 畳んだときと止めると答えたときは偽
    proceed: bool = False
    #: 答えずに畳んだわけ（時間切れ・中断）
    reason: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def reply(self, proceed: bool) -> bool:
        """答える すでに畳まれていたら何もせず偽を返す"""
        with self._lock:
            if self.done.is_set():
                return False
            self.proceed = proceed
            self.done.set()
            return True

    def give_up(self, reason: str) -> bool:
        """答えずに畳む すでに答えが決まっていたら何もせず偽を返す"""
        with self._lock:
            if self.done.is_set():
                return False
            self.reason = reason
            self.done.set()
            return True


class EditorBridge:
    """AI からの操作を、UI スレッドで実行する"""

    def __init__(
        self,
        host: EditorHost,
        *,
        auto_approve: bool = False,
        usage: UsageMeter | None = None,
        send_log: SendLog | None = None,
    ) -> None:
        self._host = host
        #: 送った物の記録と、最後に送った物の下見（#425） 画面は設定の置き場へ残す物を渡す
        #: 渡さなければ覚えない物（試験・CLI）
        self.send_log = send_log if send_log is not None else SendLog()
        #: 道具の呼び出しごとに尋ねるか（設定 #425） 偽なら種類ごとにアプリを閉じるまで 1 回
        self.ask_each_call = False
        #: 開いている作品の計画（#340） 文書は作品を開き直しても同じ物なので、作ったときに
        #: 引いておけば AI のスレッドから編集画面を通さずに止めたかを見られる
        self.plan: WorkPlan = plan_for(host.document)
        #: 画面のスレッドが 1 件を拾うのを待つ上限（秒） ``None`` は :data:`CALL_TIMEOUT`
        #: 本物の窓を並べて走らせる試験だけが長くする（画面のスレッドが他の試験の描画と
        #: GPU を取り合って止まっても、試験の結果は変わらないため）
        self.call_timeout: float | None = None
        #: 使った量と上限（#344） 画面は 1 日の量を設定の置き場へ残す物を渡す
        #: 渡さなければ覚えない物（試験・CLI） 上限は既定の値で効く
        self.usage = usage if usage is not None else UsageMeter()
        self._budget_requests: queue.Queue[BudgetRequest] = queue.Queue()
        #: 画面が取り出して出している「続けますか」 中断のときに畳む
        self._budget_asking: BudgetRequest | None = None
        #: 尋ねずに止めたときの知らせ（設定が「尋ねずに止める」） 画面が拾って会話の欄に出す
        self._budget_notices: queue.Queue[Overrun] = queue.Queue()
        #: 止めると決まった後に断った道具の数 :data:`HALT_AFTER_REFUSALS` で会話を止めさせる
        self._refused_after_stop = 0
        self._work: queue.Queue[_Work] = queue.Queue()
        self._approvals: queue.Queue[Approval] = queue.Queue()
        self._cancel = threading.Event()
        #: 変更系を確認なしで通すか 既定は偽
        self.auto_approve = auto_approve
        #: 動かす前の問い（:attr:`Operation.asks_first` グループの解除 #428）を尋ねるか
        #: 本人の設定（:attr:`Preferences.ai_ask_before_ungroup`）で切れる 切ると、ほかの
        #: 取り消せる編集と同じ許可の窓（自動で承認なら無し）だけになる
        self.ask_first = True
        #: 「このツールは以降ずっと許可」と言われたもの
        self._always: set[str] = set()
        #: 「この指示の間は許可」と言われた（#414） 取り消せる編集を指示 1 回分だけ確かめない
        #: 指示の始まりと終わりで下ろす 次の指示まで持ち越すと、別の頼みの編集まで黙って進む
        self._turn_allowed = False
        #: UI が取り出して、まだ返事をもらっていない確認 中断のときに畳む
        self._outstanding: Approval | None = None
        self._questions: queue.Queue[Question] = queue.Queue()
        #: UI が取り出して画面に出している質問 中断のときに畳む
        self._asked: Question | None = None
        #: 外へ送ってよいか（設定の「AI へ送る物」） 画面が設定を読んだときに入れ替える
        #: 既定は尋ねる 画面の無い所（試験・CLI）で作ったブリッジも、黙って送らない
        self.send_choices: dict[Outbound, SendChoice] = dict.fromkeys(ASKED, SendChoice.ASK)
        #: 確かめの窓で「アプリを閉じるまで」送る・送らないと答えた物 設定には書かない
        self._session_sends: dict[Outbound, bool] = {}
        #: 窓の答えを覚えるのは画面か（外の AI の受け口 #559 :meth:`note_send_answer`） 真なら
        #: 待っている AI のスレッドは覚えない 遅れて覚えると、その間に設定で消した答えを書き戻す
        self.screen_keeps_answers = False
        self._sends_lock = threading.Lock()
        self._send_requests: queue.Queue[SendRequest] = queue.Queue()
        #: 画面が取り出して窓に出している確かめ 中断のときに畳む
        self._sending: SendRequest | None = None
        #: これまでに見た素材・作品の名前と場所（伏せる文字 → 印） :meth:`_learn_names` が足す
        self._known_names: dict[str, str] = {}
        #: 名前の表の錠 足すのは画面のスレッド、記録の下見を作るのは AI のスレッド
        self._names_lock = threading.Lock()

    # --- AI スレッドから ---

    def invoke(self, operation: Operation, arguments: dict[str, Any]) -> object:
        """ツールを 1 つ実行する 確認が要るものは、許可を待ってから動かす

        AI へ返す結果に同意の要る物が入っていれば、送った物の記録に残す（#425）
        """
        # 呼び出しごとの許しは、この呼び出しの文脈だけに持つ 道具は並んで呼ばれる
        # （server が呼び出しごとに別のスレッドで invoke する） ブリッジに 1 つだけ持つと、
        # 下見のために立てた許しが、返事を待つ間に呼ばれた別の道具にも効き、尋ねていない本文を送る
        token = _CALL.set(_CallGrant())
        try:
            result = self._invoke(operation, arguments)
            self._log_sent(operation, result)
            return result
        except ToolError as error:
            # 断りや失敗の文も AI へ返る 文に混ざった名前や場所も送った物として数える
            # （件数が 0 の物は残らないので、名前の無いただの断りは記録に載らない）
            self._log_sent(operation, str(error))
            raise
        finally:
            _CALL.reset(token)

    def _invoke(self, operation: Operation, arguments: dict[str, Any]) -> object:
        """:meth:`invoke` の中身

        外へ送る物の同意（#342）は、許可より先に取る 送らないと決まった道具の許可を
        尋ねても、許した後に断るだけになる
        区切りで止めた後（#340）は、同意も許可も尋ねる前に断る 止めた人に、止めた後の
        道具の確かめの窓を出さない
        使う量の上限（#344）は区切りの後、同意の前に見る 止めた計画の道具に「上限を広げて
        続けますか」を尋ねると、広げた後に区切りで断るだけになる
        検査の直しの回数の上限（#339）も区切りの後 先に見ると、区切りで止めた人の計画が
        「直しの回数の上限」で止まったように読め、設定を変えても区切りで断るだけになる
        """
        paused = self.plan.refusal(operation.name)
        if paused:
            raise ToolError(paused)
        # 量の上限は同意より先に見る 上限で止まる道具の同意を尋ねても、答えた後に断るだけになる
        self._keep_within_budget(operation)
        # 直す回数の上限（#339）も同意より先に見る 断ると決まっている道具のために送ってよいかを
        # 尋ねると、人が答えた後で断るだけになる 量の上限の後にするのは、量の上限で止めたときは
        # 「道具を使わずに終える」と返す方が、上限の種類にかかわらず AI の次の手が決まるため
        if operation.writes and (not operation.irreversible or operation.edits):
            # 取り消せない操作でも作品を変える物（Operation.edits ナレーション #335）は断る
            self._refuse_after_fix_limit(operation)
        if operation.edits:
            self._refuse_after_reopen(operation)
        held = self._agree_to_send(operation, arguments)
        if held is not None:
            # 下見のために先に動かした結果 送ると答えたので、そのまま返す 動かし直すと、
            # 下見で見せた物と別の物（間に変わった字幕・描き直した絵）を送りうる
            # 答えた後に中断が来ていたら返さない 止めた人の所へ結果が届き、送った記録にも載る
            if self._cancel.is_set():
                raise ToolError(tr_later("中断されました"))
            return held.release(self.usage)
        if operation.asks:
            # 質問は編集を変えないので許可は挟まない 「変更を自動で承認」でも聞く
            # （承認は操作の許可で、質問はどの操作をするかを決める物 別物として扱う）
            spec = operation(self._host, arguments)
            if not isinstance(spec, QuestionSpec):
                raise ToolError(
                    fill_later("{name} が質問の形を返しませんでした", name=operation.name)
                )
            return self.ask(spec)
        if operation.irreversible:
            return self._run_irreversible(operation, arguments)
        if operation.asks_first is not None and self.ask_first:
            # 尋ねた答えを許可の代わりにする 続けて許可の窓も出すと、同じことを 2 度聞かれる
            first = operation.asks_first
            asked = self.call(partial(first, self._host, arguments))
            if not isinstance(asked, FirstAsk):
                raise ToolError(
                    fill_later("{name} が問いの形を返しませんでした", name=operation.name)
                )
            self._agree_first(operation.name, asked.spec)

            def pinned() -> object:
                # 答える間に人が選び直したり束を組み直したりしていたら、許した物と違う物を
                # 解くことになる 編集画面のスレッドで、動かす直前に作り直して比べる
                again = first(self._host, asked.arguments)
                if again.basis != asked.basis:
                    raise ToolError(
                        tr_later(
                            "答える間に対象のグループが変わったので、動かしていません"
                            " もう 1 度確かめてから呼び直してください"
                        )
                    )
                return operation.start(self._host, asked.arguments)

            return self._execute(operation, asked.arguments, body=pinned)
        if operation.writes and not self._approved(operation, arguments):
            raise ToolError(tr_later("ユーザーがこの操作を許可しませんでした"))
        return self._execute(operation, arguments)

    def _execute(
        self,
        operation: Operation,
        arguments: dict[str, Any],
        body: Callable[[], object] | None = None,
    ) -> object:
        """道具を編集画面のスレッドで動かし、続きがあれば終わりまで辿る

        道具の続きは 2 通りあり、どちらもここで辿る（取り消せない操作も同じ道を通る）

        - :class:`Continue` 描き続ける間に画面へ手を返す（何コマも描く道具 #320）
          続きを 1 つずつ別の仕事として積むので、その間に画面は描き直しと人の操作を受け付ける
        - :class:`Pending` 用意ができるまで、この（AI の）スレッドで待つ（場面の解析 #321）
          待つ間も画面は動き続ける

        どちらも 1 回ごとに :meth:`call` を通すので、中断が回ごとに効き、待つ上限
        （:data:`CALL_TIMEOUT`）も 1 回ずつに掛かる 続きの中からもう一方の続きを返してもよい
        続きの戻り値も 1 回ずつ外へ送ってよい形にする（:meth:`_run`） 初めの戻り値だけを
        伏せると、待った後や描き終えた後に返る名前・本文・絵がそのまま送られる
        同意（:meth:`_agree_to_send`）は :meth:`invoke` の頭で取り終えている 続きの前に効く
        ``body`` を渡すと道具の代わりにそれを動かす（取り消せない操作で、許した中身と照らす #327）
        場面の解析（#321）と書き出し（#327）は同じ :class:`Pending` で待つ
        """
        work = body if body is not None else partial(operation.start, self._host, arguments)
        result = self.call(partial(self._run, operation, work))
        while True:
            if isinstance(result, Pending):
                # 待つのはこの（AI の）スレッド 画面のスレッドは待つ間も動き続ける
                self._wait(result)
                result = self.call(partial(self._run, operation, result.then))
            elif isinstance(result, Continue):
                result = self.call(partial(self._run, operation, result.step))
            else:
                return result

    def _refuse_after_fix_limit(self, operation: Operation) -> None:
        """検査の直しの回数が上限に達した指示では、取り消せる編集を断る（#339）

        回数を守るかを AI 任せにしない（2026-10-20 本人の決定） 送る前の同意と確かめの窓を
        出す前に断る
        出してから断ると、人が許したのに何も起きない 作品を変えない道具（取り消し・やり直し・
        書き出しの中止 :data:`~sashimono.ai.fixes.PASSES_AFTER_LIMIT`）は通す 保存と書き出しと
        開く・新規（#349）は取り消せない操作の道を通るので、ここへは来ない 取り消せない操作でも
        作品を変える物（:attr:`Operation.edits` ナレーション #335）はここへ来て断られる
        """
        if operation.name in PASSES_AFTER_LIMIT:
            return
        if self.call(lambda: refuse_after_limit(self._host.document)):
            raise ToolError(
                tr_later(
                    "この指示では、検査の後に直す回数の上限（本人の設定）に達しました これ以上は"
                    "編集しません 直した所と、残った問題（何が・どこに・なぜ直せなかったか）を"
                    "ユーザーに伝えて終えてください 続けるかはユーザーが次の指示で決めます"
                )
            )

    def _refuse_after_reopen(self, operation: Operation) -> None:
        """この指示の中で作品を開き直した後は、ファイルを書いてから作品を変える道具を断る

        開く・新規（#349）の後の AI の編集は文書（``Document.replaced_in_checkpoint``）が断るが、
        ナレーション（:attr:`Operation.edits` #335）は確かめの窓を出して WAV を書いてから置くので、
        置く所で断られると、開き直した作品のフォルダに誰も置かない WAV が残る 窓を出す前に断る
        """
        if self.call(lambda: self._host.document.replaced_in_checkpoint):
            raise ToolError(
                fill_later("{name}: {label}", name=operation.name, label=REPLACED_REFUSAL)
            )

    def _wait(self, pending: Pending) -> None:
        """用意できるか、上限の秒が過ぎるか、中断されるまで待つ

        少しずつ区切って待つのは、中断のボタンを待つ間にも効かせるため 区切らずに
        上限（最長 2 分）まで待つと、押しても止まらない
        """
        deadline = time.monotonic() + max(0.0, pending.seconds)
        while not self._cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or pending.wait(min(WAIT_SLICE, remaining)):
                return
        # 中断された この後 ``then`` は呼ばれない（:meth:`call` が断る） 道具だけが使う裏の仕事は
        # ここで止める 止めないと、ナレーションの残りの文をエンジンへ頼み続ける（#335）
        if pending.stop is not None:
            pending.stop()

    def _run_irreversible(self, operation: Operation, arguments: dict[str, Any]) -> object:
        """取り消せない操作 「変更を自動で承認」も「以降は確認しない」も見ずに、毎回確かめる

        何をどこへするか（:class:`Consent`）は編集画面のスレッドで作る 書けない場所なら
        そこで断られ、窓は出ない 出してから断ると、人が許したのに何も起きない
        """
        describe = operation.consent
        if describe is None:
            # Operation の作りで弾いてある ここへ来たら、確かめずに走らせるより止める
            raise ToolError(
                fill_later("{name} は何をするかを示せないので実行しません", name=operation.name)
            )
        consent = self.call(lambda: describe(self._host, arguments))
        if not isinstance(consent, Consent):
            raise ToolError(
                fill_later("{name} が確かめの中身を返しませんでした", name=operation.name)
            )
        approval = Approval(
            tool=operation.name,
            summary=f"{consent.text()}\n{describe_call(operation, arguments)}",
            arguments=arguments,
            consent=consent,
        )
        if not self._wait_for(approval):
            raise ToolError(
                tr_later(
                    "ユーザーがこの操作を許可しませんでした（取り消せない操作は毎回確かめます）"
                )
            )

        def run_where_approved() -> object:
            # 確かめの箱はモードレス 出ている間に人が〔名前を付けて保存〕などで作品の場所を
            # 変えると、道具が書く先を解き直したとき、箱に出して許された場所と別のファイルに
            # なる（上書き保存なら移した先の作品を潰す） 許した中身を実行まで固定し、
            # 作り直した中身と照らして違えば断る 照らすのと実行を同じ 1 件の仕事にして、
            # 間に画面の操作が挟まらないようにする
            # 照らすのは箱に見せた中身すべて（何を・どこへ・添えた注意）と、その元の身元
            # 場所が同じでも、箱が出ている間に同じ名前のファイルができる・描くコマや書き出す
            # 範囲が変わると、許していない物を書く
            again = describe(self._host, arguments)
            if again != consent:
                if isinstance(again, Consent) and again.target != consent.target:
                    what = fill_later(
                        "書き込み先が変わりました（許した場所: {before} 今の場所: {after}）",
                        before=consent.target,
                        after=again.target,
                    )
                elif isinstance(again, Consent):
                    # この文は AI へ返る 箱にだけ出す本人の文（Consent.private ナレーションの
                    # 台本 #335）は載せない 載せると、字幕と文字を送らない人の文まで送る
                    what = fill_later(
                        "中身が変わりました（許した時: {before} 今: {after}）",
                        before=consent.detail,
                        after=again.detail,
                    )
                else:
                    what = tr_later("中身が変わりました")
                raise ToolError(
                    fill_later(
                        "確かめた後に{label} 何も書いていません 今の中身でもう 1 "
                        "度頼み直してください",
                        label=what,
                    )
                )
            # 書く処理には人が許した確かめの中身を渡す 書く先の身元はそこから取り、採り直さない
            # 採り直すと、上の照らし合わせの後に書き換えられた中身を新しい基準として受け入れる
            approved = operation.approved
            if approved is not None:
                return approved(self._host, arguments, consent)
            # 続き（Continue）は :meth:`_execute` が 1 回ずつ辿る ここで辿り切らない
            return operation.start(self._host, arguments)

        return self._execute(operation, arguments, run_where_approved)

    def call(self, work: Callable[[], object]) -> object:
        """UI スレッドで実行して、結果を返す"""
        if self._cancel.is_set():
            raise ToolError(tr_later("中断されました"))

        # この呼び出しの許し（:data:`_CALL`）を画面のスレッドへ持ち込む 画面のスレッドの文脈は
        # 呼び出しをまたいで 1 つなので、持ち込まないと許しが見えず、持ち込んだまま残すと次の
        # 仕事に漏れる 仕事の間だけ立てる
        item = _Work(run=partial(_under, _current(), work))
        self._work.put(item)
        timeout = CALL_TIMEOUT if self.call_timeout is None else self.call_timeout
        # 待ちは区切って、頼んだ相手が切れたか（外の受け口 #507）も見る 1 回で待ち切ると、
        # HTTP の受け口を閉じるときに、画面の順番を待つ読み取りが終わりまで戻らず、受け口の
        # 閉じ方が待ち切れずに素の誤り（500）で切ることになる
        gone = self._gone()
        deadline = time.monotonic() + timeout
        while not item.done.wait(min(WAIT_SLICE, max(0.0, deadline - time.monotonic()))):
            if gone is not None and gone.is_set() and item.abandon():
                # 積んだ仕事は拾われても動かない 相手の居ない所で作品を読まない・変えない
                raise ToolError(tr_later("頼んだ相手との接続が切れたので、動かしていません"))
            if time.monotonic() >= deadline:
                break
        if not item.done.is_set():
            if item.abandon():
                # 積んだ仕事は拾われても動かない 断ったと返した後に作品が変わらないように
                raise ToolError(tr_later("編集画面が応答しません（重い処理の最中かもしれません）"))
            # 画面のスレッドがちょうど動かし始めていた 終わりをもう 1 回分だけ待つ 終われば
            # 動いた結果を返す（断ったと返すと、変わった作品と答えが食い違う）
            # 期限なく待つと、素材の読み取りが止まったときに呼び出しが返らない（PR #566 の
            # CodeRabbit の指摘） 待ち切れなければ、作品が変わりうることを書いて返す
            if not item.done.wait(timeout):
                raise ToolError(
                    tr_later(
                        "編集画面が応答しません 頼んだ操作は動き始めていて、後で作品が変わるかも"
                        "しれません 作品を読み直してから、頼み直すかを決めてください"
                    )
                )
        if item.error is not None:
            raise item.error
        return item.result

    # --- 使う量の上限（#344） ---

    def _keep_within_budget(self, operation: Operation) -> None:
        """上限に当たっていれば、設定に従って尋ねるか断る 続けてよければ戻る

        絵を返す道具は、これから送る 1 枚を足して確かめる 送ってから数えると、上限の 1 枚
        先まで描いて送ってしまう 絵をクリップボードへ出すだけの道具（``copy_snapshot``）は
        AI へ絵を返さないので足さない
        """
        adding = 1 if operation.returns_frames else 0
        while (overrun := self.usage.overrun(adding_images=adding)) is not None:
            if self.usage.stopped is not None:
                self._refused_after_stop += 1
                raise ToolError(_stop_message(overrun))
            if self.usage.limits.action is LimitAction.STOP:
                self._stop(overrun)
                self._budget_notices.put(overrun)
                raise ToolError(_stop_message(overrun))
            request = BudgetRequest(overrun)
            self._budget_requests.put(request)
            if self._cancel.is_set():
                # 積んだ後に確かめる（:meth:`ask` と同じ） 積む前の中断を見落とすと 10 分待つ
                request.give_up(tr_later("中断されました"))
            if not request.done.wait(BUDGET_TIMEOUT):
                request.give_up(tr_later("続けるかの返事がありませんでした"))
            if not request.proceed:
                self._stop(overrun)
                stop = _stop_message(overrun)
                if request.reason:
                    # 文字でつながない 断りの理由と止めた文の両方の形が落ちる
                    stop = fill_later("{label} {more}", label=request.reason, more=stop)
                raise ToolError(stop)
            self.usage.extend(overrun.kind)

    def _stop(self, overrun: Overrun) -> None:
        self.usage.stop(overrun)
        self._refused_after_stop = 1

    @property
    def wants_halt(self) -> bool:
        """止めると決まった後も道具を呼び続けている 画面は会話を止める（中断と同じ）"""
        return self._refused_after_stop >= HALT_AFTER_REFUSALS

    def begin_turn(self) -> None:
        """指示に取りかかった 量を数え直す 画面のスレッドから呼ぶ"""
        self._refused_after_stop = 0
        self._turn_allowed = False
        self.usage.begin_turn()

    def end_turn(self) -> None:
        """指示が終わった 量を 1 日の分へ足す 画面のスレッドから呼ぶ"""
        self._refused_after_stop = 0
        self._turn_allowed = False
        self.usage.end_turn()

    def take_budget_request(self) -> BudgetRequest | None:
        """「続けますか」が 1 件あれば取り出す 無ければ ``None`` 画面のスレッドから呼ぶ"""
        try:
            request = self._budget_requests.get_nowait()
        except queue.Empty:
            return None
        self._budget_asking = request
        return request

    def take_budget_notice(self) -> Overrun | None:
        """尋ねずに止めた知らせが 1 件あれば取り出す 無ければ ``None``"""
        try:
            return self._budget_notices.get_nowait()
        except queue.Empty:
            return None

    # --- 外へ送る物（#342） ---

    def may_send(self, kind: Outbound) -> bool:
        """今それを外へ送ってよいか 確かめの窓の答え（アプリを閉じるまで）が設定より先"""
        if not kind.asked or kind in _current().kinds:
            return True
        with self._sends_lock:
            answered = self._session_sends.get(kind)
        if answered is not None:
            return answered
        return self.send_choices.get(kind, SendChoice.ASK) is SendChoice.ALLOW

    def set_send_choices(self, choices: dict[Outbound, SendChoice]) -> None:
        """設定の「AI へ送る物」を当てる 画面のスレッドから呼ぶ

        変わった物は、確かめの窓で答えた分（アプリを閉じるまで）を忘れる 設定を
        「送る前に尋ねる」へ戻した人には、次に送るときにまた尋ねる 忘れないと、
        前に窓で「送らない」と答えた物を設定で「尋ねずに送る」にしても送らない
        """
        before = self.send_choices
        self.send_choices = dict(choices)
        with self._sends_lock:
            for kind in ASKED:
                if before.get(kind) != choices.get(kind):
                    self._session_sends.pop(kind, None)

    def answered(self, kind: Outbound) -> bool | None:
        """今その物を尋ねずに決められるか 送るなら真、送らないなら偽、尋ねるなら ``None``

        窓へ出す前に読み直す 先に積まれた問いの間に別の問いで「送らない」と答えていれば、
        アプリを閉じるまで尋ねない約束を守る
        """
        with self._sends_lock:
            answered = self._session_sends.get(kind)
        if answered is not None and not (answered and self.ask_each_call):
            return answered
        choice = self.send_choices.get(kind, SendChoice.ASK)
        if choice is SendChoice.ASK:
            return None
        return choice is SendChoice.ALLOW

    def answer_send(self, request: SendRequest, answer: SendAnswer) -> bool:
        """窓の答えを覚えてから、待っている AI のスレッドへ渡す 渡せたら真

        覚えるのと渡すのを同じ錠の中で行い、覚え終えてから放す 先に放すと、待っていた
        スレッドが前の答え（呼び出しごとに尋ねる設定へ変える前の「送る」など）を読んで、
        今「送らない」と答えた物を送りうる 渡せなかった（中断か時間切れで畳まれた）答えは
        覚えたのを元へ戻す
        """
        with self._sends_lock:
            before = {kind: self._session_sends.get(kind) for kind in request.kinds}
            self._note_locked(request, answer)
            if request.reply(answer):
                return True
            for kind, value in before.items():
                if value is None:
                    self._session_sends.pop(kind, None)
                else:
                    self._session_sends[kind] = value
            return False

    def note_send_answer(self, request: SendRequest, answer: SendAnswer) -> None:
        """画面が窓で受けた答えを、この場で「アプリを閉じるまで」の答えとして覚える

        覚えるのは待っている AI のスレッド（:meth:`_agree_to_send`）と同じ決まり 画面のスレッドでも
        先に覚えておくと、答えた直後にブリッジを取り替えても（外の AI の受け口を切る #559）、
        スレッドが覚える前の答えを取りこぼさない
        """
        with self._sends_lock:
            self._note_locked(request, answer)

    def _note_locked(self, request: SendRequest, answer: SendAnswer) -> None:
        """答えを「アプリを閉じるまで」の答えにする 錠を持って呼ぶ"""
        allowed = answer is not SendAnswer.DENY
        for kind in request.kinds:
            if not allowed:
                self._session_sends[kind] = False
            elif not self.ask_each_call:
                self._session_sends[kind] = True
            else:
                # 呼び出しごとに尋ねる設定では「送る」を覚えない 前に覚えた「送る」も消す
                # 残すと、次の呼び出しで尋ねずに送る（may_send が前の答えを先に読む）
                self._session_sends.pop(kind, None)

    def carry_send_answers(self, other: EditorBridge) -> None:
        """``other`` の確かめの窓の答え（アプリを閉じるまで）を受け継ぐ

        外の AI の受け口（#559）は、切るたびにブリッジを取り替える 答えを受け継がないと、
        アプリを閉じていないのに、入れ直しただけで同じ物をまた尋ねる（送らない答えも消える）
        """
        with other._sends_lock:
            answers = dict(other._session_sends)
        with self._sends_lock:
            self._session_sends.update(answers)

    def _agree_to_send(self, operation: Operation, arguments: dict[str, Any]) -> _Held | None:
        """道具の結果に入りうる物のうち、同意の要る物を確かめる 断られたら道具を動かさない

        素材の名前と場所は断られても動かす 結果の中を伏せ字にする（:meth:`_run`）
        確かめの窓には送る物の下見を出す（#425） 下見を結果から作る道具
        （:attr:`Operation.preview`）は、ここで先に動かして結果を保留する 送ると答えたら
        保留した結果を返し（:class:`_Held`）、断ったら捨てる 外へ出るのは答えた後だけ
        """
        pending = self._pending_sends(operation)
        # 尋ねない物の中に断った絵か文があれば、尋ねる前に断る 先に断らないと、名前と場所だけを
        # 尋ねる間に下見のための道具（文字の読み取りなど）を動かし、待たせた後で結局断る
        # （CodeRabbit の指摘 #450）
        self._refuse_unsent(operation, waiting=frozenset(pending))
        if not pending:
            return None
        preview = operation.preview
        if preview is None:
            # Operation の作りで弾いてある ここへ来たら、下見を出さずに尋ねるより止める
            raise ToolError(
                fill_later("{name} は送る物の下見を作れないので実行しません", name=operation.name)
            )
        held: _Held | None = None
        if preview.source is PreviewSource.RESULT:
            held = self._hold(operation, arguments, frozenset(pending))
            shown: object = held.shown
        else:
            # 引数の中の名前を伏せた後の形を見せるため、今の作品の名前を表に入れておく
            self.call(self._learn_names)
            shown = arguments
            reader = preview.reader
            if reader is not None:
                try:
                    shown = self.call(partial(reader, self._host, arguments))
                except ToolError:
                    # 読めない（字幕が無い・ID が違う）なら道具も同じ訳で断る 下見は引数で出す
                    shown = arguments
        samples = build_samples(
            pending,
            shown,
            preview,
            pairs=self._name_pairs(),
            name_keys=operation.name_keys,
        )
        source, deadline = self._origin()
        request = SendRequest(
            tool=operation.name,
            kinds=tuple(pending),
            samples=samples,
            each_call=self.ask_each_call,
            source=source,
            deadline=deadline,
            gone=self._gone(),
        )
        self._send_requests.put(request)
        if self._cancel.is_set():
            # 積んだ後に確かめる（:meth:`ask` と同じ） 積む前の中断を見落とすと 10 分待つ
            request.give_up(tr_later("中断されました"))
        unanswered = self._await_answer(
            request.done, SEND_TIMEOUT, tr_later("送ってよいかの返事がありませんでした")
        )
        if unanswered:
            request.give_up(unanswered)
        if request.answer is None:
            _grant(frozenset())
            # 答えていないので覚えない 次に送るときにまた尋ねる
            raise ToolError(
                fill_later(
                    "{label} 送っていません 推測で進めず、ここで作業を止めてください",
                    label=request.reason,
                )
            )
        allowed = request.answer is not SendAnswer.DENY
        # 下見のために立てた許しは、答えで置き換える 送らないと答えた物を、この呼び出しの
        # 残り（伏せ字にして動かし直す道）で送らないように
        _grant(frozenset(pending) if allowed else frozenset())
        if not self.screen_keeps_answers:
            # 画面が覚えるブリッジでは覚えない（答えた時に覚えてある） この呼び出しには
            # 上の許しが効く
            with self._sends_lock:
                for kind in pending:
                    if not allowed:
                        self._session_sends[kind] = False
                    elif not self.ask_each_call:
                        self._session_sends[kind] = True
        self._refuse_unsent(operation)
        # 名前と場所だけを断ったときは、保留した結果を捨てて伏せ字の道で動かし直す
        # 保留した結果は名前を伏せずに作ったので、そのまま返すと断った名前が外へ出る
        return held if allowed else None

    def _pending_sends(self, operation: Operation) -> list[Outbound]:
        """これから尋ねる物 設定で決めた物と、アプリを閉じるまで答えた物は尋ねない

        呼び出しごとに尋ねる設定（:attr:`ask_each_call`）では「送る」と答えた物も尋ね直す
        「送らない」と答えた物は、どちらの設定でもアプリを閉じるまで尋ねない（何度も断らせない）
        """
        pending: list[Outbound] = []
        for kind in operation.asked_kinds:
            choice = self.send_choices.get(kind, SendChoice.ASK)
            if choice is not SendChoice.ASK:
                continue
            with self._sends_lock:
                answered = self._session_sends.get(kind)
            if answered is False or (answered is True and not self.ask_each_call):
                continue
            pending.append(kind)
        return pending

    def _refuse_unsent(
        self, operation: Operation, waiting: frozenset[Outbound] = frozenset()
    ) -> None:
        """送ってよいと言われていない絵と文を返す道具を断る 名前と場所は伏せて通す

        ``waiting`` はこれから尋ねる物 答えを聞く前なので、まだ許していなくても断らない
        """
        refused = [
            kind
            for kind in operation.asked_kinds
            if kind is not Outbound.FILES and kind not in waiting and not self.may_send(kind)
        ]
        if refused:
            # 名前は入れ子の形でつなぐ 文字でつなぐと、英語の画面で名前だけ日本語に残る
            names = refused[-1].label
            for kind in reversed(refused[:-1]):
                names = fill_later("{label}・{more}", label=kind.label, more=names)
            raise ToolError(
                fill_later(
                    "ユーザーは「{label}」を外へ送ることを許していないので、{name} "
                    "は使えません この道具を使わずに進めるか、要るならユーザーに 表示 → "
                    "設定… の「AI へ送る物」で変えてもらうよう伝えてください "
                    "同じ道具を何度も呼ばないでください",
                    label=names,
                    name=operation.name,
                )
            )

    def _hold(
        self, operation: Operation, arguments: dict[str, Any], pending: frozenset[Outbound]
    ) -> _Held:
        """下見のために道具を先に動かし、結果を保留する（読み取りだけの道具 #425）

        尋ねている物を送ってよい扱いにして動かす 断る前提で動かすと、伏せ字や断りの結果に
        なり、送ると答えたときに見せた下見と送る物が食い違う 外へはまだ何も返さない
        道具が失敗したら、その訳の文を保留する 訳の文にも名前や本文が混ざりうる
        """
        _grant(pending, previewing=True)
        try:
            return _Held(value=self._execute(operation, arguments))
        except ToolError as error:
            return _Held(error=error)
        finally:
            _grant(pending)

    def _log_sent(self, operation: Operation, result: object) -> None:
        """AI へ返す結果に入った、同意の要る物の件数を記録に残す（#425）

        名前と場所を断った人の結果は伏せ字にしてあるので、名前と場所は数えない
        記録は引数から下見を作る道具でも、実際に返した結果から作る 引数は AI が書いた物で、
        外へ出るのは結果の方 引数で数えると、保存の道具が返す場所などが記録から抜ける
        """
        # 伏せて送る物（hidden）も、許してあれば伏せずに送るので数える
        kinds = [kind for kind in ASKED if kind in operation.sends and self.may_send(kind)]
        if not kinds:
            return
        keys = operation.preview.text_keys if operation.preview is not None else None
        samples = build_samples(
            kinds,
            result,
            Preview(PreviewSource.RESULT, keys) if keys is not None else from_result(),
            pairs=self._name_pairs(),
            name_keys=operation.name_keys,
        )
        self.send_log.add(operation.name, samples)

    def _name_pairs(self) -> list[tuple[str, str]]:
        """覚えた名前の表 どのスレッドからでも読める（画面のスレッドで足す物の写し）"""
        with self._names_lock:
            return secret_pairs(dict(self._known_names))

    def _run(self, operation: Operation, work: Callable[[], object]) -> object:
        """道具を動かし、外へ送ってよい形にして返す 編集画面のスレッドで呼ぶ

        名前と場所を送らないなら、結果とエラーの文の中を伏せ字にする 宣言していない
        道具の結果も伏せる 書き漏らしても外へは出ない
        字幕と文字を伏せて送る道具（:attr:`Operation.hidden` 取り消しと履歴）は、送ってよいと
        言われていなければ、結果の中の文字も伏せる
        """
        texts: list[str] | None = None
        hide_body = Outbound.TEXT in operation.hidden and not self.may_send(Outbound.TEXT)
        if hide_body:
            # 動かす前の文も表に入れる 取り消すと、取り消した操作が足した文は作品から消える
            texts = text_secrets(self._host.document.project)
        elif operation.labels and not self.may_send(Outbound.FILES):
            # 名前と場所だけを断った人 操作の名前の対象を形で伏せる（表は使わない）
            # 置いた後に消した素材の名前は今の作品に無く、表からは伏せられない
            texts = []
        try:
            result = self._guarded(operation, work)
        except ToolError as exc:
            if texts is None:
                raise
            words = texts

            def hide_words(text: str) -> str:
                return str(self._hide_text(text, words, hide_body, operation.labels))

            # 伏せた後も訳せる形を保つ 文字にすると人の画面で訳せない（PR #615 のレビュー）
            raise ToolError(_hidden_reason(exc, hide_words)) from None
        if texts is None:
            return result
        return self._hide_text(result, texts, hide_body, operation.labels)

    def _hide_text(self, value: object, before: list[str], body: bool, labels: bool) -> object:
        after = text_secrets(self._host.document.project) if body else []
        return hide_text(value, sorted({*before, *after}, key=len, reverse=True), labels=labels)

    def _guarded(self, operation: Operation, work: Callable[[], object]) -> object:
        """道具を動かし、名前と場所を送らないなら伏せる（:meth:`_run` の前半）"""
        # 動かす前の名前も覚える 道具が素材を消すと、動かした後の作品からは名前が拾えない
        self._learn_names()
        hide = not self.may_send(Outbound.FILES)
        # 欄の型で伏せる道具（get_clip など #391）が、結果を組む所で今の許しを引けるようにする
        # 立てずに動かすと、編集画面の中から直に呼んだ扱いになり、欄の値を全部載せる
        allowed = frozenset(kind for kind in Outbound if self.may_send(kind))
        try:
            with sending(allowed):
                result = work()
        except (ToolError, ValueError, KeyError) as exc:
            if not hide:
                raise
            # 型をそろえる 文面を伏せた後は、元の型で投げ直しても中身は同じ扱いになる
            # （サーバはどれも同じく AI へのエラーとして返す）
            secrets = self._file_secrets()
            raise ToolError(_hidden_reason(exc, lambda text: str(redact(text, secrets)))) from None
        if isinstance(result, ImageResult):
            if Outbound.FRAMES not in operation.sends:
                # 絵は伏せられない 宣言せずに絵を返す道具は、同意を取らずに送ることになる
                raise ToolError(
                    fill_later(
                        "{name} は絵を返すと書いていないので、送りません", name=operation.name
                    )
                )
            # 送る絵として数える（#344） 描けなかった・断った絵は送らないので数えない
            # 下見のために先に描いた絵は、送ると答えたときに数える（:meth:`_Held.release`）
            if not _current().previewing:
                self.usage.record_image()
            if hide:
                return ImageResult(
                    png=result.png, caption=str(redact(result.caption, self._file_secrets()))
                )
            return result
        return redact(result, self._file_secrets(), operation.name_keys) if hide else result

    def _learn_names(self) -> None:
        """今の作品と履歴に残った作品から、名前と場所を覚える 画面のスレッドで呼ぶ

        覚えた物はアプリを閉じるまで忘れない 履歴の上限で古い段が落ちたり、別の作品を
        開いて履歴が消えたりしても、字幕起こしの記録や AI の会話の中には前の名前が残る
        名前と場所を許している人にも覚えておく 後から断ったときに、前の名前も伏せられるように
        """
        host = self._host
        document = host.document
        learned = file_secrets(
            (document.project, *document.past_projects),
            project_path=host.project_path,
            export_folder=host.export_folder,
            media=document.seen_media,
            names=document.seen_project_names,
            remembered=host.remembered_names(),
        )
        with self._names_lock:
            for secret, mark in learned.items():
                self._known_names.setdefault(secret, mark)

    def _file_secrets(self) -> list[tuple[str, str]]:
        self._learn_names()
        return self._name_pairs()

    def take_send_request(self) -> SendRequest | None:
        """送ってよいかの確かめが 1 件あれば取り出す 無ければ ``None`` 画面のスレッドから呼ぶ"""
        try:
            request = self._send_requests.get_nowait()
        except queue.Empty:
            return None
        self._sending = request
        return request

    def _agree_first(self, tool: str, spec: QuestionSpec) -> None:
        """動かす前の問い（:attr:`Operation.asks_first`）を尋ね、最初の選択肢でなければ断る

        書いた答えも断りの文に添える 「この 2 本だけは解いてよい」などの訳を AI が読めないと、
        同じ頼み方で何度も尋ねることになる
        """
        answer = self.ask(spec, gate=tool)
        selected = answer.get("selected")
        if isinstance(selected, list) and spec.choices[0].label in selected:
            return
        written = answer.get("free_text")
        # 答えの本文は本人の文なので {answer} で埋めて訳さない 添える説明は文ごと分けて訳す
        if written:
            raise ToolError(
                fill_later(
                    "ユーザーが「{label_text}」を選ばなかったので、動かしていません"
                    "（ユーザーの答え: {answer}） "
                    "この操作をせずに進めるか、どうするかをユーザーに確かめてください",
                    label_text=spec.choices[0].label,
                    answer=written,
                )
            )
        raise ToolError(
            fill_later(
                "ユーザーが「{label_text}」を選ばなかったので、動かしていません "
                "この操作をせずに進めるか、どうするかをユーザーに確かめてください",
                label_text=spec.choices[0].label,
            )
        )

    def _approved(self, operation: Operation, arguments: dict[str, Any]) -> bool:
        """確かめずに通すのは、自動の承認・この指示の間は許す・以降も許す、のどれかのときだけ

        それ以外は画面の確かめを待つ 待つ間は AI のスレッドが止まるので、画面のスレッドでは呼ばない
        """
        if self.auto_approve or self._turn_allowed or operation.name in self._always:
            return True

        approval = Approval(
            tool=operation.name,
            summary=describe_call(operation, arguments),
            arguments=arguments,
        )
        return self._wait_for(approval)

    def _wait_for(self, approval: Approval) -> bool:
        """確かめを画面へ積み、返事を待つ"""
        self._approvals.put(approval)
        if self._cancel.is_set():
            # 積んだ後に確かめる（:meth:`ask` と同じ） 積む前の中断を見落とすと 10 分待つ
            approval.deny("中断されました")
        unanswered = self._await_answer(
            approval.done, APPROVAL_TIMEOUT, "確認の返事がありませんでした"
        )
        if unanswered:
            approval.deny(unanswered)
        return approval.allowed

    def _await_answer(self, done: threading.Event, seconds: float, unanswered: str) -> str:
        """人の返事（許可・送ってよいか）を待つ 返事が来たら空、来なければ畳む訳を返す

        外の AI のブリッジ（#560 :class:`~sashimono.ai.remote.ExternalBridge`）は、相手が切れた
        ときと、外の AI の時間切れより前の締め切りで畳むよう置き換える
        """
        return "" if done.wait(seconds) else unanswered

    def _origin(self) -> tuple[str, float | None]:
        """確かめの窓に書く出し所と締め切り アプリの中の AI は空と無し（今までの文面のまま）"""
        return "", None

    def _gone(self) -> threading.Event | None:
        """頼んだ相手が切れたら立つ合図 アプリの中の AI には無い（外の AI のブリッジが置き換える）

        立っていれば、窓の答えを受けない
        """
        return None

    def ask(self, spec: QuestionSpec, *, gate: str = "") -> dict[str, object]:
        """画面に質問を出し、答えを待つ 答えなければ失敗にする

        失敗で返すのは、返事が無いのに推測で進めさせないため 答えの代わりに空の
        結果を返すと、AI は「どれでもよい」と読んで、聞いた意味が無くなる
        """
        question = Question(spec, gate=gate)
        self._questions.put(question)
        if self._cancel.is_set():
            # 積んだ後に確かめる 積む前に確かめると、確かめてから積むまでの間に中断された
            # とき、中断の側は積む前のキューを畳み終えていて、誰も畳まずに 10 分待つ
            question.give_up(tr_later("中断されました"))
        if not question.done.wait(QUESTION_TIMEOUT):
            minutes = round(QUESTION_TIMEOUT / 60)
            question.give_up(
                fill_later(
                    "質問への返事がありませんでした（{minutes} 分待ちました）"
                    " 推測で進めず、ここで作業を止めて、返事が無かったことを伝えてください",
                    minutes=minutes,
                )
            )
        if not question.answered:
            raise ToolError(question.reason)
        return question.answer()

    def cancel(self) -> None:
        """走っているツールを諦めさせる 中断ボタンから呼ぶ"""
        self._cancel.set()
        # 待っている承認は拒否として畳む 放っておくと AI スレッドが
        # 10 分間止まったままになる UI がすでに取り出して画面に出している分も
        # 対象にする 取り出した時点で手が届かなくなると、中断が効かない
        outstanding = self._outstanding
        if outstanding is not None and not outstanding.done.is_set():
            outstanding.deny("中断されました")
        self._outstanding = None
        while True:
            try:
                self._approvals.get_nowait().deny("中断されました")
            except queue.Empty:
                break
        # 質問も同じ 畳まないと、中断したのに AI のスレッドが返事を 10 分待ち続ける
        asked = self._asked
        if asked is not None:
            asked.give_up(tr_later("中断されました"))
        self._asked = None
        while True:
            try:
                self._questions.get_nowait().give_up(tr_later("中断されました"))
            except queue.Empty:
                break
        # 送ってよいかの確かめも同じ 畳まないと、AI のスレッドが返事を 10 分待ち続ける
        sending = self._sending
        if sending is not None:
            sending.give_up(tr_later("中断されました"))
        self._sending = None
        while True:
            try:
                self._send_requests.get_nowait().give_up(tr_later("中断されました"))
            except queue.Empty:
                break
        # 上限の「続けますか」も同じ 畳まないと、AI のスレッドが返事を 10 分待ち続ける
        asking = self._budget_asking
        if asking is not None:
            asking.give_up(tr_later("中断されました"))
        self._budget_asking = None
        while True:
            try:
                self._budget_requests.get_nowait().give_up(tr_later("中断されました"))
            except queue.Empty:
                break

    def resume(self) -> None:
        self._cancel.clear()

    # --- UI スレッドから ---

    def pump(self) -> None:
        """溜まった仕事を実行する タイマーから定期的に呼ぶ"""
        while True:
            try:
                item = self._work.get_nowait()
            except queue.Empty:
                return
            if self._cancel.is_set():
                # 積んだ時は中断の前でも、拾う時に中断されていれば動かさない 動かすと、
                # 描きかけの続き（最後の 1 コマと PNG）が中断の後に描き上がり、AI へ返る
                item.error = ToolError("中断されました")
                item.done.set()
                continue
            if not item.claim():
                # 待つ側が時間切れで諦めた仕事 動かさない
                continue
            try:
                item.result = item.run()
            except (ToolError, ValueError, KeyError, OSError, RuntimeError) as exc:
                item.error = exc
            finally:
                item.done.set()
            if isinstance(item.result, Continue):
                # 続きのある道具は、ここで一度タイマーへ返す 続きを同じ回で拾うと、
                # 全部を描き終えるまで画面が描き直されず、分けた意味が無くなる
                return

    def take_approval(self) -> Approval | None:
        """確認待ちが 1 件あれば取り出す 無ければ ``None``"""
        try:
            approval = self._approvals.get_nowait()
        except queue.Empty:
            return None
        self._outstanding = approval
        return approval

    def take_question(self) -> Question | None:
        """返事待ちの質問が 1 件あれば取り出す 無ければ ``None``"""
        try:
            question = self._questions.get_nowait()
        except queue.Empty:
            return None
        self._asked = question
        return question

    def allow_always(self, tool: str) -> None:
        """このツールは以降ずっと許可する この会話の間だけ有効

        取り消せない操作は覚えない 覚えると、1 度許した上書き保存が、次から黙って走る
        """
        operation = find_operation(tool)
        if operation is not None and operation.irreversible:
            return
        self._always.add(tool)

    def forget_always(self) -> None:
        self._always.clear()
        self._turn_allowed = False

    def allow_turn(self) -> None:
        """今の指示が終わるまで、取り消せる編集を確かめずに通す（#414）

        取り消せない操作・外へ送る物・グループを解く前の問いは、これまでどおり尋ねる
        """
        self._turn_allowed = True


def _hidden_reason(error: BaseException, hide: Callable[[str], str]) -> str:
    """断りの理由の名前と場所を伏せる 伏せた後も、訳せる形（Filled）をできるだけ保つ

    形の値を 1 つずつ伏せて組み直し、文全体を伏せた物と同じになれば形のまま返す 値の外
    （形の文の中）に名前が混ざっていれば、伏せた文字だけを返す 伏せる前の値を形に残すと、
    人の画面へ出す訳から伏せた名前が戻る（PR #615 のレビュー）
    ``hide`` は文字を伏せる手（名前と場所の表で伏せる・字幕の文を伏せる）
    """
    reason = reason_of(error)
    hidden = hide(str(error))
    if hidden == str(error):
        return reason
    again = _hidden_form(reason, hide)
    return again if isinstance(again, str) and str(again) == hidden else hidden


def _hidden_form(value: object, hide: Callable[[str], str]) -> object:
    """``value`` の名前と場所を伏せる 入れ子の Filled は形のまま 1 つずつ伏せて組み直す

    中の Filled を文字にすると、外の形は訳せても中の文（変わった理由など）が日本語に残る
    組み直せない形は文字のまま伏せる（呼ぶ側が文全体と照らして、合わなければ文字で返す）
    """
    if isinstance(value, Filled):
        values = {name: _hidden_form(inner, hide) for name, inner in value.values.items()}
        try:
            return Filled(value.template, values)
        except (KeyError, IndexError, ValueError, TypeError):
            return hide(str(value))
    if isinstance(value, str | Path):
        return hide(str(value))
    return value


def _stop_message(overrun: Overrun) -> str:
    """上限で止めたときに AI へ返す文 まとめて終えるよう頼む（道具を呼び直させない）"""
    return fill_later(
        "{label} ユーザーが設定した上限なので、ここで作業を止めます"
        " これ以上道具を使わず、ここまでにしたことと残っていることを短く伝えて終えてください"
        "（続けるかはユーザーが決めます 上限は 表示 → 設定… の「AI の上限」で変えられます）",
        label=overrun.text(),
    )


def describe_call(operation: Operation, arguments: dict[str, Any]) -> str:
    """確認ダイアログに出す 1 行

    ツール名だけでは何が起きるか分からない 引数まで見せて、押す前に判断できる
    ようにする
    """
    if not arguments:
        return operation.description
    parts = []
    for name, value in arguments.items():
        text = str(value)
        if len(text) > 40:
            text = text[:39] + "…"
        parts.append(f"{name}={text}")
    return f"{operation.description}\n{', '.join(parts)}"
