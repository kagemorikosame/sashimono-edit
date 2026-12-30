"""AviUtl2 に描かせて測った 点滅・振動・震える・砕け散る・リール回転・エッジ抽出・粒子化

#600 #604

測った数は ``tools/aviutl_motion_effect_probes.py`` の見本（白い四角・4 色の升・白い棒・
灰と橙の升）を AviUtl2 v2.1.6a に書き出させて読んだ物 ここへ定数で持ち、読み込みと描き方が
その数を出すかを見る
乱数で動く物（振動・震える・砕け散る・粒子化）は画素ではなく統計（振れ幅・向きの入れ替わり・
重心の落ち方・穴の広がり）で見る

写し先の効果は「効き方」の欄（:mod:`sashimono.effects.manner`）で AviUtl2 の効き方を選ぶ
欄の無い古い作品は今の効き方のまま開く（本人の決定 2026-12-19）
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from typing import ClassVar

import numpy as np
import pytest

from sashimono.compat.aviutl.exo import ExoEntry
from sashimono.compat.aviutl.mapping import _filter, script_filter_effects
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.io.serialize import NEWEST_FORMAT_VERSION, project_from_dict, project_to_dict
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.definition import turned_object
from sashimono.effects.manner import AVIUTL, AVIUTL_TREMBLE, MANNER, NATIVE
from sashimono.effects.sources import SHAPE
from sashimono.effects.spec import TrackSpec
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import Program
from sashimono.engine.render import FrameRenderer, RenderQuality
from tests.platform_skips import APPLE_SINE, require_not_apple_software

WIDTH, HEIGHT = 400, 400
#: 測った見本と同じ 60fps
RATE = 60


def _entry(name: str, **params: str) -> ExoEntry:
    return ExoEntry(name=name, params=params)


def _mapped(name: str, **params: str) -> tuple[Effect, CompatibilityReport]:
    report = CompatibilityReport()
    effect = _filter(_entry(name, **params), (), report)
    assert effect is not None
    return effect, report


def _value(effect: Effect, name: str) -> object:
    value = effect.params[name]
    return value.at(0) if isinstance(value, AnimatedValue) else value


#: AviUtl2 v2.1.6a が名前だけの効果を保存したときに埋める既定の値（#460 の全部入りの .aup2）
DEFAULTS: dict[str, dict[str, str]] = {
    "振動": {
        "X": "10",
        "Y": "10",
        "Z": "0",
        "周期": "1",
        "ランダムに強さを変える": "1",
        "複雑に振動": "0",
    },
    "震える": {"振幅": "5.0", "角度": "10.0", "間隔": "0.0"},
    "砕け散る": {
        "開始時間": "0.00",
        "再生速度": "1.00",
        "中心X": "0.0",
        "中心Y": "0.0",
        "中心Z": "0.0",
        "破片サイズ": "50.0",
        "速度": "100.0",
        "重力": "100.0",
        "時間差": "100.0",
        "距離影響": "100.0",
        "ランダム回転": "100.0",
        "ランダム方向": "100.0",
    },
    "点滅": {"速さ": "1.00", "点滅割合": "50.0", "点灯速度": "100.0", "消灯速度": "75.0"},
    "リール回転": {"回転数": "1", "ブラー": "100.0", "横回転": "0"},
    "粒子化": {
        "開始時間": "0.00",
        "再生速度": "1.00",
        "起点X": "0.0",
        "起点Y": "0.0",
        "速度": "20.0",
        "角度": "0.0",
        "粒子速度": "1.00",
        "拡大速度": "1.00",
        "ゆらぎ": "100",
        "ゆがみ": "100",
        "ぼかし": "10",
    },
    "エッジ抽出": {
        "強さ": "100.0",
        "しきい値": "0.00",
        "色": "ffffff",
        "輝度エッジを抽出": "1",
        "透明度エッジを抽出": "0",
    },
}


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


type Draw = Callable[..., list[np.ndarray]]


@pytest.fixture
def draw(gl: OffscreenGLContext) -> Iterator[Draw]:
    """1 クリップだけのプロジェクト（400x400・60fps）を描く 同じ描き手でフレームを続けて描く"""
    renderers: list[FrameRenderer] = []

    def render(
        source: GeneratedSource,
        effects: tuple[Effect, ...],
        frames: range | list[int],
        *,
        length: int = 60,
    ) -> list[np.ndarray]:
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))
        )
        clip = Clip(timeline_start=0, duration=length, source=source, effects=effects)
        track = Track(kind=TrackKind.VIDEO, clips=(clip,))
        project = project.with_timeline(
            project.timeline.__class__(rate=project.rate, tracks=(track,))
        )
        renderer = FrameRenderer(project, context=gl)
        renderers.append(renderer)
        return [np.asarray(renderer.render(frame))[..., :3].copy() for frame in frames]

    yield render
    for renderer in renderers:
        renderer.close()


def _square(size: int = 100) -> GeneratedSource:
    return SHAPE.create(shape="rect", width=size, height=size, color=(1.0, 1.0, 1.0, 1.0))


def _centre(image: np.ndarray) -> tuple[float, float]:
    """明るい所の重心 右と上が正 画面の真ん中が 0"""
    weight = image.max(axis=2).astype(float)
    ys, xs = np.nonzero(weight > 0)
    w = weight[ys, xs]
    return (
        float((xs * w).sum() / w.sum()) - (WIDTH - 1) / 2,
        (HEIGHT - 1) / 2 - float((ys * w).sum() / w.sum()),
    )


class TestMappingCoversDefaults:
    """全部入りの .aup2 の既定の値が、どの項目も記録に残らずに写る（#600 #604 の目標）"""

    @pytest.mark.parametrize("name", sorted(DEFAULTS))
    def test_no_item_is_left_unmapped(self, name: str) -> None:
        # 落とすと全部入りの .aup2 の数え直しで受け持ちの項目が 0 にならない
        _, report = _mapped(name, **DEFAULTS[name])
        assert report.lines() == ()

    @pytest.mark.parametrize(
        ("name", "manner"),
        [
            ("振動", AVIUTL),
            ("震える", AVIUTL_TREMBLE),
            ("砕け散る", AVIUTL),
            ("点滅", AVIUTL),
            ("リール回転", AVIUTL),
            ("エッジ抽出", AVIUTL),
        ],
    )
    def test_imported_effects_use_the_aviutl_manner(self, name: str, manner: str) -> None:
        # 標準 のまま写すと、測った決まりを足しても読み込んだ作品に効かない
        effect, _ = _mapped(name, **DEFAULTS[name])
        assert effect.params[MANNER] == manner

    def test_particles_become_the_dissolve(self) -> None:
        # YMM4 のパーティクル（放ち口から写しを放つ）へ写すと、AviUtl2 で元の四角のまま残る
        # 1 秒目に 300 四方へ広がった（#460 の f5an06 差 8.88）
        effect, _ = _mapped("粒子化", **DEFAULTS["粒子化"])
        assert effect.kind == "dissolve"
        assert _value(effect, "play") == pytest.approx(100.0)
        assert _value(effect, "fly") == pytest.approx(100.0)

    def test_crash_playback_speed_is_a_ratio(self) -> None:
        # 1.00 を % のまま入れると 1% の速さで崩れ、破片が元の位置に残っていた（f5an03）
        effect, _ = _mapped("砕け散る", **DEFAULTS["砕け散る"])
        assert _value(effect, "speed") == pytest.approx(100.0)

    def test_blink_speed_is_times_per_second(self) -> None:
        # 秒として読むと 速さ 2 が 2 秒に 1 回の点滅になり、4 倍遅い
        effect, _ = _mapped("点滅", **{**DEFAULTS["点滅"], "速さ": "2.00"})
        assert _value(effect, "rate") == pytest.approx(2.0)

    def test_moving_blink_speed_is_joined_as_a_speed(self) -> None:
        # 端の速さを周期へ直してから結ぶと、速さ 1 から 4 の途中（2.5）の周期が 0.4 秒でなく
        # 0.625 秒になる 速さのまま結び、描くときに逆数にする
        entry = _entry("点滅", **{**DEFAULTS["点滅"], "速さ": "1.00,4.00,直線移動,0"})
        effect = _filter(entry, (0, 60), CompatibilityReport())
        assert effect is not None
        rate = effect.params["rate"]
        assert isinstance(rate, AnimatedValue)
        assert rate.at(30) == pytest.approx(2.5)

    def test_shake_period_is_in_frames(self) -> None:
        # 秒として読むと 周期 4 で 4 秒に 1 度しか動かない
        effect, _ = _mapped("振動", **{**DEFAULTS["振動"], "周期": "4"})
        assert _value(effect, "period") == pytest.approx(4.0)


