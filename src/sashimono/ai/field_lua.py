"""AI の道具が作品の欄の Lua（``lua_script``）の本文を置くのを断る（#594）

欄の Lua は合成した画面の画素を読めるコードで、作品と同じく描くたびに走る AI に作品の
編集を許しただけで、取り込んだファイルも無いまま AI が本文を書いて置けると、映像を AI へ送るのを
許していない人の所でも、別の素材の画素を使う処理を作品に入れられる

断るのは、道具の 1 回の編集で、作品の中に無かった本文が現れたとき 置き方（``add_effect``・
``set_param``・プリセット・貼り付け・読み込み）を道具ごとに見分けず、当てる前の作品と試しに
当てた作品の本文を比べて根で閉じる 空の本文は何も走らせないので比べない
人が置いた本文でも、欄の Lua が新しく走る所が増える編集（別のクリップ・トラックへ写す・貼る、
切ってあった物を入れる、同じ列にもう 1 つ足す、無効のクリップを有効にする、映らないトラックを
映す）は断る 同じ本文を別の素材の上で走らせれば、新しい本文と同じく別の画素を読める
走る所は描く側が実際に走らせる所だけを、描く側と同じ判定で見る（:func:`_run_view`）
描く時刻を選ぶ物の形を替える編集も、及ぶ先に欄の Lua が 1 つでもあれば断る（:func:`_retimed`）
置いた場面とグループ制御の置く時刻・長さ・頭出し・速さ・トラック・有効と無効・置く場面、
置く・消す、置いた場面の中のクリップの同じ物 置いた場面の中は置いたクリップが描く時刻だけ
走るので、替えると前は走っていなかった時刻の欄の Lua が走りうる 走る数を数えて比べる作りは
数え方の穴が回ごとに出たので、形で断る（PR #649 の 39 回目のレビュー）
AI の取り消し・やり直しも、戻る先の作品を同じ判定に通す 人が置いた走る所へ戻すだけなら通す
（:class:`_Ledger`） 描く時刻の形は人の物でも戻さない
本編と置いていない場面で同じクリップのまま動かす・長さを変える・割る・切るのは、走る相手が
変わらないので通す 割るだけなら置いた場面の中でも通す（線の引き方は :func:`new_runs`）
本文を置くのは人が設定パネルで行う

AI に Lua を書かせたい人もいるので、許すかは受け口ごとに切り替えられる
（:attr:`EditorHost.allows_field_lua`） 画面の AI と外の AI（MCP・HTTP）は本人の設定
（既定は許さない）、CLI は打った人が付ける ``--allow-field-lua`` 許したときも、置いた・
書き換えた本文は日時と一緒に設定の置き場の :data:`FIELD_LUA_RECORD_FILE` に残す
後で作品の欄の Lua を誰が書いたかを確かめられるように
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from sashimono.ai.host import EditorHost, ToolError
from sashimono.core.commands import Author, Command, Document, InScene, noting_pieces
from sashimono.core.commands.edit import _reads_source_time
from sashimono.core.i18n import tr_later
from sashimono.core.io.atomic import held_for_update, write_atomic
from sashimono.core.model import (
    GROUP_AS_ONE,
    GROUP_LAYERS,
    Clip,
    ClipId,
    Effect,
    MediaId,
    Project,
    SceneId,
    Timeline,
    Track,
    TrackId,
    applied_groups,
    composites,
    group_as_one,
    group_reaches,
)
from sashimono.core.projection import MAX_SCENE_DEPTH
from sashimono.core.timebase import FrameRate, seconds_to_frame
from sashimono.core.userdirs import config_root
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE
from sashimono.engine.shapes3d import stands_in_3d

__all__ = [
    "FIELD_LUA_RECORD_FILE",
    "REFUSED_BY_PREFERENCE",
    "REFUSED_WITHOUT_FLAG",
    "UNWRITABLE_BODY",
    "FieldLuaGuard",
    "field_lua_records",
    "field_lua_sources",
    "guarded",
    "record_field_lua",
]

#: 画面の AI と外の AI へ返す断り 許し方は本人の設定 AI が読んで本人へ伝えられるように
#: 項目の名前まで書く
REFUSED_BY_PREFERENCE = tr_later(
    "欄の Lua（lua_script）の本文を置く・書き換える・別のクリップへ写す・切ってある物を入れるのは"
    " AI からはできません 画面の画素を読めるコードなので、人が設定パネルで行ってください"
    " AI に任せるときは、本人が 表示 → 設定… の「AI が作品の欄の Lua を書くのを許す」を入れます"
)
#: 記録に残せない本文への断り 単独のサロゲートは UTF-8 にできず、ハッシュも本文も残せない
UNWRITABLE_BODY = tr_later(
    "欄の Lua（lua_script）の本文に UTF-8 にできない文字（対になっていないサロゲート）が"
    "入っているので置けません 文字を直してから置き直してください"
)
#: CLI へ返す断り CLI は設定を見ないので、付ける引数を案内する
REFUSED_WITHOUT_FLAG = tr_later(
    "欄の Lua（lua_script）の本文を置く・書き換える・別のクリップへ写す・切ってある物を入れるのは"
    " --allow-field-lua を付けたときだけできます 画面の画素を読めるコードなので、走らせてよい"
    "本文かを確かめてから付けて打ち直してください"
)

#: 許したときに置いた本文の記録 置き場は設定と同じ（:func:`config_root`） 消せる控えの置き場に
#: 置くと、片付けで誰が書いたかの記録まで消える
FIELD_LUA_RECORD_FILE = "ai_field_lua.json"
#: 記録の件数の上限 AI に Lua を任せる人の所で、ファイルが膨らみ続けないように
KEEP_RECORDS = 500
#: 1 つの本文で残す文字の上限 本文はふつう数十行 長い物は頭だけ残し、全体はハッシュで見分ける
KEEP_CHARS = 20_000


def _effects(project: Project) -> Iterator[Effect]:
    """作品の中のエフェクトすべて（本編と場面 トラック・クリップ・後の場面・縁取りの層）"""
    for timeline in (project.timeline, *(scene.timeline for scene in project.scenes)):
        for track in timeline.tracks:
            yield from track.effects
            for clip in track.clips:
                yield from clip.effects
                yield from clip.after_effects
                if clip.source is not None:
                    for stroke in clip.source.strokes:
                        yield from stroke.effects


def field_lua_sources(project: Project) -> set[str]:
    """作品の中の欄の Lua の本文（空でない物）"""
    found: set[str] = set()
    for effect in _effects(project):
        if effect.kind != SCRIPT_CONTROL_KIND:
            continue
        source = effect.params.get(SCRIPT_SOURCE, "")
        if isinstance(source, str) and source.strip():
            found.add(source)
    return found


#: 列の中の欄の Lua の鍵 （入れたタイムライン（本編は ``None``）, 列を持つクリップ, 列, 本文,
#: 列の中で同じ本文の何個目か）
#: クリップは割った片を割った元へ戻した ID 同じ列に同じ本文の欄をもう 1 つ足す・入れるのも
#: 新しい鍵になる 描く側は列を順に走らせるので、2 つ目は別の段の絵と値の上でもう 1 度走る
_ListKey = tuple[SceneId | None, ClipId, str, str, int]
#: 走る所の鍵 列の中の欄の Lua の鍵と、その列を走らせる絵のクリップ（割った片は割った元の ID）
#: 走らせるクリップが列を持つクリップと違うのは 1 本ずつに掛けるグループ制御だけ 並べ替えで
#: 受け持つ相手が替われば、走る数が同じでも別の素材の上で走るので、新しい鍵になる
#: （PR #649 の 21 回目のレビュー）
_RunKey = tuple[SceneId | None, ClipId, str, str, int, ClipId]


#: 背景の組 描く順の（クリップ（割った片は割った元）, 素材の中身の印） 印は素材の今のファイルの
#: 場所 素材を持たないクリップ（テキスト・図形）は空 ファイルが見つからない素材のクリップは
#: 読める絵を持たないので入れない 素材を付け替えると、素材とクリップの ID はそのままで読む画素が
#: 別のファイルになるので、印が替われば新しく走る所になる 欠けた側へ替わるだけ（読む物が減る）は
#: 組から抜けるだけなので、減るだけの決まりで通る（PR #649 の 26 回目のレビュー）
#: 欄を持つクリップ自身の素材も、組の最後に同じ印で入れる
_Backdrop = tuple[tuple[ClipId, str], ...]

#: 背景の組を測る足場 （合成の範囲のトラック（本の並びのまま 外の重ねは ``None``）,
#: 測る絵のトラック, 頭, 終わり, 測る絵のクリップ（割った片は割った元））
#: 背景の組は、合成の範囲の中で測る絵のトラックより先に描かれ、時間の重なる絵のクリップ
#: 1 枚にまとめるグループ制御の中で走る列はまとめる中の重ねだけを読み、グループ制御自身の列は
#: 外の重ね（グループ制御の下）を読む 範囲を分けないと、中で走る列の背景に外の絵が入り、
#: 入力の変わらない外の移動まで断る（PR #649 の 24 回目のレビュー）
_Anchor = tuple[tuple[TrackId, ...] | None, TrackId, int, int, ClipId]


@dataclass(slots=True)
class _Local:
    """1 本のタイムラインの中だけを見た走る所（入れ子のシーンの中は見ない）"""

    #: 走る所 → そのタイムラインを描く深さがいくつまでなら走るか
    runs: dict[_RunKey, int]
    #: 走る所 → 背景の組を測る足場（:data:`_Anchor`） 欄の Lua は下に描いた絵（frm）を読むので、
    #: 背景の組が替われば同じ列でも別の入力になる（PR #649 の 23 回目のレビュー）
    anchors: dict[_RunKey, set[_Anchor]] = field(default_factory=dict)
    #: 走る所 → 背景の組（:func:`_backdrops` が足場から作る）
    backdrops: dict[_RunKey, _Backdrop] = field(default_factory=dict)


def _keys(
    scene: SceneId | None, owner: ClipId, name: str, effects: Iterable[Effect]
) -> list[_ListKey]:
    """1 つの列の中で走る欄の Lua の鍵 切った物と空の本文は何も走らせない"""
    keys: list[_ListKey] = []
    seen: Counter[str] = Counter()
    for effect in effects:
        if not effect.enabled or effect.kind != SCRIPT_CONTROL_KIND:
            continue
        source = effect.params.get(SCRIPT_SOURCE, "")
        if isinstance(source, str) and source.strip():
            keys.append((scene, owner, name, source, seen[source]))
            seen[source] += 1
    return keys


class _Walk:
    """1 本のタイムラインを、描く側（``_compose_tracks`` と ``_compose_visible``）と同じ順と
    同じ判定でたどる 描く側を写した別の決まりを持たないよう、分け方は描く側の並びのまま置く

    描く側が走らせない列は数えない トラックの列（描く側は読まない）、場面切り替えでない
    クリップの後の場面の列（読むのは ``_draw_transition`` だけ）、縁取りの層の列（層は
    :func:`~sashimono.effects.strokes.takes_stroke_effect` の種類だけを掛ける） 数えると、
    走らない欄の Lua のミュートを外すだけの編集を断る
    """

    def __init__(
        self,
        project: Project,
        scene: SceneId | None,
        timeline: Timeline,
        canonical: Callable[[ClipId], ClipId],
    ) -> None:
        self._project = project
        self._scene = scene
        self._canonical = canonical
        # グループ制御が受け持つ本数は、描かないトラックも含めた並びで数える（描く側と同じ）
        self._order = timeline.picture_tracks()
        self.local = _Local({})

    def _note(self, keys: Iterable[_ListKey], target: ClipId, limit: int, anchor: _Anchor) -> None:
        for key in keys:
            slot = (*key, target)
            if limit > self.local.runs.get(slot, -1):
                self.local.runs[slot] = limit
            self.local.anchors.setdefault(slot, set()).add(anchor)

    def _anchor(self, scope: tuple[TrackId, ...] | None, track: Track, clip: Clip) -> _Anchor:
        return (
            scope,
            track.id,
            clip.timeline_start,
            clip.timeline_end,
            self._canonical(clip.id),
        )

    def _own(self, clip: Clip, name: str = "clip") -> list[_ListKey]:
        effects = clip.after_effects if name == "after" else clip.effects
        return _keys(self._scene, self._canonical(clip.id), name, effects)

    def picture(
        self,
        clip: Clip,
        extra: int,
        groups: Iterable[tuple[Track, Clip]],
        anchor: _Anchor,
    ) -> None:
        """絵を描くクリップ（シーン・フィルタ・素材・生成物）を ``extra`` 段深く描く

        シーンは描く側の ``_draw_scene`` が深さの上限で止め、止めると自分の列も走らない
        ほかのクリップは深さで止めない（止めるのは包むシーン・グループの側）
        """
        owner = self._canonical(clip.id)
        # シーンは自分の列も含めて 1 段深い所で止まる
        limit = MAX_SCENE_DEPTH - extra - (1 if clip.scene_id is not None else 0)
        self._note(self._own(clip), owner, limit, anchor)
        for _, group in groups:
            # グループ制御の列は、受け持つクリップとグループ制御の重なる時刻にだけ走る クリップの
            # 全長で測ると、置いた場面の頭出しを替えてグループ制御の掛かる時刻を描かせても、
            # 前と同じ区間に掛かって見え、前は走っていなかったグループ制御の欄の Lua が走る
            # （PR #649 の 38 回目のレビュー）
            scope, track, start, end, target = anchor
            shared = (
                scope,
                track,
                max(start, group.timeline_start),
                min(end, group.timeline_end),
                target,
            )
            self._note(self._own(group), owner, limit, shared)

    def transition(self, clip: Clip, extra: int, anchor: _Anchor) -> None:
        """場面切り替え 描く側は深さの上限で何もせずに返す 前の場面と後の場面の列が走る"""
        owner = self._canonical(clip.id)
        limit = MAX_SCENE_DEPTH - extra - 1
        self._note(self._own(clip), owner, limit, anchor)
        self._note(self._own(clip, "after"), owner, limit, anchor)

    def _groups(self, track: Track, frame: int, drawn: set[TrackId]) -> list[tuple[Track, Clip]]:
        """描く側と同じく、1 本ずつに掛けるグループ制御だけ（まとめる物は自分で描く）"""
        return applied_groups(self._order, track.id, frame, drawn)

    def frame(
        self,
        tracks: list[Track],
        frame: int,
        extra: int,
        scope: tuple[TrackId, ...] | None = None,
    ) -> set[ClipId]:
        """``frame`` の絵を、描く側の ``_compose_visible`` と同じ分け方でたどる 描いたクリップ
        （割った片は割った元の ID 1 枚にまとめた中の物も）を返す ``scope`` は合成の範囲
        （1 枚にまとめる中なら受け持つトラック 外の重ねは ``None``）
        """
        visible = [
            (track, clip)
            for track in tracks
            if (clip := track.clip_at(frame)) is not None and self._project.draws_clip(track, clip)
        ]
        drawn = {track.id for track in tracks}
        together = composites(self._order, tracks, visible, frame, stands=stands_in_3d)
        bundled: set[TrackId] = set()
        painted: set[ClipId] = set()
        for track, clip in visible:
            if track.id in bundled:
                continue
            # 立体の効果を積んだまとめる物は、カメラ制御が撮らなければ中を集めず、自分だけを
            # 立体のクリップとして描く 中の物は外の重ねで描かれる（:func:`composites`）
            alone = group_as_one(clip) and track.id not in together.members
            if clip.is_group and not alone:
                if group_as_one(clip):
                    # 1 枚にまとめるグループ制御は、受け持つトラックを 1 段深く描いてから
                    # 自分の列を掛ける 描く側は深さの上限で中も自分の列も描かずに返す
                    targets = list(together.members[track.id])
                    bundled.update(other.id for other in targets)
                    limit = MAX_SCENE_DEPTH - extra - 1
                    if targets and limit >= 0:
                        owner = self._canonical(clip.id)
                        inner = self.frame(
                            targets, frame, extra + 1, tuple(other.id for other in targets)
                        )
                        # まとめた絵は受け持つトラックの中で描いたクリップから作る 並べ替えや
                        # 足したクリップで中身が替われば、同じ列が別の素材の上で走るので、
                        # 中で描いたクリップごとに走る所を分ける（PR #649 の 22 回目のレビュー）
                        lists = [self._own(clip)]
                        controls = self._groups(track, frame, drawn)
                        lists.extend(self._own(group) for _, group in controls)
                        # グループ制御の列はまとめた絵を外の重ねへ置く所で走り、外の下の絵を読む
                        anchor = self._anchor(scope, track, clip)
                        for keys in lists:
                            for target in (owner, *inner):
                                self._note(keys, target, limit, anchor)
                        painted.add(owner)
                        painted |= inner
                continue
            painted.add(self._canonical(clip.id))
            anchor = self._anchor(scope, track, clip)
            if clip.is_transition:
                self.transition(clip, extra, anchor)
            elif clip.is_filter:
                # フィルタにはグループ制御を当てない（描く側も当てる前に分ける）
                self.picture(clip, extra, (), anchor)
            else:
                self.picture(clip, extra, self._groups(track, frame, drawn), anchor)
        return painted


def _spans(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """重なる区間をまとめて、頭の順に並べる"""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _leaves(clip: Clip, spans: list[tuple[int, int]]) -> bool:
    """``clip`` の範囲に、``spans`` のどれにも入らない時刻があるか"""
    cursor = clip.timeline_start
    for start, end in spans:
        if cursor >= clip.timeline_end:
            return False
        if end <= cursor:
            continue
        if start > cursor:
            return True
        cursor = end
    return cursor < clip.timeline_end


def _scan(
    project: Project,
    scene: SceneId | None,
    timeline: Timeline,
    canonical: Callable[[ClipId], ClipId],
    marks: _Marks,
) -> _Local:
    """1 本のタイムラインの走る所 描く側と同じく、映るトラック
    （:meth:`Timeline.active_picture_tracks`）の描くクリップ（:meth:`Project.draws_clip`）だけ

    グループ制御の掛かる所は時刻で変わるので、グループ制御のある時刻はクリップの切れ目ごとに
    1 度ずつ描く側の分け方でたどる（切れ目の間は、どのトラックも同じクリップを描く）
    グループ制御の無い時刻のクリップは、どれもそのまま描かれる 時刻を 1 つずつたどらないのは、
    グループ制御の無い作品で重さを増やさないため
    """
    walk = _Walk(project, scene, timeline, canonical)
    tracks = list(timeline.active_picture_tracks())
    groups = _spans(
        (clip.timeline_start, clip.timeline_end)
        for track in tracks
        for clip in track.clips
        if clip.is_group and project.draws_clip(track, clip)
    )
    for track in tracks:
        for clip in track.clips:
            if clip.is_group or not project.draws_clip(track, clip) or not _leaves(clip, groups):
                continue
            anchor = walk._anchor(None, track, clip)
            if clip.is_transition:
                walk.transition(clip, 0, anchor)
            else:
                walk.picture(clip, 0, (), anchor)
    if groups:
        starts = [start for start, _ in groups]
        edges = {
            edge
            for track in tracks
            for clip in track.clips
            for edge in (clip.timeline_start, clip.timeline_end)
        }
        for frame in sorted(edges):
            at = bisect_right(starts, frame) - 1
            if at >= 0 and frame < groups[at][1]:
                walk.frame(tracks, frame, 0)
    local = walk.local
    local.backdrops = _backdrops(project, tracks, local.anchors, canonical, marks)
    return local


class _Marks:
    """クリップの素材の中身の印（:data:`_Backdrop`）と、シーンのクリップが描く中身

    ファイルの有無は素材ごとに、シーンの中身はシーンごとに 1 度だけ作る（作品を 1 度見る間だけ
    覚える） 持ち出し用に作品へ入れた素材（``packed``）は、ファイルが無くても読める
    """

    def __init__(self, project: Project, canonical: Callable[[ClipId], ClipId]) -> None:
        self._project = project
        self._canonical = canonical
        self._media = {item.id: item for item in project.media}
        self._known: dict[MediaId, str | None] = {}
        self._scenes: dict[tuple[SceneId, tuple[int, int]], _Backdrop] = {}

    def __call__(self, clip: Clip) -> str | None:
        """素材の印 素材を持たないクリップは空 見つからない素材は ``None``"""
        if clip.media_id is None:
            return ""
        if clip.media_id not in self._known:
            item = self._media.get(clip.media_id)
            if item is None:
                self._known[clip.media_id] = None
            else:
                place = Path(item.path)
                try:
                    present = bool(item.packed) or place.is_file()
                except OSError:
                    present = False
                self._known[clip.media_id] = str(place) if present else None
        return self._known[clip.media_id]

    def inside(self, clip: Clip, begin: int, end: int) -> _Backdrop:
        """シーンのクリップが、外の時刻 ``[begin, end)`` の間に描く中身（クリップと素材の印
        入れ子のシーンも :data:`MAX_SCENE_DEPTH` まで） シーンでなければ空

        シーンのクリップの ID と印だけを見ると、AI がシーンの中へ素材を置いても背景の組が同じに
        見え、外の欄の Lua が読む画素が増えても通った（PR #649 の 28 回目のレビュー） シーン全体で
        数えると、シーンの中のクリップを外の欄が走る時刻へ動かしても組が同じに見えた（29 回目）
        中の時刻は描く側と同じく、シーンのクリップの位置・頭出し・速さ（:meth:`Clip.picture_time`）
        で外の時刻へ写し、外の範囲と重なる物だけを入れる シーンと範囲ごとに 1 度だけ作る
        """
        window = self.window(clip, begin, end)
        if clip.scene_id is None or window is None:
            return ()
        return self._scene(clip.scene_id, window, ())

    def window(self, clip: Clip, begin: int, end: int) -> tuple[int, int] | None:
        """外の時刻 ``[begin, end)`` のうちクリップが描く所を、クリップの中の時刻へ写した範囲
        重ならなければ ``None`` 速さが負でも止めた絵でも、写した両端の小さい方から大きい方まで
        """
        low, high = max(begin, clip.timeline_start), min(end, clip.timeline_end)
        if low >= high:
            return None
        rate = self._project.rate
        first = seconds_to_frame(clip.picture_time(low - clip.timeline_start, rate), rate)
        last = seconds_to_frame(clip.picture_time(high - 1 - clip.timeline_start, rate), rate)
        return min(first, last), max(first, last) + 1

    def _scene(
        self, scene_id: SceneId, window: tuple[int, int], stack: tuple[SceneId, ...]
    ) -> _Backdrop:
        known = self._scenes.get((scene_id, window))
        if known is not None:
            return known
        scene = self._project.find_scene(scene_id)
        # 描く側は深さの上限で中を描かない 循環も同じ所で止まる
        if scene is None or scene_id in stack or len(stack) >= MAX_SCENE_DEPTH:
            return ()
        begin, end = window
        entries: dict[tuple[ClipId, str], None] = {}
        for track in scene.timeline.active_picture_tracks():
            for clip in track.clips:
                if not self._project.draws_clip(track, clip):
                    continue
                if clip.is_group or clip.is_transition or clip.is_filter:
                    continue
                if not (clip.timeline_start < end and begin < clip.timeline_end):
                    continue
                mark = self(clip)
                if mark is None:
                    continue
                entries[(self._canonical(clip.id), mark)] = None
                inner = self.window(clip, begin, end)
                if clip.scene_id is not None and inner is not None:
                    entries.update(
                        dict.fromkeys(self._scene(clip.scene_id, inner, (*stack, scene_id)))
                    )
        found = tuple(entries)
        if not stack:
            # 上から入った時だけ覚える 途中で深さや循環で切った中身は、入り方で変わる
            self._scenes[(scene_id, window)] = found
        return found


def _backdrops(
    project: Project,
    tracks: list[Track],
    anchors: Mapping[_RunKey, set[_Anchor]],
    canonical: Callable[[ClipId], ClipId],
    marks: _Marks,
) -> dict[_RunKey, _Backdrop]:
    """走る所ごとの背景の組 足場（:data:`_Anchor`）の合成の範囲の中で、測る絵より先に描かれ、
    時間の重なる絵のクリップ（描く順）

    足場ごとに 1 度だけ作る（足場はクリップごとで、フレームごとに作ると重い） 絵を持たない
    クリップ（グループ制御・場面切り替え・フィルタ）は素材ではないので入れない
    """
    if not anchors:
        return {}
    order = {track.id: index for index, track in enumerate(tracks)}
    imprints: dict[ClipId, str | None] = {}
    #: 割った片ごとのシーンのクリップ（割った元の ID で引く） 片ごとに頭出しが違う
    scenes: dict[ClipId, list[Clip]] = {}
    pictures = []
    for track in tracks:
        for clip in track.clips:
            if not project.draws_clip(track, clip):
                continue
            owner = canonical(clip.id)
            imprints[owner] = marks(clip)
            if clip.scene_id is not None:
                scenes.setdefault(owner, []).append(clip)
            if not (clip.is_group or clip.is_transition or clip.is_filter):
                pictures.append(
                    (order[track.id], clip.timeline_start, clip.timeline_end, track.id, owner)
                )
    pictures.sort()
    measured: dict[_Anchor, _Backdrop] = {}

    def measure(anchor: _Anchor) -> _Backdrop:
        scope, at, begin, stop, self_id = anchor
        within = None if scope is None else set(scope)
        seen: dict[tuple[ClipId, str], None] = {}
        for index, start, end, track, owner in pictures:
            if index >= order.get(at, -1):
                break
            if owner == self_id or (within is not None and track not in within):
                continue
            imprint = imprints.get(owner)
            if imprint is not None and start < stop and begin < end:
                seen[(owner, imprint)] = None
                # シーンのクリップは、外の欄が走る範囲の間に中で描く物も読む
                for piece in scenes.get(owner, ()):
                    seen.update(dict.fromkeys(marks.inside(piece, begin, stop)))
        # 欄を持つクリップ自身の素材と、シーンなら中身 替われば同じ列が別の画素の上で走る
        own = imprints.get(self_id)
        if own:
            seen[(self_id, own)] = None
        for piece in scenes.get(self_id, ()):
            seen.update(dict.fromkeys(marks.inside(piece, begin, stop)))
        return tuple(seen)

    found: dict[_RunKey, _Backdrop] = {}
    for run, places in anchors.items():
        merged: dict[tuple[ClipId, str], None] = {}
        for anchor in sorted(places, key=lambda place: (order.get(place[1], -1), place[2])):
            if anchor not in measured:
                measured[anchor] = measure(anchor)
            merged.update(dict.fromkeys(measured[anchor]))
        found[run] = tuple(merged)
    return found


def _grows(before: _Backdrop, after: _Backdrop) -> bool:
    """背景の組が ``before`` から増えたか、残った物の順が替わったか 減るだけなら増えていない

    減るだけ（下のクリップを消す・欄のクリップを縮める）は読む素材が増えないので通す
    """
    known = set(before)
    if any(owner not in known for owner in after):
        return True
    kept = set(after)
    return [owner for owner in before if owner in kept] != list(after)


#: 作品の中の走る所の見え方 走る所 → 背景の組
#: 走る所の有る無しだけを見て、道の数（置いた場面を何度描くか）は数えない 場面の中の走る所は
#: 場面を開けば走るので、根の場面から深さ 0 で必ず入る 置き方で描く時刻が変わる所は、数えて
#: 比べる代わりに形で断る（:func:`_retimed`） 数えて比べる作りは、道の数と描く時刻の区間の和の
#: 数え方で回ごとに穴が出た（PR #649 の 37〜39 回目のレビュー）
_RunView = dict[_RunKey, _Backdrop]


def _run_view(
    project: Project, canonical: Callable[[ClipId], ClipId] = lambda clip: clip
) -> _RunView:
    """作品の中で欄の Lua が走る所と、その背景の組

    タイムライン（本編と場面）ごとに 1 度だけ見る（:func:`_scan`） 場面は開いて見られるので、
    どの場面も深さ 0 の根になる 1 枚にまとめるグループ制御が同じタイムラインの中で深くする分は
    描く側と同じく :data:`MAX_SCENE_DEPTH` で止める（:class:`_Walk`）
    """
    timelines: dict[SceneId | None, Timeline] = {None: project.timeline}
    timelines.update((scene.id, scene.timeline) for scene in project.scenes)
    marks = _Marks(project, canonical)
    view: _RunView = {}
    for key, timeline in timelines.items():
        local = _scan(project, key, timeline, canonical, marks)
        for run, limit in local.runs.items():
            if limit >= 0:
                view[run] = local.backdrops.get(run, ())
    return view


def _own_lua(clip: Clip) -> set[str]:
    """クリップ自身の列（前と後の場面の列）で走りうる欄の Lua の本文"""
    return {
        key[3]
        for name, effects in (("clip", clip.effects), ("after", clip.after_effects))
        for key in _keys(None, clip.id, name, effects)
    }


#: クリップの形のうち、描く時刻と描くかどうかを決める物 （トラック, 描くか, 有効か, 速さ,
#: 止める時刻, 置く場面, 素材, 絵を出すか, 中身の種類, グループ制御の受け持つ本数, まとめるか）
_Static = tuple[object, ...]
#: 割った片をつないだ 1 続きの形 （:data:`_Static`, 頭, 終わり, 素材の読み始め）
_Segment = tuple[_Static, int, int, Fraction]
#: クリップの描く時刻の形 （つないだ形の並び, 掛かるグループ制御（割った元の ID, まとめるか））
_Shape = tuple[tuple[_Segment, ...], frozenset[tuple[ClipId, bool]]]


class _Shapes:
    """作品の中のクリップの描く時刻の形と、編集の及ぶ先の欄の Lua（:func:`_retimed`）"""

    def __init__(self, project: Project, canonical: Callable[[ClipId], ClipId]) -> None:
        self._project = project
        self._timelines: dict[SceneId | None, Timeline] = {None: project.timeline}
        self._timelines.update((scene.id, scene.timeline) for scene in project.scenes)
        #: （タイムライン, 割った元の ID） → 片とそのトラック
        self.pieces: dict[tuple[SceneId | None, ClipId], list[tuple[Track, Clip]]] = {}
        #: どこかのシーンのクリップが置いている場面
        self.placed: set[SceneId] = set()
        self._canonical = canonical
        #: タイムラインごとのグループ制御（トラック, クリップ）と、受け持ちを数えるトラックの並び
        self._groups: dict[SceneId | None, list[tuple[Track, Clip]]] = {}
        self._orders = {key: timeline.picture_tracks() for key, timeline in self._timelines.items()}
        for key, timeline in self._timelines.items():
            groups = self._groups.setdefault(key, [])
            for track in timeline.tracks:
                for clip in track.clips:
                    self.pieces.setdefault((key, canonical(clip.id)), []).append((track, clip))
                    if clip.scene_id is not None:
                        self.placed.add(clip.scene_id)
                    if clip.is_group:
                        groups.append((track, clip))
        self._reach: dict[tuple[SceneId, int], frozenset[str]] = {}
        self._active = {
            key: {track.id for track in timeline.active_picture_tracks()}
            for key, timeline in self._timelines.items()
        }

    def _static(self, key: SceneId | None, track: Track, clip: Clip) -> _Static:
        drawn = track.id in self._active[key] and self._project.draws_clip(track, clip)
        source = clip.source
        params = source.params if source is not None else {}
        return (
            track.id,
            drawn,
            clip.enabled,
            clip.speed,
            clip.hold_at,
            clip.scene_id,
            clip.media_id,
            clip.show_picture,
            source.kind if source is not None else None,
            params.get(GROUP_LAYERS) if clip.is_group else None,
            params.get(GROUP_AS_ONE) if clip.is_group else None,
            clip.group_target,
        )

    def shape(self, place: tuple[SceneId | None, ClipId]) -> _Shape:
        """割った片を、割る前の 1 本に戻した形と、掛かるグループ制御 割るだけなら割る前と同じ形

        掛かるグループ制御も比べる トラックの並べ替えは片の形を変えないが、1 枚にまとめる
        グループ制御の受け持ちから外れると描く深さが浅くなり、深さの上限で止まっていた場面の
        中の欄の Lua が走り始める（PR #649 の 40 回目のレビュー） 受け持ちの変わらない並べ替えは
        同じ形になって通る

        つなぐのは、前の片の終わりから次の片が始まり、素材の読み始めが前の片の進んだ分だけ
        進んでいて（割る命令と同じ :func:`_reads_source_time` の数え方）、ほかの形が同じ時だけ
        描く時刻が 1 枚も変わらない時だけ同じに見える
        """
        rate = self._project.rate
        segments: list[_Segment] = []
        ended: Fraction | None = None
        for track, clip in sorted(
            self.pieces.get(place, ()), key=lambda pair: pair[1].timeline_start
        ):
            static = self._static(place[0], track, clip)
            if segments and ended is not None:
                last = segments[-1]
                if last[0] == static and last[2] == clip.timeline_start and ended == clip.source_in:
                    segments[-1] = (static, last[1], clip.timeline_end, last[3])
                    ended = clip.source_in + self._consumed(clip, rate)
                    continue
            segments.append((static, clip.timeline_start, clip.timeline_end, clip.source_in))
            ended = clip.source_in + self._consumed(clip, rate)
        return tuple(segments), self._controllers(place)

    def _controllers(self, place: tuple[SceneId | None, ClipId]) -> frozenset[tuple[ClipId, bool]]:
        """片のどれかに掛かり得るグループ制御（割った元の ID と、1 枚にまとめるか）

        対象から外した物（``group_target``）も届くだけで数える 1 枚の絵に入っていれば、直に
        掛からないグループ制御もまとめた絵ごと掛かる 多めに数えて困るのは断る側だけ
        """
        key = place[0]
        order = self._orders.get(key)
        found: set[tuple[ClipId, bool]] = set()
        if order is None:
            # 片側にしか無い場面（足した・消した場面） 形は片の有る無しで違う
            return frozenset(found)
        for track, clip in self.pieces.get(place, ()):
            for group_track, group in self._groups[key]:
                if (
                    group is not clip
                    and group.overlaps(clip.timeline_start, clip.timeline_end)
                    and group_reaches(order, group_track.id, group, track.id)
                ):
                    found.add((self._canonical(group.id), group_as_one(group)))
        return frozenset(found)

    def _consumed(self, clip: Clip, rate: FrameRate) -> Fraction:
        if not _reads_source_time(self._project, clip):
            return Fraction(0)
        return clip.duration * rate.frame_duration * clip.speed

    def reach(self, scene: SceneId, level: int = 1) -> frozenset[str]:
        """場面を置いた所から ``level`` 段目に描く場面の中と、その先の :data:`MAX_SCENE_DEPTH`
        段目までの場面の中にある欄の Lua の本文

        置いたクリップがどの深さにあるかは置き方で変わるので、いちばん浅い所（深さ 0）に
        置いたとみなす 場面と段ごとに 1 度だけ作るので、同じ場面を何度置いても重くならない
        """
        known = self._reach.get((scene, level))
        if known is not None:
            return known
        timeline = self._timelines.get(scene)
        found: set[str] = set()
        if timeline is not None:
            for track in timeline.tracks:
                for clip in track.clips:
                    # 1 段深く描く物（シーン・場面切り替え・1 枚にまとめるグループ制御）は、
                    # 深さの上限の段では描く側が自分の列も走らせずに返す（:class:`_Walk`）
                    # 集めると、描かれない欄の Lua のために置き方の手直しまで断る
                    deeper = (
                        clip.scene_id is not None
                        or clip.is_transition
                        or (clip.is_group and group_as_one(clip))
                    )
                    if level < MAX_SCENE_DEPTH or not deeper:
                        found |= _own_lua(clip)
                    if clip.scene_id is not None and level < MAX_SCENE_DEPTH:
                        found |= self.reach(clip.scene_id, level + 1)
        result = frozenset(found)
        self._reach[(scene, level)] = result
        return result

    def _inner(self, clip: Clip) -> set[str]:
        """クリップ自身の列と、シーンなら中の場面の欄の Lua"""
        found = _own_lua(clip)
        if clip.scene_id is not None:
            found |= self.reach(clip.scene_id)
        return found

    def touches(self, place: tuple[SceneId | None, ClipId], placed: set[SceneId]) -> set[str]:
        """``place`` のクリップの描く時刻が替わった時に、走る時刻が変わりうる欄の Lua の本文

        シーンのクリップは中の場面 グループ制御は自身と受け持つクリップ（シーンなら中も）
        ほかのクリップは、どこかに置いた場面の中にある時だけ、自身と掛かるグループ制御の列
        置いた場面の中の時刻は、置いたクリップが描く時刻だけが走るので、動かすと走る時刻が
        増えうる 本編と置いていない場面は、根から全部の時刻を描くので、動かしても走る時刻は
        そのクリップの時刻のまま（下に読む絵が替われば背景の組が見る）
        """
        found: set[str] = set()
        key = place[0]
        timeline = self._timelines.get(key)
        # 足した・消した場面の中は片方の作品にしか無い 無い側は及ぶ先も無い
        if timeline is None:
            return found
        order = timeline.picture_tracks()
        for track, clip in self.pieces.get(place, ()):
            if clip.scene_id is not None:
                found |= self._inner(clip)
            elif clip.is_group:
                found |= _own_lua(clip)
                for other in timeline.tracks:
                    if not group_reaches(order, track.id, clip, other.id):
                        continue
                    for target in other.clips:
                        if target.overlaps(clip.timeline_start, clip.timeline_end):
                            found |= self._inner(target)
            elif key is not None and key in placed:
                found |= _own_lua(clip)
                for group_track in timeline.tracks:
                    for group in group_track.clips:
                        if (
                            group.is_group
                            and group.overlaps(clip.timeline_start, clip.timeline_end)
                            and group_reaches(order, group_track.id, group, track.id)
                        ):
                            found |= _own_lua(group)
        return found


def _retimed(before: Project, after: Project, canonical: Callable[[ClipId], ClipId]) -> set[str]:
    """編集が描く時刻の形（置く時刻・長さ・頭出し・速さ・トラック・有効と無効・描くか・置く
    場面・足す・消す）を替えたクリップのうち、及ぶ先に欄の Lua がある物の本文

    割るだけの編集（:meth:`_Shapes.shape` が同じ）は入れない 走る数を数えて比べると、置いた
    場面のどの時刻を描くかの数え方で穴が出るので、及ぶ先に欄の Lua があれば形だけで断る
    （PR #649 の 39 回目のレビュー）
    """
    earlier = _Shapes(before, canonical)
    later = _Shapes(after, canonical)
    placed = earlier.placed | later.placed
    found: set[str] = set()
    for place in earlier.pieces.keys() | later.pieces.keys():
        if earlier.shape(place) == later.shape(place):
            continue
        found |= earlier.touches(place, placed)
        found |= later.touches(place, placed)
    return found


def _canonical(pieces: Mapping[ClipId, ClipId]) -> Callable[[ClipId], ClipId]:
    """割った片を割った元の ID へ戻す関数"""

    def canonical(clip: ClipId) -> ClipId:
        seen: set[ClipId] = set()
        while clip in pieces and clip not in seen:
            seen.add(clip)
            clip = pieces[clip]
        return clip

    return canonical


def new_runs(before: Project, after: Project, pieces: Mapping[ClipId, ClipId]) -> set[str]:
    """``after`` で欄の Lua が新しく走る所か、走る時刻が変わりうる所の本文 本文が前から作品に
    あっても入る

    線は「同じ物（クリップ）の同じ列が、同じ有効な本文を、描かれる所で持ち続けるか」と
    「描く時刻を選ぶ物（置いた場面・グループ制御）の形を替えた先に欄の Lua があるか」で引く
    本編と置いていない場面で同じクリップを動かす・長さを変える・別のトラックへ移す・切る・
    ミュートするのは入れない 写す・貼る・別の物へ移す・切ってあった物を入れる・同じ列に
    もう 1 つ足す・無効のクリップを有効にする・映らないトラックを映す・欄の Lua を持つ 1 本
    ずつのグループ制御の下へクリップを足す・中に欄の Lua がある場面の置き方を替える・置く・
    消す・置いた場面の中の欄の Lua を動かすのは入る

    割った片は ``pieces``（割る命令が作った片と元 :func:`~sashimono.core.commands.noting_pieces`）
    で割った元の ID へ戻して比べる（前と後の両方 前の作品にも前の編集で割った片がある）
    割った片は元のクリップが走っていたフレームの続きで、断ると
    欄の Lua を持つ作品でカットや挿入の道具が使えない 置き場で見分けると、挿入貼り付けで元の
    置き場へ入った写しまで片に見える（PR #649 の 19 回目のレビュー）
    """
    canonical = _canonical(pieces)
    return _sources(_increased(before, after, canonical)) | _retimed(before, after, canonical)


def _increased(
    before: Project,
    after: Project,
    canonical: Callable[[ClipId], ClipId],
    allowed: _Allowance | None = None,
) -> set[_RunKey]:
    """``after`` で新しく走る所（:func:`_compared`）"""
    return _compared(_run_view(before, canonical), _run_view(after, canonical), allowed)


#: 人が置いた走る所 人の段ごとの走る所と背景の組
#: 走る所と背景の組は同じ段の対で許す 別々に許すと、ある段の走る所と別の段の背景の組を
#: 合わせた、人が一度も置いていない走る所が通る（PR #649 の 24 回目のレビュー）
_Allowance = Iterable[Mapping[_RunKey, _Backdrop]]


def _compared(
    earlier: _RunView, later: _RunView, allowed: _Allowance | None = None
) -> set[_RunKey]:
    """``later`` で新しく現れたか、背景の組が増えた・順が替わった走る所

    ``allowed`` に入る物（人の段のどれか 1 つが置いた走る所で、その段で見た背景の組から
    増えていない）は入れない
    """
    seen_by_person = list(allowed) if allowed is not None else []
    found: set[_RunKey] = set()
    for key, backdrop in later.items():
        grown = key not in earlier or _grows(earlier[key], backdrop)
        if not grown:
            continue
        if any(key in seen and not _grows(seen[key], backdrop) for seen in seen_by_person):
            continue
        found.add(key)
    return found


def _sources(runs: Iterable[_RunKey]) -> set[str]:
    return {key[3] for key in runs}


def _unwritable(sources: Iterable[str]) -> bool:
    """UTF-8 にできない本文（単独のサロゲート）があるか 記録はハッシュと本文を UTF-8 で残す"""
    for source in sources:
        try:
            source.encode("utf-8")
        except UnicodeEncodeError:
            return True
    return False


def _step_name(host: EditorHost, label: str) -> str:
    """当てた編集の取り消しの名前 履歴が付けた頭（〔外の AI …〕）ごと記録に残す

    道具が渡す名前だけでは、画面の AI・外の AI のどの接続が置いたかが記録から分からない
    指示の段の中なら、その中で積んだ最後の小さな段の名前を使う
    """
    document = host.document
    steps = document.steps_in_checkpoint
    if document.in_checkpoint and steps:
        return steps[-1]
    return document.undo_label or label


class FieldLuaGuard:
    """AI の道具に渡すホスト 編集を当てる前に、欄の Lua の新しい本文が現れないかを見る

    ほかは元のホストへそのまま渡す（:class:`EditorHost` は Protocol で、型で見分ける所は無い）
    """

    def __init__(self, host: EditorHost) -> None:
        self._host = host

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """試しに当てた作品に、当てる前に無かった欄の Lua の本文があれば当てずに断る

        受け口が許していれば（:attr:`EditorHost.allows_field_lua`）当てて、本文を記録に残す

        試しに当てられない（命令が弾く）ときは見ずに渡す 本当に当てる所が同じ訳で断る
        """
        document = self._host.document
        ledger = _observed(document)
        project = document.project
        scene = self._host.active_scene
        tried = project
        try:
            with noting_pieces() as pieces:
                for command in commands:
                    # 編集画面と同じく、開いているシーンの中で当てる（包まないと別の所へ当たる）
                    if scene is not None and not isinstance(command, InScene):
                        command = InScene(scene, command)
                    tried = command.apply(tried)
        except (ValueError, KeyError):
            with ledger.applying():
                self._host.apply_commands(commands, label)
            return
        placed = field_lua_sources(tried) - field_lua_sources(project)
        # 本文の一致だけで通すと、人が置いた本文を別のクリップへ写す・切ってあった物を入れるだけで、
        # 別の素材の上で画素を読ませられる（PR #649 の 18 回目のレビュー）
        canonical = _canonical({**ledger.lineage, **pieces})
        started = _sources(_increased(project, tried, canonical)) | _retimed(
            project, tried, canonical
        )
        if (placed or started) and not self._host.allows_field_lua:
            raise ToolError(self._host.field_lua_refusal)
        if _unwritable(placed | started):
            # 当ててから記録で落ちると、作品は変わったのに道具は断りを返し、記録も残らない
            # （PR #649 の 39 回目のレビュー）
            raise ToolError(UNWRITABLE_BODY)
        # 本当に当てる所でも割った片を覚える 試しに当てた片とは ID が違う（挿入は当てるたびに
        # 新しい ID を振る） 覚えないと、割った段を AI がやり直すとき片が新しい所に見える
        try:
            with noting_pieces() as real, ledger.applying():
                self._host.apply_commands(commands, label)
        finally:
            ledger.lineage.update(real)
        if placed or started:
            # 当てられた後にだけ残す 当てる所で断られた本文は作品に入っていない
            record_field_lua(_step_name(self._host, label), placed | started)

    def undo(self) -> None:
        """AI の取り消しも、戻した後の作品を当てる前と同じ判定に通す（PR #649 の 20 回目のレビュー）

        通さないと、許していない時でも、前に許して AI が置いた段を取り消し・やり直しで戻すだけで、
        人が置いた事の無い本文が再び走る
        """
        document = self._host.document
        self._restoring(document.undo_target, document.undo_label, self._host.undo)

    def redo(self) -> None:
        """AI のやり直しも同じ判定に通す（:meth:`undo` と同じ訳）"""
        document = self._host.document
        self._restoring(document.redo_target, document.redo_label, self._host.redo)

    def _restoring(
        self, target: Project | None, label: str | None, step: Callable[[], None]
    ) -> None:
        """戻る先で増える走る所のうち、人が置いた事の無い物だけを見る

        人が置いた走る所（:class:`_Ledger`）まで断ると、AI が人の欄の Lua を持つクリップを
        消した・欄を切った段を取り消すだけの手が通らない 人の物を元へ戻すだけで、新しく
        走る物は無い 戻した後に見るのでは遅い 画面は戻した所で作品をプレビューへ渡し、
        欄の Lua が走る
        """
        document = self._host.document
        ledger = _observed(document)
        project = document.project
        if target is None or target is project:
            step()
            return
        placed = field_lua_sources(target) - field_lua_sources(project) - ledger.sources
        canonical = _canonical(ledger.lineage)
        # 描く時刻の形を替える所は人の物でも許さない 人の段で見た形を覚えて比べると、
        # 数えて比べる作りと同じく比べ方の穴が出る 人が置き直せば通る
        started = _sources(
            _increased(project, target, canonical, allowed=ledger.allowance())
        ) | _retimed(project, target, canonical)
        if (placed or started) and not self._host.allows_field_lua:
            raise ToolError(self._host.field_lua_refusal)
        if _unwritable(placed | started):
            raise ToolError(UNWRITABLE_BODY)
        step()
        if placed or started:
            record_field_lua(label or "", placed | started)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


#: 人の段の前後を溜めておく数の上限 守りが呼ばれるまで溜め、呼ばれた時にまとめて数える
#: 越えたら古い段からその場で数えて人の物へ畳む（捨てると人の物が減り、人の欄を AI が消した
#: 段を取り消せなくなる） 上限を置かないと、AI を呼ばずに長く編集する間に古い作品を抱え続ける
KEEP_STEPS = 200


@dataclass(slots=True)
class _Credit:
    """人の段 1 つが人の物へ足した分（:class:`_Ledger`）"""

    #: 段の番号（:meth:`Document.watch_steps`） 戻された段の分を後で外すのに使う
    serial: int
    #: 足した走る所と、その段で見た背景の組
    runs: _RunView
    sources: set[str]
    #: 作品を開いた（最初に見た・差し替えた）時の分か ここから後の分だけが今の作品の物
    opened: bool = False


@dataclass(slots=True)
class _Ledger:
    """作品（:class:`Document`）ごとに守りが覚えておく物

    人が置いた走る所は、人の段（:class:`~sashimono.core.commands.Author` が人の段 アプリが
    自分で当てた変更も人の側）が実際に増やした走る所と本文だけ 履歴の段ごとに前後を比べて
    増えた分を足す（:meth:`Document.watch_steps`） 作品が変わった事だけで中の物をすべて人の物に
    すると、人が名前を変えただけで前に許して AI が置いた物まで人の物になる（PR #649 の 21 回目の
    レビュー） 人の取り消し・やり直しは段を積まないので、人が履歴から AI の物を戻しても人の物に
    ならない 前に見た作品と比べると、戻した後の人の別の編集でまとめて人の物になる（22 回目）
    守りが自分で当てた段も印によらず数えない（CLI は打った人の印で当てる） 途中で落ちて
    段ごと戻されたまとめ（:meth:`Document.checkpoint`）の中の段の分は外す（23 回目） 戻された
    段の作品は履歴に残らないので、人の物に残すと、その本文を戻す AI の取り消しが通る

    守りが最初に見た作品は前が無いので、中の物をすべて人の物にする 作品のファイルを開くのは
    利用者で、中にある欄の Lua は取り込んだ台本と同じく利用者の物として走る 作品を開き直した
    時（:meth:`Document.reset`）も同じ 開き直した時は前の作品の分を許しに使わない（24 回目）
    同じクリップ ID を持つ別の版を開くと、前の作品で人が置いた走る所と本文が、新しい作品で
    人の置いていない物まで通す 前の分は捨てずに残す（開き直しを含むまとめが途中で落ちて
    前の作品へ戻ったら、開いた分を外して前の分へ戻る） 開き直す前の溜めた段も数えてから
    残す（捨てると、戻った前の作品の人の欄を AI の取り消しで戻せない）
    """

    #: AI の道具が当てた編集で割った片と割った元（:func:`noting_pieces`） 取り消し・やり直しで
    #: 戻る作品の片を、割った元へ戻して比べるのに使う ID は振り直さないので持ち続けてよい
    lineage: dict[ClipId, ClipId] = field(default_factory=dict)
    #: 人の段ごとの足した分 何も足さなかった段は持たない
    credits: list[_Credit] = field(default_factory=list)
    #: まだ数えていない人の段（番号, 前, 後）
    pending: list[tuple[int, Project, Project]] = field(default_factory=list)
    #: 守りが当てている間か（:meth:`applying`）
    busy: bool = False

    def _current(self) -> list[_Credit]:
        """今の作品の分 最後に開いた時の分とその後の分"""
        start = max(
            (index for index, credit in enumerate(self.credits) if credit.opened), default=0
        )
        return self.credits[start:]

    @property
    def sources(self) -> set[str]:
        """人の段が足した本文と、人の段が増やした走る所の本文（前から作品にあった物も）

        本文だけを足した物で見ると、人が切ってあった AI の欄を入れた後、AI がその欄を消して
        取り消すと、戻る本文を新しい本文と見て断る
        """
        return {source for credit in self._current() for source in credit.sources}

    def allowance(self) -> _Allowance:
        """人の段ごとの走る所と背景の組（:data:`_Allowance`）"""
        return [credit.runs for credit in self._current()]

    def stepped(
        self, serial: int, before: Project, after: Project, by: Author, replaced: bool
    ) -> None:
        """文書が積んだ段（:meth:`Document.watch_steps`） 人の段だけを溜める"""
        # 守りが当てている段と、AI の段（画面の AI・外の AI）は人の物にしない
        if self.busy or by is not Author.PERSON:
            return
        if replaced:
            self.settle()
            self.everything(after, serial)
            return
        # まとめて数えるのは守りが呼ばれた時（人の手ごとに数えると重い）
        self.pending.append((serial, before, after))
        while len(self.pending) > KEEP_STEPS:
            self._count(*self.pending.pop(0))

    def rolled_back(self, since: int) -> None:
        """番号 ``since`` より後の段が戻された その段の分を外す"""
        self.pending = [step for step in self.pending if step[0] <= since]
        self.credits = [credit for credit in self.credits if credit.serial <= since]

    def settle(self) -> None:
        """溜めた人の段の前後を 1 段ずつ比べて、増えた走る所と本文を人の物へ足す"""
        steps, self.pending = self.pending, []
        for step in steps:
            self._count(*step)

    def _count(self, serial: int, before: Project, after: Project) -> None:
        canonical = _canonical(self.lineage)
        later = _run_view(after, canonical)
        grown = _compared(_run_view(before, canonical), later)
        sources = _sources(grown) | (field_lua_sources(after) - field_lua_sources(before))
        if grown or sources:
            runs = {key: later[key] for key in grown}
            self.credits.append(_Credit(serial, runs, sources))

    def everything(self, project: Project, serial: int = 0) -> None:
        """``project`` の中の物をすべて人の物にする（最初に見た作品・開き直した作品）"""
        view = _run_view(project, _canonical(self.lineage))
        self.credits.append(_Credit(serial, view, field_lua_sources(project), opened=True))

    @contextmanager
    def applying(self) -> Iterator[None]:
        """守りが当てている間の段を、人の段として数えない"""
        earlier, self.busy = self.busy, True
        try:
            yield
        finally:
            self.busy = earlier


_LEDGERS: WeakKeyDictionary[Document, _Ledger] = WeakKeyDictionary()


def _observed(document: Document) -> _Ledger:
    """``document`` の覚え書き 溜めた人の段を数えてから返す"""
    ledger = _LEDGERS.get(document)
    if ledger is None:
        ledger = _LEDGERS[document] = _Ledger()
        ledger.everything(document.project, document.step_serial)
        document.watch_steps(ledger)
    ledger.settle()
    return ledger


def guarded(host: EditorHost) -> EditorHost:
    """``host`` を :class:`FieldLuaGuard` で包む 包んだ物は包み直さない"""
    if isinstance(host, FieldLuaGuard):
        return host
    wrapped: Any = FieldLuaGuard(host)
    return wrapped  # type: ignore[no-any-return]


def _record_path() -> Path:
    return config_root() / FIELD_LUA_RECORD_FILE


def _read_records(path: Path) -> list[dict[str, Any]]:
    """記録を全部読む 壊れた物は落とし、読めなければ空"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        # 深すぎる入れ子は RecursionError で来る 漏らすと、当てた後の記録で道具が失敗を返し、
        # ファイルが残る間は本文を置くたびに同じ失敗が続く
        return []
    raw = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def record_field_lua(label: str, sources: Iterable[str], *, path: Path | None = None) -> bool:
    """許して置いた欄の Lua の本文を記録に足す 足せたか

    書けなくても編集は止めない（AI へ送った物の記録と同じ考え方） 当てた後に止めると、作品は
    変わったのに道具は失敗と返し、AI が同じ編集を繰り返す
    """
    target = path if path is not None else _record_path()
    entry = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "label": str(label),
        "bodies": [
            {
                "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "chars": len(source),
                "text": source[:KEEP_CHARS],
            }
            for source in sorted(sources)
        ],
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # 読んで足して書き戻すまでを錠で守る 2 つの窓（画面と CLI）が同時に足すと片方が消える
        with held_for_update(target.with_name(target.name + ".lock")):
            entries = [*_read_records(target), entry][-KEEP_RECORDS:]
            write_atomic(target, json.dumps({"entries": entries}, ensure_ascii=False, indent=1))
    except OSError:
        return False
    return True


def field_lua_records(*, path: Path | None = None) -> list[dict[str, Any]]:
    """残っている記録 古い順"""
    return _read_records(path if path is not None else _record_path())
