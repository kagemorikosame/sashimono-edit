"""色と音の雑音の自動補正の計算（#336） AI の道具と、タイムラインの右クリックが同じ所を通る

AI の ``auto_color`` ``reduce_noise`` と、人の〔色を自動で整える…〕〔ノイズを自動で減らす…〕は、
ここで測って同じ命令を作る 入口ごとに書くと、同じクリップで人と AI の直し方が食い違う
命令を当てるのは呼ぶ側（AI は :meth:`EditorHost.apply_commands`、人は窓の ``execute_all`` で
人の印 :attr:`Author.PERSON`）で、どちらも取り消し 1 回で戻る

ここは Qt を知らない 測る材料（サムネイルと波形）は :class:`FixSource` から受け取る
編集画面（:class:`~sashimono.ui.main_window.MainWindow`）も AI のホストもそれを満たす
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, Protocol

import numpy as np

from sashimono.ai.host import ToolError
from sashimono.core.commands import (
    AddEffect,
    Command,
    ParamPath,
    RemoveEffect,
    SetEffectEnabled,
    SetParam,
)
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.mixing import track_gain_db
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    ClipId,
    Effect,
    EffectId,
    MediaId,
    MediaItem,
    Project,
    Track,
    TrackKind,
    heard_stream,
)
from sashimono.effects import registry
from sashimono.effects.audio import DENOISE_KIND, LIMITER_KIND
from sashimono.effects.limiter import (
    CEILING_DB_RANGE,
    DEFAULT_CEILING_DB,
    DEFAULT_RELEASE_MS,
    ceiling_before_fader,
)
from sashimono.engine.audio.noise import QUIET_NOISE_DB, NoiseEstimate, estimate_noise
from sashimono.engine.audio.waveform import Waveform
from sashimono.engine.auto_color import (
    GRADE_KIND,
    graded,
    pixels_of,
    plan_auto,
    plan_match,
    thinned,
)
from sashimono.engine.cache.thumbnails import Filmstrip
from sashimono.engine.checks.report import CheckReport

__all__ = [
    "AUTO_GRADE_PARAMS",
    "COLOR_SAMPLE_TILES",
    "ColorFix",
    "ColorRequest",
    "FixSource",
    "NoiseFix",
    "NoiseRequest",
    "can_auto_color",
    "clips_overlap",
    "has_limiter",
    "left_limiters",
    "limited_ceiling",
    "limited_peak",
    "limiter_ceiling",
    "limiter_commands",
    "limiters_match",
    "measures_apart",
    "picture_clip",
    "plan_color_fix",
    "plan_noise_fix",
    "raise_cap",
    "track_gain_db",
]


def has_limiter(clip: Clip) -> bool:
    """リミッターが効いているクリップか（#414）"""
    return any(effect.kind == LIMITER_KIND and effect.enabled for effect in clip.effects)


def clips_overlap(clips: Sequence[Clip]) -> bool:
    """同じ時刻に 2 本以上が鳴るか（トラックをまたいで見る）

    リミッターはクリップごとに掛かるので、重なって鳴る音の和は上限を越えうる AI の道具と
    人の〔音量を基準にそろえる…〕が同じここで見て、確かめ直すよう伝える
    """
    spans = sorted((clip.timeline_start, clip.timeline_end) for clip in clips)
    reach = None
    for begin, finish in spans:
        if reach is not None and begin < reach:
            return True
        reach = finish if reach is None else max(reach, finish)
    return False


#: 補間の行き過ぎ（back・elastic）を拾うため、キーフレームの間を何点で見るか 上限の山と谷は
#: 区間の 1/32 より細かくは動かない
_CURVE_SAMPLES = 32


