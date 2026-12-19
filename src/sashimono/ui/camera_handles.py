"""プレビューの上でカメラ制御を回す・寄せる取っ手（#592）

数の欄だけでは、カメラを目標の周りへ回した絵を思い描きながら X・Y・Z を 3 つ打つことになる
選んだカメラ制御をプレビューの上でドラッグすると、目標を中心に回る（左右で横へ、上下で上下へ）
Shift を押しながら上下へドラッグすると、目標へ寄る・離れる

値は数の欄と同じ空間（Y は上が正 カメラは既定で Z -1024 の手前）で求める 1 回のドラッグを
離したときに 1 段だけ履歴へ積む（:class:`~sashimono.ui.preview.PreviewWidget` が流す）
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from sashimono.core.commands import Command, ParamPath, SetKeyframe, SetParam
from sashimono.core.model import AnimatedValue, ClipId, ParamValue, Project
from sashimono.effects.sources import CAMERA, CAMERA_DISTANCE
from sashimono.effects.spec import TrackSpec
from sashimono.ui.preview_handles import KEYFRAME_DRAG_AT_PLAYHEAD, KEYFRAME_DRAG_SHIFT_ALL

__all__ = [
    "CAMERA_POSITION",
    "ORBIT_DEGREES_PER_PIXEL",
    "camera_commands",
    "camera_start",
    "dolly_values",
    "orbit_values",
]

#: 取っ手で変える欄 目標は動かさない（回す中心がずれると、どこを見ているのか分からなくなる）
CAMERA_POSITION = ("pos_x", "pos_y", "pos_z")

#: 画面の 1 画素あたりに回す角度 360 画素で 1 周の 4 分の 1 弱 細かく合わせたい所でも
#: 1 画素で 0.4 度なら手が震えて跳ねない
ORBIT_DEGREES_PER_PIXEL = 0.4

#: 上下に回せる角度の端 真上・真下まで回すと、カメラの上向きが決まらず絵が急に回る
_PITCH_LIMIT = 89.0

#: 寄るときの 1 画素あたりの割合 上へ 100 画素で距離が約 0.6 倍
_DOLLY_PER_PIXEL = 0.005

#: これより目標へは寄らない 0 にすると向きが決まらない
_NEAREST = 1.0

_TARGETS = ("target_x", "target_y", "target_z")


def camera_start(params: Mapping[str, ParamValue], local: int) -> dict[str, float]:
    """掴んだ時点のカメラの位置と目標 ``local`` はクリップの頭から数えた時刻"""
    values: dict[str, float] = {}
    for name in (*CAMERA_POSITION, *_TARGETS):
        value = params.get(name)
        if isinstance(value, AnimatedValue):
            values[name] = value.at(local)
        else:
            values[name] = _default(name)
    return values


def orbit_values(start: Mapping[str, float], dx: float, dy: float) -> dict[str, float]:
    """目標を中心にカメラを回した位置 ``dx`` ``dy`` は掴んだ所からの画素（Y は下が正）

    右へドラッグすると絵が右へ回るよう、カメラは目標の左へ回る 下へドラッグすると上から
    見下ろす側へ回る（絵を手で回す向き）
    """
    offset = _offset(start)
    distance = math.sqrt(sum(value * value for value in offset))
    if distance < 1e-9:
        return {}
    x, y, z = offset
    yaw = math.degrees(math.atan2(x, -z))
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, y / distance))))
    yaw -= dx * ORBIT_DEGREES_PER_PIXEL
    pitch = max(-_PITCH_LIMIT, min(_PITCH_LIMIT, pitch + dy * ORBIT_DEGREES_PER_PIXEL))
    yaw_r, pitch_r = math.radians(yaw), math.radians(pitch)
    turned = (
        distance * math.cos(pitch_r) * math.sin(yaw_r),
        distance * math.sin(pitch_r),
        -distance * math.cos(pitch_r) * math.cos(yaw_r),
    )
    return _placed(start, turned)


def dolly_values(start: Mapping[str, float], dy: float) -> dict[str, float]:
    """目標へ寄せた・離した位置 上へドラッグ（``dy`` が負）で寄る"""
    offset = _offset(start)
    distance = math.sqrt(sum(value * value for value in offset))
    if distance < 1e-9:
        return {}
    wanted = max(_NEAREST, distance * math.exp(dy * _DOLLY_PER_PIXEL))
    ratio = wanted / distance
    return _placed(start, tuple(value * ratio for value in offset))


def camera_commands(
    project: Project,
    clip_id: ClipId,
    changes: Mapping[str, float],
    frame: int,
    *,
    keyframes: str = KEYFRAME_DRAG_AT_PLAYHEAD,
) -> list[Command]:
    """カメラ制御の欄を ``changes`` にする命令 決まりは配置の取っ手と同じ

    キーフレームのある値は、既定では再生ヘッドの所へ点を打つ 設定で「全部の点を同じだけ
    ずらす」を選んでいれば、その時刻の値との差を全部の点へ足す
    """
    located = project.timeline.locate_clip(clip_id)
    if located is None:
        return []
    _, clip = located
    if clip.source is None or clip.source.kind != CAMERA.kind:
        return []
    local = min(max(frame - clip.timeline_start, 0), max(clip.duration - 1, 0))
    commands: list[Command] = []
    for name, wanted in changes.items():
        value = _clamped(name, wanted)
        path = ParamPath.of_source(clip_id, name)
        current = clip.source.params.get(name)
        if isinstance(current, AnimatedValue) and current.is_animated:
            delta = value - current.at(local)
            if abs(delta) < 1e-9:
                continue
            if keyframes == KEYFRAME_DRAG_SHIFT_ALL:
                commands.extend(
                    SetKeyframe(path, point.frame, _clamped(name, point.value + delta))
                    for point in current.keyframes
                )
            else:
                commands.append(SetKeyframe(path, local, value))
            continue
        if isinstance(current, AnimatedValue) and abs(current.static - value) < 1e-9:
            continue
        commands.append(SetParam(path, AnimatedValue(value)))
    return commands


def _offset(start: Mapping[str, float]) -> tuple[float, float, float]:
    return (
        start["pos_x"] - start["target_x"],
        start["pos_y"] - start["target_y"],
        start["pos_z"] - start["target_z"],
    )


def _placed(start: Mapping[str, float], offset: tuple[float, ...]) -> dict[str, float]:
    """目標から ``offset`` だけ離れた位置 欄の幅に収まらない小数は丸めない（戻すと絵がずれる）"""
    return {
        "pos_x": start["target_x"] + offset[0],
        "pos_y": start["target_y"] + offset[1],
        "pos_z": start["target_z"] + offset[2],
    }


def _spec(name: str) -> TrackSpec | None:
    spec = CAMERA.spec(name)
    return spec if isinstance(spec, TrackSpec) else None


def _default(name: str) -> float:
    spec = _spec(name)
    if spec is not None:
        return float(spec.default)
    return -CAMERA_DISTANCE if name == "pos_z" else 0.0


def _clamped(name: str, value: float) -> float:
    """設定パネルと同じ範囲に収める 範囲の外は、パネルで開いたときに端へ丸められる"""
    spec = _spec(name)
    if spec is None:
        return value
    return min(max(value, spec.minimum), spec.maximum)
