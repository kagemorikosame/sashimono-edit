"""AviUtl2 のグループの届き方を、置く前のオブジェクトの並びから解く（#595）

こちらのグループ制御（:func:`~sashimono.core.model.controlling_groups`）は、描く絵だけを、
対象レイヤー数の届くトラックだけ動かす AviUtl2 v2.1.6a に絵と音を書き出させて測ると
（``tools/aviutl_generator_probes.py`` の ``ogr11``〜``ogr14`` と ``tools/aviutl_sound_probes.py``）
次の 4 つが違ったので、読み込みでそろえる

- グループは入れ子で効く 外のグループが内のグループに届けば、内のグループの受け持つ物も、
  外の対象レイヤー数を越えていても動く（:func:`widened_groups`）
- 見出しに ``group.control=0`` と書かれた物は、どのグループにも動かされない（レイヤーの数には入る）
  クリップの同じ印（:attr:`~sashimono.core.model.Clip.group_target`）へ写す
- 画像合成(オブジェクト) の中では、グループ制御は何も動かさない（:func:`still_in_composites`）
- グループ制御(音声) は受け持つ物の音の大きさと左右だけを動かす オーディオバッファは、手前の
  レイヤーまでに混ぜた音を 1 つにして鳴らし直す（クリアすると元の音は消える）

音の 2 つは、受け持つ物それぞれへ音のエフェクトを足して写す（:func:`with_sound_controls`
YMM4 の GroupItem を中身へ移すのと同じ形） どの処理も標本ごとの掛け算と左右の足し算なので、
混ぜてから掛けても 1 つずつ掛けてから混ぜても同じ音になる 音のグループという置き物を
新しく作らないので、保存の版は上がらず、前の版の本体でも同じ音で開ける
代わりに、読み込んだ後で受け持つ物を動かしても、グループの範囲には付いて行かない
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from heapq import heappop, heappush
from itertools import accumulate

from sashimono.compat.aviutl.exo import ExoEntry, ExoObject
from sashimono.compat.aviutl.motion import (
    Lined,
    Motion,
    claimed_points,
    has_curve_room,
    has_room,
    is_curved,
    parse_motion,
    take_keyframes,
)
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.mapped import MappedObject
from sashimono.core.commands.fixed import loose_slot
from sashimono.core.model import AnimatedValue, Effect, Interpolation, Keyframe
from sashimono.effects import registry

__all__ = [
    "AUDIO_BUFFER",
    "COMPOSITE",
    "GROUP_CONTROL",
    "REACH_KEY",
    "SOUND_GROUP",
    "SoundControl",
    "before_levels",
    "nested_composites",
    "omitted_reach",
    "still_in_composites",
    "widened_groups",
    "with_sound_controls",
]

GROUP_CONTROL = "グループ制御"
#: 手前のレイヤーを 1 枚に重ねてから置く
COMPOSITE = "画像合成(オブジェクト)"
#: 手前の物を 3D に置いて撮る
CAMERA_CONTROL = "カメラ制御"
SOUND_GROUP = "グループ制御(音声)"
AUDIO_BUFFER = "オーディオバッファ"
#: 受け持つレイヤーの数の項目 0 は手前のすべて
REACH_KEY = "対象レイヤー数"

#: 掛けても音を変えない値 グループが受け持たない間はこの値で止める
_NEUTRAL: dict[str, dict[str, float]] = {
    "audio_volume": {"volume": 100.0, "pan": 0.0},
    "audio_monaural": {"ratio": 0.0},
}
_FADE = "audio_fade"
_MIXER = "audio_monaural"


def omitted_reach(entry: ExoEntry) -> int:
    """対象レイヤー数の行が無いときの値

    AviUtl2 に行を抜いたグループ制御・画像合成(オブジェクト)・グループ制御(音声) を書き出させると、
    どれも手前のすべてを受け持った（``ogr15``・``ogr16``・``oic00``・``none_reach``） AviUtl1 は
    測っていないので前のまま 広げるかを決める側と写す側が違う値を使うと、外の動きが記録も無く消える
    """
    return 0 if entry.generation >= 2 else 1


# --- 絵のグループ制御 -------------------------------------------------------------------------


def _reach_of(obj: ExoObject) -> int | None:
    """グループ制御の対象レイヤー数 動く数や読めない数は ``None``（写す側が数える）

    値が同じでも参照式なら動く 固定の数と見て広げると、行が数だけに書き換わり、写す側が
    動きを止めたと数えられない（PR #672 の CodeRabbit の指摘）
    """
    motion = _reach_line(obj)
    return None if motion is not None and motion.varies else _first_reach(obj)


def _reach_line(obj: ExoObject) -> Motion | None:
    return parse_motion(obj.content.params.get(REACH_KEY)) if obj.content is not None else None


def _first_reach(obj: ExoObject) -> int | None:
    """写す側が使う対象レイヤー数 動く数は先頭の値で止める（``mapping._target_layers``）"""
    if obj.content is not None and REACH_KEY not in obj.content.params:
        return omitted_reach(obj.content)
    motion = _reach_line(obj)
    if motion is None:
        return None
    first = motion.first
    return max(0, int(first)) if math.isfinite(first) and abs(first) < 1e9 else None


def _reaches(reach: int, distance: int) -> bool:
    return distance > 0 and (reach == 0 or distance <= reach)


def _overlap(one: ExoObject, other: ExoObject) -> bool:
    return one.start <= other.end and other.start <= one.end


class _InTime:
    """始まりの順に並べた物から、ある時間に重なる物だけを引く

    1 つずつ全部と比べると、画像合成と図形とグループ制御が数百個ずつある作品で、比べる組が
    3 乗で増えて読み込みが数秒止まる（#679 の審査）
    """

    def __init__(self, objects: Iterable[ExoObject]) -> None:
        self._objects = sorted(objects, key=lambda obj: obj.start)
        self._starts = [obj.start for obj in self._objects]
        # そこまでで一番遅い終わり レイヤーをまたいで並べるので、終わりは始まりの順に並ばない
        self._latest = list(accumulate((obj.end for obj in self._objects), max))

    def touching(self, start: int, end: int) -> list[ExoObject]:
        """``[start, end]``（終わりも含む）に重なる物"""
        low, high = bisect_left(self._latest, start), bisect_right(self._starts, end)
        return [obj for obj in self._objects[low:high] if obj.end >= start]


class _NearestLayer:
    """ある時間に重なる物のうち、一番手前（番号の大きい側）のレイヤーを引く

    画像合成より手前に、時間の重なるグループ制御があるかは、これと合成のレイヤーを比べれば済む
    合成ごとにグループを並べ直すと、入れ子の深い作品でかえって遅くなる
    """

    def __init__(self, objects: Iterable[ExoObject]) -> None:
        waiting = sorted(objects, key=lambda obj: obj.start, reverse=True)
        #: 掛かる物の替わる時刻 ``_table[0][n]`` は ``_marks[n]`` から次の時刻までの答え
        self._marks = sorted({mark for obj in waiting for mark in (obj.start, obj.end + 1)})
        nearest: list[float] = []
        open_now: list[tuple[int, int]] = []
        for mark in self._marks:
            while waiting and waiting[-1].start <= mark:
                obj = waiting.pop()
                heappush(open_now, (-obj.layer, obj.end))
            while open_now and open_now[0][1] < mark:
                heappop(open_now)
            nearest.append(-open_now[0][0] if open_now else -math.inf)
        # 2 の累乗の長さごとの一番大きい値 どの長さの区間も、重ねた 2 つで答えられる
        self._table = [nearest]
        width = 1
        while width * 2 <= len(nearest):
            last = self._table[-1]
            self._table.append([max(a, b) for a, b in zip(last, last[width:], strict=False)])
            width *= 2

    def between(self, start: int, end: int) -> float:
        """``[start, end]``（終わりも含む）に重なる物の一番手前のレイヤー 無ければ負の無限大"""
        low = max(bisect_right(self._marks, start) - 1, 0)
        high = bisect_right(self._marks, end)
        if low >= high:
            return -math.inf
        level = (high - low).bit_length() - 1
        row = self._table[level]
        return max(row[low], row[high - (1 << level)])


def _by_layer[T](
    controls: Sequence[tuple[ExoObject, int]], make: Callable[[Iterable[ExoObject]], T]
) -> Callable[[int], T]:
    """レイヤーの番号から、そこへ届く ``controls`` をまとめた物を返す関数

    届くかはレイヤーだけで決まるので、レイヤーごとに 1 度だけ絞る 届く物の顔ぶれが同じレイヤーは
    同じ物を使い回す（0＝手前のすべて が多いので、ほとんどのレイヤーで同じになる）
    """
    layers: dict[int, T] = {}
    made: dict[tuple[int, ...], T] = {}

    def of(layer: int) -> T:
        if layer not in layers:
            key = tuple(
                at
                for at, (control, reach) in enumerate(controls)
                if _reaches(reach, layer - control.layer)
            )
            if key not in made:
                made[key] = make([controls[at][0] for at in key])
            layers[layer] = made[key]
        return layers[layer]

    return of


def widened_groups(
    objects: Sequence[ExoObject],
    log: CompatibilityReport,
    hidden: frozenset[int] = frozenset(),
) -> tuple[ExoObject, ...]:
    """入れ子のグループ制御の対象レイヤー数を、内のグループの届く所まで広げた並び

    AviUtl2 に、対象 1 のグループ（X 200）・対象 1 のグループ（Y 100）・四角の順で描かせると、
    四角は右へ 200、下へ 100 動いた こちらは外のグループが四角に直に届かないので下へしか動かない
    内のグループが外のグループの時間の一部にしか無いときは、広げると残りの時間に余計な物まで
    動くので、広げずに数える
    """
    result = list(objects)
    # 届く数は 1 度だけ読む グループの組ごとに書かれた行を読み直すと、数千段の入れ子で何十秒も掛かる
    known = {
        index: reach
        for index, obj in enumerate(result)
        if obj.content is not None
        and obj.content.name == GROUP_CONTROL
        and obj.layer not in hidden
        and (reach := _first_reach(obj)) is not None
    }
    if not known:
        return tuple(objects)
    # 動く対象レイヤー数は広げない（先頭の値で止めて写す側が数える）
    places = [at for at in known if _reach_of(result[at]) is not None]
    uneven = False
    # 手前（番号の大きい側）から広げる 内のグループが先に広がっていれば、外は 1 度見れば足りる
    ordered = sorted(places, key=lambda at: result[at].layer)
    layers = [result[at].layer for at in ordered]
    for index in reversed(ordered):
        outer = result[index]
        reach = known[index]
        for number in range(bisect_right(layers, outer.layer), len(ordered)):
            at = ordered[number]
            distance = layers[number] - outer.layer
            if reach == 0 or distance > reach:
                # 近い順に見ているので、この先のグループにはどれも届かない
                break
            inner = result[at]
            if not inner.group_target or not _overlap(outer, inner):
                continue
            wanted = 0 if known[at] == 0 else distance + known[at]
            if wanted != 0 and wanted <= reach:
                continue
            if inner.start <= outer.start and inner.end >= outer.end:
                reach = wanted
            else:
                uneven = True
        if reach != known[index]:
            known[index] = reach
            head = outer.entries[0]
            entry = replace(head, params={**head.params, REACH_KEY: str(reach)})
            result[index] = replace(outer, entries=(entry, *outer.entries[1:]))
    if uneven:
        log.note_missing("入れ子のグループ制御（内のグループが時間の一部だけ 外の動きを写さない）")
    return tuple(result)


def nested_composites(
    objects: Sequence[ExoObject],
    log: CompatibilityReport,
    hidden: frozenset[int] = frozenset(),
) -> tuple[ExoObject, ...]:
    """入れ子の 画像合成(オブジェクト) の対象レイヤー数を、内の合成の届く先にそろえた並び

    AviUtl2 では、外の合成が内の合成に届けば、集めるのは内の合成が集める物まで 外の対象レイヤー数が
    足りなくても内の分は入り（``gxu18``・``gxu25``）、手前のすべてでも内の合成より先は入らなかった
    （``gxu15``・``gxu22``・``gxu24`` 合成した絵の外にそのまま描かれた）
    内の合成が外の時間の一部にしか無いか、時刻で届く先が違うときは、1 つの数では合わせられない
    書かれた数のまま残して記録に数える 決められなかった合成に届く外の合成も、何段外でも同じに扱う
    内の書かれた数を届く先と見て外を縮めると、内が遠くへ届く時間の物が外の絵から落ちる
    （#679 の審査） 動く対象レイヤー数の合成も、届く先が時刻で変わるので決められない物に入る
    """
    result = list(objects)
    by_layer: dict[int, list[int]] = {}
    for index, obj in enumerate(result):
        if (
            obj.content is not None
            and obj.content.name == COMPOSITE
            and obj.layer not in hidden
            and _first_reach(obj) is not None
        ):
            by_layer.setdefault(obj.layer, []).append(index)
    if len(by_layer) < 2:
        return tuple(objects)
    layers = sorted(by_layer)
    for places in by_layer.values():
        places.sort(key=lambda at: result[at].start)
    known = {at: _first_reach(result[at]) or 0 for places in by_layer.values() for at in places}
    #: 届く先を 1 つの数に決められない合成 動く数は写す側が先頭の値で止めて数える
    unsettled = {at for at in known if _reach_of(result[at]) is None}
    uneven = 0
    # 手前から決める 内の合成の届く先が先に決まっていれば、外はすぐ内の合成だけを見れば足りる
    for number in range(len(layers) - 2, -1, -1):
        for index in by_layer[layers[number]]:
            if index in unsettled:
                # 動く数は書き換えると、動きを止めた記録が消える
                continue
            outer = result[index]
            # 時刻ごとに、すぐ内の合成の届く先を集める 同じレイヤーに並ぶ物も、すぐ内のレイヤーの
            # 切れ目から見えるさらに手前の物も数える 1 つ目だけで決めると、残りの時間の違いを
            # 黙って捨てる（#679 の審査）
            wanted: set[int] = set()
            settled = True
            open_spans = [(outer.start, outer.end)]
            for layer in layers[number + 1 :]:
                distance = layer - outer.layer
                if not open_spans or not _reaches(known[index], distance):
                    break
                left: list[tuple[int, int]] = []
                near = by_layer[layer]
                for start, end in open_spans:
                    # 同じレイヤーの物は重ならないので、終わりも始まりと同じ順に並ぶ
                    at = bisect_left(near, start, key=lambda place: result[place].end)
                    while at < len(near) and result[near[at]].start <= end:
                        inner = result[near[at]]
                        reach = known[near[at]]
                        settled = settled and near[at] not in unsettled
                        wanted.add(0 if reach == 0 else distance + reach)
                        if inner.start > start:
                            left.append((start, inner.start - 1))
                        start = inner.end + 1
                        at += 1
                    if start <= end:
                        left.append((start, end))
                open_spans = left
            if open_spans:
                # 内の合成の無い時間は、書かれたとおりに集める
                wanted.add(known[index])
            if not settled or len(wanted) > 1:
                # 1 つの数では全部の時間を合わせられない
                unsettled.add(index)
                uneven += 1
                continue
            if wanted == {known[index]}:
                continue
            (reach,) = wanted
            known[index] = reach
            head = outer.entries[0]
            entry = replace(head, params={**head.params, REACH_KEY: str(reach)})
            result[index] = replace(outer, entries=(entry, *outer.entries[1:]))
    if uneven:
        log.note_missing("入れ子の画像合成(オブジェクト)（内の合成の届く先が時刻で違う）", uneven)
    return tuple(result)


def still_in_composites(
    objects: Sequence[ExoObject],
    log: CompatibilityReport,
    hidden: frozenset[int] = frozenset(),
) -> frozenset[tuple[int, int]]:
    """画像合成(オブジェクト) の中で、同じ中のグループ制御に動かされない物の（レイヤー, 始まり）

    AviUtl2 に、画像合成・グループ制御（Y 100）・四角の順で描かせると、四角は合成した絵の中で
    動かなかった（``gxt12``〜``gxt16`` グループを対象から外しても同じ） 画像合成が届かず、グループ
    だけが届く四角は動く（``gxt17``） こちらの 1 枚にまとめるグループは中のグループも効くので、
    受け持つ物を対象から外して写す 外しても 1 枚の絵には入る
    画像合成が時間の一部にしか掛からない物は、外すと残りの時間まで止まるので、外さずに数える
    """

    def controls(name: str) -> list[tuple[ExoObject, int]]:
        return [
            (obj, reach)
            for obj in objects
            if obj.content is not None
            and obj.content.name == name
            and obj.layer not in hidden
            and (reach := _first_reach(obj)) is not None
        ]

    composites, groups = controls(COMPOSITE), controls(GROUP_CONTROL)
    if not composites:
        return frozenset()
    holding, moving = _by_layer(composites, _InTime), _by_layer(groups, _NearestLayer)
    found: set[tuple[int, int]] = set()
    uneven = False
    for obj in objects:
        if obj.content is None or not obj.group_target or obj.layer in hidden:
            continue
        if obj.content.name == GROUP_CONTROL:
            # 中のグループ制御そのものは外さない 画像合成の外の物へ届く時は、奥のグループの動きも
            # このグループを伝って届く（``gxu02``・``gxu10`` 外すとそこで止まる）
            continue
        near = moving(obj.layer)
        nearest = near.between(obj.start, obj.end)
        if nearest == -math.inf:
            # どのグループにも動かされない物は、合成を 1 つも見ずに済む
            continue
        for composite in holding(obj.layer).touching(obj.start, obj.end):
            if composite.start <= obj.start and obj.end <= composite.end:
                if composite.layer < nearest:
                    found.add((max(1, obj.layer), obj.start))
            elif not uneven:
                low, high = max(composite.start, obj.start), min(composite.end, obj.end)
                uneven = composite.layer < near.between(low, high)
    # こちらの 1 枚の絵の中のカメラは、中の物を撮り、外の物は撮らない AviUtl2 は逆だった
    # （``gxu20``・``gxu26``・``gxu27``・``gxu30``） 印では写せないので数える
    if any(
        holding(obj.layer).touching(obj.start, obj.end)
        for obj in objects
        if obj.content is not None
        and obj.content.name == CAMERA_CONTROL
        and obj.layer not in hidden
    ):
        log.note_missing("画像合成(オブジェクト)の中のカメラ制御（中の物を撮り、外の物は撮らない）")
    if uneven:
        log.note_missing(
            "画像合成(オブジェクト)の中のグループ制御（合成が時間の一部だけ 中の動きを止めない）"
        )
    return frozenset(found)


# --- 音のグループとオーディオバッファ ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SoundControl:
    """手前か奥の音を動かす置き物 1 つ フレームは作品の（終わりは含まない）"""

    layer: int
    start: int
    end: int
    #: グループ制御(音声) の対象レイヤー数 0 は手前のすべて
    reach: int = 0
    #: オーディオバッファか 真なら自分より奥（番号の小さい側）のレイヤーの音を受け持つ
    buffer: bool = False
    #: ほかのグループに動かされるか
    group_target: bool = True
    #: 積んだ音のフィルタ（音量調整 のほか） 受け持つ物のフィルタの後ろ、音量と左右の前に掛かる
    filters: tuple[Effect, ...] = ()
    #: 音量と左右 積んだ 音量調整 の分も入る
    volume: tuple[Effect, ...] = ()
    #: 中間点のある補間移動を直線で結んだ写し 曲線が枠に入らない時に使う 補間移動が無ければ ``None``
    lined: Lined[SoundControl | None] | None = None


#: 音の置き物と、それが効くフレームの範囲
type _Span = tuple[SoundControl, int, int]


def _group_spans(
    groups: Sequence[SoundControl], layer: int, start: int, end: int, target: bool
) -> list[_Span]:
    """``layer`` の物の ``[start, end)`` の音を動かすグループ 近い物から

    ``groups`` は :func:`_near_first` で並べた物 物を受け持つのは届くうちで一番近いグループ 1 つで、
    その外のグループは、近いグループを動かすことで効く（AviUtl2 で内のグループを対象から外すと、
    外の対象レイヤー数が 0 でも内の分しか効かなかった） 時間の途中で受け持つグループが変われば、
    範囲を分けて解く
    """
    if not target:
        return []
    found: list[_Span] = []
    # 自分を呼ぶ形にすると、1000 段ほどの入れ子で Python の深さの上限に当たり、読み込み全体が止まる
    waiting = _holders(groups, layer, start, end)[::-1]
    while waiting:
        span = waiting.pop()
        found.append(span)
        group, low, high = span
        if group.group_target:
            waiting += _holders(groups, group.layer, low, high)[::-1]
    return found


def _near_first(controls: Sequence[SoundControl]) -> list[SoundControl]:
    """音のグループだけを、番号の大きいレイヤーから"""
    return sorted((c for c in controls if not c.buffer), key=lambda c: (-c.layer, c.start))


def _holders(groups: Sequence[SoundControl], layer: int, start: int, end: int) -> list[_Span]:
    """``layer`` の ``[start, end)`` を直に受け持つグループと、その範囲"""
    found: list[_Span] = []
    left = [(start, end)]
    for index in range(bisect_right(groups, -layer, key=lambda c: -c.layer), len(groups)):
        if not left:
            break
        group = groups[index]
        if not _reaches(group.reach, layer - group.layer):
            continue
        rest: list[tuple[int, int]] = []
        for a, b in left:
            low, high = max(a, group.start), min(b, group.end)
            if low >= high:
                rest.append((a, b))
                continue
            found.append((group, low, high))
            rest += [(x, y) for x, y in ((a, low), (high, b)) if x < y]
        left = rest
    return found


def _is_heard(item: MappedObject) -> bool:
    """音を鳴らす物か シーンは絵と音が 1 つのクリップ"""
    return item.kind == "音声ファイル" or item.with_sound or item.scene_number is not None


def with_sound_controls(
    items: Iterable[MappedObject],
    controls: Sequence[SoundControl],
    log: CompatibilityReport,
    *,
    fps: float,
    off_target: frozenset[tuple[int, int]] = frozenset(),
) -> list[MappedObject]:
    """音のグループとオーディオバッファを、受け持つ物の音のエフェクトにした並び

    ``off_target`` は対象から外した物の（レイヤー, 始まり） 1 つのレイヤーに同じ始まりの物は
    2 つ置けないので、これで見分ける
    """
    if not controls:
        return list(items)
    groups = _near_first(controls)
    return [
        _controlled(
            item,
            controls,
            groups,
            log,
            fps,
            (item.layer, item.clip.timeline_start) not in off_target,
        )
        if _is_heard(item)
        else item
        for item in items
    ]


def before_levels(effects: Sequence[Effect], mixer: Sequence[Effect]) -> list[Effect]:
    """``mixer``（モノラル化 を含む列）を、``effects`` にある固定でない音量と左右の前へ入れた並び

    AviUtl2 は 1 つの物の左右を、どの欄の物でも、モノラル化 で混ぜた後に掛けた（左だけの音に
    左右 100 とモノラル化 0 で 0.0 / 1.0 ``order_clip_pan_mono``・``mono_group_scene_pan``）
    並びのまま積むと、右へ振って空にした音を混ぜることになり、無音になる
    モノラル化 のすぐ前の音量調整は比率の分なので動かさない（:func:`mapping._monaural`）
    """
    levels: list[Effect] = []
    rest: list[Effect] = []
    for effect, after in zip(effects, [*effects, None][1:], strict=True):
        ratio = after is not None and after.kind == _MIXER
        loose = effect.kind == "audio_volume" and not effect.fixed and not ratio
        (levels if loose else rest).append(effect)
    return [*rest, *mixer, *levels]


def _controlled(
    item: MappedObject,
    controls: Sequence[SoundControl],
    groups: Sequence[SoundControl],
    log: CompatibilityReport,
    fps: float,
    target: bool,
) -> MappedObject:
    start, end = item.clip.timeline_start, item.clip.timeline_end
    stages = [_group_spans(groups, item.layer, start, end, target)]
    # オーディオバッファは奥のレイヤーから順に、そこまでの音を 1 つにして鳴らし直す
    for buffer in sorted((c for c in controls if c.buffer), key=lambda c: (c.layer, c.start)):
        low, high = max(start, buffer.start), min(end, buffer.end)
        if buffer.layer > item.layer and low < high:
            stages.append(
                [
                    (buffer, low, high),
                    *_group_spans(groups, buffer.layer, low, high, buffer.group_target),
                ]
            )
    own = item.audio_effects if item.with_sound else item.clip.effects
    at = loose_slot(own)
    effects = list(own[:at])
    for number, spans in enumerate(stages):
        if number and _pans(item) and any(_mixes(control) for control, _, _ in spans):
            # 物の左右の欄は列の最後に掛かる 混ぜるフィルタがその前に来ると、振る前の音を混ぜる
            log.note_missing("左右に振った音をまとめて混ぜるモノラル化（混ぜてから振る）")
        placed = [
            _placed(control, (low, high), (start, end), fps, log) for control, low, high in spans
        ]
        filters = [effect for made in placed for effect in made[0]]
        if number == 0 and any(effect.kind == _MIXER for effect in filters):
            # オーディオバッファ（2 段目から）は、振り終えた音を混ぜる 前へ入れるのは 1 段目だけ
            effects = before_levels(effects, filters)
        else:
            effects += filters
        effects += [effect for made in placed for effect in made[1]]
    if len(effects) == at:
        return item
    heard = (*effects, *own[at:])
    if item.with_sound:
        return replace(item, audio_effects=heard)
    return replace(item, clip=replace(item.clip, effects=heard))


def _mixes(control: SoundControl) -> bool:
    return any(effect.kind == _MIXER for effect in control.filters)


def _pans(item: MappedObject) -> bool:
    for effect in (*item.audio_effects, *item.clip.effects):
        if effect.kind != "audio_volume" or not effect.fixed:
            continue
        pan = effect.params.get("pan")
        if isinstance(pan, AnimatedValue) and (pan.is_animated or pan.static != 0.0):
            return True
    return False


def _placed(
    control: SoundControl,
    part: tuple[int, int],
    whole: tuple[int, int],
    fps: float,
    log: CompatibilityReport,
) -> tuple[list[Effect], list[Effect]]:
    """``control`` の（フィルタ, 音量と左右）を ``whole`` に置いた物へ写す

    1 つでも焼く枠に入らなければ、この制御は丸ごと当てない 500% は音量調整 2 つ、モノラル化は
    音量調整と組で写すので、片方だけを残すと、下げるはずの音が何倍にもなる
    当てなければ、先に写した分の点は枠へ戻す 戻さないと、後ろの制御まで入らなくなる

    補間移動の曲線があれば、どの動きも止めずに入るかをまず試し、入らなければ曲線を直線へ戻して
    写す 順に取ると、先に取った曲線のせいで後ろの反復移動が先頭の値で止まる
    """
    if control.lined is not None:
        copied = _copied(control, part, whole, fps, log, strict=True)
        if copied is not None:
            return copied
    lined = control.lined
    # 読めるかどうかは枠によらないので、読み直しだけが ``None`` になることは無い
    straight = lined.value if lined is not None else None
    copied = _copied(straight or control, part, whole, fps, log)
    if copied is not None and lined is not None:
        lined.adopt(log)
    if copied is None:
        log.note_missing("音のグループ・オーディオバッファ（焼く点が多すぎるので当てない）")
        return [], []
    return copied


def _copied(
    control: SoundControl,
    part: tuple[int, int],
    whole: tuple[int, int],
    fps: float,
    log: CompatibilityReport,
    *,
    strict: bool = False,
) -> tuple[list[Effect], list[Effect]] | None:
    """:func:`_placed` の写し 枠に入らなければ、取った点を戻して ``None``

    ``strict`` なら、動きを 1 つでも先頭の値で止めることになれば ``None``（記録もしない
    呼ぶ側が直線にして写し直すので、枠は手間も含めて入る前へ戻す）
    """
    found: list[list[Effect]] = []
    with claimed_points() as claim:
        for effects in (control.filters, control.volume):
            made: list[Effect] = []
            for effect in effects:
                windowed = _windowed(effect, control, part, whole, fps, log, strict)
                if windowed is None:
                    claim.drop(retried=strict)
                    return None
                made += windowed
            found.append(made)
    return found[0], found[1]


def _windowed(
    effect: Effect,
    control: SoundControl,
    part: tuple[int, int],
    whole: tuple[int, int],
    fps: float,
    log: CompatibilityReport,
    strict: bool,
) -> tuple[Effect, ...] | None:
    """``control`` のエフェクトを ``whole`` に置いた物の時刻へ直す ``part`` の外では何もしない

    何も変えない物は空 点が焼く枠に入らなければ ``None``
    """
    (low, high), (start, end) = part, whole
    source, length = low - control.start, high - low
    if effect.kind == _FADE:
        if (control.start, control.end) == (start, end) == (low, high):
            # 端がそろっていても、途中に別のグループが挟まると受け持つ区間は前後に分かれる
            # 区間ごとにそのまま積むと、フェードが 2 回掛かり、間の音まで小さくなる
            values = [v for v in effect.params.values() if isinstance(v, AnimatedValue)]
            curves = sum(len(v.keyframes) for v in values if is_curved(v))
            points = sum(len(v.keyframes) for v in values if not is_curved(v))
            fits = has_curve_room(curves) and has_room(points + curves)
            if not fits and strict:
                return None
            if fits:
                take_keyframes(curves, log, _LABEL, curved=True)
                take_keyframes(points, log, _LABEL)
                return (effect,)
            # 入らないと分かっている物を取りに行き、止めた記録と数えを残す
            take_keyframes(points + curves, log, _LABEL, curved=curves > 0)
            return (_still(effect),)
        moves = any(isinstance(v, AnimatedValue) and v.is_animated for v in effect.params.values())
        # 動く時間はフレームごとに持つ 写すときの境目の 3 点まで入るかを、作る前に確かめる
        if moves and not has_room(length + 3):
            if strict:
                return None
            take_keyframes(length + 3, log, _LABEL)
            effect = _still(effect)
        effect = _fade_as_volume(effect, control.end - control.start, fps, source, length)
    definition = registry.require(effect.kind)
    neutral = _NEUTRAL[effect.kind]
    params = dict(effect.params)
    changed = False
    for name, rest in neutral.items():
        value = params[name]
        assert isinstance(value, AnimatedValue)
        if not value.is_animated and value.static == rest:
            continue
        changed = True
        window = _affordable(value, rest, source, low - start, length, end - start, log, strict)
        if window is None:
            return None
        params[name] = window
    return (definition.create(**params),) if changed else ()


#: 焼く枠の記録に出す名前
_LABEL = "グループ制御(音声)の動き"


def _still(effect: Effect) -> Effect:
    """動く値を先頭の値で止めた ``effect``"""
    return replace(
        effect,
        params={
            name: AnimatedValue(value.at(0)) if isinstance(value, AnimatedValue) else value
            for name, value in effect.params.items()
        },
    )


def _affordable(
    value: AnimatedValue,
    rest: float,
    source: int,
    at: int,
    length: int,
    duration: int,
    log: CompatibilityReport,
    strict: bool,
) -> AnimatedValue | None:
    """焼く枠に入ると分かってから作る :func:`_window` 入らなければ区間の頭の値で止める

    受け持つ物の数だけ点が増える 作ってから数えると、枠が尽きていても長い区間を物の数だけ
    計算しては捨てる 止めた値も、受け持ちの境目に最大 3 点を持つので同じく枠から取る
    それも入らなければ ``None``（呼ぶ側が制御を当てずに数える） ``strict`` なら止めずに ``None``
    """
    still = AnimatedValue(value.at(source))
    for wanted in (value, still) if value.is_animated else (still,):
        need = _points_needed(wanted, source, at, length, duration)
        curved = is_curved(wanted)
        if not (has_curve_room(need) if curved else has_room(need)):
            if strict:
                return None
            # 入らないと分かっている物を取りに行き、止めた記録と数えを残す
            take_keyframes(need, log, _LABEL, curved=curved)
            continue
        window = _window(wanted, rest, source, at, length, duration)
        take_keyframes(len(window.keyframes), log, _LABEL, curved=curved)
        return window
    return None


def _points_needed(value: AnimatedValue, source: int, at: int, length: int, duration: int) -> int:
    """:func:`_window` が作る点の数の上限 フレームは 1 つも計算しない"""
    edges = (at > 0) + (at + length < duration)
    if not value.is_animated:
        return edges + 1 if edges else 0
    first, stop = _near(value, source, length)
    keys, last = value.keyframes, source + length - 1
    count = stop - first + 1 + edges + (keys[first].frame > source)
    for index in {first, stop - 1}:
        if first <= index < stop and _is_cut(keys[index], keys[index + 1], source, last):
            # 途中で切る曲線は、形が変わればフレームごとの値で持つ
            count += min(keys[index + 1].frame, last) - max(keys[index].frame, source) + 1
    return count


def _window(
    value: AnimatedValue, rest: float, source: int, at: int, length: int, duration: int
) -> AnimatedValue:
    """``value`` の ``source`` から ``length`` フレームを、``at`` へ置いた値 外では ``rest``

    音の値は映像のフレームごとに解くので（:mod:`sashimono.engine.audio.mixer`）、整数の
    フレームの値さえ合えばよい
    """
    whole = at == 0 and length == duration
    if not value.is_animated:
        if whole:
            return value
        inside: tuple[Keyframe, ...] = (Keyframe(0, value.static),)
    else:
        inside = _cut(value, source, length)
    keys = [replace(key, frame=key.frame + at) for key in inside]
    if keys[0].frame > at:
        keys.insert(0, Keyframe(at, keys[0].value, Interpolation.HOLD))
    if at > 0:
        keys.insert(0, Keyframe(0, rest, Interpolation.HOLD))
    if at + length < duration:
        # 最後の点から受け持ちの終わりまでは、その値のまま止めておく
        keys[-1] = Keyframe(keys[-1].frame, keys[-1].value, Interpolation.HOLD)
        keys.append(Keyframe(at + length, rest))
    return AnimatedValue(static=keys[0].value, keyframes=tuple(keys))


def _cut(value: AnimatedValue, source: int, length: int) -> tuple[Keyframe, ...]:
    """動く ``value`` の ``source`` から ``length`` フレームの点 頭を 0 から数え直す

    見るのは区間に掛かる点だけ 長い音のグループは点もフレームも多く、全部を引き比べると
    読み込みが止まって見える（1 時間の反復移動で 10 秒を越えた）
    """
    first, stop = _near(value, source, length)
    last = source + length - 1
    near = value.keyframes[first : stop + 1]
    part = AnimatedValue(keyframes=near)
    if source > 0:
        part = part.split_at(source)[1]
    if part.keyframes and part.keyframes[-1].frame >= length:
        part = part.split_at(length)[0]
    if not part.keyframes:
        return (Keyframe(0, part.static),)
    inside = part.keyframes
    # 切った区間だけを元と比べる 名前の付いた曲線は途中で切ると形が変わる フレームごとの値で持つ
    # 後ろから直すのは、前を直すと点の数が変わり、後ろの区間の番号がずれるから
    for index in sorted({len(near) - 2, 0}, reverse=True):
        if index < 0 or len(near) < 2:
            continue
        left, right = near[index], near[index + 1]
        if not _is_cut(left, right, source, last):
            continue
        whole = AnimatedValue(keyframes=(left, right))
        low, high = max(left.frame, source) - source, min(right.frame, last) - source
        at = bisect_left(inside, low, key=_frame_of)
        piece = AnimatedValue(keyframes=inside[at : at + 2])
        if any(abs(piece.at(f) - whole.at(source + f)) > 1e-6 for f in range(low, high + 1)):
            made = tuple(Keyframe(f, whole.at(source + f)) for f in range(low, high))
            # 終わりで切った点も元から読み直す 頭と終わりを続けて切ると、頭で変わった形から値を取る
            rest = inside[at + 1 :] if right.frame <= last else (Keyframe(high, whole.at(last)),)
            inside = (*inside[:at], *made, *rest)
    return inside


def _near(value: AnimatedValue, source: int, length: int) -> tuple[int, int]:
    """``source`` から ``length`` フレームに掛かる点の、最初と最後の番号"""
    keys = value.keyframes
    first = max(bisect_right(keys, source, key=_frame_of) - 1, 0)
    stop = min(bisect_left(keys, source + length - 1, key=_frame_of), len(keys) - 1)
    return first, max(first, stop)


def _is_cut(left: Keyframe, right: Keyframe, source: int, last: int) -> bool:
    """区間の端で途中から切られる曲線か 直線と瞬間移動は、切っても形が変わらない"""
    return left.interpolation not in (Interpolation.LINEAR, Interpolation.HOLD) and (
        left.frame < source or last < right.frame
    )


def _frame_of(key: Keyframe) -> int:
    return key.frame


def _fade_as_volume(effect: Effect, duration: int, fps: float, source: int, length: int) -> Effect:
    """グループの長さで掛かるフェードを、フレームごとの音量にする

    フェードのエフェクトはクリップの端から数えるので、グループと端が違う物へそのまま足すと
    掛かる所がずれる 音量はフレームの間は同じ値なので、フレームの真ん中の値を持たせる
    （AviUtl2 は標本ごとに滑らかに変わる 差はフレーム半分の変わり方まで）

    イン と アウト には動きも付けられ、AviUtl2 はそのフレームの値を長さとして使った（先頭の値で
    止めない ``fade_moves_*`` の見本で差 0.001〜0.03） 動く物は、使う ``source`` から
    ``length`` フレームの分だけをフレームごとに持つ
    """
    fade_in, fade_out = effect.params["fade_in"], effect.params["fade_out"]
    assert isinstance(fade_in, AnimatedValue)
    assert isinstance(fade_out, AnimatedValue)
    # AviUtl2 の アウト は、最後のフレームの頭で 0 になった（クリップの終わりではない）
    last = duration - 1

    def gain(frame: int) -> float:
        middle = frame + 0.5
        rising, falling = fade_in.at(frame) * fps, fade_out.at(frame) * fps
        level = min(1.0, middle / rising) if rising > 0.0 else 1.0
        if falling > 0.0:
            level = min(level, (last - middle) / falling)
        return 100.0 * max(level, 0.0)

    if fade_in.is_animated or fade_out.is_animated:
        levels = [Keyframe(f, gain(f)) for f in range(source, source + length)]
        # 上がり切って 100 のまま続く所などは、両端の点だけで足りる
        keys = tuple(
            key
            for index, key in enumerate(levels)
            if index in (0, len(levels) - 1)
            or not levels[index - 1].value == key.value == levels[index + 1].value
        )
    else:
        rising, falling = fade_in.static * fps, fade_out.static * fps
        marks = {0, last, last - 1}
        corners = [rising - 0.5, last - falling - 0.5]
        if rising + falling > 0.0:
            # 2 つのフェードが重なるときの山
            corners.append(last * rising / (rising + falling) - 0.5)
        for corner in corners:
            marks |= {math.floor(corner), math.ceil(corner)}
        keys = tuple(Keyframe(f, gain(f)) for f in sorted(marks) if 0 <= f < duration)
    if all(key.value == 100.0 for key in keys):
        volume = AnimatedValue(100.0)
    elif len(keys) == 1:
        volume = AnimatedValue(keys[0].value)
    else:
        volume = AnimatedValue(static=keys[0].value, keyframes=keys)
    return registry.require("audio_volume").create(volume=volume)
