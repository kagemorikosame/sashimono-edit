"""AviUtl2 の本体の中身のうち、新しい生成物や置き方が要った物を読む（#595）

項目の名前と既定値は AviUtl2（v2.1.6a）が保存した .aup2 から取った 値の写し方は
AviUtl2 に描かせた絵を測って決めた（``tools/aviutl_generator_probes.py``）
"""

from __future__ import annotations

import time
from collections.abc import Mapping

import pytest

from sashimono.compat.aviutl.exo import parse_exo
from sashimono.compat.aviutl.mapping import map_object
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.model import AnimatedValue, Clip, Effect, Keyframe, ParamValue
from sashimono.core.model.timeline import GROUP_LAYERS
from sashimono.core.timebase import FrameRate
from sashimono.effects.scenery import VIGNETTE
from sashimono.effects.sources import FILTER, GROUP

RATE = FrameRate(60)


def _map(*blocks: str, frames: str = "0,59") -> tuple[Clip | None, CompatibilityReport]:
    """``blocks`` を積んだ 1 つのオブジェクト 各要素は ``名前\\n項目=値`` の形"""
    lines = ["[Object]", f"frame={frames}"]
    for index, block in enumerate(blocks):
        name, _, body = block.partition("\n")
        lines.append(f"[Object.{index}]")
        lines.append(f"effect.name={name}")
        lines.extend(line for line in body.splitlines() if line)
    report = CompatibilityReport()
    item = map_object(parse_exo("\n".join(lines) + "\n").objects[0], RATE, report=report)
    return (item.clip if item is not None else None), report


def _value(params: Mapping[str, object], name: str) -> float:
    value = params[name]
    assert isinstance(value, AnimatedValue)
    return value.static


DRAW = "標準描画\nX=0.00\nY=0.00\n拡大率=100.000\n透明度=0.00\n合成モード=通常"


