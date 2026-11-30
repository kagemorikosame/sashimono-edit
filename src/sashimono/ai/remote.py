"""外の AI（``--mcp`` の子）からの問いに答える、アプリの側の受け口（#559）

名前付きパイプ（:mod:`sashimono.external.pipe`）で届いた 1 通を、契約
（:mod:`sashimono.ai.contract`）の名前で呼ぶ 操作を動かすのはブリッジ
（:meth:`~sashimono.ai.bridge.EditorBridge.invoke`）で、
アプリの中の AI と同じく編集画面のスレッドで順に動く ここで操作を直に呼ばない 呼ぶと
送る前の同意（#342）と画面のスレッドの順番を飛ばす

出すのは作品を読むだけの 12 個（:data:`~sashimono.ai.operations.QUIET_READS` #504 の 1 段目）
区分が読み取りでも、人と分け合う物（コピーの置き場・選択・再生位置・計画）を書き換える操作
（``copy_clips``・``select_clips``・``seek`` など）と人に尋ねる操作は出さない 外の AI が人の
作業中の置き場や選択を黙って変えないように（#562） 出さない操作は一覧に載せず、名前を
知っていても知らない名前と同じ文で断る（:meth:`Registry.call`）

結果の形はアプリの中の MCP と同じ物を使う（:func:`~sashimono.ai.server.result_content`）
受け口ごとに作ると、絵の渡し方や長すぎる結果の断り方が食い違う
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sashimono import __version__
from sashimono.ai.contract import Invoke, Operation, OperationSpec, Registry, Status, allowing
from sashimono.ai.operations import QUIET_READS, REGISTRY
from sashimono.ai.server import result_content
from sashimono.external.pipe import (
    PipeError,
    PipeServer,
    reply_error,
    reply_ok,
    supported,
)

__all__ = ["EXPOSED", "EXTERNAL_SOURCE", "RemoteAccess", "RemoteService", "mcp_tool"]

#: アプリの名前 ``hello`` の答えに入れる（外の AI の記録で、どのアプリに繋がったかが分かる）
APP_NAME = "Sashimono Edit"
#: 送ってよいかの窓に出す、外の AI の名乗り 繋いだ AI の名前は受け口まで届かないので、繋ぎ方で言う
EXTERNAL_SOURCE = "MCP で繋いだ AI"
#: 外の AI に出す操作 一覧と名前での呼び出しの両方をこれで絞る（片方だけだと、一覧に無い
#: 操作を名前で呼べる）
EXPOSED = allowing(QUIET_READS)


def mcp_tool(spec: OperationSpec) -> dict[str, Any]:
    """MCP の ``tools/list`` の 1 本 スキーマは書き換えずに渡す（契約の約束）"""
    return {
        "name": spec.name,
        "description": spec.description,
        "inputSchema": spec.input_schema,
        # 読み取りだけの道具に印を付ける 外の AI は印を見て、許可を尋ねずに使える
        "annotations": {"readOnlyHint": not spec.writes},
    }


class RemoteService:
    """1 通の要求に答える パイプのスレッドから呼ばれる（編集画面のスレッドではない）"""

    def __init__(
        self,
        invoke: Invoke,
        *,
        registry: Registry = REGISTRY,
        exposed: Callable[[Operation], bool] = EXPOSED,
    ) -> None:
        self._invoke = invoke
        self._registry = registry
        self._exposed = exposed

    def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "hello":
            return reply_ok({"app": APP_NAME, "version": __version__})
        if method == "tools/list":
            return reply_ok(
                {"tools": [mcp_tool(spec) for spec in self._registry.specs(self._exposed)]}
            )
        if method == "tools/call":
            return self._call(params)
        return reply_error("method", f"知らない問いです: {method}")

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            return reply_error("invalid", "道具の name を文字で送ってください")
        reply = self._registry.call(name, params.get("arguments", {}), self._invoke, self._exposed)
        if reply.status is Status.UNKNOWN:
            return reply_error("unknown", reply.message)
        if not reply.ok:
            # 断りの文は直し方を書いてある AI がそれを読んで呼び直せるよう、道具の失敗として返す
            return reply_ok(
                {
                    "content": [{"type": "text", "text": reply.message}],
                    "isError": True,
                    "status": str(reply.status),
                }
            )
        content = result_content(reply.value)
        return reply_ok(
            {
                "content": content["content"],
                "isError": bool(content.get("is_error")),
                "status": str(reply.status),
            }
        )


class RemoteAccess:
    """設定「外の AI からの接続を受け付ける」の入切に合わせて、パイプを開け閉めする

    切のときはパイプを作らない（名前も見えない） 外の AI からは、アプリが起動していないのと
    同じに見える
    """

    def __init__(
        self,
        handle: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        name: str | None = None,
    ) -> None:
        self._handle = handle
        self._name = name
        self._server: PipeServer | None = None
        #: 設定で入れているか（開けたかどうかに依らない）
        self._wanted = False

    @property
    def listening(self) -> bool:
        server = self._server
        return server is not None and server.running

    def set_handle(self, handle: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """次に開くときから使う答え方 開いている間に受けた接続は、受けた時の物で答える"""
        self._handle = handle

    @property
    def waiting_to_open(self) -> bool:
        """入れたのに、前の接続が残っていて開けずにいる 画面が時々 :meth:`retry` を呼ぶ"""
        return self._wanted and not self.listening

    def retry(self) -> bool:
        """開けずにいた受け口をもう 1 度開いてみる 開けたら真"""
        return self._wanted and not self.set_enabled(True)

    def set_enabled(self, enabled: bool) -> str:
        """入切を当てる 開けなかったときは訳の文を返す（開けたか切ったなら空）

        開けなかったときも入れたことは覚え、:attr:`waiting_to_open` を立てる 前の接続が終われば
        :meth:`retry` で開ける 覚えないと、設定は入なのに受け口が無いまま残る
        """
        self._wanted = enabled
        if not enabled:
            self.close()
            return ""
        if self.listening:
            return ""
        if self._server is not None and self._server.stopping:
            # 前の受け口がまだ閉じ終えていない 開けたとは返さない（次に設定を当てたときにまた試す）
            return "前の受け口を閉じている途中です 少し待ってから設定を入れ直してください"
        if not supported():
            return "外の AI からの接続は、今は Windows だけで使えます"
        try:
            # 受け口は作り直さず使い回す 前に切った時の接続が残っていれば、それが終わるまで
            # 開かずに訳を返す（別の物にすると、残った接続を見分けられない）
            if self._server is None:
                self._server = PipeServer(self._handle, name=self._name)
            self._server.start(self._handle)
        except PipeError as exc:
            return str(exc)
        return ""

    def close(self) -> None:
        """受け付けをやめる 画面のスレッドから呼ぶので、答えを作っている接続は待たない"""
        if self._server is not None:
            self._server.stop()