class TestOldWorksKeepTheirLook:
    """欄の無い古い .sme は今の効き方で開く"""

    @pytest.mark.parametrize(
        "name", ["振動", "震える", "砕け散る", "点滅", "リール回転", "エッジ抽出"]
    )
    def test_script_requests_keep_the_previous_mapping(self, name: str) -> None:
        # スクリプトの obj.effect は描くたびに写す ここで AviUtl2 と同じ効き方を選ぶと、
        # 保存済みの作品のスクリプトの見た目まで変わる
        (effect,) = script_filter_effects(name, {}, report=CompatibilityReport())
        assert effect.params[MANNER] == NATIVE

    def test_script_particles_stay_the_previous_effect(self) -> None:
        # 新しい dissolve へ写すと、保存済みの作品のスクリプトの粒子化の見た目が変わる
        (effect,) = script_filter_effects("粒子化", {}, report=CompatibilityReport())
        assert effect.kind == "particles"

    def test_script_shake_period_keeps_the_previous_field(self) -> None:
        # 周期 を新しい欄へ写すと、標準 の効き方では使われず既定の間隔で揺れる
        (effect,) = script_filter_effects("振動", {"周期": 3.0}, report=CompatibilityReport())
        assert _value(effect, "interval") == pytest.approx(3.0)

    @pytest.mark.parametrize(
        "kind", ["repeat_opacity", "random_move", "crash", "reel_spin", "edge_detect"]
    )
    def test_missing_manner_falls_back_to_native(self, kind: str) -> None:
        # 欄の無い古い .sme が AviUtl2 の効き方で開くと、今までの作品の見た目が変わる
        definition = registry.require(kind)
        spec = definition.spec(MANNER)
        assert spec is not None
        assert spec.coerce(None) == NATIVE
        assert definition.default_params()[MANNER] == NATIVE


