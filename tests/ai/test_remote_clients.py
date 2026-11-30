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
from sashimono.ai.remote_clients import ClientBook, ConnectAnswer, Refusal, Session


def _session(book: ClientBook, name: str = "codex") -> Session:
    session = book.hello({"name": name, "version": "1", "pid": 7})
    assert isinstance(session, Session)
    return session


def test_an_unknown_token_is_turned_back_to_say_hello_again() -> None:
    """札の無い呼び出しを通すと、許しを飛ばして読める 断り方を分けないと、子が名乗り直せない"""
    book = ClientBook()
    for token in (None, "", "偽の札", 3):
        refusal = book.admit(token, None, time.monotonic() + 5)
        assert isinstance(refusal, Refusal)
        assert refusal.kind == "session"


def test_an_unanswered_question_refuses_in_time_and_asks_again() -> None:
    """待ち切れずに外の AI の時間切れを越えると、答えた許しがどこにも届かない
    時間切れを断ったのと同じにすると、席を外していた人の外の AI が二度と使えない
    """
    book = ClientBook()
    session = _session(book)
    refusal = book.admit(session.token, None, time.monotonic() + 0.2)
    assert isinstance(refusal, Refusal)
    assert refusal.kind == "unanswered"
    assert not session.denied
    first = book.take_request()
    assert first is not None and first.done.is_set()
    # 次の呼び出しでもう 1 度尋ねる
    threading.Timer(0.05, lambda: _answer(book, ConnectAnswer.ONCE)).start()
    assert book.admit(session.token, None, time.monotonic() + 30) is None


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
        results.append(book.admit(session.token, None, time.monotonic() + 30))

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
