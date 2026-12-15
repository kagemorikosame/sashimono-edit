"""外の AI（Claude Code・Codex）に貼る設定の文（#561）

設定画面の〔コピー〕と手順書が同じ文を使う 文はこの PC の今の起動の場所から組む
（配る版は ``Sashimono.exe`` 開発の環境は仮想環境の python と ``-m sashimono``） 置き場を
決め打ちで書くと、``C:\\Program Files`` 以外へ展開した人の設定がそのままでは繋がらない

このモジュールは Qt も :mod:`sashimono.ai` も読まない 手順書を組む道具や試験からも読めるように
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

__all__ = [
    "SERVER_KEY",
    "claude_code_command",
    "codex_config",
    "codex_tool_timeout",
    "mcp_command",
]

#: 外の AI の設定に書くサーバの名前 Claude Code の ``claude mcp add`` の名前と、Codex の
#: ``[mcp_servers.<名前>]`` の名前
#: 道具は外の AI の側で ``mcp__sashimono__get_project`` のように見える
SERVER_KEY = "sashimono"

#: 外の AI の道具の待ちに足す余り（秒） アプリが断りを返してから外の AI へ届くまでの分
_TIMEOUT_MARGIN = 15
#: Codex の道具の待ちの既定（秒 ``tool_timeout_sec``） これより短くは書かない
_CODEX_DEFAULT_TIMEOUT = 60


def mcp_command(*, frozen: bool | None = None, executable: str | None = None) -> list[str]:
    """外の AI が子として起こすコマンド（最後は ``--mcp``）

    配る版は exe そのもの 開発の環境は ``python -m sashimono`` で、開発版のアプリを繋ぐ
    ``frozen`` と ``executable`` は試験が配る版を真似るための口
    """
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    program = sys.executable if executable is None else executable
    if is_frozen:
        return [program, "--mcp"]
    return [program, "-m", "sashimono", "--mcp"]


#: 包まずに PowerShell へ渡せる文字 これ以外を含む引数は単一引用符で包む
_PLAIN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:\\/")
#: PowerShell が単一引用符として読む文字（ASCII の ' と ‘ ’ ‚ ‛） どれも 2 つ重ねて文字にする
#: ASCII の物だけ重ねると、O’Brien のような場所で文字列がそこで終わる
#: （PR #568 の CodeRabbit の指摘）
_SINGLE_QUOTES = frozenset("'‘’‚‛")


def _quoted(argument: str) -> str:
    """PowerShell で文字どおりに 1 つの引数として届く書き方

    単一引用符で包み、中の単一引用符（‘ ’ ‚ ‛ も）は 2 つ重ねる 二重引用符で包むと ``$HOME`` の
    ような所を PowerShell が展開し、包まないと ``;`` で文が切れる（PR #568 の CodeRabbit の指摘
    2026-12-01 に PowerShell 5.1 で、``;`` ``$`` ``'`` ``’`` と空白を含む場所が台本へそのまま届く
    ことを確かめた） 重ねる書き方は PowerShell だけの物で、コマンドプロンプトと Git Bash では
    違う文字が届くので、案内は PowerShell に貼る形に限る
    """
    if argument and all(character in _PLAIN for character in argument):
        return argument
    return "'" + "".join(c + c if c in _SINGLE_QUOTES else c for c in argument) + "'"


def claude_code_command(command: Sequence[str]) -> str:
    """Claude Code の端末に貼る 1 行（``claude mcp add``）

    範囲は ``--scope user``（どのフォルダで Claude Code を起こしても使える） 既定の範囲は
    その場のフォルダだけで、別のフォルダで起こすと道具が見えず、繋がらないと思われる
    ``--`` の後ろはそのまま子の起動になる（Claude Code の公式の書き方）

    ``--`` は単一引用符で包む npm で入れた Claude Code の入口は PowerShell の台本
    （``claude.ps1``）で、PowerShell は台本へ渡す素の ``--`` を落とす 落ちると後ろの ``--mcp`` を
    Claude Code が自分の引数として読み、登録に失敗する 包んだ物は PowerShell で ``--`` として
    届く（2026-11-30 と 12-01 に PowerShell 5.1 で確かめた）
    """
    program, *arguments = command
    parts = ["claude", "mcp", "add", "--scope", "user", SERVER_KEY, "'--'", _quoted(program)]
    parts.extend(_quoted(argument) for argument in arguments)
    return " ".join(parts)


def codex_tool_timeout(wait_seconds: int) -> int:
    """Codex の道具の待ち（秒） アプリが待つ長さより長くし、既定の 60 秒より短くはしない

    アプリの待ちより短いと、窓に答える前に Codex が諦め、答えた結果がどこにも届かない
    """
    return max(_CODEX_DEFAULT_TIMEOUT, wait_seconds + _TIMEOUT_MARGIN)


def _toml_string(value: str) -> str:
    """TOML の文字 Windows の場所の ``\\`` を書き直さずに済むよう、文字どおりの形（'…'）にする

    文字どおりの形に書けない物（``'`` と、TOML が許さない制御の文字 U+0000〜U+001F と U+007F
    タブは除く）を含むときは、逃がした形（"…"）にする 制御の文字を逃がさずに書くと、貼った
    設定のファイルを Codex が読めない（PR #568 の CodeRabbit の指摘 Windows のフォルダの名前には
    U+007F を入れられる）
    """
    if "'" not in value and not any(_toml_control(character) for character in value):
        return f"'{value}'"
    out: list[str] = []
    for character in value:
        if character == "\\":
            out.append("\\\\")
        elif character == '"':
            out.append('\\"')
        elif _toml_control(character):
            out.append(f"\\u{ord(character):04X}")
        else:
            out.append(character)
    return '"' + "".join(out) + '"'


def _toml_control(character: str) -> bool:
    """TOML の文字の中にそのままは書けない制御の文字か（タブは書ける）"""
    code = ord(character)
    return (code < 0x20 and character != "\t") or code == 0x7F


def codex_config(command: Sequence[str], wait_seconds: int) -> str:
    """Codex の ``config.toml`` に足す節（``[mcp_servers.sashimono]``）

    ``tool_timeout_sec`` はアプリの待つ長さ（設定「外の AI の頼みを待つ長さ」）に合わせる
    Codex の側の確かめを省く行（``default_tools_approval_mode``）は既定では書かず、入れたい人が
    外せるよう注釈で添える 省いてもアプリの許可の窓が守る
    """
    program, *arguments = command
    listed = ", ".join(_toml_string(argument) for argument in arguments)
    return "\n".join(
        [
            r"# %USERPROFILE%\.codex\config.toml に足す",
            "# すでにこの節があるなら、足さずに丸ごと置き換える",
            "# （同じ節が 2 つあると TOML として読めず、ほかの MCP の設定も効かなくなる）",
            f"[mcp_servers.{SERVER_KEY}]",
            f"command = {_toml_string(program)}",
            f"args = [{listed}]",
            "# アプリの窓に答える間に Codex が諦めないよう、アプリの待つ長さより長くする",
            f"tool_timeout_sec = {codex_tool_timeout(wait_seconds)}",
            "# 編集の道具を Codex の側でも確かめるのを省くなら、次の行の頭の # を外す",
            "# 省いても、作品を変える前にアプリの許可の窓が出る",
            '# default_tools_approval_mode = "approve"',
            "",
        ]
    )
