"""AviUtl2 のグループの届き方を、置く前のオブジェクトの並びから解く（#595）

こちらのグループ制御（:func:`~sashimono.core.model.controlling_groups`）は、描く絵だけを、
対象レイヤー数の届くトラックだけ動かす AviUtl2 v2.1.6a に絵と音を書き出させて測ると
（``tools/aviutl_generator_probes.py`` の ``ogr11``〜``ogr14`` と ``tools/aviutl_sound_probes.py``）
次の 3 つが違ったので、読み込みでそろえる

- グループは入れ子で効く 外のグループが内のグループに届けば、内のグループの受け持つ物も、
  外の対象レイヤー数を越えていても動く（:func:`widened_groups`）
- 見出しに ``group.control=0`` と書かれた物は、どのグループにも動かされない（レイヤーの数には入る）
  こちらに同じ印は無いので、動かされてしまう物を数える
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
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from sashimono.compat.aviutl.exo import ExoObject
from sashimono.compat.aviutl.motion import parse_motion, take_keyframes
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.mapped import MappedObject
from sashimono.core.commands.fixed import loose_slot
from sashimono.core.model import AnimatedValue, Effect, Interpolation, Keyframe
from sashimono.effects import registry

__all__ = [
    "AUDIO_BUFFER",
    "GROUP_CONTROL",
    "REACH_KEY",
    "SOUND_GROUP",
    "SoundControl",
    "widened_groups",
    "with_sound_controls",
]

GROUP_CONTROL = "グループ制御"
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


# --- 絵のグループ制御 -------------------------------------------------------------------------


def _reach_of(obj: ExoObject) -> int | None:
    """グループ制御の対象レイヤー数 動く数や読めない数は ``None``（写す側が数える）"""
    content = obj.content
    motion = parse_motion(content.params.get(REACH_KEY)) if content is not None else None
    if motion is None or len(set(motion.values)) > 1:
        return None
    first = motion.first
    return max(0, int(first)) if math.isfinite(first) and abs(first) < 1e9 else None


def _reaches(reach: int, distance: int) -> bool:
    return distance > 0 and (reach == 0 or distance <= reach)


def _overlap(one: ExoObject, other: ExoObject) -> bool:
    return one.start <= other.end and other.start <= one.end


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
    places = [
        index
        for index, obj in enumerate(result)
        if obj.content is not None
        and obj.content.name == GROUP_CONTROL
        and obj.layer not in hidden
        and _reach_of(obj) is not None
    ]
    if not places:
        return tuple(objects)
    uneven = False
    # 手前（番号の大きい側）から広げる 内のグループが先に広がっていれば、外は 1 度見れば足りる
    for index in sorted(places, key=lambda at: -result[at].layer):
        outer = result[index]
        reach = _reach_of(outer)
        assert reach is not None
        inners = sorted(
            (
                result[at]
                for at in places
                if at != index and result[at].group_target and _overlap(outer, result[at])
            ),
            key=lambda obj: obj.layer,
        )
        for inner in inners:
            distance = inner.layer - outer.layer
            inner_reach = _reach_of(inner)
            assert inner_reach is not None
            if reach == 0 or not _reaches(reach, distance):
                continue
            wanted = 0 if inner_reach == 0 else distance + inner_reach
            if wanted != 0 and wanted <= reach:
                continue
            if inner.start <= outer.start and inner.end >= outer.end:
                reach = wanted
            else:
                uneven = True
        if reach != _reach_of(outer):
            head = outer.entries[0]
            entry = replace(head, params={**head.params, REACH_KEY: str(reach)})
            result[index] = replace(outer, entries=(entry, *outer.entries[1:]))
    if uneven:
        log.note_missing("入れ子のグループ制御（内のグループが時間の一部だけ 外の動きを写さない）")
    for obj in result:
        content = obj.content
        if (
            content is None
            or obj.group_target
            or obj.layer in hidden
            or content.name in ("音声ファイル", SOUND_GROUP, AUDIO_BUFFER)
        ):
            continue
        for index in places:
            group = result[index]
            reach = _reach_of(group)
            if (
                reach is not None
                and group.layer != obj.layer
                and _reaches(reach, obj.layer - group.layer)
                and _overlap(group, obj)
            ):
                log.note_missing("グループ制御の対象から外したオブジェクト（外せずに動く）")
                break
    return tuple(result)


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
    #: 積んだ音のフィルタ 受け持つ物のフィルタの後ろ、音量と左右の前に掛かる
    filters: tuple[Effect, ...] = ()
    #: 音量と左右
    volume: tuple[Effect, ...] = ()


#: 音の置き物と、それが効くフレームの範囲
type _Span = tuple[SoundControl, int, int]


def _group_spans(
    controls: Sequence[SoundControl], layer: int, start: int, end: int, target: bool
) -> list[_Span]:
    """``layer`` の物の ``[start, end)`` の音を動かすグループ 近い物から

    物を受け持つのは届くうちで一番近いグループ 1 つで、その外のグループは、近いグループを
    動かすことで効く（AviUtl2 で内のグループを対象から外すと、外の対象レイヤー数が 0 でも
    内の分しか効かなかった） 時間の途中で受け持つグループが変われば、範囲を分けて解く
    """
    if not target:
        return []
    found: list[_Span] = []
    left = [(start, end)]
    groups = (c for c in controls if not c.buffer and _reaches(c.reach, layer - c.layer))
    for group in sorted(groups, key=lambda c: (-c.layer, c.start)):
        rest: list[tuple[int, int]] = []
        for a, b in left:
            low, high = max(a, group.start), min(b, group.end)
            if low >= high:
                rest.append((a, b))
                continue
            found.append((group, low, high))
            found += _group_spans(controls, group.layer, low, high, group.group_target)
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
    return [
        _controlled(
            item, controls, log, fps, (item.layer, item.clip.timeline_start) not in off_target
        )
        if _is_heard(item)
        else item
        for item in items
    ]


def _controlled(
    item: MappedObject,
    controls: Sequence[SoundControl],
    log: CompatibilityReport,
    fps: float,
    target: bool,
) -> MappedObject:
    start, end = item.clip.timeline_start, item.clip.timeline_end
    stages = [_group_spans(controls, item.layer, start, end, target)]
    # オーディオバッファは奥のレイヤーから順に、そこまでの音を 1 つにして鳴らし直す
    for buffer in sorted((c for c in controls if c.buffer), key=lambda c: (c.layer, c.start)):
        low, high = max(start, buffer.start), min(end, buffer.end)
        if buffer.layer > item.layer and low < high:
            stages.append(
                [
                    (buffer, low, high),
                    *_group_spans(controls, buffer.layer, low, high, buffer.group_target),
                ]
            )
    effects: list[Effect] = []
    for number, spans in enumerate(stages):
        if number and _pans(item) and any(_mixes(control) for control, _, _ in spans):
            # 物の左右の欄は列の最後に掛かる 混ぜるフィルタがその前に来ると、振る前の音を混ぜる
            log.note_missing("左右に振った音をまとめて混ぜるモノラル化（混ぜてから振る）")
        for part in ("filters", "volume"):
            for control, low, high in spans:
                for effect in getattr(control, part):
                    made = _windowed(effect, control, (low, high), (start, end), fps, log)
                    if made is not None:
                        effects.append(made)
    if not effects:
        return item
    if item.with_sound:
        at = loose_slot(item.audio_effects)
        heard = (*item.audio_effects[:at], *effects, *item.audio_effects[at:])
        return replace(item, audio_effects=heard)
    at = loose_slot(item.clip.effects)
    own = item.clip.effects
    return replace(item, clip=replace(item.clip, effects=(*own[:at], *effects, *own[at:])))


def _mixes(control: SoundControl) -> bool:
    return any(effect.kind == "audio_monaural" for effect in control.filters)


def _pans(item: MappedObject) -> bool:
    for effect in (*item.audio_effects, *item.clip.effects):
        if effect.kind != "audio_volume" or not effect.fixed:
            continue
        pan = effect.params.get("pan")
        if isinstance(pan, AnimatedValue) and (pan.is_animated or pan.static != 0.0):
            return True
    return False


def _windowed(
    effect: Effect,
    control: SoundControl,
    part: tuple[int, int],
    whole: tuple[int, int],
    fps: float,
    log: CompatibilityReport,
) -> Effect | None:
    """``control`` のエフェクトを ``whole`` に置いた物の時刻へ直す ``part`` の外では何もしない"""
    (low, high), (start, end) = part, whole
    if effect.kind == _FADE:
        if (control.start, control.end) == (start, end) == (low, high):
            # 端がそろっていても、途中に別のグループが挟まると受け持つ区間は前後に分かれる
            # 区間ごとにそのまま積むと、フェードが 2 回掛かり、間の音まで小さくなる
            return effect
        effect = _fade_as_volume(effect, control.end - control.start, fps)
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
        window = _window(value, rest, low - control.start, low - start, high - low, end - start)
        if not take_keyframes(len(window.keyframes), log, "グループ制御(音声)の動き"):
            # 受け持つ物の数だけ点が増える 枠を越える物は動きを捨てて先頭の値で止める
            still = AnimatedValue(value.at(low - control.start))
            window = _window(still, rest, 0, low - start, high - low, end - start)
        params[name] = window
    if not changed:
        return None
    return definition.create(**params)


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
    keys, last = value.keyframes, source + length - 1
    first = max(bisect_right(keys, source, key=_frame_of) - 1, 0)
    stop = min(bisect_left(keys, last, key=_frame_of), len(keys) - 1)
    near = keys[first : max(stop, first) + 1]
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
        if left.interpolation in (Interpolation.LINEAR, Interpolation.HOLD) or (
            source <= left.frame and right.frame <= last
        ):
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


def _frame_of(key: Keyframe) -> int:
    return key.frame


def _fade_as_volume(effect: Effect, duration: int, fps: float) -> Effect:
    """グループの長さで掛かるフェードを、フレームごとの音量にする

    フェードのエフェクトはクリップの端から数えるので、グループと端が違う物へそのまま足すと
    掛かる所がずれる 音量はフレームの間は同じ値なので、フレームの真ん中の値を持たせる
    （AviUtl2 は標本ごとに滑らかに変わる 差はフレーム半分の変わり方まで）
    """

    def frames(name: str) -> float:
        value = effect.params[name]
        return value.static * fps if isinstance(value, AnimatedValue) else 0.0

    fade_in, fade_out = frames("fade_in"), frames("fade_out")
    # AviUtl2 の アウト は、最後のフレームの頭で 0 になった（クリップの終わりではない）
    last = duration - 1

    def gain(frame: int) -> float:
        middle = frame + 0.5
        level = min(1.0, middle / fade_in) if fade_in > 0.0 else 1.0
        if fade_out > 0.0:
            level = min(level, (last - middle) / fade_out)
        return 100.0 * max(level, 0.0)

    marks = {0, last, last - 1}
    corners = [fade_in - 0.5, last - fade_out - 0.5]
    if fade_in + fade_out > 0.0:
        # 2 つのフェードが重なるときの山
        corners.append(last * fade_in / (fade_in + fade_out) - 0.5)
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