class TestSavedManner:
    """効き方の欄は保存と読み込みで往復し、前の版には「更新してください」で止めさせる"""

    def test_manner_round_trips(self) -> None:
        # 欄が保存で落ちると、読み込んだ作品を開き直したときに今の効き方へ戻る
        effect, _ = _mapped("振動", **DEFAULTS["振動"])
        project = Project.create(ProjectSettings(width=WIDTH, height=HEIGHT))
        clip = Clip(timeline_start=0, duration=60, source=_square(), effects=(effect,))
        project = project.with_timeline(
            project.timeline.__class__(
                rate=project.rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),)
            )
        )
        data = project_to_dict(project)
        assert data["version"] >= 11
        (loaded,) = project_from_dict(data).timeline.tracks[0].clips
        assert loaded.effects[0].params[MANNER] == AVIUTL

    @pytest.mark.parametrize(
        "name", ["振動", "震える", "砕け散る", "点滅", "リール回転", "エッジ抽出"]
    )
    def test_a_preset_with_an_aviutl_manner_is_written_as_the_new_version(self, name: str) -> None:
        # 0.2.9 までの本体は効き方の欄を捨てて標準の効き方で黙って当てるので、新しい版で書く
        effect, _ = _mapped(name, **DEFAULTS[name])
        written = Preset(name="互換", effects=(effect,)).to_dict()
        assert written["version"] == PRESET_VERSION
        assert Preset.from_dict(json.loads(json.dumps(written))).effects == (effect,)

    def test_a_preset_with_the_dissolve_is_written_as_the_new_version(self) -> None:
        # 0.2.9 までの本体は粒子化（dissolve）を知らず、黙って描かない
        effect, _ = _mapped("粒子化", **DEFAULTS["粒子化"])
        assert Preset(name="互換", effects=(effect,)).to_dict()["version"] == PRESET_VERSION

    @pytest.mark.parametrize(
        "kind", ["repeat_opacity", "random_move", "crash", "reel_spin", "edge_detect"]
    )
    def test_a_native_preset_keeps_the_old_version(self, kind: str) -> None:
        # 標準の効き方だけの物まで版を上げると、前の版で読めていたプリセットが消える
        effect = registry.require(kind).create()
        assert Preset(name="標準", effects=(effect,)).to_dict()["version"] == 1

    def test_the_previous_version_is_told_to_update(self) -> None:
        # 10 までの本体は効き方の欄と粒子化（dissolve）を知らず、黙って欠けた絵を描く
        assert NEWEST_FORMAT_VERSION > 10


class TestBlink:
    """点滅 の濃さ（白い四角の真ん中の値 255 で割った物）をフレームごとに測った（m6bl）"""

    #: 速さ 1・点滅割合 25・点灯速度 50・消灯速度 50 頭の 40 フレーム
    RATIO25 = (
        0.133, 0.267, 0.4, 0.533, 0.667, 0.8, 0.929, 1.0, 1.0, 1.0,
        1.0, 1.0, 1.0, 1.0, 1.0, 0.953, 0.906, 0.863, 0.82, 0.773,
        0.729, 0.686, 0.639, 0.596, 0.553, 0.506, 0.467, 0.424, 0.376, 0.333,
        0.29, 0.243, 0.2, 0.157, 0.11, 0.067, 0.024, 0.0, 0.0, 0.0,
    )  # fmt: skip

    def test_ratio_and_ramps_follow_aviutl2(self, draw: Draw) -> None:
        # 坂の長さを割合の取り方で間違えると、点くのも消えるのも AviUtl2 とずれる
        effect, _ = _mapped("点滅", 速さ="1.00", 点滅割合="25.0", 点灯速度="50.0", 消灯速度="50.0")
        images = draw(_square(), (effect,), range(40))
        levels = [image[200, 200, 0] / 255.0 for image in images]
        assert levels == pytest.approx(self.RATIO25, abs=0.02)

    def test_full_ratio_stays_lit_when_the_cycle_splits_a_frame(self, draw: Draw) -> None:
        # 60fps・速さ 7 は周期がフレームの長さで割り切れない 周期の番号を頭の時刻で数えると、
        # 周期より先の時刻を見て、点滅割合 100 でも区切りのフレームで消えた（#645 のレビュー）
        effect, _ = _mapped(
            "点滅", 速さ="7.00", 点滅割合="100.0", 点灯速度="100.0", 消灯速度="100.0"
        )
        images = draw(_square(), (effect,), range(30))
        assert all(int(image[200, 200, 0]) == 255 for image in images)

    def test_default_goes_dark_on_the_last_frame_of_a_cycle(self, draw: Draw) -> None:
        # 頭のフレームから数えると 1 フレーム早く消えた 時刻はフレームの終わりで数える
        effect, _ = _mapped("点滅", **DEFAULTS["点滅"])
        images = draw(_square(), (effect,), [0, 29, 30, 36, 59, 60], length=120)
        levels = [round(image[200, 200, 0] / 255.0, 2) for image in images]
        assert levels == pytest.approx([1.0, 1.0, 0.86, 0.06, 0.0, 1.0], abs=0.02)


