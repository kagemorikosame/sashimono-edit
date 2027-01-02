"""タイムラインのメモ 動画にも書き出しにも出ない、時間に貼る覚え書き（#458 #690）

目印（:class:`~sashimono.core.model.timeline.Marker`）とは別の物にする 目印は名前を付けると
動画のチャプターに埋まり、ID が無く位置で指す 覚え書きを目印に書くと、書き出した動画の目次に
覚え書きが出る
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sashimono.core.model.author import Author
from sashimono.core.model.ids import NoteId, new_note_id

__all__ = ["DEFAULT_NOTE_COLOR", "Note"]

#: 目印（黄）・書き出し範囲（黄緑）・再生ヘッド（赤）のどれとも取り違えない青緑
DEFAULT_NOTE_COLOR = "#35b5c4"


@dataclass(frozen=True, slots=True)
class Note:
    """時間に貼るメモ 1 つ 同じ位置に何個でも置けるので、位置ではなく ID で指す"""

    frame: int
    #: 長さ（フレーム） 0 なら点、1 以上なら ``[frame, frame + duration)`` の範囲
    duration: int = 0
    text: str = ""
    color: str = DEFAULT_NOTE_COLOR
    #: AI に読ませるか 偽のメモは、字幕と文字を送る同意があっても AI の道具の結果に入れない
    #: 既定は読ませる（2026-11-09 利用者の決定 AI が見るための機能なので）
    ai_readable: bool = True
    #: 置いた人 後から人が直しても変えない（誰の気付きかが分からなくなる）
    author: Author = Author.PERSON
    id: NoteId = field(default_factory=new_note_id)

    @property
    def end(self) -> int:
        """範囲の終わり（含まない） 点なら位置と同じ"""
        return self.frame + self.duration