def _lowest_ceiling(effect: Effect) -> float:
    """リミッターが実際に使う上限のいちばん低い所（dBFS） 省いた欄は既定、範囲の外は範囲に収める

    リミッターと同じ読み方をしないと、省いた上限（-1 dBFS）や補間で下へ行き過ぎた所で潰れるのに、
    基準に届いたと答える（PR #451 の CodeRabbit の指摘）
    """
    value = effect.params.get("ceiling", DEFAULT_CEILING_DB)
    if isinstance(value, AnimatedValue):
        if value.is_animated:
            keys = value.keyframes
            points = [k.value for k in keys]
            for left, right in pairwise(keys):
                span = right.frame - left.frame
                points += [
                    value.at(left.frame + span * step / _CURVE_SAMPLES)
                    for step in range(1, _CURVE_SAMPLES)
                ]
        else:
            points = [value.static]
    elif isinstance(value, int | float):
        points = [float(value)]
    else:
        points = [DEFAULT_CEILING_DB]
    low, high = CEILING_DB_RANGE
    return float(np.clip(min(points), low, high))


def limited_ceiling(targets: Sequence[tuple[Track, Clip]], ceiling: float) -> float:
    """``ceiling`` と、効いているリミッターが書き出しで止める所の低い方 上げる量の上限に使う

    :func:`~sashimono.core.mixing.loudness_gain` の ``raise_ceiling`` へ渡す 上げる量だけを
    止め、下げる理由にはしない

    音量の欄はリミッターの前に掛かる 上限より上へ上げた分はリミッターが潰すので、測った音量より
    上がらないのに基準に届いたと答える（PR #451 の CodeRabbit の指摘） 測った山はトラックの音量の
    後の値なので、リミッターの上限にもトラックの倍率を足して同じ所で比べる
    """
    lowest = ceiling
    for track, clip in targets:
        for effect in clip.effects:
            if effect.kind == LIMITER_KIND and effect.enabled:
                lowest = min(lowest, _lowest_ceiling(effect) + track_gain_db(track))
    return lowest


def raise_cap(targets: Sequence[tuple[Track, Clip]], ceiling: float) -> float | None:
    """:func:`~sashimono.core.mixing.loudness_gain` の ``raise_ceiling`` に渡す値

    前に積んだリミッターが ``ceiling`` より下で止めるときだけ、その所を返す それ以外は None
    ``ceiling`` を渡すと、新しく積むリミッターで山を抑えて（squeeze）上げる分まで止め、
    設定でリミッターを入れても基準に届かない 画面と AI の両方がここを通る（PR #451 の CodeRabbit）
    """
    cap = limited_ceiling(targets, ceiling)
    return cap if cap < ceiling else None


def limiter_ceiling(track: Track, ceiling: float) -> float:
    """書き出しの山を ``ceiling`` dBFS に収めるため、``track`` のクリップのリミッターに置く上限

    トラックの倍率の分だけ下げる 欄の範囲（:data:`CEILING_DB_RANGE` -20〜+20 dB #499）を越える分は
    収め切れないので、
    :func:`limited_peak` で書き出しの山を言い直す
    """
    return ceiling_before_fader(ceiling, track_gain_db(track))


#: 重なる分だけ下げて置いた上限の控え（#494） 欄には無く、音にも効かない 上限がこの値のままなら
#: そろえたときの物、違えば人が直した物と読む 控えないと、下げた物を人の物と読んで掛け直せない
FITTED_CEILING = "fitted_ceiling"
#: 前にそろえたときのリミッターと読む、上限と戻る速さの差
_SAME_LIMITER = 0.05
#: 欄の上端が 0 dB だった頃（#499 の前）の上端 そろえる道具はここで頭打ちにして置いた
_OLD_TOP_DB = 0.0