class TestShake:
    """振動 の振れ方（m6sh）"""

    def test_fixed_strength_swings_on_a_sine_of_the_period(self, draw: Draw) -> None:
        # 周期 4・強さを変えない で X と画面の下向きの Y が 0, 7.04, 10, 7.04, 0, -7.04 …
        effect, _ = _mapped(
            "振動", **{**DEFAULTS["振動"], "周期": "4", "ランダムに強さを変える": "0"}
        )
        images = draw(_square(), (effect,), range(8))
        xs = [round(_centre(image)[0], 1) for image in images]
        ys = [round(_centre(image)[1], 1) for image in images]
        assert xs == pytest.approx([0, 7.07, 10, 7.07, 0, -7.07, -10, -7.07], abs=0.3)
        assert ys == pytest.approx([-x for x in xs], abs=0.3)

    def test_period_one_without_random_strength_does_not_move(self, draw: Draw) -> None:
        # AviUtl2 で四角は 1 画素も動かなかった
        effect, _ = _mapped("振動", **{**DEFAULTS["振動"], "ランダムに強さを変える": "0"})
        images = draw(_square(), (effect,), range(6))
        assert all(abs(_centre(image)[0]) < 0.05 for image in images)

    def test_default_flips_every_frame_with_random_reach(self, draw: Draw) -> None:
        # AviUtl2 は 60 フレームで向きの入れ替わりが 97%、|X| の平均 5.3（幅 10 の一様）
        effect, _ = _mapped("振動", **DEFAULTS["振動"])
        xs = np.array([_centre(image)[0] for image in draw(_square(), (effect,), range(60))])
        flips = np.mean(np.sign(xs[1:]) * np.sign(xs[:-1]) < 0)
        assert flips > 0.9
        assert 3.5 < np.abs(xs).mean() < 6.5
        assert np.abs(xs).max() <= 10.05


class TestTremble:
    """震える の揺れ方（m6tr）"""

    def test_offsets_are_whole_pixels_within_the_amplitude(self, draw: Draw) -> None:
        # 端数の位置へ動かすと、AviUtl2 ではくっきりした縁がぼやけて揺れる
        effect, _ = _mapped("震える", 振幅="20.0", 角度="0.0", 間隔="0.0")
        xs = np.array([_centre(image)[0] for image in draw(_square(), (effect,), range(60))])
        assert np.allclose(xs, np.round(xs), atol=0.05)
        assert np.abs(xs).max() <= 20.05
        # AviUtl2 は |X| の平均 9.7（一様なら 10.5）
        assert 7.0 < np.abs(xs).mean() < 13.0

    def test_interval_links_the_picks_smoothly(self, draw: Draw) -> None:
        # 間隔 3 は隣のフレームの相関 0.6 3 フレーム離れると 0 近く 間隔 0 は 0 近く
        effect, _ = _mapped("震える", 振幅="5.0", 角度="0.0", 間隔="3.0")
        xs = np.array([_centre(image)[0] for image in draw(_square(), (effect,), range(60))])
        xs = xs - xs.mean()
        lag1 = float((xs[:-1] * xs[1:]).mean() / (xs * xs).mean())
        assert lag1 > 0.4

    @pytest.mark.parametrize("interval", ["1.0", "3.0"])
    def test_linked_offsets_stay_whole_pixels(self, draw: Draw, interval: str) -> None:
        require_not_apple_software(APPLE_SINE)
        # AviUtl2 は間隔のあるときも、間隔ごとの点も間のフレームも整数の画素だけずらした
        # （m6tr02 m6tr05 の 120 フレームすべて） 結んだ値のまま置くと端数の位置へ動き、
        # くっきりした縁がぼやけて揺れた（#645 のレビュー）
        effect, _ = _mapped("震える", 振幅="5.0", 角度="0.0", 間隔=interval)
        centres = [_centre(image) for image in draw(_square(), (effect,), range(12))]
        xs = np.array([x for x, _ in centres])
        ys = np.array([y for _, y in centres])
        assert np.allclose(xs, np.round(xs), atol=0.05)
        assert np.allclose(ys, np.round(ys), atol=0.05)
        assert np.ptp(xs) > 0


