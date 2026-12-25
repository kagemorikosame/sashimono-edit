"""カメラ制御（#592）の光の数式 GL を使わない

カメラ制御のクリップに積んだ光源の効果（:mod:`sashimono.effects.space`）を、描く所
（:mod:`sashimono.engine.gpu.scene3d`）へ渡す形にまとめる

決まりは AviUtl2 に描かせて測った（640x360 の白い板 色は 8 ビットの値の割合）

- 光源が 1 つも無ければ光を当てない（元の色のまま）
- 環境光は明るさの割合をそのまま掛ける（50 で 127）
- 平行・点・スポットは ``明るさ × cos × 0.965`` を足し合わせる cos は面の向きと光の来る
  向き 0.965 は 60 度・45 度・35 度に傾けた板の明るさ（189・214・171）から 3 つとも
  同じ値になった
- 環境光が無いとき、光の当たらない所の明るさは ``Π(1 - 明るさ)`` 2 つの平行光源
  （50 と 50）で正面の板が 238 になった（足すと 0、大きい方だけだと 127 になり合わない）
  色の付いた光では、この底の明るさは白のまま（赤い光で正面の板が 255 127 127）
- 点光源とスポット光源の減衰は ``1 / (1 + (距離 × 減衰² / 102400)²)`` 減衰 20 で距離
  233・297・377 の明るさの比（0.547・0.424・0.315）が同じ式に乗った 減衰 10 と 50 も合う
- スポット光源の範囲は光の軸からの角度（範囲 15 で 1024 先の板に半径 280 の円）
  ぼかしはその縁をぼかす角度
- 面の照り返し（光沢）は Blinn-Phong 材質の光沢度で鋭さを決める
- 緯度は正で上から、経度は正で右から当たる（緯度 20 で影が下へ、経度 20 で左へ落ちた）

空間の向きは :mod:`sashimono.engine.camera3d` と同じ Y が下向き 欄は Y が上向きなので、
ここへ入る所で符号を返す
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sashimono.core.model import AnimatedValue, Effect, ParamValue
from sashimono.effects.space import (
    AMBIENT_LIGHT,
    BLOOM,
    DIRECTIONAL_LIGHT,
    MATERIAL,
    POINT_LIGHT,
    SPOT_LIGHT,
)

__all__ = [
    "DIFFUSE",
    "MAX_LIGHTS",
    "Bloom",
    "Light",
    "Lighting",
    "gloss_of",
    "scene_bloom",
    "scene_lighting",
]

#: 1 つのカメラで使える光源の数（平行・点・スポットを合わせて） シェーダの配列の長さ
MAX_LIGHTS = 8

#: 拡散の強さ（明るさ 100 で正面から当たった面にこの割合の光が乗る）
DIFFUSE = 0.965

#: 減衰の距離の目安（画素） 減衰 d で、距離 102400 / d² のときに光が半分になる
_DECAY_SCALE = 102400.0
#: 減衰の欄の上限（:func:`sashimono.effects.space._decay` の範囲） 二乗する前にここへ収める
#: 保存した作品の値はそのまま入るので、有限でも大きな値（1e200 など）を二乗すると
#: ``OverflowError`` でカメラの描画ごと落ちる（#653 の CodeRabbit）
_DECAY_LIMIT = 100.0

#: 材質設定を置かない面の光沢度
_DEFAULT_GLOSS = 70.0

#: 光の種類の番号（シェーダと同じ）
_KIND = {DIRECTIONAL_LIGHT: 0, POINT_LIGHT: 1, SPOT_LIGHT: 2}


def _number(params: Mapping[str, ParamValue], name: str, frame: int, default: float) -> float:
    value = params.get(name)
    if isinstance(value, AnimatedValue):
        result = value.at(frame)
    elif isinstance(value, bool) or not isinstance(value, int | float):
        return default
    else:
        result = float(value)
    return result if math.isfinite(result) else default


def _color(params: Mapping[str, ParamValue]) -> tuple[float, float, float]:
    value = params.get("color")
    if isinstance(value, tuple) and len(value) >= 3:
        try:
            return (
                min(max(float(value[0]), 0.0), 1.0),
                min(max(float(value[1]), 0.0), 1.0),
                min(max(float(value[2]), 0.0), 1.0),
            )
        except (TypeError, ValueError):
            pass
    return (1.0, 1.0, 1.0)


@dataclass(frozen=True, slots=True)
class Light:
    """平行・点・スポットの 1 つ 位置と向きは Y 下向きの空間（画素）

    ``towards`` は平行光源の光の来る向き（面から光へ向かう単位の向き）、スポット光源の
    光の軸（光から目標へ向かう単位の向き） 点光源では使わない
    """

    kind: int
    color: tuple[float, float, float]
    strength: float
    position: tuple[float, float, float]
    towards: tuple[float, float, float]
    decay: float
    cone_inner: float
    cone_outer: float
    shadow: bool
    shadow_range: float
    tilt: float


@dataclass(frozen=True, slots=True)
class Bloom:
    strength: float
    spread: float


@dataclass(frozen=True, slots=True)
class Lighting:
    """1 コマの光 ``base`` は光の当たらない所の明るさ（RGB）"""

    base: tuple[float, float, float]
    lights: tuple[Light, ...]

    @property
    def shadowed(self) -> tuple[Light, ...]:
        return tuple(light for light in self.lights if light.shadow)


def _unit(vector: Sequence[float]) -> tuple[float, float, float]:
    length = math.sqrt(sum(v * v for v in vector))
    if length < 1e-9:
        return (0.0, 0.0, 1.0)
    return (vector[0] / length, vector[1] / length, vector[2] / length)


def _light(effect: Effect, frame: int) -> Light:
    params = effect.params

    def read(name: str, default: float) -> float:
        return _number(params, name, frame, default)

    strength = min(max(read("brightness", 50.0) / 100.0, 0.0), 1.0)
    position = (read("pos_x", 0.0), -read("pos_y", 0.0), read("pos_z", -1024.0))
    towards: tuple[float, float, float] = (0.0, 0.0, 1.0)
    inner = outer = -1.0
    if effect.kind == DIRECTIONAL_LIGHT:
        latitude = math.radians(read("latitude", 0.0))
        longitude = math.radians(read("longitude", 0.0))
        towards = (
            math.sin(longitude) * math.cos(latitude),
            -math.sin(latitude),
            -math.cos(longitude) * math.cos(latitude),
        )
    elif effect.kind == SPOT_LIGHT:
        target = (read("target_x", 0.0), -read("target_y", 0.0), read("target_z", 0.0))
        towards = _unit([t - p for t, p in zip(target, position, strict=True)])
        cone = max(read("range", 15.0), 0.0)
        blur = max(read("blur", 1.0), 0.0)
        inner = math.cos(math.radians(min(max(cone - blur / 2.0, 0.0), 179.0)))
        outer = math.cos(math.radians(min(cone + blur / 2.0, 179.9)))
        if inner <= outer:
            inner = outer + 1e-6
    shadow = effect.kind != POINT_LIGHT and params.get("shadow", True) is not False
    return Light(
        kind=_KIND[effect.kind],
        color=_color(params),
        strength=strength,
        position=position,
        towards=towards,
        decay=min(max(read("decay", 0.0), 0.0), _DECAY_LIMIT) ** 2 / _DECAY_SCALE,
        cone_inner=inner,
        cone_outer=outer,
        shadow=shadow,
        shadow_range=max(read("shadow_range", 20000.0), 1.0),
        tilt=read("tilt", 0.0),
    )


def scene_lighting(effects: Sequence[Effect], frame: int) -> Lighting | None:
    """カメラ制御のクリップの効果から光をまとめる 光源が 1 つも無ければ ``None``"""
    lights: list[Light] = []
    ambient: list[tuple[float, float, float]] = []
    for effect in effects:
        if not effect.enabled:
            continue
        if effect.kind == AMBIENT_LIGHT:
            strength = min(max(_number(effect.params, "brightness", frame, 50.0), 0.0), 100.0)
            red, green, blue = _color(effect.params)
            share = strength / 100.0
            ambient.append((red * share, green * share, blue * share))
        elif effect.kind in _KIND and len(lights) < MAX_LIGHTS:
            lights.append(_light(effect, frame))
    if not lights and not ambient:
        return None
    if ambient:
        base = (
            sum(c[0] for c in ambient),
            sum(c[1] for c in ambient),
            sum(c[2] for c in ambient),
        )
    else:
        dark = 1.0
        for light in lights:
            dark *= 1.0 - light.strength
        base = (dark, dark, dark)
    return Lighting(base=base, lights=tuple(lights))


def scene_bloom(effects: Sequence[Effect], frame: int) -> Bloom | None:
    """ライトブルーム 無いか強さ 0 なら ``None``"""
    for effect in effects:
        if effect.enabled and effect.kind == BLOOM:
            strength = max(_number(effect.params, "strength", frame, 100.0), 0.0) / 100.0
            spread = max(_number(effect.params, "spread", frame, 400.0), 0.0)
            if strength > 0.0 and spread > 0.0:
                return Bloom(strength=strength, spread=spread)
    return None


def gloss_of(effects: Sequence[Effect], frame: int) -> float:
    """撮られるクリップの光沢度（0..100） 材質設定が無ければ既定"""
    for effect in effects:
        if effect.enabled and effect.kind == MATERIAL:
            return min(max(_number(effect.params, "gloss", frame, _DEFAULT_GLOSS), 0.0), 100.0)
    return _DEFAULT_GLOSS
