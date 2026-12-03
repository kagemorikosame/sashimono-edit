"""同じ PC の中のプログラムから編集を扱う HTTP の API（#507）

AI 以外のプログラム（自作の道具・ほかの言語・Node.js や TypeScript）からも、起動中のアプリの
作品を読み、取り消せる編集を行えるようにする 名前付きパイプの JSON-RPC（#559）だけでは、
HTTP しか話せない道具から呼べない

層は 3 つに分ける

- :mod:`~sashimono.http_api.service` 呼び出しとジョブの帳面 FastAPI を読まない
  操作は契約（:mod:`sashimono.ai.contract`）の名前で呼び、承認と取り消しはブリッジに任せる
- :mod:`~sashimono.http_api.app` FastAPI の受け口 要求を読み、守り（合言葉・Host・Origin・
  127.0.0.1）を通し、:class:`~sashimono.ai.contract.Reply` を状態の番号へ直すだけ
  編集の処理は書かない（MCP・CLI・HTTP で同じ操作を使い回す）
- :mod:`~sashimono.http_api.server` uvicorn を Qt の UI スレッドと別のスレッドで動かす

FastAPI と uvicorn は受け口を開くときに初めて読む 設定が切（既定）の人の起動を重くしない
"""

from __future__ import annotations

import secrets

__all__ = ["new_api_token"]


def new_api_token() -> str:
    """新しい合言葉 推し量れない乱数（32 バイト）を URL に使える文字で書く

    見出し（``Authorization``）にそのまま入るよう、空白や記号の無い形にする
    """
    return secrets.token_urlsafe(32)