class TestReel:
    """リール回転 の送り方（4 色の升の左上の白がどこまで下へ動いたか m6re）"""

    #: 回転数 1・ブラー 0・60 フレームの見本で、白の上端が下へ動いた画素（絵の高さ 100 で折り返す）
    SHIFTS: ClassVar[dict[int, int]] = {
        0: 0,
        8: 1,
        15: 9,
        21: 30,
        24: 48,
        29: 90,
        30: 0,
        36: 52,
        45: 91,
        53: 0,
    }

    def test_follows_the_measured_ease(self, draw: Draw) -> None:
        # 加減速の形か送る長さを間違えると、回る途中の絵の位置がずれる
        effect, _ = _mapped("リール回転", 回転数="1", ブラー="0.0", 横回転="0")
        # 白い四角では送っても絵が変わらない
        # 下半分を透明にした四角（4 色の升の上半分の代わり）で見る
        clip_top = registry.require("crop").create(bottom=50.0)
        images = draw(_square(), (clip_top, effect), sorted(self.SHIFTS))
        for frame, image in zip(sorted(self.SHIFTS), images, strict=True):
            column = image[150:250, 200, 0] > 128
            starts = [i for i in range(100) if column[i] and not column[i - 1]]
            assert starts, frame
            assert starts[0] == pytest.approx(self.SHIFTS[frame], abs=1), frame


class TestEdge:
    """エッジ抽出（m6ed）"""

    def test_white_square_leaves_nothing(self, draw: Draw) -> None:
        # 絵の範囲の外を端の画素で読み直す 前は 300 四方の枠が残った（#460 の f5ed）
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        (image,) = draw(_square(200), (effect,), [0])
        assert int(image.max()) == 0

    def test_half_white_square_marks_two_pixels(self, draw: Draw) -> None:
        # 線が細いか薄いと、AviUtl2 より境が弱く見える
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        crop = registry.require("crop").create(bottom=50.0)
        source = _square(100)
        (image,) = draw(source, (crop, effect), [0])
        lit = image[:, 200, 0]
        rows = np.nonzero(lit > 0)[0]
        # 白と透明の境 上の 2 画素が 255（4 色の升の境と同じ幅）
        assert len(rows) >= 2
        assert int(lit.max()) == 255


class TestCrash:
    """砕け散る（白い四角 200 の重心の落ち方 m6cr）"""

    def test_pieces_fall_like_aviutl2(self, draw: Draw) -> None:
        # ランダム回転 と ランダム方向 を切った見本 AviUtl2 の重心は 0.2 秒で -13、0.4 秒で -73
        # （400 四方の画面では 0.6 秒目から下の端で欠けるので 0.4 秒まで見る）
        effect, _ = _mapped(
            "砕け散る", **{**DEFAULTS["砕け散る"], "ランダム回転": "0.0", "ランダム方向": "0.0"}
        )
        images = draw(_square(200), (effect,), [12, 24], length=120)
        ys = [_centre(image)[1] for image in images]
        assert ys[0] == pytest.approx(-13, abs=8)
        assert ys[1] == pytest.approx(-73, rel=0.25)

    def test_same_frame_draws_the_same_pieces(self, draw: Draw) -> None:
        require_not_apple_software(APPLE_SINE)
        # 乱数の種が時刻の外から入ると、同じフレームを描き直すたびに欠片が動く
        effect, _ = _mapped("砕け散る", **DEFAULTS["砕け散る"])
        first, second = draw(_square(200), (effect,), [20, 20], length=120)
        assert np.array_equal(first, second)


class TestDissolveAtPreviewQuality:
    """粒子化 を 1/2・1/4 画質で描いても、書き出しと同じ広がり方になる"""

    @staticmethod
    def _stats(gl: OffscreenGLContext, divisor: int) -> tuple[float, float]:
        """明るさの合計と、明るい所の面積（どちらも等倍の画素に直す）"""
        # ゆがみ と ゆらぎ を切り、粒の広がりの差だけが残るようにする
        effect = registry.require("dissolve").create(
            speed=100.0, grain=8.0, blur=10.0, distortion=0.0, wobble=0.0
        )
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))
        )
        clip = Clip(timeline_start=0, duration=60, source=_square(), effects=(effect,))
        track = Track(kind=TrackKind.VIDEO, clips=(clip,))
        project = project.with_timeline(
            project.timeline.__class__(rate=project.rate, tracks=(track,))
        )
        renderer = FrameRenderer(project, context=gl, quality=RenderQuality(divisor))
        try:
            image = np.asarray(renderer.render(10))[..., 0].astype(float)
        finally:
            renderer.close()
        area = divisor * divisor
        return float(image.sum()) * area, float((image > 0).sum()) * area

    @pytest.mark.parametrize("divisor", [2, 4])
    def test_spread_and_brightness_match_the_export(
        self, gl: OffscreenGLContext, divisor: int
    ) -> None:
        # ぼかし に画質の倍率を 2 回掛けると、縮めた画質で粒が狭く広がり、明るい所の面積が
        # 書き出しより 4 分の 1 ほど減った（#645 のレビュー） 直した後は 1/4 画質の丸めで 1.6 割ほど
        full_sum, full_area = self._stats(gl, 1)
        light_sum, light_area = self._stats(gl, divisor)
        # 粒子化が何も描かなくなると両方 0 で比べが成り立つので、等倍に絵があるかを先に見る
        assert full_sum > 0
        assert full_area > 0
        assert light_sum == pytest.approx(full_sum, rel=0.1)
        assert light_area == pytest.approx(full_area, rel=0.2)


