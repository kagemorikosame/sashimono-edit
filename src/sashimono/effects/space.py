"""3D の空間（カメラ制御 #592）の効果

どれも絵を直接は変えない（シェーダを持たない） カメラ制御のクリップに積む物（光源・
カメラの動き）と、カメラ制御が撮るクリップに積む物（材質・向き）があり、カメラ制御で
撮るときに :mod:`sashimono.engine.render.camera` が読んで使う カメラ制御の外では何もしない

値の意味は AviUtl2 に描かせて測った（:mod:`sashimono.engine.lighting` の冒頭）
位置は画面の中央が原点で Y は上が正、Z は奥が正（変形の Z と同じ）
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.spec import CheckSpec, ColorSpec, SelectSpec, TrackSpec

__all__ = [
    "AMBIENT_LIGHT",
    "BLOOM",
    "CAMERA_EFFECTS",
    "CAMERA_OPTION",
    "DIRECTIONAL_LIGHT",
    "DOLLY_ZOOM",
    "LIGHTS",
    "MATERIAL",
    "ORBIT",
    "POINT_LIGHT",
    "SHAKE",
    "SPACE_EFFECTS",
    "SPOT_LIGHT",
    "register_space_effects",
]

#: 光源の種類（カメラ制御のクリップに積む）
DIRECTIONAL_LIGHT = "light_directional"
SPOT_LIGHT = "light_spot"
POINT_LIGHT = "light_point"
AMBIENT_LIGHT = "light_ambient"
#: 光の当たった明るい所をにじませる（カメラ制御のクリップに積む）
BLOOM = "light_bloom"
#: カメラを動かす物（カメラ制御のクリップに積む）
SHAKE = "camera_shake"
ORBIT = "camera_orbit"
DOLLY_ZOOM = "camera_dolly_zoom"
#: 撮られる側のクリップに積む物
MATERIAL = "material_3d"
CAMERA_OPTION = "camera_option"

LIGHTS = frozenset({DIRECTIONAL_LIGHT, SPOT_LIGHT, POINT_LIGHT, AMBIENT_LIGHT})
#: カメラ制御のクリップで、絵ではなく撮り方に使う効果 カメラの絵へは掛けない
CAMERA_EFFECTS = frozenset({*LIGHTS, BLOOM, SHAKE, ORBIT, DOLLY_ZOOM})
#: ここで足す物すべて どれもシェーダを持たず、カメラ制御の 3D の描画だけが読む
#: （1 枚の絵へ掛ける効果の試験は、これを外して 3D の試験で見る）
SPACE_EFFECTS = frozenset({*CAMERA_EFFECTS, MATERIAL, CAMERA_OPTION})

_CATEGORY = tr_later("3D")
_WHITE = (1.0, 1.0, 1.0, 1.0)


def _position(default_z: float) -> tuple[TrackSpec, ...]:
    return (
        TrackSpec("pos_x", "X", -100000, 100000, 0, step=1, unit="px"),
        TrackSpec("pos_y", "Y", -100000, 100000, 0, step=1, unit="px"),
        TrackSpec("pos_z", "Z", -100000, 100000, default_z, step=1, unit="px"),
    )


def _brightness() -> TrackSpec:
    # 光の強さ 0..100 光の当たる所の明るさの割合で、当たらない所はその分だけ暗くなる
    return TrackSpec("brightness", tr_later("明るさ"), 0, 100, 50, unit="%")


def _decay() -> TrackSpec:
    return TrackSpec("decay", tr_later("減衰"), 0, 100, 0)


def register_space_effects() -> None:
    definitions = (
        EffectDefinition(
            kind=DIRECTIONAL_LIGHT,
            label=tr_later("平行光源"),
            category=_CATEGORY,
            parameters=(
                # 緯度は正で上から、経度は正で右から当たる（AviUtl2 と同じ向き）
                TrackSpec("latitude", tr_later("緯度"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("longitude", tr_later("経度"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("tilt", tr_later("傾き"), -3600, 3600, 0, unit=tr_later("度")),
                _brightness(),
                ColorSpec("color", tr_later("色"), _WHITE, with_alpha=False),
                CheckSpec("shadow", tr_later("影を付ける"), True),
                TrackSpec(
                    "shadow_range", tr_later("影の範囲"), 100, 100000, 20000, step=1, unit="px"
                ),
            ),
        ),
        EffectDefinition(
            kind=SPOT_LIGHT,
            label=tr_later("スポット光源"),
            category=_CATEGORY,
            parameters=(
                *_position(-1024),
                TrackSpec("target_x", tr_later("目標 X"), -100000, 100000, 0, step=1, unit="px"),
                TrackSpec("target_y", tr_later("目標 Y"), -100000, 100000, 0, step=1, unit="px"),
                TrackSpec("target_z", tr_later("目標 Z"), -100000, 100000, 0, step=1, unit="px"),
                _brightness(),
                _decay(),
                TrackSpec("range", tr_later("範囲"), 0, 90, 15, unit=tr_later("度")),
                TrackSpec("blur", tr_later("ぼかし"), 0, 90, 1, unit=tr_later("度")),
                ColorSpec("color", tr_later("色"), _WHITE, with_alpha=False),
                CheckSpec("shadow", tr_later("影を付ける"), True),
            ),
        ),
        EffectDefinition(
            kind=POINT_LIGHT,
            label=tr_later("点光源"),
            category=_CATEGORY,
            parameters=(
                *_position(-1024),
                _brightness(),
                _decay(),
                ColorSpec("color", tr_later("色"), _WHITE, with_alpha=False),
            ),
        ),
        EffectDefinition(
            kind=AMBIENT_LIGHT,
            label=tr_later("環境光"),
            category=_CATEGORY,
            parameters=(
                _brightness(),
                ColorSpec("color", tr_later("色"), _WHITE, with_alpha=False),
            ),
        ),
        EffectDefinition(
            kind=BLOOM,
            label=tr_later("ライトブルーム"),
            category=_CATEGORY,
            parameters=(
                TrackSpec("strength", tr_later("強さ"), 0, 500, 100),
                TrackSpec("spread", tr_later("拡散"), 0, 2000, 400, step=1, unit="px"),
            ),
        ),
        EffectDefinition(
            kind=SHAKE,
            label=tr_later("手ぶれ"),
            category=_CATEGORY,
            parameters=(
                TrackSpec("amplitude", tr_later("振幅"), 0, 100, 10, unit="px"),
                TrackSpec("angle", tr_later("角度"), 0, 180, 0.1, step=0.01, unit=tr_later("度")),
                TrackSpec("interval", tr_later("間隔"), 0, 100, 50),
                TrackSpec("seed", tr_later("乱数の種"), 0, 100000, 0, step=1),
            ),
        ),
        EffectDefinition(
            kind=ORBIT,
            label=tr_later("目標中心回転"),
            category=_CATEGORY,
            parameters=(
                TrackSpec("horizontal", tr_later("水平回転"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("vertical", tr_later("垂直回転"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("distance", tr_later("距離"), -10000, 10000, 0, step=1, unit="px"),
            ),
        ),
        EffectDefinition(
            kind=DOLLY_ZOOM,
            label=tr_later("目標サイズ固定視野角"),
            category=_CATEGORY,
            parameters=(
                TrackSpec("amount", tr_later("増減値"), -120, 120, 0, unit=tr_later("度")),
            ),
        ),
        EffectDefinition(
            kind=MATERIAL,
            label=tr_later("材質設定"),
            category=_CATEGORY,
            parameters=(TrackSpec("gloss", tr_later("光沢度"), 0, 100, 70),),
        ),
        EffectDefinition(
            kind=CAMERA_OPTION,
            label=tr_later("カメラ制御オプション"),
            category=_CATEGORY,
            parameters=(
                SelectSpec(
                    "facing",
                    tr_later("オブジェクトの向き"),
                    (
                        ("standard", tr_later("標準")),
                        ("yaw", tr_later("カメラの方を向く（横方向のみ）")),
                        ("upright", tr_later("カメラの方を向く（縦横方向のみ）")),
                        ("face", tr_later("カメラの方を向く")),
                    ),
                    "standard",
                ),
                CheckSpec("cull", tr_later("裏面を表示しない"), False),
            ),
        ),
    )
    for definition in definitions:
        registry.register(definition)
