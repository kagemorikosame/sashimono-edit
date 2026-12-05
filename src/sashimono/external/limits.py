"""受け口が受ける 1 通の大きさの上限と、外の AI からの頼みを待つ長さ

アプリの中の MCP（:mod:`sashimono.ai.server`）と外の受け口（#559）で同じ値を使う
外の受け口の ``--mcp`` の子は :mod:`sashimono.ai` を読まない（読むと Qt まで読む）ので、
上限の元の値はここに置き、:mod:`sashimono.ai.sheet` と :mod:`sashimono.ai.server` が
ここから読む 別々に書くと、絵の上限を変えたときに片方だけが古い上限で断る
"""

from __future__ import annotations

__all__ = [
    "DEFAULT_WAIT_SECONDS",
    "HTTP_API_DEFAULT_PORT",
    "HTTP_API_PORT_RANGE",
    "MAX_MESSAGE_BYTES",
    "MAX_SHEET_EDGE",
    "WAIT_CHOICES",
]

#: 外の AI からの頼みを待つ長さの選べる値（秒 設定「外の AI の頼みを待つ長さ」 #560）
#: 許可の窓・送ってよいかの窓・アプリの中の AI の作業の終わりを待つ分の合計に効く
#: Codex の道具の待ちは既定で約 60 秒 それより長く待つと、窓に答える前に外の AI が諦め、
#: 答えた結果がどこにも届かない 長くするときは外の AI の待ち（Codex の tool_timeout_sec）も伸ばす
#: 設定（:mod:`sashimono.ui.workspace`）も読むので、Qt と AI の部品を読まないここに置く
WAIT_CHOICES = (30, 45, 90, 180, 600)
#: 既定は Codex の既定の待ちに収まる長さ 知らない人の所で、窓に答えたのに外の AI へ届かない
#: （外の AI は失敗と思って頼み直す）ことが起きないように
DEFAULT_WAIT_SECONDS = 45

#: 道具が返す 1 枚の絵の長い辺の上限（画素） 理由は :mod:`sashimono.ai.sheet` の説明
MAX_SHEET_EDGE = 1568

#: 道具が返す 1 枚の絵の、縮まらないときの大きさ 長い辺の上限の正方形を RGBA のまま持つ形
_LARGEST_IMAGE_BYTES = MAX_SHEET_EDGE * MAX_SHEET_EDGE * 4
#: Claude Code から届く 1 通の上限（SDK の ``max_buffer_size``）
#: 既定の 1 MiB では編集の途中で会話が落ちた Claude Code は道具の結果と ``tool_use_result`` に
#: 同じ絵の base64 を書くので、絵が 2 回入り、PNG が 39 万バイトを超えるだけで既定を越える
#: 絵の base64（4/3 倍）2 回分に、説明の文と JSON の分として 1 MiB を足す 絵を描く道具は
#: どれも長い辺を :data:`MAX_SHEET_EDGE` までに収める 1 指示の絵の枚数（既定 30）は掛けない
#: 道具の結果は 1 つずつ別の 1 通で届く（通しの確かめの記録で、並べて呼んだ道具も別の通だった）
#: 上限は読むときの見張りで、前もって確保する量ではない 大きくしてもふだんの記憶は増えないが、
#: 受けた 1 通は読み終えるまで持つ（標準入力の 1 行・パイプの中身） 上げると、それまで断っていた
#: 大きな 1 通を持つことになり、受けている間に使う記憶の最大は増える
#: 外の受け口（#559）も、標準入出力の 1 行と名前付きパイプの 1 通をこれで断る 結果の 1 通には
#: 絵が 1 回しか入らないので、収まる
MAX_MESSAGE_BYTES = (_LARGEST_IMAGE_BYTES * 4 // 3 + 4) * 2 + 1024 * 1024

#: HTTP の API（#507）の既定のポート
#: よく使われる開発用のポート（3000・5000・8000・8080 など）を避けた
#: 設定（:mod:`sashimono.ui.workspace`）も読むので、FastAPI と AI の部品を読まないここに置く
HTTP_API_DEFAULT_PORT = 47823
#: 設定で選べるポートの範囲 1024 より下は Windows では開けても、ほかの決まったサービスとぶつかる
HTTP_API_PORT_RANGE = (1024, 65535)
