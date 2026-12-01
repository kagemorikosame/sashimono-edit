"""外の AI の接続の帳面（#561 :mod:`sashimono.ai.remote_clients`）と MCP の道具の印"""

from __future__ import annotations

import threading
import time

from sashimono.ai.operations import REGISTRY
from sashimono.ai.remote import (
    ADDITIVE_EDITS,
    EDITS,
    EXPOSED,
    IDEMPOTENT_EDITS,
    tool_annotations,
)
from sashimono.ai.remote_clients import (
    ClientBook,
    ConnectAnswer,
    ConnectRequest,
    Refusal,
    Session,
)


def _session(book: ClientBook, name: str = "codex") -> Session:
    session = book.hello({"name": name, "version": "1", "pid": 7})
    assert isinstance(session, Session)
    return session


def test_an_unknown_token_is_turned_back_to_say_hello_again() -> None:
    """札の無い呼び出しを通すと、許しを飛ばして読める 断り方を分けないと、子が名乗り直せない"""
    book = ClientBook()
    for token in (None, "", "偽の札", 3):
        refusal = book.admit(token, threading.Event(), time.monotonic() + 5)
        assert isinstance(refusal, Refusal)
        assert refusal.kind == "session"


def test_an_unanswered_question_refuses_in_time_and_asks_again() -> None:
    """待ち切れずに外の AI の時間切れを越えると、答えた許しがどこにも届かない
    時間切れを断ったのと同じにすると、席を外していた人の外の AI が二度と使えない
    """
    book = ClientBook()
    session = _session(book)
    refusal = book.admit(session.token, threading.Event(), time.monotonic() + 0.2)
    assert isinstance(refusal, Refusal)
    assert refusal.kind == "unanswered"
    assert not session.denied
    first = book.take_request()
    assert first is not None and first.done.is_set()
    # 次の呼び出しでもう 1 度尋ねる
    threading.Timer(0.05, lambda: _answer(book, ConnectAnswer.ONCE)).start()
    assert book.admit(session.token, threading.Event(), time.monotonic() + 30) is None


def _answer(book: ClientBook, answer: ConnectAnswer) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        request = book.take_request()
        if request is not None:
            request.allow(answer)
            return
        time.sleep(0.01)


def test_a_hung_up_caller_folds_the_question() -> None:
    """切れた後も窓が残ると、外の AI が居ないのに許しを覚えられる"""
    book = ClientBook()
    session = _session(book)
    gone = threading.Event()
    gone.set()
    refusal = book.admit(session.token, gone, time.monotonic() + 30)
    assert isinstance(refusal, Refusal)
    request = book.take_request()
    assert request is not None and request.done.is_set()
    assert request.allow(ConnectAnswer.ALWAYS) is False
    assert book.remembered == ()


def test_calls_side_by_side_share_one_question() -> None:
    """並べて呼んだ道具ごとに窓を出すと、同じ接続に何度も答えさせる"""
    book = ClientBook()
    session = _session(book)
    results: list[Refusal | None] = []

    def call() -> None:
        results.append(book.admit(session.token, threading.Event(), time.monotonic() + 30))

    threads = [threading.Thread(target=call) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)
    request = book.take_request()
    assert request is not None
    assert book.take_request() is None
    request.allow(ConnectAnswer.ONCE)
    for thread in threads:
        thread.join(30)
    assert results == [None, None, None]


def test_too_many_connections_are_turned_away() -> None:
    """際限なく受けると、開けたままの 1 本でパイプの受け口が埋まり、道具の呼び出しが通らない"""
    book = ClientBook(max_sessions=2)
    _session(book)
    _session(book)
    refused = book.hello({"name": "third"})
    assert isinstance(refused, Refusal)
    assert refused.kind == "busy"


def test_names_cannot_break_the_window_or_the_undo_label() -> None:
    """名乗りの改行や括弧をそのまま出すと、窓の文や取り消しの名前の出し所を偽れる"""
    book = ClientBook()
    session = _session(book, "codex\n〔外の AI 本人〕（")
    # 改行は制御の文字として落ちる（空白にもしない）
    assert session.name == "codex外の AI 本人"