def _render_at(
    gl: OffscreenGLContext,
    effects: tuple[Effect, ...],
    frame: int,
    divisor: int,
    *,
    size: int = 100,
) -> np.ndarray:
    """白い四角（``size`` 四方）に ``effects`` を掛けて ``divisor`` 分の 1 の画質で描く"""
    project = Project.create(
        ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))
    )
    clip = Clip(timeline_start=0, duration=60, source=_square(size), effects=effects)
    track = Track(kind=TrackKind.VIDEO, clips=(clip,))
    project = project.with_timeline(project.timeline.__class__(rate=project.rate, tracks=(track,)))
    renderer = FrameRenderer(project, context=gl, quality=RenderQuality(divisor))
    try:
        return np.asarray(renderer.render(frame))[..., :3].astype(float)
    finally:
        renderer.close()


def _shrunk(image: np.ndarray, divisor: int) -> np.ndarray:
    """等倍の絵を ``divisor`` 分の 1 へ面積の平均で縮めた物（書き出しを縮めて見た絵）"""
    height, width = image.shape[0] // divisor, image.shape[1] // divisor
    return (
        image[: height * divisor, : width * divisor]
        .reshape(height, divisor, width, divisor, image.shape[2])
        .mean(axis=(1, 3))
    )


class TestEdgeAtPreviewQuality:
    """エッジ抽出 を 1/2・1/4 画質で描いても、書き出しを縮めた絵と同じ太さと濃さになる

    どれも等倍で描いた結果を縮めた絵と比べる 縁の画素の見分けを規則で当てる書き方は、
    白い四角・端の 1 列の模様・外の半透明の模様のどれかで等倍と食い違った（#645 のレビュー）
    """

    @staticmethod
    def _compare(
        gl: OffscreenGLContext, effects: tuple[Effect, ...], divisor: int, size: int
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        full = _render_at(gl, effects, 0, 1, size=size)
        light = _render_at(gl, effects, 0, divisor, size=size)
        return full, light, _shrunk(full, divisor)

    @pytest.mark.parametrize("divisor", [2, 4])
    def test_a_white_square_draws_no_frame(self, gl: OffscreenGLContext, divisor: int) -> None:
        # 等倍の白い四角は何も残さない（AviUtl2 も同じ） 縮めた画質では外形の画素が半ば
        # 覆われて透けて届くので、そのまま読むと等倍に無い枠の線が外形に出た
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        full, light, shrunk = self._compare(gl, (effect,), divisor, 100)
        assert full.max() < 8
        assert float(np.abs(light - shrunk).max()) < 8

    @pytest.mark.parametrize("divisor", [2, 4])
    def test_the_line_covers_like_the_export_shrunk(
        self, gl: OffscreenGLContext, divisor: int
    ) -> None:
        # 合成の 1 テクセルで前後を読むので、薄めないと 1/4 画質で線が画面の 8 画素幅の
        # 濃い帯になり、書き出しの 2 画素幅の線より 4 倍明るく見えた
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        crop = registry.require("crop").create(bottom=50.0)
        full, light, shrunk = self._compare(gl, (crop, effect), divisor, 100)
        assert full.max() > 200
        # 明るさの合計（画面の画素に直す）が合い、1 画素ずつの差も小さい
        assert light.sum() * divisor * divisor == pytest.approx(full.sum(), rel=0.15)
        assert float(np.abs(light - shrunk).max()) < 40

    @pytest.mark.parametrize("side", ["left", "right", "top", "bottom"])
    @pytest.mark.parametrize("divisor", [2, 4])
    def test_a_pattern_on_the_screen_edge_is_kept(
        self, gl: OffscreenGLContext, side: str, divisor: int
    ) -> None:
        # 画面いっぱいの絵の端の 4 画素だけを透かす 縮めた画質で外の 1 画素を一律に外として
        # 読むと、1/4 画質では端の 1 列の境が消え、線が 1 本も出なかった
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        crop = registry.require("crop").create(**{side: 4.0})
        full, light, shrunk = self._compare(gl, (crop, effect), divisor, WIDTH)
        assert full.max() > 200
        assert light.sum() * divisor * divisor == pytest.approx(full.sum(), rel=0.15)
        assert float(np.abs(light - shrunk).max()) < 40

    @pytest.mark.parametrize("side", ["left", "right", "top", "bottom"])
    @pytest.mark.parametrize("divisor", [2, 4])
    def test_a_half_clear_rim_on_the_screen_edge_is_kept(
        self, gl: OffscreenGLContext, side: str, divisor: int
    ) -> None:
        # 画面いっぱいの絵の外の半分の画素ぶんだけを透かす 縮めた絵では外の 1 画素が不透明度
        # 0.5 ほどの本当の模様になり、その内側は不透明 半ば透けた外の画素を内側で読み替えると
        # 段差が消え、等倍に出る線が縮めた画質では出なかった
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        crop = registry.require("crop").create(**{side: float(divisor) / 2.0})
        full, light, shrunk = self._compare(gl, (crop, effect), divisor, WIDTH)
        assert full.max() > 200
        assert light.sum() * divisor * divisor == pytest.approx(full.sum(), rel=0.15)
        # 等倍の線は縮めた絵の 1 画素の中にあり、縮めた画質ではその画素と隣の画素の境に出る
        # 画素の中の位置は縮めた絵からは分からないので、隣り合う 2 画素をまとめて比べる
        assert float(np.abs(_shrunk(light, 2) - _shrunk(shrunk, 2)).max()) < 40


class TestExactBoxAfterReshaping:
    """回す・広げる効果の後も、丸める前の入れ物を同じ変形で追う

    丸めた入れ物で置き換えると、縁の画素の覆う割合が 1 になり、縮めたプレビューだけ外形の
    線が濃くなった（#645 のレビュー）
    """

    @staticmethod
    def _exact_seen(
        gl: OffscreenGLContext, effects: tuple[Effect, ...], monkeypatch: pytest.MonkeyPatch
    ) -> tuple[float, ...]:
        seen: list[tuple[float, ...]] = []
        original = Program.set_vec4

        def spy(self: Program, name: str, values: Sequence[float]) -> None:
            if name == "u_object_exact":
                seen.append(tuple(float(v) for v in values))
            original(self, name, values)

        monkeypatch.setattr(Program, "set_vec4", spy)
        _render_at(gl, effects, 0, 4)
        # エッジ抽出はいちばん後ろに積むので、最後に渡した値がエッジ抽出の読む範囲
        return seen[-1]

    def test_the_exact_box_grows_with_expand_area(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 100 四方の白い四角は 1/4 画質で 37.5〜62.5 4 画素の領域拡張は合成の 1 画素
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        expand = registry.require("expand_area").create(top=4.0, bottom=4.0, left=4.0, right=4.0)
        exact = self._exact_seen(gl, (expand, effect), monkeypatch)
        assert exact == pytest.approx((36.5, 36.5, 63.5, 63.5))

    def test_the_exact_box_turns_with_a_spiral(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 回して収まる範囲を丸めた範囲から作ると、支点と半径が丸めたぶんずれ、縁の画素の
        # 覆う割合が丸めた箱の値になる 丸める前の範囲を同じ決まりで回した値と同じか見る
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        spiral = registry.require("spiral").create(angle=30.0)
        exact = self._exact_seen(gl, (spiral, effect), monkeypatch)
        assert exact == pytest.approx(turned_object((37.5, 37.5, 62.5, 62.5)))

    def test_a_corner_pivot_turns_both_boxes_alike(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 描く側は u_object（1/4 画質で 37〜63）から支点を決める 丸める前の範囲（37.5〜62.5）
        # から支点を別に求めると、左下を支点にした回転で上端が 72.855 と 73.062 にずれ、縁の
        # 1 画素の行の覆う割合が 1 より小さく出て不透明度が最大 15% ほどずれた（#645 のレビュー）
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        spiral = registry.require("spiral").create(angle=30.0, pivot_h="left", pivot_v="bottom")
        exact = self._exact_seen(gl, (spiral, effect), monkeypatch)
        assert exact == pytest.approx(turned_object((37.5, 37.5, 62.5, 62.5), (37.0, 37.0)))

    def test_an_expanded_square_lines_like_the_export_shrunk(self, gl: OffscreenGLContext) -> None:
        # 広げた入れ物の縁の画素は半ばだけ入れ物に掛かるので、線もその割合で薄める 等倍を
        # 縮めた絵と明るさの合計を比べる 四角の縁は 1/4 画質で合成の画素の真ん中に乗り、
        # 縮めると画素の中の位置が分からなくなるので、この直しと関わりなく 2 割ほど明るく出る
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        expand = registry.require("expand_area").create(top=4.0, bottom=4.0, left=4.0, right=4.0)
        full = _render_at(gl, (expand, effect), 0, 1)
        light = _render_at(gl, (expand, effect), 0, 4)
        assert full.max() > 200
        assert light.sum() * 16 == pytest.approx(full.sum(), rel=0.3)


def _centroid(image: np.ndarray, axis: int) -> float:
    """明るさで重みを付けた重心（画素 ``axis`` が 0 なら縦、1 なら横）"""
    weight = image[..., 0]
    where = np.arange(weight.shape[axis], dtype=float)
    where = where[:, None] if axis == 0 else where[None, :]
    return float((weight * where).sum() / weight.sum())


class TestStepsAtPreviewQuality:
    """画素の刻みで動く物（震える・リール回転）を、画面の画素で刻んでから縮める"""

    def test_a_tremble_of_one_pixel_still_moves(self, gl: OffscreenGLContext) -> None:
        # 振幅（px）は縮めて届く 縮めたまま整数を選ぶと、振幅 1 が 1/4 画質で 0 に丸まり、
        # 等倍で -1〜1 画素揺れる絵が止まった（#645 のレビュー）
        effect, _ = _mapped("震える", 振幅="1.0", 角度="0.0", 間隔="0.0")
        xs = [_centroid(_render_at(gl, (effect,), frame, 4), 1) for frame in range(8)]
        assert max(xs) - min(xs) >= 0.2

    def test_the_reel_steps_like_the_export_shrunk(self, gl: OffscreenGLContext) -> None:
        # 送りを合成の画素で丸めると、等倍で 1 画素送るフレームが 1/4 画質では 0 に丸まり、
        # 等倍を縮めた絵から合成の 0.25〜0.5 画素ずれた（#645 のレビュー） 直した後は手元の GPU で
        # 0.06、llvmpipe で 0.12 まで
        effect, _ = _mapped("リール回転", 回転数="1", ブラー="0.0", 横回転="0")
        clip_top = registry.require("crop").create(bottom=50.0)
        for frame in (8, 9, 10, 11):
            full = _render_at(gl, (clip_top, effect), frame, 1)
            light = _render_at(gl, (clip_top, effect), frame, 4)
            shrunk = _shrunk(full, 4)
            assert _centroid(light, 0) == pytest.approx(_centroid(shrunk, 0), abs=0.15), frame


class TestExactBoxGuards:
    """丸める前の入れ物を測れないときは測らず、測った物は作り直した絵ごとに測り直す"""

    @staticmethod
    def _recording(monkeypatch: pytest.MonkeyPatch) -> list[object]:
        measured: list[object] = []
        measure = FrameRenderer._exact_box

        def recorded(
            self: FrameRenderer,
            clip: Clip,
            image: np.ndarray,
            effects: tuple[Effect, ...],
            frame: int,
        ) -> object:
            box = measure(self, clip, image, effects, frame)
            measured.append(box)
            return box

        monkeypatch.setattr(FrameRenderer, "_exact_box", recorded)
        return measured

    def test_a_cut_measuring_picture_is_not_used(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 画面の画素の絵は一辺 MAX_CANVAS で切れる 切れた縁を範囲にすると、表示の絵には無い境を
        # エッジ抽出が読んだ（#645 のレビュー） 上限を 600 に下げ、800 四方の図形の等倍の絵
        # だけを切る（1/4 画質の表示の絵は 200 四方で切れない）
        from sashimono.engine import sources

        monkeypatch.setattr(sources, "MAX_CANVAS", 600)
        measured = self._recording(monkeypatch)
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        _render_at(gl, (effect,), 0, 4, size=800)
        assert measured == [None]

    def test_a_remade_picture_is_measured_again(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 音声の素材を復旧すると、鍵（設定とフレーム）が同じまま表示の絵を作り直す 測った覚えを
        # 鍵で引くと、作り直す前に測れなかった None を使い続けた（#645 のレビュー）
        # 測れない時を作るため、1 回目だけ範囲が絵の端に触れたと見なす
        import sashimono.engine.render.renderer as renderer_module

        measured = self._recording(monkeypatch)
        monkeypatch.setattr(renderer_module, "_touches_edge", lambda box, image: True)
        effect, _ = _mapped("エッジ抽出", **DEFAULTS["エッジ抽出"])
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))
        )
        clip = Clip(timeline_start=0, duration=60, source=_square(), effects=(effect,))
        track = Track(kind=TrackKind.VIDEO, clips=(clip,))
        project = project.with_timeline(
            project.timeline.__class__(rate=project.rate, tracks=(track,))
        )
        renderer = FrameRenderer(project, context=gl, quality=RenderQuality(4))
        try:
            renderer.render(0)
            monkeypatch.undo()
            measured = self._recording(monkeypatch)
            # 復旧したときと同じく、表示の絵だけを捨てて作り直させる
            renderer._generated.pop(clip.id, None)
            renderer.render(0)
        finally:
            renderer.close()
        assert measured == [pytest.approx((37.5, 37.5, 62.5, 62.5))]


class TestDissolveGrainFloor:
    """粒の大きさの下限が描く側の升目の下限とそろう"""

    def test_the_grain_spec_starts_at_the_drawn_minimum(self) -> None:
        # 欄の下限が描く側より小さいと、1 を選んでも 2 へ引き上げられて粒が小さくならない
        definition = registry.require("dissolve")
        spec = definition.spec("grain")
        assert isinstance(spec, TrackSpec)
        assert definition.pieces is not None
        assert spec.minimum == definition.pieces.minimum


class TestBlinkFullRatioOverLongRuns:
    """点滅割合 100 は、長く続いても周期の区切りで消えない"""

    def test_full_ratio_stays_lit_late_in_a_long_clip(self, gl: OffscreenGLContext) -> None:
        # 周期の番号が float の刻みより細かい差で 1 つずれると、周期より先の時刻を見て
        # 消える側へ入りうる（60fps・速さ 59.99 の 17993 フレーム目 #645 のレビュー）
        effect, _ = _mapped(
            "点滅", 速さ="59.99", 点滅割合="100.0", 点灯速度="100.0", 消灯速度="100.0"
        )
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))
        )
        clip = Clip(timeline_start=0, duration=20000, source=_square(), effects=(effect,))
        track = Track(kind=TrackKind.VIDEO, clips=(clip,))
        project = project.with_timeline(
            project.timeline.__class__(rate=project.rate, tracks=(track,))
        )
        renderer = FrameRenderer(project, context=gl)
        try:
            levels = [int(np.asarray(renderer.render(f))[200, 200, 0]) for f in range(17985, 18000)]
        finally:
            renderer.close()
        assert levels == [255] * len(levels)