def redoable_limiters(targets: Sequence[tuple[Track, Clip]], ceiling: float) -> frozenset[EffectId]:
    """外して測り直してよいリミッター 効いている物が全部そろえた形のときだけ返す（#494）

    そろえた形は、末尾に 1 つ・上限が :func:`limiter_ceiling` か重なる分だけ下げて置いた値
    （:data:`FITTED_CEILING` の控えと同じ）・戻る速さが既定・どれも動かない物
    人が整えたリミッターを外して測ると、その人の作った音と違う音から掛ける量を決める 1 つでも
    違えば空（前の形のとおり、抑えた後の音を測って重ねて抑えない）
    """
    found: set[EffectId] = set()
    for track, clip in targets:
        active = [e for e in clip.effects if e.kind == LIMITER_KIND and e.enabled]
        if not active:
            continue
        if len(active) > 1 or active[0] is not clip.effects[-1]:
            return frozenset()
        fitted = active[0].params.get(FITTED_CEILING)
        ceilings = [limiter_ceiling(track, ceiling)]
        if ceilings[0] > _OLD_TOP_DB:
            # 欄が 0 dB までだったときに頭打ちで置いた物（#499） 人の物と読むと外して測れず、
            # 音量を下げたトラックが前の止まる所のまま基準に届かない（PR #501 の Sourcery の指摘）
            ceilings.append(_OLD_TOP_DB)
        if isinstance(fitted, AnimatedValue) and not fitted.is_animated:
            ceilings.append(fitted.static)
        wanted = {"ceiling": ceilings, "release": [DEFAULT_RELEASE_MS]}
        for name, allowed in wanted.items():
            value = active[0].params.get(name, allowed[0])
            if isinstance(value, AnimatedValue):
                if value.is_animated:
                    return frozenset()
                value = value.static
            if not isinstance(value, int | float) or all(
                abs(value - expected) > _SAME_LIMITER for expected in allowed
            ):
                return frozenset()
        found.add(active[0].id)
    return frozenset(found)


def measures_apart(targets: Sequence[tuple[Track, Clip]], ceiling: float) -> bool:
    """混ぜた後の音からは、リミッターの抑える量が読めない形か（#494）

    重なって鳴る・定位を振っている・トラックの音量で止まる所が頼んだ上限と違う のどれか
    その形だけ、クリップの組とリミッターの前の山を分けて測る（手間が増える）
    """
    if clips_overlap([clip for _, clip in targets]):
        return True
    for track, _clip in targets:
        if track.kind is not TrackKind.VIDEO and track.pan != 0.0:
            return True
        if abs(limiter_ceiling(track, ceiling) + track_gain_db(track) - ceiling) > 1e-6:
            return True
    return False


def loudness_predictor(
    report: CheckReport, ceiling: float, clips: Sequence[Clip]
) -> Callable[[float], float | None] | None:
    """掛ける量から抑えた後の音量を見積もる手（#494） 見積もれなければ ``None``

    トラックの音量は測った音に入っているので、書き出しで止まる所（``ceiling``）で見積もる
    重なって鳴るクリップでは見積もらない リミッターはクリップごとに掛かるのに、測ったのは混ぜた
    後の音 混ぜた山を抑える見込みで上げると、抑えられなかった分だけ基準より大きくなる
    """
    dynamics = report.dynamics
    if dynamics is None or clips_overlap(clips):
        return None
    # ミキサのリミッターはクリップの頭で絞る量を持ち越さない（前のクリップの音を読まない）
    starts = [(clip.timeline_start - report.start) / report.fps for clip in clips]
    return lambda gain: dynamics.limited_loudness(gain, ceiling, starts)


def limited_peak(targets: Sequence[tuple[Track, Clip]], ceiling: float) -> float:
    """:func:`limiter_commands` で積んだリミッターが、書き出しで山を止める所の一番高い所（dBFS）

    トラックの倍率が大きすぎて上限の範囲で収め切れないと ``ceiling`` より高くなる
    """
    return max(
        (limiter_ceiling(track, ceiling) + track_gain_db(track) for track, _ in targets),
        default=ceiling,
    )


def limiters_match(targets: Sequence[tuple[Track, Clip]], ceiling: float) -> bool:
    """どのクリップにも、上限が ``ceiling`` に当たる効いたリミッターがもうあるか"""
    for track, clip in targets:
        wanted = limiter_ceiling(track, ceiling)
        found = next((e for e in clip.effects if e.kind == LIMITER_KIND and e.enabled), None)
        if found is None or abs(_lowest_ceiling(found) - wanted) > _SAME_LIMITER:
            return False
    return True


def left_limiters(
    targets: Sequence[tuple[Track, Clip]], ceiling: float, bypassed: frozenset[EffectId]
) -> list[tuple[Track, Clip]]:
    """外して測った（``bypassed``）のに、上限が ``ceiling`` と違う値のまま残るリミッターのクリップ

    抑える量が 0 の計画でも、残った低い上限は書き出しで効く 外して測った音量と食い違う
    """
    return [
        (track, clip)
        for track, clip in targets
        if any(effect.id in bypassed for effect in clip.effects)
        and not limiters_match([(track, clip)], ceiling)
    ]


