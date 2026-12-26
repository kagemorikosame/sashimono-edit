"""現在のプロジェクトと Undo 履歴を保持する

モデルが frozen なので、履歴は「変更前のプロジェクト」をそのまま持つだけで足りる
構造共有により、1 クリップの変更で複製されるのは根までの経路上のオブジェクトだけなので、
数百段の履歴でもメモリは問題にならない
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from sashimono.core.commands.base import Command
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import MediaId, Project
from sashimono.core.packed import HistoryReader, packed_refusal

__all__ = ["REPLACED_REFUSAL", "Author", "Document", "HistoryEntry", "SeenMedia", "StepWatcher"]

#: 指示の中で作品を開き直した後の AI の編集を断る文（#349 2026-10-20 利用者の決定）
#: 差し替えた作品を同じ指示のまま編集すると、指示の取り消し（#333）が前の作品の段を指す
REPLACED_REFUSAL = tr_later(
    "この指示の中で作品を開き直したので、編集はしません 次の指示で頼んでください"
)

#: 保持する履歴の上限 これを超えた分は古い方から捨てる
DEFAULT_HISTORY_LIMIT = 200


class Author(Enum):
    """履歴の段を誰が変えたか（#333）

    AI の取り消しとやり直しは、人が手で変えた段を戻さない（2026-10-18 利用者の決定）
    印が無いと、AI が「さっきの指示を取り消して」で人の後からの変更を巻き戻す
    アプリが自分で当てる変更（字幕起こしの結果など）も人の側に数える AI が頼んだ物でも、
    AI の段に混ぜると AI の指示を戻したときに一緒に消える
    """

    PERSON = "person"
    AI = "ai"
    #: 外の AI（#560 ``--mcp`` から繋いだ Claude Code・Codex など）の編集 本人が窓で許した物
    #: アプリの中の AI の段と分ける 同じ印だと、アプリの中の AI の取り消しが、頼んでいない
    #: 外の AI の編集まで戻す 履歴は作品のファイルに書かないので、保存の形式は変わらない
    EXTERNAL = "external"


class StepWatcher(Protocol):
    """:meth:`Document.watch_steps` へ渡す物"""

    def stepped(
        self, serial: int, before: Project, after: Project, by: Author, replaced: bool
    ) -> None:
        """段を積んだ 番号・変える前・変えた後・誰の段か・作品を差し替えたか"""

    def rolled_back(self, since: int) -> None:
        """途中で落ちたまとめが作品を戻した 番号 ``since`` より後の段は無かった事になった"""


@dataclass(frozen=True, slots=True)
class SeenMedia:
    """文書が一度でも持った素材の、名前と場所だけの軽い記録（:attr:`Document.seen_media`）"""

    id: MediaId
    name: str
    path: Path


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """履歴 1 段 ``before`` はこの操作を行う前のプロジェクト ``by`` は誰が変えたか"""

    label: str
    before: Project
    by: Author = Author.PERSON


class Document:
    """編集対象のプロジェクトと、その変更履歴

    UI もエンジンも AI もこのオブジェクト越しにプロジェクトを触る
    :meth:`execute` 以外の経路でプロジェクトが変わることはない
    """

    def __init__(
        self,
        project: Project,
        *,
        history_limit: int = DEFAULT_HISTORY_LIMIT,
        sound_history: HistoryReader | None = None,
    ) -> None:
        if history_limit < 1:
            raise ValueError(f"履歴上限は 1 以上必要: {history_limit}")
        self._project = project
        # 前の音を読むエフェクトの長さ（エンジン層が知る）を受け取って、持ち出し用パッケージの
        # 範囲の確かめに使う（#445） 渡さなければ頭より前は数えない
        self._sound_history = sound_history
        self._history_limit = history_limit
        self._undo: list[HistoryEntry] = []
        self._redo: list[HistoryEntry] = []
        self._listeners: list[Callable[[Project], None]] = []
        #: 積んだ段ごとに前後と誰の段かを受け取る物（:meth:`watch_steps`）
        self._step_watchers: list[StepWatcher] = []
        #: 最後に渡した段の番号（:attr:`step_serial`）
        self._step_serial = 0
        self._checkpoint_depth = 0
        self._checkpoint_label = ""
        self._checkpoint_before: Project | None = None
        self._checkpoint_merge = False
        self._checkpoint_by = Author.PERSON
        #: 一番外の段を開いた回数 段（AI の 1 回の指示）ごとに数え直す物（検査の直しの
        #: 回数 #339）が、新しい指示に替わったことをこれで知る 名前で見分けると、同じ文の
        #: 指示を続けたときに数え直さない
        self._checkpoint_serial = 0
        #: 作品を差し替えた回数（:attr:`generation`）
        self._generation = 0
        #: 誰の変更を何回積んだか（:meth:`changes_by`） 段の中の段は閉じたときに 1 回と数える
        self._changes: dict[Author, int] = dict.fromkeys(Author, 0)
        #: 最後に積んだ段 続けて行う操作（ホイールで高さを変えるなど）は、この段が
        #: まだ一番上に残っているときだけ同じ段へまとめる 取り消したあとの段へ
        #: まとめると、関係の無い古い操作と一緒に戻ってしまう
        self._merge_anchor: HistoryEntry | None = None
        #: 開いた段の中の小さな段（道具 1 回分・コマンド 1 つ分） 閉じると 1 段にまとまる
        #: AI の 1 回の指示は段を開いたまま進むので、その間の取り消しはここから戻す
        #: ここを持たずに段の外の履歴を引き抜くと、閉じた後の履歴から 1 段が消える（#333）
        self._inner_undo: list[HistoryEntry] = []
        self._inner_redo: list[HistoryEntry] = []
        self._inner_anchor: HistoryEntry | None = None
        #: 開いた段の中で何か変えたか 変えた後の段の外のやり直しは、もう当てられない
        #: （当てると、段の中の変更を飛ばして古い形へ跳ぶ） ただし段が断られて元へ戻ったら
        #: 変えなかったことにする 断られただけで、前に取り消した物をやり直せなくなる
        self._inner_touched = False
        #: 開いた段の中で、もう 1 つ内側に開いた段（道具 1 回分のまとめ）の始まり
        self._nested_before: Project | None = None
        self._nested_label = ""
        self._nested_merge = False
        self._nested_by = Author.PERSON
        #: 開いた段が別の人の変更で割れたとき、先に積んだ前半の段の ``before`` 段の外へ
        #: 積んでも、この段（指示）の物として数える（:attr:`undo_in_checkpoint`）
        #: 段を覚えず ``before`` で見分けるのは、取り消して・やり直すと段が作り直されるため
        self._earlier_parts: list[Project] = []
        #: 前半として先に積んだ段ごとの、段の中の小さな段の名前と、別の人の変更で割ったか
        #: （偽なら検査の直しの回で区切った :meth:`split_checkpoint`） 段の ``before`` で引く
        #: 先に積むと段の中の小さな段は捨てるので、ここに写さないと「この指示で変えた手」から
        #: 前半の手が消える（引き継ぎ #346 が、AI が変えた後に人が割ると「変えた手 0 件」と出した）
        self._earlier_steps: list[tuple[Project, tuple[str, ...], bool]] = []
        #: 開いている一番外の段の中で作品を差し替えたか（:attr:`replaced_in_checkpoint`）
        self._replaced = False
        #: 今積む段の名前の頭に付ける文字（:meth:`labelled` 外の AI の編集 #560）
        self._label_prefix = ""
        #: 今積む段の印を、渡された印に関わらずこれにする（:meth:`labelled` の ``by``）
        self._author_override: Author | None = None
        #: 取り消しで段の中の手を捨てるか（:meth:`discarding`）
        self._discarding = False
        #: この文書が一度でも持った素材と作品の名前 :attr:`seen_media` を見る
        self._seen_media: set[SeenMedia] = set()
        self._seen_names: set[str] = set()
        self._remember(project)

    @property
    def seen_media(self) -> tuple[SeenMedia, ...]:
        """この文書が一度でも持った素材の ID・名前・場所（消した物・開き直す前の作品の物も）

        AI へ送る結果の伏せ字（#342）が、作品の外の記録（字幕起こしの知らせ・履歴の名前）に
        残った名前を拾うのに使う 履歴は上限で古い段が落ち、別の作品を開くと消えるので、
        履歴からは拾い切れない 素材そのもの（:class:`MediaItem`）は持たない 字幕と単語の
        時刻まで抱え、起こし直すたびに古い字幕が溜まっていく
        """
        return tuple(sorted(self._seen_media, key=lambda seen: (str(seen.id), seen.name)))

    @property
    def seen_project_names(self) -> tuple[str, ...]:
        """この文書が一度でも持った作品の名前（名前を変える前・開き直す前の物も）"""
        return tuple(sorted(self._seen_names))

    def _remember(self, project: Project) -> None:
        for media in project.media:
            # 名前を変えた素材は変える前の名前も残す（ID だけで見ると前の名前を忘れる）
            self._seen_media.add(SeenMedia(media.id, media.name, media.path))
        self._seen_names.add(project.name)

    @property
    def project(self) -> Project:
        return self._project

    def subscribe(self, listener: Callable[[Project], None]) -> Callable[[], None]:
        """プロジェクトが変わったときに呼ばれる関数を登録する

        戻り値を呼ぶと解除される
        """
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def watch_steps(self, watcher: StepWatcher) -> Callable[[], None]:
        """コマンドで作品を変えるたびに、段の番号・変える前と後の作品・誰の段か・作品を差し替えたかを
        渡す（:meth:`StepWatcher.stepped`） 途中で落ちたまとめが作品を戻した時は、まとめを始めた
        時の番号を渡す（:meth:`StepWatcher.rolled_back`） 戻された段の作品は履歴に残らない

        取り消し・やり直しでは呼ばない（新しい段を積まない 前の段の形へ戻るだけ） 作品を
        差し替えた時（:meth:`reset`）は人の段として、差し替えたと添えて渡す
        欄の Lua の守り（``sashimono.ai.field_lua``）が、人の段が実際に増やした物だけを
        人の物として数えるのに使う 作品が変わった事だけで見ると、人の取り消しで戻った AI の
        物や、人が名前を変えただけの作品の中の AI の物まで人の物になる
        戻り値を呼ぶと解除される
        """
        self._step_watchers.append(watcher)

        def unwatch() -> None:
            if watcher in self._step_watchers:
                self._step_watchers.remove(watcher)

        return unwatch

    @property
    def step_serial(self) -> int:
        """最後に :meth:`watch_steps` へ渡した段の番号 まだ無ければ 0"""
        return self._step_serial

    def _tell_step(self, before: Project, after: Project, by: Author, *, replaced: bool) -> None:
        self._step_serial += 1
        for watcher in list(self._step_watchers):
            watcher.stepped(self._step_serial, before, after, by, replaced)

    def _tell_rollback(self, since: int) -> None:
        for watcher in list(self._step_watchers):
            watcher.rolled_back(since)

    def execute(self, command: Command, *, by: Author | None = None) -> Project:
        """コマンドを適用し、新しいプロジェクトを返す ``by`` は誰が変えたか

        ``by`` を省くと、開いている段の印を継ぐ（段の外なら人） 編集画面の人の操作は
        ``Author.PERSON`` を書く 書かないと、AI の指示の途中の人の変更が AI の段に混ざる
        まとめ（段の中の段）の中では、まとめの印が勝つ（1 つのまとめは 1 人の変更）
        コマンドが例外を投げた場合、プロジェクトも履歴も一切変わらない
        何も変えなかったコマンド（同じプロジェクトを返した）は履歴に積まない 積むと、
        取り消しても何も起きない段が挟まり、人の段に数えられて AI の取り消しを止める
        """
        by = self._author_override or by
        updated = command.apply(self._project)
        if updated is self._project:
            return updated
        refusal = packed_refusal(self._project, updated, self._sound_history)
        if refusal is not None:
            # 持ち出し用パッケージの範囲の外は素材が無い（#445） コマンドごとでなくここで断るので、
            # 画面の操作も AI の道具も、後から足すコマンドも同じ理由で断られる
            raise ValueError(refusal)

        author = by or (self._checkpoint_by if self._checkpoint_depth else Author.PERSON)
        if self._replaced and author is Author.AI:
            raise ValueError(REPLACED_REFUSAL)
        if self._checkpoint_depth <= 1:
            # まとめ（段の中の段）の中のコマンドは数えない まとめを閉じたときに、まとめの印で数える
            self._changes[author] += 1
        label = self._labelled(command.label)
        if self._checkpoint_depth == 0:
            self._push_undo(HistoryEntry(label, self._project, author))
            self._redo.clear()
        elif self._checkpoint_depth == 1:
            if author is not self._checkpoint_by:
                self._land_other(label, self._project, updated, author, merge=False)
            else:
                self._push_inner(HistoryEntry(label, self._project, author), merge=False)

        before = self._project
        self._set_project(updated)
        # まとめ（段の中の段）の中は、まとめの印の段として積む（:meth:`_close_nested`）
        step_by = self._nested_by if self._checkpoint_depth >= 2 else author
        self._tell_step(before, updated, step_by, replaced=False)
        return updated

    def refusal(self, updated: Project, *, by: Author | None = None) -> str | None:
        """今の作品を ``updated`` に変える頼みを :meth:`execute` が断るなら、その理由

        命令の ``apply`` だけで試すと、文書の側で断る物（持ち出し用パッケージの範囲の外・
        開き直した後の AI の変更）を見落とす 見落としたまま段の中で実行すると、その例外で
        段ごと戻り、先に通した変更まで消える
        """
        refusal = packed_refusal(self._project, updated, self._sound_history)
        if refusal is not None:
            return refusal
        by = self._author_override or by
        author = by or (self._checkpoint_by if self._checkpoint_depth else Author.PERSON)
        if self._replaced and author is Author.AI:
            return REPLACED_REFUSAL
        return None

    @contextmanager
    def checkpoint(
        self, label: str, *, merge: bool = False, by: Author | None = None
    ) -> Iterator[None]:
        """複数のコマンドを 1 回の Undo でまとめて戻せるようにする

        AI エージェントが 1 つの指示で何十回も編集を行うため、これがないと
        取り消しに同じ回数の操作が必要になる 入れ子にした場合は一番外側だけが
        履歴に載る

        途中のコマンドが失敗したら、この ``with`` に入る前の状態へ戻す 複数の
        クリップをまとめて動かして 3 本目で失敗したとき、2 本だけ動いた中途半端な
        状態が 1 段として残ると、何が起きたのか分からなくなる

        ``merge`` と ``by`` については :meth:`begin_checkpoint` を参照
        """
        start = self._project
        serial = self._step_serial
        # 一番外の段なら、始めた時の履歴を覚える 段の途中で別の人の変更を分けると、段を
        # その場で履歴へ積む（_land_other） 断られて形だけ戻すと、戻した後の形に合わない段が残る
        outermost = self._checkpoint_depth == 0
        history = (list(self._undo), list(self._redo), self._merge_anchor)
        self.begin_checkpoint(label, merge=merge, by=by)
        try:
            yield
        except BaseException:
            if outermost and self._checkpoint_depth == 1:
                # 一番外の段が断られた 段の中の小さな段は戻した先に無いので捨て、
                # 履歴も始めた時へ戻す 残すと、閉じる所で前に取り消した物のやり直しまで消し、
                # 途中で積んだ段が戻した後の形に合わないまま残る
                self._reset_inner()
                self._undo, self._redo, self._merge_anchor = history
                self._checkpoint_before = start
            if self._project is not start:
                self._set_project(start)
            if self._step_serial != serial:
                # 戻した段を見ていた物に知らせる 知らせないと、戻した段の前後を人の段として数え、
                # 履歴に残らない作品の本文まで人の物にする（PR #649 の 23 回目のレビュー）
                self._tell_rollback(serial)
            raise
        finally:
            self.end_checkpoint()

    def begin_checkpoint(
        self, label: str, *, merge: bool = False, by: Author | None = None
    ) -> None:
        """チェックポイントを開く :meth:`end_checkpoint` と必ず対にする

        ``with`` で囲めない場合のための入口 AI エージェントの 1 往復は、開始と
        終了が別のスレッドから・別の時点で来るので、文の構造には収まらない

        ``merge`` が真で、直前に積んだ同じ名前の段がまだ一番上にあれば、新しい段を
        積まずにそこへまとめる ホイールを回し続けたぶんが 1 段ずつ積まれると、
        戻すのに同じ回数だけ取り消すことになる

        ``by`` は誰の変更か 段は 1 人の変更だけを持つ AI の段（AI の指示）を開いている間に
        人が変えた物は、その段に混ぜずに人の段として分けて積む（2026-10-18 利用者の決定）
        混ぜると、AI の指示を取り消したときに人の変更まで消える 逆に人の段の中の AI の変更も
        分ける 省くと開いている段の印を継ぐ（段の外なら人）
        """
        label = self._labelled(label)
        by = self._author_override or by
        if self._checkpoint_depth == 0:
            self._checkpoint_serial += 1
            self._checkpoint_label = label
            self._checkpoint_before = self._project
            self._checkpoint_merge = merge
            self._checkpoint_by = by or Author.PERSON
            self._reset_inner()
            self._earlier_parts = []
            self._earlier_steps = []
        elif self._checkpoint_depth == 1:
            if self._replaced and (by or self._checkpoint_by) is Author.AI:
                # 人の変更は通す 開き直した作品を人が触るのは止めない
                raise ValueError(REPLACED_REFUSAL)
            self._nested_before = self._project
            self._nested_label = label
            self._nested_merge = merge
            self._nested_by = by or self._checkpoint_by
        self._checkpoint_depth += 1

    def end_checkpoint(self) -> None:
        """チェックポイントを閉じる 開いていなければ何もしない"""
        if self._checkpoint_depth == 0:
            return
        self._checkpoint_depth -= 1
        if self._checkpoint_depth == 1:
            self._close_nested()
            return
        if self._checkpoint_depth > 0:
            return

        before = self._checkpoint_before
        self._checkpoint_before = None
        self._replaced = False
        inner_redo = list(self._inner_redo)
        touched = self._inner_touched
        self._reset_inner()
        self._earlier_parts = []
        self._earlier_steps = []
        changed = before is not None and before is not self._project
        if touched:
            # 段の中で変えた後は、段の外の古いやり直しは当てられない 段の中で最後に
            # 取り消した物だけを、閉じた後も人が Ctrl+Y でやり直せるよう残す
            # 段の中で変えていなければ（段の外を取り消し・やり直しで辿っただけなら）、
            # 段の外のやり直しの残りはそのまま残す 新しい変更が無いのに捨てる訳が無い
            self._redo = inner_redo
        # 何も変わらなかったチェックポイントは履歴に残さない
        # 「取り消しても何も起きない」段が挟まると操作感が悪い
        if not changed or before is None:
            # 何も変わらなかった操作でも、続けて行う操作の区切りにはなる（続きとして
            # 頼まれたものでも） ここで区切らないと、上限に張り付いて変わらなかった
            # ホイールのあとの操作が、前の続けた操作の段へまとまってしまう
            self._merge_anchor = None
            return
        top = self._undo[-1] if self._undo else None
        continued = (
            self._checkpoint_merge
            and top is not None
            and top is self._merge_anchor
            and top.label == self._checkpoint_label
            and top.by is self._checkpoint_by
        )
        if not continued:
            self._push_undo(HistoryEntry(self._checkpoint_label, before, self._checkpoint_by))

    def _reset_inner(self) -> None:
        self._inner_undo.clear()
        self._inner_redo.clear()
        self._inner_anchor = None
        self._inner_touched = False

    def _close_nested(self) -> None:
        """開いた段の中の段（道具 1 回分）を閉じ、変わっていれば小さな段として積む"""
        before = self._nested_before
        self._nested_before = None
        if before is None or before is self._project:
            self._inner_anchor = None
            return
        self._changes[self._nested_by] += 1
        if self._nested_by is not self._checkpoint_by:
            self._land_other(
                self._nested_label, before, self._project, self._nested_by, merge=self._nested_merge
            )
            return
        entry = HistoryEntry(self._nested_label, before, self._nested_by)
        self._push_inner(entry, merge=self._nested_merge)

    def _land_other(
        self, label: str, before: Project, after: Project, by: Author, *, merge: bool
    ) -> None:
        """開いた段の途中に別の人（``by``）が変えた ``before`` → ``after`` を、別の段として積む

        それまでの段の変更は、開いた段と同じ名前の段として先に積み、別の人の段の後の
        変更はまた同じ名前で始め直す 1 つの指示が 2 段に割れるが、別の人の変更を挟んだ
        前後の形しか持たないので、その人の変更だけを残して指示を戻すにはこう分けるしかない
        先に積んだ段は「この段の前半」として覚える（:attr:`undo_in_checkpoint`）
        呼ぶ側は変わった時だけ呼ぶ（断られた・何も変えなかった操作では割らない）
        """
        own_before = self._checkpoint_before
        if own_before is not None and own_before is not before:
            self._push_undo(HistoryEntry(self._checkpoint_label, own_before, self._checkpoint_by))
            self._earlier_parts.append(own_before)
            self._note_earlier_steps(own_before, by_other=True)
        self._reset_inner()
        top = self._undo[-1] if self._undo else None
        continued = (
            merge
            and top is not None
            and top is self._merge_anchor
            and top.label == label
            and top.by is by
        )
        if not continued:
            self._push_undo(HistoryEntry(label, before, by))
        # 新しい変更の後は、前に取り消した物はやり直せない（人の Ctrl+Y と同じ 1 本の履歴）
        self._redo.clear()
        self._checkpoint_before = after

    def _push_inner(self, entry: HistoryEntry, *, merge: bool) -> None:
        top = self._inner_undo[-1] if self._inner_undo else None
        continued = (
            merge and top is not None and top is self._inner_anchor and top.label == entry.label
        )
        if not continued:
            self._inner_undo.append(entry)
            self._inner_anchor = entry
            if len(self._inner_undo) > self._history_limit:
                # 段の中の小さな段も上限まで 1 つの指示で何百手も積むと、手ごとの形を
                # 閉じるまで抱えて重くなる 一番古い 2 手を 1 手にまとめて数を保つ
                # 捨てると、戻し切った時に段の始まりへ届かず、段の外を引き抜いてしまう
                first, second = self._inner_undo[0], self._inner_undo[1]
                self._inner_undo[:2] = [HistoryEntry(second.label, first.before, first.by)]
        self._inner_redo.clear()
        self._inner_touched = True

    @property
    def in_checkpoint(self) -> bool:
        return self._checkpoint_depth > 0

    @property
    def generation(self) -> int:
        """作品を差し替えた回数（:meth:`reset` のたびに 1 つ増える 編集・取り消しでは変わらない）

        同じ作品のままかを見るのに使う（引き継ぎ #346） 履歴の中の形で見ると、履歴の上限を
        超えて編集した後は止まった時の形が履歴から落ち、同じ作品なのに別の作品と見なす
        作品の外で開いている作品に付けて持つ物（AI の作業の計画 #340）も、今の作品の物かを
        これで見分ける 文書は作品を開き直しても同じ物を使い回すので、文書だけで見ると
        前の作品の計画を次の作品で続けてしまう
        """
        return self._generation

    @property
    def checkpoint_before(self) -> Project | None:
        """開いている一番外の段の始めの作品 段を開いていなければ None

        段の中で作品を差し替える（:meth:`reset`）と差し替えた作品になる 差し替える前に読めば、
        段を断った時に :meth:`checkpoint` が戻す作品と同じ物
        """
        return self._checkpoint_before

    @property
    def checkpoint_serial(self) -> int:
        """一番外の段を開いた回数 開くたびに 1 つ増える（段を開いていなくても前の値のまま）"""
        return self._checkpoint_serial

    def changes_by(self, author: Author) -> int:
        """``author`` が作品を変えた回数（取り消し・やり直しは数えない 減らない）

        AI が検査の後に自分で直したかを、人の変更と分けて見るのに使う（#339） 作品が変わったかで
        見ると、調べ直す間に人が手で変えた分まで AI の直した回に数え、AI の直せる回が減る
        """
        return self._changes[author]

    @property
    def checkpoint_label(self) -> str | None:
        """開いている一番外の段の名前 段を開いていなければ ``None``"""
        return self._checkpoint_label if self._checkpoint_depth else None

    @contextmanager
    def labelled(self, prefix: str, *, by: Author | None = None) -> Iterator[None]:
        """この中で積む段と、段の中の小さな段の名前の頭に ``prefix`` を付ける

        外の AI の編集（#560）が、どの接続から来たかを取り消しの名前に残すのに使う 道具が付ける
        名前（「テキストを追加: …」）は道具が決めるので、段を開く前には分からない 段の名前だけを
        後から替えると、道具の途中で画面が読んだ取り消しのメニュー（段の中の小さな段の名前）には
        出し所が付かないまま残る

        ``by`` を渡すと、この中で積む段の印を渡された印に関わらずそれにする 道具は編集画面の口
        （``apply_commands``）を通り、口は AI の印で段を開くので、外の AI の印で包んでも中の段が
        別の人の段として割れる
        """
        before = self._label_prefix, self._author_override
        self._label_prefix = prefix
        if by is not None:
            self._author_override = by
        try:
            yield
        finally:
            self._label_prefix, self._author_override = before

    @contextmanager
    def discarding(self) -> Iterator[None]:
        """この中の取り消しは、開いた段の中の手を捨てる（やり直しに積まない）

        外の AI の編集（#560）を確かめで断ったとき、本人の〔元に戻す〕と同じ口（画面も今の形に
        合わせる）で戻すのに使う ふつうの取り消しだと断った手がやり直しに積まれ、本人が
        Ctrl+Y を押すと確かめを通らずに戻り、本人が前に戻した物のやり直しも消える
        （PR #566 の Codex の指摘）
        """
        before = self._discarding
        self._discarding = True
        try:
            yield
        finally:
            self._discarding = before

    def _labelled(self, label: str) -> str:
        prefix = self._label_prefix
        if not prefix or label.startswith(prefix):
            return label
        # 文字でつながない 頭と名前の形が落ちて、英語の画面で両方とも日本語のまま出る
        return fill_later("{head}{label}", head=prefix, label=label)

    def rename_checkpoint(self, label: str) -> bool:
        """開いている一番外の段の名前を替える 替えたら真 段を開いていない・まとめの途中なら偽

        外の AI の編集（#560）は、道具が付けた名前（「テキストを追加: …」）を見てから段の名前に
        する 開く前に名前を決めると、道具の名前（``add_text``）しか書けず、取り消しのメニューで
        何が戻るのかが読めない :meth:`labelled` の中なら頭の文字も付ける
        """
        if self._checkpoint_depth != 1:
            return False
        self._checkpoint_label = self._labelled(label)
        return True

    def split_checkpoint(self, label: str) -> bool:
        """開いている段をここで区切り、ここから先を ``label`` の段として続ける（#339）

        それまでに変えた分は今の名前の段として先に積む 人が段の途中で変えたときに段を割るのと
        同じ形で、先に積んだ段もこの段（指示）の前半として数える（:attr:`undo_in_checkpoint`）
        AI が検査で見つけた問題を直すたびに、直した回を Ctrl+Z 1 回で戻せる段にするために使う
        区切らないと、直した分が指示の段に混ざり、直しだけを戻すと指示の編集まで消える

        区切れたら真 段を開いていない・まとめ（段の中の段）の途中なら区切らずに偽
        まとめの途中で区切ると、まとめの始まりが積んだ段の後ろに残り、閉じる所で形が合わない
        何も変えていなければ段は積まず、名前だけを替える（中身の無い段を履歴に挟まない）
        """
        if self._checkpoint_depth != 1:
            return False
        own_before = self._checkpoint_before
        if own_before is not None and own_before is not self._project:
            self._push_undo(HistoryEntry(self._checkpoint_label, own_before, self._checkpoint_by))
            self._earlier_parts.append(own_before)
            self._note_earlier_steps(own_before, by_other=False)
            self._reset_inner()
            # 新しい段を積んだので、前に取り消した物はやり直せない（人の変更で割るときと同じ）
            self._redo.clear()
            self._checkpoint_before = self._project
        self._checkpoint_label = label
        # 区切った後の段は前の段へまとめない まとめると直した回が前の段に吸い込まれる
        self._checkpoint_merge = False
        return True

    @property
    def steps_in_checkpoint(self) -> tuple[str, ...]:
        """開いた段の中で積んだ小さな段の名前 古い順 段を開いていなければ空

        AI の道具が「この指示で変えた物」を数えるのに使う（#333）
        """
        return tuple(entry.label for entry in self._inner_undo)

    @property
    def undo_in_checkpoint(self) -> bool:
        """次に戻す段が、開いている段（指示）の物か

        段の中の小さな段と、別の人の変更で割れて段の外へ先に積んだ前半の段が当たる
        AI の「この指示を全部戻す」は、これが真の間だけ戻す（#333）
        """
        entry = self._next_undo()
        if entry is None or not self._checkpoint_depth:
            return False
        if self._inner_undo:
            return True
        return self._is_earlier_part(entry)

    @property
    def parts_left_in_checkpoint(self) -> bool:
        """開いている段（指示）の前半の段が、まだ段の外の履歴に残っているか

        別の人の段の下にあると戻せない AI に「前半は戻していない」と伝えるのに使う
        """
        return any(self._is_earlier_part(entry) for entry in self._undo)

    def _note_earlier_steps(self, before: Project, *, by_other: bool) -> None:
        """前半として先に積む段の、段の中の手の名前を写す（積む直前 段の中を捨てる前に呼ぶ）

        同じ ``before`` の前の写しは捨てる 同じ形から前半を積み直すのは、前の前半を段の外で
        戻した後だけで（戻さずに続けると ``before`` は新しい形になる）、戻した前半はもう
        やり直せない（新しい段を積むとやり直しは消える） 残すと履歴の前半 1 つに前と今の
        写しの両方が当たり、戻した手を変えた手に数え、区切った数も 1 多くなる（CodeRabbit #396）
        """
        self._earlier_steps = [noted for noted in self._earlier_steps if noted[0] is not before]
        self._earlier_steps.append((before, self.steps_in_checkpoint, by_other))

    def _parts_left(self) -> list[tuple[tuple[str, ...], bool]]:
        """前半の段のうち、段の外の履歴に今も残っている物の（手の名前, 別の人が割ったか） 古い順

        段の中で戻して段の外のやり直しへ移った前半は数えない 戻した手は作品に残っていない
        """
        if not self._checkpoint_depth:
            return []
        present = [entry.before for entry in self._undo if self._is_earlier_part(entry)]
        return [
            (steps, by_other)
            for before, steps, by_other in self._earlier_steps
            if any(before is part for part in present)
        ]

    @property
    def steps_split_off(self) -> tuple[str, ...]:
        """前半として先に積んだ段の中の小さな段の名前 古い順 段を開いていなければ空

        :attr:`steps_in_checkpoint` は最後に割った後の手だけなので、前に足すと指示全体の手になる
        人の変更で割った分も、検査の直しの回で区切った分（#339）も入る 引き継ぎ（#346）が使う
        """
        return tuple(name for steps, _ in self._parts_left() for name in steps)

    @property
    def parts_split_by_others(self) -> int:
        """前半の段のうち、別の人の変更で割れた所の数（段の外に残っている物）"""
        return sum(1 for _, by_other in self._parts_left() if by_other)

    @property
    def parts_split_for_rounds(self) -> int:
        """前半の段のうち、検査の直しの回で区切った所の数（段の外に残っている物 #339）"""
        return sum(1 for _, by_other in self._parts_left() if not by_other)

    def _is_earlier_part(self, entry: HistoryEntry) -> bool:
        return entry.by is self._checkpoint_by and any(
            entry.before is part for part in self._earlier_parts
        )

    @property
    def can_undo(self) -> bool:
        return self._next_undo() is not None

    @property
    def can_redo(self) -> bool:
        return self._next_redo() is not None

    @property
    def undo_label(self) -> str | None:
        entry = self._next_undo()
        return entry.label if entry is not None else None

    @property
    def redo_label(self) -> str | None:
        entry = self._next_redo()
        return entry.label if entry is not None else None

    @property
    def undo_by(self) -> Author | None:
        """次に戻す段を誰が変えたか AI の取り消しは人の段なら断る（#333）"""
        entry = self._next_undo()
        return entry.by if entry is not None else None

    @property
    def redo_by(self) -> Author | None:
        """次にやり直す段を誰が変えたか"""
        entry = self._next_redo()
        return entry.by if entry is not None else None

    @property
    def _applying(self) -> bool:
        """まとめて当てている途中（段の中の段が開いている）か

        この間に取り消すと、まとめの始まりが行き先と食い違い、閉じる所で戻した物を
        「変えた」と数える 窓の中で待つ間に Ctrl+Z が届いても、何もしないで済ませる
        """
        return self._checkpoint_depth > 1

    def _next_undo(self) -> HistoryEntry | None:
        """次に戻す段 段を開いている間は段の中の小さな段から"""
        if self._applying:
            return None
        if self._inner_undo:
            return self._inner_undo[-1]
        return self._undo[-1] if self._undo else None

    def _next_redo(self) -> HistoryEntry | None:
        """次にやり直す段 段の中で変えた後は、段の外のやり直しは当てない"""
        if self._applying:
            return None
        if self._inner_redo:
            return self._inner_redo[-1]
        if self._checkpoint_depth and self._inner_touched:
            return None
        return self._redo[-1] if self._redo else None

    @property
    def undo_target(self) -> Project | None:
        """次の :meth:`undo` が戻す先の作品 何もしないなら ``None``

        戻す前に、戻した後の作品を確かめるのに使う（AI が欄の Lua を新しく走らせないか
        :mod:`sashimono.ai.field_lua`） 戻してから見るのでは遅い 画面は戻した所で作品を
        プレビューへ渡し、欄の Lua が走り始める :meth:`undo` と同じ順で段を選ぶ
        """
        if self._applying:
            return None
        if self._checkpoint_depth == 1 and self._inner_undo:
            return self._inner_undo[-1].before
        return self._undo[-1].before if self._undo else None

    @property
    def redo_target(self) -> Project | None:
        """次の :meth:`redo` がやり直す先の作品 何もしないなら ``None``

        戻す前に確かめる訳は :attr:`undo_target` と同じ
        """
        if self._applying:
            return None
        if self._checkpoint_depth == 1 and self._inner_redo:
            return self._inner_redo[-1].before
        if self._next_redo() is None:
            return None
        return self._redo[-1].before

    def undo(self) -> Project:
        """直前の操作を取り消す 履歴が空なら何もしない

        段を開いている間は、段の中の小さな段から戻す 段の中に戻す物が無ければ段の外の
        1 段を戻し、段の始まりをそこへ動かす 動かさないと、閉じる所でその段の取り消しが
        「変えた」と数えられ、戻した段の代わりに今の段が積まれて履歴から 1 段が消える
        """
        if self._applying:
            return self._project
        if self._checkpoint_depth == 1:
            if self._inner_undo:
                entry = self._inner_undo.pop()
                if self._discarding:
                    # 断った手を捨てる やり直しに積まない 積むと Ctrl+Y で断った物が確かめを
                    # 通らずに戻る 段の中のやり直しも捨てる どれも捨てた手の後の形を持つので、
                    # 残すとやり直した所で捨てた手も一緒に戻る（PR #566 の CodeRabbit の指摘）
                    # 戻し切って段の中が空なら、段の中で何も変えなかったことにする（段の外の
                    # やり直しを本人が前に戻した物のまま残し、メニューもそれを出す）
                    self._inner_redo.clear()
                    if not self._inner_undo:
                        self._inner_touched = False
                else:
                    self._inner_redo.append(HistoryEntry(entry.label, self._project, entry.by))
                self._inner_anchor = None
                self._set_project(entry.before)
                return self._project
            if not self._undo:
                return self._project
            # 段の中のやり直しは、段の外を戻すと順が崩れるので段の外のやり直しへ移す
            # 段の中で変えた後なら、段の外の古いやり直しは当てられないので捨てる
            if self._inner_touched:
                self._redo = list(self._inner_redo)
            else:
                self._redo.extend(self._inner_redo)
            self._inner_redo.clear()
            self._inner_touched = False
            entry = self._undo.pop()
            self._redo.append(HistoryEntry(entry.label, self._project, entry.by))
            self._merge_anchor = None
            self._checkpoint_before = entry.before
            self._set_project(entry.before)
            return self._project
        if not self._undo:
            return self._project
        entry = self._undo.pop()
        self._redo.append(HistoryEntry(entry.label, self._project, entry.by))
        self._merge_anchor = None
        self._set_project(entry.before)
        return self._project

    def redo(self) -> Project:
        """取り消した操作をやり直す 段を開いている間は :meth:`undo` と同じ順で辿る"""
        if self._applying:
            return self._project
        if self._checkpoint_depth == 1 and self._inner_redo:
            entry = self._inner_redo.pop()
            self._inner_undo.append(HistoryEntry(entry.label, self._project, entry.by))
            self._inner_anchor = None
            self._set_project(entry.before)
            return self._project
        if self._next_redo() is None:
            return self._project
        entry = self._redo.pop()
        self._undo.append(HistoryEntry(entry.label, self._project, entry.by))
        self._merge_anchor = None
        if self._checkpoint_depth == 1:
            self._checkpoint_before = entry.before
        self._set_project(entry.before)
        return self._project

    @property
    def history_labels(self) -> tuple[str, ...]:
        """古い順に並べた Undo 可能な操作名 履歴パネル用

        段を開いている間は、段の中の小さな段も後ろに並ぶ（取り消すとそこから戻る）
        """
        return tuple(entry.label for entry in (*self._undo, *self._inner_undo))

    @property
    def past_projects(self) -> tuple[Project, ...]:
        """履歴（取り消しとやり直し）に残ったプロジェクト 古い順

        AI へ送る結果の伏せ字（#342）が、今の作品から消えた素材の名前も拾うのに使う
        履歴の名前（「配置: 〜」）には、消した素材の名前が残るため 開いた段の中の
        取り消しとやり直しの分も入れる 入れないと、指示の中で取り消した物の名前が漏れる
        """
        entries = (
            *self._undo,
            *self._inner_undo,
            *reversed(self._inner_redo),
            *reversed(self._redo),
        )
        return tuple(entry.before for entry in entries)

    def reset(self, project: Project, *, within_checkpoint: bool = False) -> None:
        """別のプロジェクトを読み込み、履歴を捨てる ファイルを開いたときに使う

        ``within_checkpoint`` は AI の指示の段（一番外の段）を開いたまま差し替える（AI の
        開く・新規 #349） 段は閉じずに中身を空にし、始まりを差し替えた作品にする 閉じると、
        指示の段を開いた画面の側（AI のパネル）と段の数が食い違う 段の中の残りの道具は
        :attr:`replaced_in_checkpoint` を見て断る（差し替えた作品を同じ指示で編集しない
        2026-10-20 利用者の決定） まとめ（段の中の段）の途中では、従来どおり断る
        """
        if self._checkpoint_depth and not within_checkpoint:
            raise RuntimeError("チェックポイントの途中でプロジェクトを差し替えられない")
        if self._checkpoint_depth > 1:
            raise RuntimeError("まとめの途中でプロジェクトを差し替えられない")
        self._undo.clear()
        self._redo.clear()
        self._merge_anchor = None
        self._generation += 1
        if self._checkpoint_depth:
            self._reset_inner()
            self._earlier_parts = []
            self._earlier_steps = []
            self._checkpoint_before = project
            self._replaced = True
        before = self._project
        self._set_project(project)
        # 開くのは人（AI の開く・新規でも、開いたファイルの中身は利用者の物）
        self._tell_step(before, project, Author.PERSON, replaced=True)

    @property
    def replaced_in_checkpoint(self) -> bool:
        """開いている一番外の段の中で、作品を差し替えたか（:meth:`reset` の ``within_checkpoint``）

        段を閉じると偽へ戻る 戻さないと、次の指示でも編集が断られ続ける
        """
        return self._replaced

    def _push_undo(self, entry: HistoryEntry) -> None:
        self._undo.append(entry)
        self._merge_anchor = entry
        if len(self._undo) > self._history_limit:
            del self._undo[: len(self._undo) - self._history_limit]

    def _set_project(self, project: Project) -> None:
        self._project = project
        self._remember(project)
        for listener in list(self._listeners):
            listener(project)
