"""AviUtl2 の本体の中身のうち、新しい生成物や置き方が要った物を読む（#595）

項目の名前と既定値は AviUtl2（v2.1.6a）が保存した .aup2 から取った 値の写し方は
AviUtl2 に描かせた絵を測って決めた（``tools/aviutl_generator_probes.py``）
"""

from __future__ import annotations

from collections.abc import Mapping

from sashimono.compat.aviutl.exo import parse_exo
from sashimono.compat.aviutl.mapping import map_object
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.model import AnimatedValue, Clip
from sashimono.core.timebase import FrameRate
from sashimono.effects.scenery import VIGNETTE
from sashimono.effects.sources import FILTER, GROUP

RATE = FrameRate(60)


def _map(*blocks: str) -> tuple[Clip | None, CompatibilityReport]:
    """``blocks`` を積んだ 1 つのオブジェクト 各要素は ``名前\\n項目=値`` の形"""
    lines = ["[Object]", "frame=0,59"]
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