def limiter_commands(
    targets: Sequence[tuple[Track, Clip]], ceiling: float, lowered: float = 0.0
) -> list[Command]:
    """どのクリップにもリミッターを積む もうあれば上限だけを置き換える（重ねて掛けない #414）

    AI の ``normalize_loudness`` と人の〔音量を基準にそろえる…〕が同じここを通る 積む位置は
    音量とフェードの後（``AddEffect`` が決める） 上限はトラックの倍率を引いた値
    （:func:`limiter_ceiling`） ``lowered`` は重なる分の余裕として下げる量（#494）
    """
    commands: list[Command] = []
    for track, clip in targets:
        local = limiter_ceiling(track, ceiling - lowered)
        placed = registry.require(LIMITER_KIND).create(ceiling=local)
        if lowered > 0:
            placed = placed.with_param(FITTED_CEILING, AnimatedValue(static=local))
        limiters = [effect for effect in clip.effects if effect.kind == LIMITER_KIND]
        # 外して測った物（:func:`redoable_limiters`）と同じ、効いている物を先に取る 前にある無効な
        # 物を取ると、積み直した物と効いていた物が 2 つ重なって潰れる
        found = next((e for e in limiters if e.enabled), limiters[0] if limiters else None)
        if found is None:
            commands.append(AddEffect(clip.id, placed))
            continue
        value = found.params.get("ceiling")
        if isinstance(value, AnimatedValue) and value.is_animated:
            # 人が付けた動きを 1 つの値で黙って消さない（ノイズ除去の掛け直しと同じ）
            raise ToolError(
                fill_later(
                    "{id} のリミッターは上限をキーフレームで動かしています "
                    "置き換えると動きが消えるので触りません limiter を false "
                    "にして呼び直すか、設定パネルで直してください",
                    id=clip.id,
                )
            )
        if found is not clip.effects[-1]:
            # 読み込んだファイルでは、無効のリミッターが音量の欄やほかの音のエフェクトより前に
            # あることがある そのまま有効にすると、後で上げた音量の山を抑えない 末尾へ積み直す
            # （固定の欄はまたいで動かせないので、動かすのでなく外して足す）
            commands += [RemoveEffect(clip.id, found.id), AddEffect(clip.id, placed)]
            continue
        path = ParamPath.of_effect(clip.id, found.id, "ceiling")
        commands.append(SetParam(path, AnimatedValue(static=local)))
        if lowered > 0 or FITTED_CEILING in found.params:
            # 通常の値へ戻すときも控えを書き換える 残すと、人が前の値へ直した上限をそろえた物と読む
            note = ParamPath.of_effect(clip.id, found.id, FITTED_CEILING)
            commands.append(SetParam(note, AnimatedValue(static=local)))
        if not found.enabled:
            commands.append(SetEffectEnabled(clip.id, found.id, True))
    return commands


#: 色を測るのに使うサムネイルの枚数の上限 0.5 秒ごとの絵なので、長いクリップでも
#: 等間隔に間引いてこれだけを見る 明るさの分布と色の平均はこの数で落ち着く
COLOR_SAMPLE_TILES = 24
#: 色の自動補正が入れる値（拡張色調補正の欄） 掛け直すときはここだけを置き換え、人が足した
#: ほかの欄（リフト・色相など）は残す
AUTO_GRADE_PARAMS = (
    "luma_gain",
    "luma_offset",
    "luma_gamma",
    "sat_gain",
    "red_gain",
    "green_gain",
    "blue_gain",
)


class FixSource(Protocol):
    """測る材料を出す所（編集画面か AI のホスト）"""

    def filmstrip(self, media: MediaItem, stream: int | None = None) -> Filmstrip | None: ...

    def waveform(self, media: MediaItem, stream: int | None = None) -> Waveform | None: ...

    def analyze(self, media: MediaItem) -> None: ...


@dataclass(frozen=True, slots=True)
class ColorRequest:
    """色の直し方 AI の引数と右クリックの窓の欄が同じ形"""

    strength: float
    exposure: bool = True
    white_balance: bool = True
    #: 合わせる相手のクリップ ``None`` なら素材ごとに整える
    match: ClipId | None = None