def test_reading_tools_are_marked_read_only_and_edits_are_not() -> None:
    """読み取りに readOnlyHint を付け忘れると、Codex は作品を読むだけの道具も確かめに回し、
    codex exec では断る（#560） 編集に付けると、外の AI が確かめずに作品を変える
    閉じた世界の印（openWorldHint 偽）が無いと、ネットに触れる道具として扱われる
    """
    specs = REGISTRY.specs(EXPOSED)
    for spec in specs:
        hints = tool_annotations(spec)
        assert hints["readOnlyHint"] is (not spec.writes), spec.name
        assert hints["openWorldHint"] is False
        if not spec.writes:
            assert hints["destructiveHint"] is False
    names = {spec.name for spec in specs}
    # 印の名前の並びが、出している編集から外れたら気付く（名前を変えたのに並びが古いまま）
    assert ADDITIVE_EDITS <= EDITS <= names
    assert IDEMPOTENT_EDITS <= EDITS
    deleting = {"delete_clip", "delete_clips", "cut_range", "remove_track", "set_param"}
    for spec in specs:
        if spec.name in deleting:
            assert tool_annotations(spec)["destructiveHint"] is True


class _AnsweringBook(ClientBook):
    """窓の代わりに決めた答えを返す帳面 答える間に起きることを ``during`` で真似る"""

    def __init__(self, answer: ConnectAnswer, during: object = None, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]  # 試験の帳面に設定をそのまま渡す
        self.answer = answer
        self.during = during

    def _ask(
        self, session: Session, gone: threading.Event | None, deadline: float
    ) -> ConnectAnswer | Refusal:
        if callable(self.during):
            self.during()
        return self.answer


def test_a_connection_cut_while_answering_is_not_remembered() -> None:
    """切った接続の「次からも」を覚えると、切った後の処理が次の接続を黙って通す記録を作る
    （PR #568 の CodeRabbit の指摘）
    """
    book = _AnsweringBook(ConnectAnswer.ALWAYS)
    book.during = book.end_all
    session = _session(book)
    refusal = book.admit(session.token, threading.Event(), time.monotonic() + 5)
    assert isinstance(refusal, Refusal)
    assert refusal.kind == "session"
    assert book.remembered == ()
    assert book.take_remembered() == []


def test_an_answer_already_given_is_shared_and_not_asked_again() -> None:
    """答えた直後に並べて来た呼び出しへ問いを作り直すと、許したばかりの接続にもう 1 度尋ね、
    断るとその接続が拒んだ状態になる（PR #568 の CodeRabbit の指摘）
    """
    book = ClientBook()
    session = _session(book)
    answered = ConnectRequest(session.name, session.version, session.pid, time.monotonic() + 5)
    answered.allow(ConnectAnswer.ONCE)
    session.asking = answered
    assert book.admit(session.token, threading.Event(), time.monotonic() + 5) is None
    assert book.take_request() is None
    assert session.permission is ConnectAnswer.ONCE


def test_remembering_stops_at_the_limit_the_settings_can_keep() -> None:
    """設定が読み込む数を越えて覚えると、次の起動で許したはずの名乗りを黙って忘れる
    越えた分はこの接続の間だけ許し、そう知らせる（PR #568 の CodeRabbit の指摘）
    """
    book = _AnsweringBook(
        ConnectAnswer.ALWAYS, remembered=[("old", "2026-11-30T00:00:00")], remember_limit=1
    )
    session = _session(book, "new")
    assert book.admit(session.token, threading.Event(), time.monotonic() + 5) is None
    assert session.permission is ConnectAnswer.ONCE
    assert book.remembered == (("old", "2026-11-30T00:00:00"),)
    assert book.take_remembered() == []
    (note,) = book.take_notes()
    assert "上限" in note


def test_cutting_a_connection_stops_only_its_admitted_calls() -> None:
    """取り消した接続の、通した後の呼び出しに知らせないと、待っている編集が取り消した後に動く
    ほかの接続の呼び出しまで止めると、取り消していない外の AI の頼みが失敗する（PR #568）
    """
    book = ClientBook(remembered=[("codex", "t"), ("claude", "t")])
    first = _session(book, "codex")
    second = _session(book, "claude")
    first_call = threading.Event()
    second_call = threading.Event()
    assert book.admit(first.token, first_call, time.monotonic() + 5) is None
    assert book.admit(second.token, second_call, time.monotonic() + 5) is None
    book.set_remembered([("claude", "t")])
    assert first_call.is_set()
    assert not second_call.is_set()


def test_a_name_not_yet_written_to_the_settings_is_not_revoked() -> None:
    """「次からも」と許して画面が設定へ書く前に設定の窓の OK が来ると、その名乗りを取り消しと
    読んで忘れ、繋がっている接続も切る（PR #568 の 2 回目の指摘）
    """
    book = _AnsweringBook(ConnectAnswer.ALWAYS)
    session = _session(book, "codex")
    call = threading.Event()
    assert book.admit(session.token, call, time.monotonic() + 5) is None
    book.set_remembered([])
    assert not call.is_set()
    assert dict(book.remembered) == {"codex": session.started}
    assert book.take_remembered() == [("codex", session.started)]
