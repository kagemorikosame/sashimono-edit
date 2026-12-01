"""外の AI の接続の帳面（#561）を、試験で尋ねずに通す形

接続を許すかの窓は、確かめる試験（``tests/ai/test_remote_clients.py`` と
``tests/ui/test_external_access.py``）だけが出す ほかの外の AI の試験は、読み取りと編集の道を
見るので、どの接続も「この接続の間だけ」と許した形にする
"""

from __future__ import annotations

import threading

from sashimono.ai.remote_clients import ClientBook, ConnectAnswer, Refusal, Session
from sashimono.external import pipe

__all__ = ["AllowingBook", "session_token"]


def session_token(name: str, client: dict[str, object] | None = None) -> str:
    """パイプへ直に名乗り、接続の札を受け取る 札の無い道具の呼び出しはアプリが断る

    ``attach`` は張らない（試験はその 1 通だけを見る） 帳面は ``attach`` が来ない接続も、
    ``hello`` から 60 秒は持っている
    """
    answer = pipe.request({"method": "hello", "params": {"client": client or {}}}, name=name)
    token = answer["result"]["session"]
    assert isinstance(token, str)
    return token


class AllowingBook(ClientBook):
    """尋ねずに「この接続の間だけ」と許す帳面 札と ``attach`` の道は本物のまま"""

    def _ask(
        self, session: Session, gone: threading.Event | None, deadline: float
    ) -> ConnectAnswer | Refusal:
        del session, gone, deadline
        return ConnectAnswer.ONCE