@dataclass(frozen=True, slots=True)
class ColorFix:
    """色の補正の命令と、クリップごとの様子"""

    commands: tuple[Command, ...]
    rows: tuple[dict[str, Any], ...]
    #: もう整っていて何もしなかったクリップ
    unchanged: tuple[ClipId, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class NoiseRequest:
    """雑音の減らし方"""

    reduction: float
    sensitivity: float
    #: 測って掛けないと決めたクリップにも掛けるか
    force: bool = False


@dataclass(frozen=True, slots=True)
class NoiseFix:
    """ノイズ除去の命令と、クリップごとの様子・掛けなかった訳"""

    commands: tuple[Command, ...]
    rows: tuple[dict[str, Any], ...]
    skipped: tuple[dict[str, str], ...] = field(default=())


def can_auto_color(project: Project, track: Track, clip: Clip, *, editing: bool = True) -> bool:
    """色を測れる（``editing`` なら直せる ロックしていない）クリップか

    右クリックの灰色と、窓の合わせる相手の候補に使う AI の道具と同じ決まり
    """
    try:
        _check_picture(project, track, clip, str(clip.id), editing=editing)
    except ToolError:
        return False
    return True


def picture_clip(project: Project, clip_id: object, *, editing: bool = True) -> tuple[Track, Clip]:
    """素材の絵を描くクリップ テキスト・図形・置いたシーン・音だけのクリップは測れないので断る

    変える（``editing``）ならロックしたトラックのクリップも断る 合わせる相手（見るだけ）は
    ロックしていても使う
    """
    located = project.timeline.locate_clip(ClipId(str(clip_id)))
    if located is None:
        raise ToolError(fill_later("クリップが見つかりません: {clip_id}", clip_id=clip_id))
    _check_picture(project, *located, str(clip_id), editing=editing)
    return located


def _check_picture(project: Project, track: Track, clip: Clip, name: str, *, editing: bool) -> None:
    media = project.find_media(clip.media_id) if clip.media_id is not None else None
    if media is None or not project.draws_picture(track, clip) or not media.has_video:
        raise ToolError(
            fill_later(
                "{name} は素材の絵を描くクリップではありません（テキスト・図形・置いたシ"
                "ーン・音だけのクリップは色を測れない） "
                "動画か画像のクリップを指してください",
                name=name,
            )
        )
    if editing and track.locked:
        raise ToolError(
            fill_later(
                "{name} のトラック {name2} はロックされています 変えるなら "
                "set_track_state でロックを解いてから",
                name=name,
                name2=track.name,
            )
        )


def plan_color_fix(
    source: FixSource, project: Project, targets: list[Clip], request: ColorRequest
) -> ColorFix:
    """クリップの絵を測り、拡張色調補正を積む（もうあれば置き換える）命令を作る"""
    if not request.exposure and not request.white_balance:
        raise ToolError(tr_later("exposure と white_balance の両方を false にすると何も直しません"))
    model: Clip | None = None
    if request.match is not None:
        _, model = picture_clip(project, request.match, editing=False)
        if any(clip.id == model.id for clip in targets):
            raise ToolError(
                tr_later("合わせる相手（match_clip_id）を直すクリップに入れないでください")
            )
    _require_strips(source, project, [*targets, *([model] if model is not None else [])])
    reference: Any = None
    if model is not None:
        reference = _clip_pixels(source, project, model, graded_head=True)
    rows: list[dict[str, Any]] = []
    unchanged: list[ClipId] = []
    commands: list[Command] = []
    for clip in targets:
        pixels = _clip_pixels(source, project, clip, graded_head=False)
        if reference is None:
            plan = plan_auto(
                pixels,
                strength=request.strength,
                exposure=request.exposure,
                white_balance=request.white_balance,
            )
        else:
            plan = plan_match(
                pixels,
                reference,
                strength=request.strength,
                exposure=request.exposure,
                white_balance=request.white_balance,
            )
        if not plan.changes and not _has_auto_values(clip):
            unchanged.append(clip.id)
            continue
        # 直す物が無くても、頭の補正に前の自動の値（色合わせなど）が残っていれば 0 へ戻す
        # 戻さないと「整っています」と返しながら前の補正が効き続ける（#387 の Codex の指摘）
        made, replaced = _grade_commands(clip, plan.params)
        commands.extend(made)
        row: dict[str, Any] = {
            "clip_id": str(clip.id),
            "before": plan.before.summary(),
            "after": plan.after.summary(),
            "params": plan.params,
            "replaced": replaced,
        }
        if plan.notes:
            row["notes"] = list(plan.notes)
        rows.append(row)
    return ColorFix(tuple(commands), tuple(rows), tuple(unchanged))


def _require_strips(source: FixSource, project: Project, clips: list[Clip]) -> None:
    """測るクリップの素材のサムネイルがそろっているかを先に見る 足りなければ全部の用意を頼んで断る

    1 本ずつ測りながら断ると、1 本目のまだの素材で止まって残りの用意を頼まず、素材の数だけ
    呼び直すことになる（#387 の CodeRabbit の指摘） 何も作らずに断るのは今までと同じ
    名前は素材の名前なので、名前と場所を送らない人にはブリッジが伏せる（ほかの断りの文と同じ）
    """
    waiting: dict[MediaId, MediaItem] = {}
    for clip in clips:
        media = project.find_media(clip.media_id) if clip.media_id is not None else None
        if media is None or media.id in waiting:
            continue
        strip = source.filmstrip(media, clip.stream_index)
        if strip is None or strip.count == 0:
            waiting[media.id] = media
    if not waiting:
        return
    for media in waiting.values():
        source.analyze(media)
    names = "、".join(media.name for media in waiting.values())
    raise ToolError(
        fill_later(
            "{names} のサムネイルがまだできていません（取り込みの後に裏で作る） "
            "何も変えていません 少し待ってからもう 1 度呼んでください",
            names=names,
        )
    )


def _clip_tiles(source: FixSource, project: Project, clip: Clip) -> list[tuple[int, Any]]:
    """クリップに映る範囲のサムネイル（RGBA）と、それを映すクリップの中のコマ

    コマはクリップの頭から等間隔に選び、絵の時刻は描くときと同じ :meth:`Clip.picture_time`
    （速度と止めた絵を含む）で引く コマを一緒に返すのは、キーフレームで動く補正をサムネイル
    ごとに描くときと同じコマの値で当てるため（#387 の CodeRabbit の指摘）
    同じサムネイルを指すコマは最初の 1 つだけを残す まだ無ければ用意を頼んで断る
    """
    media = project.find_media(clip.media_id) if clip.media_id is not None else None
    if media is None:
        raise ToolError(fill_later("{id} の素材が見つかりません", id=clip.id))
    # 映すのはクリップの映像の流れ（映像と混合のトラックのどちらも stream_index が絵の流れ）
    # 1 本目で測ると、2 本目を映すクリップの色を別のカメラの絵で決めてしまう
    strip = source.filmstrip(media, clip.stream_index)
    if strip is None or strip.count == 0:
        source.analyze(media)
        raise ToolError(
            fill_later(
                "{name} のサムネイルがまだできていません（取り込みの後に裏で作る） "
                "少し待ってからもう 1 度呼んでください",
                name=media.name,
            )
        )
    picks = COLOR_SAMPLE_TILES
    frames: dict[int, int] = {}
    for step in range(picks):
        local = clip.duration * step // picks
        index = strip.index_at(clip.picture_time(local, project.rate))
        if index is not None:
            frames.setdefault(index, local)
    return [
        (frames[index], tile) for index in sorted(frames) if (tile := strip.tile(index)) is not None
    ]


def _head_grade(clip: Clip) -> Effect | None:
    """クリップの頭（一番先に掛かる所）にある拡張色調補正 色の自動補正が置く所"""
    if clip.effects and clip.effects[0].kind == GRADE_KIND and not clip.effects[0].fixed:
        return clip.effects[0]
    return None


def _has_auto_values(clip: Clip) -> bool:
    """頭の拡張色調補正の自動補正の欄に、0 へ戻すべき値が入っているか

    キーフレームで動いている欄は人が付けた動きなので戻さない（戻すと動きが消える）
    動きを戻す物に数えると、直す物の無いクリップで断ることになり、一緒に頼んだほかの
    クリップも直らない（#387 の CodeRabbit の指摘） 直す物があるクリップで動きを断る
    :func:`_grade_commands` の守りはそのまま
    """
    head = _head_grade(clip)
    if head is None:
        return False
    values = [head.params.get(name) for name in AUTO_GRADE_PARAMS]
    if any(isinstance(value, AnimatedValue) and value.is_animated for value in values):
        return False
    return any(isinstance(value, AnimatedValue) and value.static != 0.0 for value in values)


def _clip_pixels(source: FixSource, project: Project, clip: Clip, *, graded_head: bool) -> Any:
    """クリップの絵の画素（sRGB） ``graded_head`` なら頭の拡張色調補正を掛けた後の色

    合わせる相手は、色の自動補正を掛けた後の見え方に合わせる 素材のままの色に合わせると、
    整えたクリップに合わせたつもりで整える前の色へ寄る
    """
    tiles = _clip_tiles(source, project, clip)
    head = _head_grade(clip)
    if not (graded_head and head is not None and head.enabled):
        pixels = pixels_of([tile for _, tile in tiles])
    else:
        # 値はサムネイルを映すコマで引く（描くときと同じ AnimatedValue.at） static はキーフレームの
        # ある値では使われないので、static で読むと描いた色と大きく違う色に合わせる
        parts = [graded(pixels_of([tile]), _grade_values(head, frame)) for frame, tile in tiles]
        parts = [part for part in parts if len(part)]
        pixels = thinned(np.concatenate(parts)) if parts else np.zeros((0, 3))
    if len(pixels) == 0:
        raise ToolError(fill_later("{id} の絵がすべて透けていて色を測れません", id=clip.id))
    return pixels


def _grade_values(head: Effect, frame: int) -> dict[str, float | bool]:
    """拡張色調補正の値をクリップの頭から ``frame`` コマ目で解く（描画と同じ解き方）"""
    values: dict[str, float | bool] = {
        name: value.at(frame)
        for name, value in head.params.items()
        if isinstance(value, AnimatedValue)
    }
    values |= {name: value for name, value in head.params.items() if isinstance(value, bool)}
    return values


def _grade_commands(clip: Clip, params: dict[str, float]) -> tuple[list[Command], bool]:
    """拡張色調補正をクリップの頭へ積む 頭にもうあれば自動補正の欄だけを置き換える

    頭に積むのは、測ったのが素材の色だから 後ろに積むと、前に積んだエフェクト（色を変える
    物など）を通した後の絵に、素材の色で決めた値を掛けることになる
    返す真偽は置き換えたか
    """
    head = _head_grade(clip)
    if head is None:
        effect = registry.require(GRADE_KIND).create(**params)
        return [AddEffect(clip.id, effect, index=0)], False
    moving = [
        name
        for name in AUTO_GRADE_PARAMS
        if isinstance(value := head.params.get(name), AnimatedValue) and value.is_animated
    ]
    if moving:
        raise ToolError(
            fill_later(
                "{id} の頭の拡張色調補正は {names} をキーフレームで動かしています "
                "置き換えると動きが消えるので触りません "
                "外すか、別のクリップで試してください",
                id=clip.id,
                names=", ".join(moving),
            )
        )
    commands: list[Command] = [
        SetParam(
            ParamPath.of_effect(clip.id, head.id, name),
            AnimatedValue(static=params.get(name, 0.0)),
        )
        for name in AUTO_GRADE_PARAMS
    ]
    if not head.enabled and params:
        # 人が切った補正の値だけを直すと、効いていないのに整えたと返すことになる
        # 0 へ戻すだけ（直す物が無い）なら入れ直さない
        commands.append(SetEffectEnabled(clip.id, head.id, True))
    return commands, True


def plan_noise_fix(
    source: FixSource,
    project: Project,
    targets: list[tuple[Track, Clip]],
    request: NoiseRequest,
) -> NoiseFix:
    """音のクリップの雑音を測り、ノイズ除去を積む（もうあれば置き換える）命令を作る

    波形がまだ無い素材があれば、解析を頼んで何も作らずに断る（一部だけ掛けると、どれに
    掛かったのかを追えない）
    """
    waiting: list[MediaItem] = []
    measured: list[tuple[Clip, NoiseEstimate | None]] = []
    for track, clip in targets:
        media = project.find_media(clip.media_id) if clip.media_id is not None else None
        if media is None:
            # 置いたシーンは素材の波形を持たない 測らずに掛けるのは force のときだけ
            measured.append((clip, None))
            continue
        waveform = source.waveform(media, heard_stream(track, clip))
        if waveform is None:
            source.analyze(media)
            waiting.append(media)
            continue
        estimate = estimate_noise(waveform, clip.source_in, clip.source_out(project.rate))
        measured.append((clip, estimate))
    if waiting:
        names = "、".join(dict.fromkeys(media.name for media in waiting))
        raise ToolError(
            fill_later(
                "{names} の波形解析がまだ終わっていません 何も変えていません "
                "少し待ってから呼んでください",
                names=names,
            )
        )
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    commands: list[Command] = []
    for clip, estimate in measured:
        reason = _noise_skip_reason(estimate)
        if reason and not request.force:
            if any(effect.kind == DENOISE_KIND for effect in clip.effects):
                # 前に掛けたノイズ除去は外さない（人が足した物かもしれない） 効き続けることは
                # 書いておく 書かないと、掛けないと返したのに音が変わったままに見える
                reason += " 前からのノイズ除去はそのまま残しています"
            skipped.append({"clip_id": str(clip.id), "reason": reason})
            continue
        made, replaced = _denoise_commands(clip, request.reduction, request.sensitivity)
        commands.extend(made)
        row: dict[str, Any] = {"clip_id": str(clip.id), "replaced": replaced}
        if estimate is not None:
            row |= {
                "noise_dbfs": estimate.noise_db,
                "speech_dbfs": estimate.speech_db,
                "margin_db": round(estimate.margin_db, 1),
            }
        if reason:
            row["forced"] = reason
        rows.append(row)
    return NoiseFix(tuple(commands), tuple(rows), tuple(skipped))


def _noise_skip_reason(estimate: NoiseEstimate | None) -> str:
    """見積もりから掛けない訳 掛けてよければ空"""
    if estimate is None:
        return "素材の波形が無いか 1 秒より短く、雑音を測れません（置いたシーンなど）"
    if not estimate.audible:
        return (
            f"雑音は {estimate.noise_db:g} dBFS で聞こえない大きさです"
            f"（{QUIET_NOISE_DB:g} dBFS 以下）"
        )
    if not estimate.has_quiet_parts:
        return (
            f"静かな所と大きい所の差が {estimate.margin_db:.1f} dB しかありません"
            "（音楽か、ずっと続く音か、雑音に埋もれた声） 下げると声や音楽まで削れます"
        )
    return ""


def _denoise_commands(
    clip: Clip, reduction: float, sensitivity: float
) -> tuple[list[Command], bool]:
    """ノイズ除去を積む もうあれば値だけを置き換える（重ねて掛けると声まで削れる）"""
    found = next((effect for effect in clip.effects if effect.kind == DENOISE_KIND), None)
    if found is None:
        effect = registry.require(DENOISE_KIND).create(reduction=reduction, sensitivity=sensitivity)
        # 位置は渡さない 固定の項目（音量・フェード）の前へ入る 雑音を下げてから音量を掛ける
        return [AddEffect(clip.id, effect)], False
    moving = [
        name
        for name in ("reduction", "sensitivity")
        if isinstance(value := found.params.get(name), AnimatedValue) and value.is_animated
    ]
    if moving:
        # 拡張色調補正と同じく、人が付けた動きを 1 つの値で黙って消さない（#387 の Codex の指摘）
        raise ToolError(
            fill_later(
                "{id} のノイズ除去は {names} をキーフレームで動かしています "
                "置き換えると動きが消えるので触りません 設定パネルで直してください",
                id=clip.id,
                names=", ".join(moving),
            )
        )
    commands: list[Command] = [
        SetParam(ParamPath.of_effect(clip.id, found.id, name), AnimatedValue(static=value))
        for name, value in (("reduction", reduction), ("sensitivity", sensitivity))
    ]
    if not found.enabled:
        commands.append(SetEffectEnabled(clip.id, found.id, True))
    return commands, True
