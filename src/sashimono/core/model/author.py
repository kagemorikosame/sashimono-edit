"""変更やメモを誰が作ったか

履歴（:mod:`sashimono.core.commands.history`）とタイムラインのメモ
（:class:`~sashimono.core.model.note.Note`）の両方が使うので、モデルの側に置く
別々に持つと、片方にだけ外の AI を足して、印が食い違う
"""

from __future__ import annotations

from enum import Enum

__all__ = ["Author"]


class Author(Enum):
    """履歴の段を誰が変えたか（#333）と、タイムラインのメモを誰が置いたか（#690）

    AI の取り消しとやり直しは、人が手で変えた段を戻さない（2026-10-18 利用者の決定）
    印が無いと、AI が「さっきの指示を取り消して」で人の後からの変更を巻き戻す
    アプリが自分で当てる変更（字幕起こしの結果など）も人の側に数える AI が頼んだ物でも、
    AI の段に混ぜると AI の指示を戻したときに一緒に消える

    値の文字はメモの作者として作品のファイルに書く 変えると、前に保存した作品の AI のメモが
    人のメモとして開く
    """

    PERSON = "person"
    AI = "ai"
    #: 外の AI（#560 ``--mcp`` から繋いだ Claude Code・Codex など）の編集 本人が窓で許した物
    #: アプリの中の AI の段と分ける 同じ印だと、アプリの中の AI の取り消しが、頼んでいない
    #: 外の AI の編集まで戻す 履歴は作品のファイルに書かない
    EXTERNAL = "external"