class TestScenery:
    def test_snow_keeps_its_values_under_new_names(self) -> None:
        """項目の名前の付け替えを落とすと、個数も大きさも既定のままの雪になる"""
        clip, report = _map(
            "雪\n個数=200.0\n速度=30.0\n方向=0.0\nゆらぎ幅=2.0\nゆらぎ速度=2.0\n奥行き=15.0\n"
            "サイズ=30.0\n色=ff0000\n形状=円\n単一オブジェクト化=0",
            DRAW,
        )
        assert clip is not None and clip.source is not None
        assert clip.source.kind == "snow"
        assert _value(clip.source.params, "count") == 200.0
        assert _value(clip.source.params, "size") == 30.0
        assert clip.source.params["color"] == (1.0, 0.0, 0.0, 1.0)
        assert not report.missing

    def test_lens_flare_turns_the_direction_upward(self) -> None:
        # AviUtl2 の方向 Y は下が正 こちらは上が正
        clip, report = _map("レンズフレア\n方向X=350.0\n方向Y=300.0", DRAW)
        assert clip is not None and clip.source is not None
        assert _value(clip.source.params, "direction_x") == 350.0
        assert _value(clip.source.params, "direction_y") == -300.0
        assert not report.missing

    def test_items_we_do_not_draw_are_counted_only_when_moved(self) -> None:
        """既定のままでも数えると、全部入りの .aup2 で写せない所が消えない

        動かした物を数えないと違う絵に気付けない
        """
        clip, report = _map("雲\n位置補正=25.0", DRAW)
        assert clip is not None and not report.missing
        _, report = _map("雲\n位置補正=60.0", DRAW)
        assert "雲の項目: 位置補正" in report.missing

    def test_scanlines(self) -> None:
        """走査線を読めないと、AviUtl2 の作品の線が消える"""
        clip, report = _map("走査線\n濃さ=40.0\nライン幅=6.0\n間隔補正=0.0\n色=000000", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.kind == "scanlines"
        assert _value(clip.source.params, "line_width") == 6.0
        assert not report.missing


class TestVignette:
    def test_it_is_a_filter_over_the_picture_below(self) -> None:
        """フィルタにしないと、周辺の暗さが自分の透明な絵に掛かって何も出ない"""
        clip, report = _map(
            "周辺ボケ光量\nボケ=60.0\n光量=0.0\n半径=50.0\n境界=50.0\n光の強さ=8.0\n"
            "色ずれ量=0.0\n縦横比補正=1",
            DRAW,
        )
        assert clip is not None and clip.source is not None
        assert clip.source.kind == FILTER.kind
        (effect,) = (effect for effect in clip.effects if effect.kind == VIGNETTE)
        assert _value(effect.params, "light") == 0.0
        assert _value(effect.params, "radius") == 50.0
        assert effect.params["aspect"] is True
        assert not report.missing

    def test_a_moved_light_strength_is_counted(self) -> None:
        # 光の強さ は一様な灰の上で 100 まで上げても明るさが変わらなかった 測れていないので数える
        _, report = _map("周辺ボケ光量\n光の強さ=100.0", DRAW)
        assert "周辺ボケ光量の項目: 光の強さ" in report.missing


class TestPlacements:
    def test_particle_output_turns_the_square_into_particles(self) -> None:
        """向きの換算を間違えると、粒が真下ではなく右へ飛ぶ 生存時間 0 を 0 秒にすると粒が出ない"""
        clip, report = _map(
            "図形\n図形の種類=四角形\nサイズ=40\n色=ffffff",
            "パーティクル出力\nX=100.00\nY=0.00\nZ=0.00\n出力頻度=20.0\n出力速度=400.0\n"
            "加速度=0.0\n出力方向=90.00\n拡散角度=30.00\n透過率=0.00\n透過速度=0.00\n"
            "拡大率=100.000\n拡大速度=0.000\n回転角=0.00\n回転速度=0.00\n重力=0.00\n"
            "生存時間=0.0\n出力終了調整=0.0\n合成モード=通常",
        )
        assert clip is not None
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        # 出力方向 90 は左 粒の放つ角度は 90 が真下なので 180
        assert _value(particles.params, "emit_angle") == 180.0
        assert _value(particles.params, "rate") == 20.0
        assert _value(particles.params, "speed") == 400.0
        # 生存時間 0 は画面の外へ出るまで 対角線を進む時間より長く持たせる
        assert _value(particles.params, "lifetime") > 2203.0 / 400.0
        assert not report.missing

    def test_particle_acceleration_is_counted(self) -> None:
        """写せない項目を黙って捨てると、加速しない粒のまま気付けない"""
        _, report = _map("図形\nサイズ=40", "パーティクル出力\n加速度=400.0")
        assert "パーティクル出力の項目: 加速度" in report.missing

    def test_group_control_and_image_composite(self) -> None:
        """グループ制御を読めないと、受け持つレイヤーが動かない"""
        clip, report = _map(
            "グループ制御\nX=100.00\nY=0.00\nZ=0.00\nGroup=1\nX軸回転=0.00\nY軸回転=0.00\n"
            "Z軸回転=0.00\n拡大率=100.000\n対象レイヤー数=2"
        )
        assert clip is not None and clip.source is not None
        assert clip.source.kind == GROUP.kind
        assert not report.missing
        clip, report = _map("画像合成(オブジェクト)\n対象レイヤー数=1", DRAW)
        assert clip is not None and clip.source is not None
        assert clip.source.params.get("as_one") is True
        assert not report.missing

    def test_a_sound_group_left_at_its_defaults_changes_nothing(self) -> None:
        """既定のまま数えると写せない所が残る 動かした物を読み飛ばすと音量の違いに気付けない"""
        clip, report = _map("グループ制御(音声)\n音量=100.00\n左右=0.00\n対象レイヤー数=0")
        # 何も描かない（中身も素材も持たない）
        assert clip is None or (clip.source is None and clip.media_id is None)
        assert not report.missing
        _, report = _map("グループ制御(音声)\n音量=50.00\n左右=0.00\n対象レイヤー数=0")
        assert report.missing

    def test_a_still_time_control_is_dropped_and_a_moved_one_is_counted(self) -> None:
        """位置を動かした時間制御を黙って捨てると、時刻のずれた作品に気付けない"""
        clip, report = _map(
            "時間制御(オブジェクト)\n位置=0.000\n繰り返し=1\nコマ落ち=1\n対象レイヤー数=0"
        )
        assert clip is None or clip.source is None
        assert not report.missing
        _, report = _map(
            "時間制御(オブジェクト)\n位置=1.000\n繰り返し=1\nコマ落ち=1\n対象レイヤー数=0"
        )
        assert report.missing

    def test_basic_output_places_like_standard_drawing(self) -> None:
        """基本出力を読めないと、置いた位置と拡大率が消える"""
        clip, report = _map(
            "図形\nサイズ=40",
            "基本出力\nX=200\nY=0\nGroup=1\n拡大率=50.000\n透明度=0.00\n合成モード=通常",
        )
        assert clip is not None
        assert not report.missing

    def test_a_moving_target_layer_count_keeps_its_first_value(self) -> None:
        """動く値を整数として読むと既定の 1 へ落ち、記録した「最初の値」と違って 2 本目が外れる"""
        clip, report = _map("グループ制御\nX=0.00\nY=0.00\n対象レイヤー数=2,3,直線移動,0")
        assert clip is not None and clip.source is not None
        assert clip.source.params[GROUP_LAYERS] == 2
        assert "グループ制御の対象レイヤー数が動く（最初の値で止める）" in report.missing


PARTICLES = (
    "パーティクル出力\nX=0.00\nY=0.00\nZ=0.00\n出力頻度={rate}\n出力速度={speed}\n"
    "出力方向=0.00\n拡散角度=0.00\n拡大率=100.000\n回転角=0.00\n重力={gravity}\n"
    "生存時間={life}"
)


def _particles(frames: str = "0,59", **values: str) -> tuple[Clip, CompatibilityReport]:
    fields = {"rate": "20.0", "speed": "400.0", "gravity": "0.00", "life": "0.0", **values}
    clip, report = _map("図形\nサイズ=40", PARTICLES.format(**fields), frames=frames)
    assert clip is not None
    return clip, report


class TestParticleLimits:
    def test_too_many_particles_at_once_are_counted(self) -> None:
        """描く側は同時に 4096 粒までしか描かない 黙って通すと古い粒が消えたのに気付けない"""
        _, report = _particles(rate="1000.0", life="10.0")
        assert any("同時に居る粒の数" in line for line in report.missing)
        _, report = _particles(rate="100.0", life="10.0")
        assert not report.missing

    def test_a_moving_rate_is_counted_at_its_peak(self) -> None:
        """最初の値だけを見ると、途中で増える頻度の上限越えを見落とす"""
        _, report = _particles(rate="10.0,1000.0,直線移動,0", life="10.0")
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_a_curved_rate_is_counted_on_its_curve(self) -> None:
        """補間移動 の頻度は曲線の上で数える AviUtl2 の 1 行の補間移動はキーの値の間を出ない（#661）
        400,399,0 は 400 を超えないので、400 x 10 秒は上限の 4096 に届かず記録も出ない
        前の近似は 440 ほどまで行き過ぎ、出ない記録を出していた"""
        _, report = _particles(frames="0,1200,2400", rate="400,399,0,補間移動,0", life="10.0")
        assert not any("同時に居る粒の数" in line for line in report.missing)
        _, report = _particles(frames="0,1200,2400", rate="420,419,0,補間移動,0", life="10.0")
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_a_very_long_object_is_counted_without_walking_every_frame(self) -> None:
        """フレームを 1 つずつ見ると、尺の長い物の読み込みが返らない"""
        started = time.perf_counter()
        _, report = _particles(frames="0,999999999", rate="10.0,1000.0,直線移動,0", life="10.0")
        assert time.perf_counter() - started < 5.0
        assert any("同時に居る粒の数" in line for line in report.missing)

    def test_slow_particles_cut_short_by_the_life_limit_are_counted(self) -> None:
        """生存時間 0 の遅い粒は 30 秒で消える AviUtl2 では画面の外へ出るまで残る"""
        _, report = _particles(speed="10.0")
        assert any("生存時間 0" in line for line in report.missing)
        _, report = _particles(speed="400.0")
        assert not report.missing

    def test_a_life_longer_than_the_limit_is_counted(self) -> None:
        """寿命は 120 秒までしか持てない 200 秒を黙って切ると、古い粒が早く消えたのに気付けない
        範囲の中の寿命は記録しない"""
        clip, report = _particles(rate="1.0", speed="1.0", life="200.0")
        assert any("パーティクル出力の生存時間（120 秒より" in line for line in report.missing)
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        assert _value(particles.params, "lifetime") == 120.0
        _, report = _particles(rate="1.0", speed="400.0", life="100.0")
        assert not report.missing

    def test_held_values_outside_the_range_are_counted(self) -> None:
        """止めた出力速度・重力・生存時間が項目の範囲の外なら、収めたことを記録する

        作る所が黙って範囲へ収めるので、記録しないと AviUtl2 と違う速さで描いたのに気付けない
        """
        clip, report = _particles(rate="1.0", speed="20000.0", life="1.0")
        assert any("パーティクル出力の出力速度（20000 は" in line for line in report.missing)
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        assert _value(particles.params, "speed") < 20000.0
        _, report = _particles(rate="1.0", speed="400.0", gravity="200000.0", life="1.0")
        assert any("パーティクル出力の重力（200000 は" in line for line in report.missing)
        _, report = _particles(rate="1.0", speed="400.0", life="0.001")
        assert any("パーティクル出力の生存時間（0.001 は" in line for line in report.missing)
        _, report = _particles(rate="1.0", speed="400.0", life="1.0")
        assert not report.missing

    def test_moving_speed_and_gravity_are_held_at_their_first_value(self) -> None:
        """記録は「最初の値で止める」なのに動きを残すと、記録と違う絵になる"""
        clip, report = _particles(speed="400.0,800.0,直線移動,0", gravity="0.0,50.0,直線移動,0")
        (particles,) = (effect for effect in clip.effects if effect.kind == "particles")
        for name, first in (("speed", 400.0), ("gravity", 0.0)):
            value = particles.params[name]
            assert isinstance(value, AnimatedValue)
            assert not value.is_animated
            assert value.static == first
        assert "パーティクル出力の出力速度が動く（最初の値で止める）" in report.missing


def _partial(shape: str) -> Mapping[str, ParamValue]:
    clip, _ = _map(
        f"部分フィルタ\nX=0.00\nY=0.00\n回転=0.00\nサイズ=400.0\n縦横比=50.0\nぼかし=50.0\n"
        f"マスクの種類={shape}\nマスクの反転=0",
        "単色化\n強さ=100.0",
    )
    assert clip is not None
    (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
    return region.params


class TestPartialFilter:
    def test_a_squeezed_rectangle_keeps_the_vertical_softness(self) -> None:
        """AviUtl2 は縦横比で縮めた向きのぼけだけを縮める（横 ±25・縦 ±50 opf05）

        1 つの幅で両方を決めると、縦の境目が AviUtl2 の半分の幅で硬くなる
        """
        params = _partial("四角形")
        assert _value(params, "feather") == 50.0
        assert _value(params, "feather_aspect") == 200.0

    def test_a_nearly_flat_rectangle_keeps_the_vertical_softness(self) -> None:
        """縦横比 95 は縦が横の 20 倍 倍率を 1000% で切ると縦のぼかしが半分になる"""
        clip, _ = _map(
            "部分フィルタ\nサイズ=400.0\n縦横比=95.0\nぼかし=50.0\nマスクの種類=四角形",
            "単色化\n強さ=100.0",
        )
        assert clip is not None
        (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
        assert _value(region.params, "feather_aspect") == pytest.approx(2000.0)

    def test_an_ellipse_keeps_one_width(self) -> None:
        """楕円は短い方の半径で割って測るので、1 つの幅で縦も横も縮みに合う"""
        params = _partial("円")
        assert _value(params, "feather") == 50.0
        assert _value(params, "feather_aspect") == 100.0


class TestPresetVersion:
    def test_a_preset_with_a_squeezed_vertical_softness_needs_the_new_version(self) -> None:
        """前の版は縦の倍率の欄を捨てて縦も横と同じ幅で描くので、黙って違う絵を当てる"""
        params = _partial("四角形")
        effect = Effect(kind="partial_filter", params=dict(params))
        written = Preset(name="互換", effects=(effect,)).to_dict()
        assert written["version"] == PRESET_VERSION == 5

    @pytest.mark.parametrize("value", [100.0, AnimatedValue(static=100.0)], ids=["number", "still"])
    def test_the_plain_vertical_softness_keeps_the_old_version(self, value: ParamValue) -> None:
        """種類だけで版を上げると、前の版で同じに描ける部分フィルタまで前の版で読めなくなる"""
        effect = Effect(kind="partial_filter", params={"feather_aspect": value})
        assert Preset(name="前と同じ", effects=(effect,)).to_dict()["version"] == 1

    @pytest.mark.parametrize(
        ("feather", "version"),
        [(True, 5), (False, 1), (1, 5), (0.0, 1)],
        ids=["true", "false", "one", "zero"],
    )
    def test_the_softness_is_read_like_the_drawing(self, feather: ParamValue, version: int) -> None:
        """描く側は真偽を 1 と 0 で読む ``feather=True`` は幅 1 のぼかしで、縦の倍率が効く"""
        effect = Effect(
            kind="partial_filter",
            params={"feather": feather, "feather_aspect": AnimatedValue(static=200.0)},
        )
        assert Preset(name="真偽", effects=(effect,)).to_dict()["version"] == version

    @pytest.mark.parametrize(
        "params",
        [
            {
                "feather": AnimatedValue(keyframes=(Keyframe(0, 0.0), Keyframe(30, 0.0))),
                "feather_aspect": AnimatedValue(static=200.0),
            },
            {
                "feather": AnimatedValue(static=10.0),
                "feather_aspect": AnimatedValue(
                    keyframes=(Keyframe(0, 100.0), Keyframe(30, 100.0))
                ),
            },
        ],
        ids=["still-softness", "plain-ratio"],
    )
    def test_keys_that_never_leave_the_plain_value_keep_the_old_version(
        self, params: dict[str, ParamValue]
    ) -> None:
        """キーがあっても値が全部前の版と同じなら、絵も前の版と同じ キーがあるだけで版を
        上げると、前の版の一覧から外れる"""
        effect = Effect(kind="partial_filter", params=params)
        assert Preset(name="キーだけ", effects=(effect,)).to_dict()["version"] == 1

    def test_a_sharp_rectangle_keeps_the_old_version(self) -> None:
        """ぼかし 0 の長方形でも縦横比から倍率は入る 倍率は境目のぼかしの幅に掛かるだけなので
        絵は前の版と同じ 倍率だけで版を上げると、前の版で同じに描けるプリセットまで読めない"""
        clip, _ = _map(
            "部分フィルタ\nサイズ=400.0\n縦横比=50.0\nぼかし=0.0\nマスクの種類=四角形",
            "単色化\n強さ=100.0",
        )
        assert clip is not None
        (region,) = (effect for effect in clip.effects if effect.kind == "partial_filter")
        assert _value(region.params, "feather_aspect") != 100.0
        assert Preset(name="ぼかし無し", effects=(region,)).to_dict()["version"] == 1

    @pytest.mark.parametrize(
        "feather",
        [
            AnimatedValue(static=0.5),
            AnimatedValue(keyframes=(Keyframe(0, 0.0), Keyframe(30, 10.0))),
        ],
        ids=["still", "moving"],
    )
    def test_a_soft_edge_with_the_ratio_needs_the_new_version(self, feather: ParamValue) -> None:
        """ぼかしが少しでも効く間は、縦の倍率で絵が変わる"""
        effect = Effect(
            kind="region_blur",
            params={"feather": feather, "feather_aspect": AnimatedValue(static=200.0)},
        )
        assert (
            Preset(name="ぼかし有り", effects=(effect,)).to_dict()["version"] == PRESET_VERSION == 5
        )

    @pytest.mark.parametrize("kind", ["source", "vignette"])
    def test_scenery_needs_the_new_version(self, kind: str) -> None:
        """版 4 を読む本体は風景を描かず、周辺ボケ光量も掛けずに黙って当てる"""
        from sashimono.effects import registry
        from sashimono.effects.scenery import SNOW

        if kind == "source":
            preset = Preset(name="雪", source=SNOW.create())
        else:
            preset = Preset(name="周辺", effects=(registry.require(VIGNETTE).create(),))
        assert preset.to_dict()["version"] == PRESET_VERSION == 5

    def test_a_manner_alone_needs_the_same_version(self) -> None:
        """0.2.10 の段は 1 つ 効き方だけのプリセットも風景と同じ版 5 で書く 0.2.9 は効き方の欄を
        捨てて標準の効き方で黙って当てる（版 4 は作りかけの間だけ書いた番号）"""
        effect = Effect(kind="noise", params={"manner": "aviutl"})
        assert Preset(name="効き方", effects=(effect,)).to_dict()["version"] == PRESET_VERSION


class TestProjectVersion:
    """作品は使った物で決まる一番低い版で書く

    風景と周辺ボケ光量と縦のぼかしは 12（10 を読む本体は止まらずに欠けた絵で開く）
    """

    @staticmethod
    def _written(*clips: Clip) -> dict[str, object]:
        from sashimono.core.commands import AddClip, AddTrack
        from sashimono.core.io.serialize import project_to_dict
        from sashimono.core.model import Project, Track, TrackKind

        track = Track(TrackKind.VIDEO, "V1")
        project = AddTrack(track).apply(Project.create())
        for clip in clips:
            project = AddClip(track.id, clip).apply(project)
        return project_to_dict(project)

    def test_scenery_is_written_as_12_and_read_back(self) -> None:
        """11 を読む本体は雪を描く定義を知らず、黙って欠けた絵で開く 12 なら更新を求めて止まる"""
        from sashimono.core.io.serialize import NEWEST_FORMAT_VERSION, project_from_dict
        from sashimono.effects.scenery import SNOW

        written = self._written(Clip(timeline_start=0, duration=60, source=SNOW.create()))
        assert written["version"] == NEWEST_FORMAT_VERSION == 12
        project = project_from_dict(written)
        assert project.timeline.tracks[0].clips[0].source is not None

    def test_a_vignette_is_written_as_12(self) -> None:
        """11 を読む本体は周辺ボケ光量を知らず、掛けないまま黙って開く"""
        from sashimono.effects import registry
        from sashimono.effects.sources import FILTER as FILTER_SOURCE

        clip = Clip(
            timeline_start=0,
            duration=60,
            source=FILTER_SOURCE.create(),
            effects=(registry.require(VIGNETTE).create(),),
        )
        assert self._written(clip)["version"] == 12

    @pytest.mark.parametrize(("feather", "version"), [(50.0, 12), (0.0, 10)])
    def test_a_squeezed_soft_edge_is_written_as_12(self, feather: float, version: int) -> None:
        """縦の倍率はぼかしが効くときだけ絵を変える ぼかし 0 の長方形は 10 のまま"""
        from sashimono.effects.sources import TEXT

        region = Effect(
            kind="partial_filter",
            params={
                "feather": AnimatedValue(feather),
                "feather_aspect": AnimatedValue(200.0),
            },
        )
        clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="字"), effects=(region,))
        assert self._written(clip)["version"] == version

    def test_a_plain_work_stays_at_10(self) -> None:
        """使わない作品まで 12 にすると、10 を読む版（0.2.9）で同じ絵になる作品まで開けなくなる"""
        from sashimono.effects.sources import TEXT

        clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="字"))
        assert self._written(clip)["version"] == 10

    def test_an_alias_of_scenery_needs_the_new_clip_version(self) -> None:
        """エイリアスのクリップも作品と同じ決まり 10 のままだと前の本体が雨の無いクリップを置く"""
        from sashimono.core.io.aliases import Alias
        from sashimono.effects.scenery import RAIN
        from sashimono.effects.sources import TEXT

        rain = Alias.of("雨", Clip(timeline_start=0, duration=60, source=RAIN.create()))
        plain = Alias.of("字", Clip(timeline_start=0, duration=60, source=TEXT.create(text="字")))
        assert rain.to_dict()["clip_version"] == 12
        assert plain.to_dict()["clip_version"] == 10
        assert Alias.from_dict(rain.to_dict()).clip.source is not None


class TestPeak:
    def test_a_long_repeating_rate_is_counted_from_its_keys(self) -> None:
        """フレームや区間ごとに at() で引くと、反復移動の 3601 キーで読み込みが重くなる"""
        started = time.perf_counter()
        _, report = _particles(frames="0,3600", rate="10.0,1000.0,反復移動,0|15", life="10.0")
        assert time.perf_counter() - started < 1.0
        assert any("同時に居る粒の数" in line for line in report.missing)
