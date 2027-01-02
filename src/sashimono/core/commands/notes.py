"""タイムラインのメモ（:class:`~sashimono.core.model.Note`）を置く・直す・消すコマンドと、
編集に付いていく決まり（#690）

メモは目印と同じくタイムラインごとに持つ シーンを開いているときは :class:`InScene` で
包まれて、そのシーンのメモが変わる

操作の名前と断りの文にメモの本文を入れない 取り消しの名前は AI の道具（``get_history``）が
同意なしに返すので、入れると「AI に読ませない」メモの本文まで外へ出る
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate

from sashimono.core.commands.base import Command
from sashimono.core.commands.markers import valid_marker_color
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import Note, NoteId, Project, Timeline

__all__ = [
    "NOTE_TEXT_LIMIT",
    "AddNotes",
    "RemoveNotes",
    "UpdateNote",
    "clean_note_text",
    "find_note",
    "label_for_ai",
    "pulled_notes",
    "pushed_notes",
]

#: メモのコマンドの名前 人が画面で変えたときは、この名前のまま取り消しの履歴に載る
_ADD_LABEL = tr_later("メモを置く")
_UPDATE_LABEL = tr_later("メモを変更")
_REMOVE_LABEL = tr_later("メモを削除")
_PERSON_LABELS = frozenset({_ADD_LABEL, _UPDATE_LABEL, _REMOVE_LABEL})

#: 本文の長さの上限（文字） 覚え書きには十分で、AI の道具が 1 回の返事で返せる大きさ
NOTE_TEXT_LIMIT = 2000


def clean_note_text(text: str) -> str:
    """本文の前後の空白を落とし、改行を 1 つの書き方にそろえる 改行そのものは残す"""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def label_for_ai(label: str) -> str:
    """取り消しの名前を AI へ返す形にする 人がメモを触った段は「人の操作」とだけ書く

    そのまま返すと、AI に読ませないメモしか無い作品で「メモを置く」と出て、読める数が 0 なのに
    メモがあると分かる 読ませるメモの段も同じ形にするのは、分けると伏せたこと自体が印になるため
    AI の道具は数を添えた別の名前（「メモを置く: 3 個」）で積むので、AI 自身の段は読める
    """
    return tr_later("人の操作") if label in _PERSON_LABELS else label


def find_note(timeline: Timeline, note_id: NoteId) -> Note | None:
    return next((note for note in timeline.notes if note.id == note_id), None)


def _check(note: Note, current: Note | None = None) -> Note:
    """置く前に確かめる ``current`` は直す前のメモ 渡したときは変えた欄だけを確かめる

    読み込みは中身を確かめない（手で書いた作品を 1 つの色のために開けなくしない） 変えて
    いない欄まで確かめると、そのメモは本文を直すことも動かすこともできなくなる
    """
    text = clean_note_text(note.text)
    if (current is None or note.frame != current.frame) and note.frame < 0:
        raise ValueError(fill_later("メモの位置が負です: {frame}", frame=note.frame))
    if (current is None or note.duration != current.duration) and note.duration < 0:
        raise ValueError(fill_later("メモの長さが負です: {length}", length=note.duration))
    if current is None or note.text != current.text:
        if not text:
            raise ValueError(tr_later("メモの本文が空です"))
        if len(text) > NOTE_TEXT_LIMIT:
            raise ValueError(
                fill_later(
                    "メモの本文が長すぎます（{count} 文字 上限 {limit}）",
                    count=len(text),
                    limit=NOTE_TEXT_LIMIT,
                )
            )
    if (current is None or note.color != current.color) and not valid_marker_color(note.color):
        raise ValueError(
            fill_later("メモの色は #RRGGBB で渡してください: {color}", color=note.color)
        )
    return replace(note, text=text)


def _with_notes(project: Project, notes: Iterable[Note]) -> Project:
    """位置の順に並べて差し替える 同じ位置のメモは置いた順のまま"""
    ordered = tuple(sorted(notes, key=lambda note: note.frame))
    return project.with_timeline(replace(project.timeline, notes=ordered))


@dataclass(frozen=True, slots=True)
class AddNotes(Command):
    """メモをまとめて置く 何個でも取り消し 1 回で戻る 1 つでも置けなければ何も置かない"""

    notes: tuple[Note, ...]

    @property
    def label(self) -> str:
        return _ADD_LABEL

    def apply(self, project: Project) -> Project:
        if not self.notes:
            raise ValueError(tr_later("置くメモがありません"))
        taken = {note.id for note in project.timeline.notes}
        added: list[Note] = []
        for note in self.notes:
            if note.id in taken:
                # 通すと、ID で指して直す・消すときに別のメモまで変わる
                raise ValueError(tr_later("同じ ID のメモがもうあります"))
            taken.add(note.id)
            added.append(_check(note))
        return _with_notes(project, [*project.timeline.notes, *added])


@dataclass(frozen=True, slots=True)
class UpdateNote(Command):
    """同じ ID のメモを ``note`` に置き換える（本文・位置・長さ・色・AI に読ませるか）"""

    note: Note

    @property
    def label(self) -> str:
        return _UPDATE_LABEL

    def apply(self, project: Project) -> Project:
        current = find_note(project.timeline, self.note.id)
        if current is None:
            raise ValueError(tr_later("メモが見つかりません"))
        checked = _check(self.note, current)
        if checked == current:
            return project
        return _with_notes(
            project,
            (checked if note.id == current.id else note for note in project.timeline.notes),
        )


@dataclass(frozen=True, slots=True)
class RemoveNotes(Command):
    """``note_ids`` のメモを消す 1 つでも無ければ何も消さない

    無い物を黙って飛ばすと、古い一覧で指した側が、消したつもりのまま次へ進む
    """

    note_ids: tuple[NoteId, ...]

    @property
    def label(self) -> str:
        return _REMOVE_LABEL

    def apply(self, project: Project) -> Project:
        if not self.note_ids:
            raise ValueError(tr_later("消すメモがありません"))
        gone = set(self.note_ids)
        if not gone <= {note.id for note in project.timeline.notes}:
            raise ValueError(tr_later("メモが見つかりません"))
        return _with_notes(
            project, (note for note in project.timeline.notes if note.id not in gone)
        )


def pulled_notes(notes: tuple[Note, ...], ranges: Sequence[tuple[int, int]]) -> tuple[Note, ...]:
    """重ならず並んだ ``ranges`` を抜いて後ろを詰めたときのメモ

    点のメモは、抜く範囲の中なら消える（目印と同じ） 範囲のメモは残った長さに縮め、全部が
    抜かれたら消える（2027-01-02 利用者の決定） 範囲のメモを点にして残すと、指していた中身が
    もう無い所に「ここを直す」が残る
    """
    if not notes or not ranges:
        return notes
    starts = [start for start, _ in ranges]
    ends = [end for _, end in ranges]
    before = list(accumulate((end - start for start, end in ranges), initial=0))

    def pulled(frame: int) -> int:
        index = bisect_right(ends, frame)
        inside = frame - starts[index] if index < len(ranges) else 0
        return frame - before[index] - max(0, inside)

    kept: list[Note] = []
    for note in notes:
        start = pulled(note.frame)
        if note.duration <= 0:
            index = bisect_right(ends, note.frame)
            if index < len(ranges) and note.frame >= starts[index]:
                continue
            kept.append(replace(note, frame=start) if start != note.frame else note)
            continue
        length = pulled(note.end) - start
        if length > 0:
            same = start == note.frame and length == note.duration
            kept.append(note if same else replace(note, frame=start, duration=length))
    return tuple(kept)


def pushed_notes(notes: tuple[Note, ...], frame: int, length: int) -> tuple[Note, ...]:
    """``frame`` から後ろを ``length`` 押したときのメモ

    押す位置をまたぐ範囲のメモは終わりだけを延ばす（書き出し範囲と同じ） 延ばさないと、
    後ろへ移った中身がメモの範囲からこぼれる
    """
    moved: list[Note] = []
    for note in notes:
        if note.frame >= frame:
            moved.append(replace(note, frame=note.frame + length))
        elif note.end > frame:
            moved.append(replace(note, duration=note.duration + length))
        else:
            moved.append(note)
    return tuple(moved)
