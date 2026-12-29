"""AviUtl2 のカメラ制御と描画の奥行きを読む（#592）

見本は手で組んだ小さな文字列 形は AviUtl2 v2.1.6a に保存させた物（``tools/aup2_probes.py``）
から写した 写し方の数（Y と回転の符号・傾ける順・中心の置き方）は、同じ物を AviUtl2 と
Sashimono に描かせて画素で突き合わせて決めた（PR に差の表）
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sashimono.compat.aviutl.aup2 import load_aup2
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.looks import MISSING_MODEL, aup2_commands
from sashimono.core.commands import AddClip, AddTrack
from sashimono.core.model import (
    CAMERA_LAYERS,
    AnimatedValue,
    Clip,
    LayerMode,
    Project,
    Track,
    TrackKind,
    controlling_camera,
)
from sashimono.engine.camera3d import CameraView, camera_view
from tests.compat.test_aup2 import HEAD, TEXT, apply, place, project_with

CAMERA = """effect.name=カメラ制御
X=100.00
Y=50.00
Z=-800.00
Group=1
目標X=10.00
目標Y=20.00
目標Z=30.00
Group2=1
目標レイヤー=0
焦点レイヤー=0
傾き=15.00
深度ぼけ=0.00
視野角=60.00
対象レイヤー数=2
"""

DRAW = """effect.name=標準描画
X=0.00
Y=0.00
Z={z}
Group=1
中心X={cx}
中心Y={cy}
中心Z={cz}
Group1=1
X軸回転={rx}
Y軸回転={ry}
Z軸回転=0.00
拡大率=100.000
縦横比=0.000
透明度=0.00
合成モード=通常
"""


def _camera_object(index: int, *, layer: int = 0, extra: str = "") -> str:
    return f"[{index}]\nlayer={layer}\nframe=0,29\n[{index}.0]\n{CAMERA}{extra}"


def _text_object(
    index: int,
    *,
    layer: int,
    z: float = 0.0,
    rx: float = 0.0,
    ry: float = 0.0,
    cx: float = 0.0,
    cy: float = 0.0,
    cz: float = 0.0,
) -> str:
    draw = DRAW.format(
        z=f"{z:.2f}", rx=f"{rx:.2f}", ry=f"{ry:.2f}", cx=f"{cx:.2f}", cy=f"{cy:.2f}", cz=f"{cz:.2f}"
    )
    return (
        f"[{index}]\nlayer={layer}\nframe=0,29\n"
        f"[{index}.0]\n{TEXT.format(text='字')}[{index}.1]\n{draw}"
    )


def _clips(project: Project) -> list[Clip]:
    return [clip for track in project.timeline.tracks for clip in track.clips]


def _number(value: object) -> float:
    assert isinstance(value, AnimatedValue)
    return value.at(0)


def _transform(clip: Clip) -> dict[str, object]:
    (effect,) = [e for e in clip.effects if e.kind == "transform" and e.fixed]
    return dict(effect.params)


def test_camera_control_becomes_a_camera_clip(tmp_path: Path) -> None:
    # 写せないと、カメラ制御の下の物がカメラを通さず平らに並び、元の作品と違う向きで出る
    text = HEAD + _camera_object(0) + _text_object(1, layer=1)
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    assert camera.source is not None
    params = camera.source.params
    assert params[CAMERA_LAYERS] == 2
    # Y はどちらも上向きへ返す（AviUtl2 は下が正）
    assert [_number(params[n]) for n in ("pos_x", "pos_y", "pos_z")] == [100.0, -50.0, -800.0]
    assert [_number(params[n]) for n in ("target_x", "target_y", "target_z")] == [10.0, -20.0, 30.0]
    assert _number(params["roll"]) == 15.0
    assert _number(params["fov"]) == 60.0
    # 同じ奥行きの 2 枚は AviUtl2 と同じく半分ずつ混ぜる（読んだ物だけ）
    assert params["manner"] == "aviutl2"


def test_the_camera_position_moves_as_a_group(tmp_path: Path) -> None:
    # カメラ制御の位置と目標も X Y Z の組 AviUtl2 に 回転 と 直線移動(回転) を描かせて、組の相手を
    # 使う動きと画素まで重なった（#592 の probe10） 組にしないと 回転 の Z が -1024 から -500 へ
    # 回り、カメラが別の所から撮る（差 138）
    moving = (
        CAMERA.replace("Y=50.00", "Y=0.00,100.00,回転,0|360")
        .replace("Z=-800.00", "Z=-1024.00,-500.00,回転,0|360")
        .replace("目標X=10.00", "目標X=-200.00,200.00,直線移動(回転),0")
        .replace("目標Y=20.00", "目標Y=-100.00,100.00,直線移動(回転),0")
    )
    text = HEAD + f"[0]\nlayer=0\nframe=0,29\n[0.0]\n{moving}" + _text_object(1, layer=1)
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    assert camera.source is not None
    params = camera.source.params
    depth = params["pos_z"]
    assert isinstance(depth, AnimatedValue)
    # 回転 の 3 番目は 0 のまま 2 番目は相手の X（止まった 100）を使わず自分の差で回る
    assert all(depth.at(frame) == 0.0 for frame in range(30))
    rise = params["pos_y"]
    assert isinstance(rise, AnimatedValue)
    assert rise.is_animated
    # 直線移動(回転) は組を角度と見て回すので、目標は真っ直ぐには進まない 同じ行を AviUtl2 に
    # 描かせた見本（probe10 q08_tgt_xy_linerot）と画素の差 0.08 で重なった値 組を失って 1 行ずつ
    # 直線で進むと、15 フレームで X は -200 + 400 * 15 / 29 = 6.90、Y は -3.45 になる
    aim_x, aim_y = params["target_x"], params["target_y"]
    assert isinstance(aim_x, AnimatedValue) and isinstance(aim_y, AnimatedValue)
    assert aim_x.at(15) == pytest.approx(0.1675, abs=0.01)
    assert aim_y.at(15) == pytest.approx(-2.7746, abs=0.01)


def test_depth_blur_is_read(tmp_path: Path) -> None:
    # 写さないと、ぼかしたはずの奥の物がくっきり出る
    text = (HEAD + _camera_object(0) + _text_object(1, layer=1)).replace(
        "深度ぼけ=0.00", "深度ぼけ=10.00"
    )
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    assert camera.source is not None
    assert _number(camera.source.params["depth_blur"]) == 10.0


LIGHTS = """effect.name=平行光源(カメラ制御)
緯度=20.00
経度=-30.00
傾き=0.00
明るさ=60.00
色=ff0000
影を付ける=0
影の範囲=5000
"""

SPOT = """effect.name=スポット光源(カメラ制御)
X=10.00
Y=20.00
Z=-500.00
Group=1
目標X=0.00
目標Y=40.00
目標Z=0.00
Group2=1
明るさ=50.00
減衰=10.00
範囲=30.00
ぼかし=5.00
色=ffffff
影を付ける=1
"""


def _camera_with(effects: list[str]) -> str:
    sections = "".join(f"[0.{n}]\n{body}" for n, body in enumerate(effects, start=1))
    return f"[0]\nlayer=0\nframe=0,29\n[0.0]\n{CAMERA}{sections}"


def test_lights_and_camera_effects_go_on_the_camera(tmp_path: Path) -> None:
    # 光源とカメラの動きはカメラ制御のクリップの効果になる 落とすと平らな明るさの絵になる
    from sashimono.compat.aviutl.aup2 import load_aup2
    from sashimono.compat.aviutl.report import CompatibilityReport
    from sashimono.compat.looks import aup2_commands

    effects = [
        LIGHTS,
        SPOT,
        "effect.name=点光源(カメラ制御)\nX=0.00\nY=-30.00\nZ=-300.00\nGroup=1\n明るさ=40.00\n"
        "減衰=5.00\n色=00ff00\n",
        "effect.name=環境光(カメラ制御)\n明るさ=30.00\n色=0000ff\n",
        "effect.name=ライトブルーム(カメラ制御)\n強さ=80.0\n拡散=200\n",
        "effect.name=手ぶれ\n振幅=5.0\n角度=1.00\n間隔=20.0\n",
        "effect.name=目標中心回転\n水平回転=30.00\n垂直回転=-10.00\n距離=100.00\n",
        "effect.name=目標サイズ固定視野角\n増減値=15.00\n",
    ]
    text = HEAD + _camera_with(effects) + _text_object(1, layer=1)
    source = tmp_path / "光.aup2"
    source.write_text(text, encoding="utf-8")
    report = CompatibilityReport()
    project = project_with(LayerMode.MIXED)
    _found, commands = aup2_commands(
        load_aup2(source), source, project, lambda _path: None, report=report
    )
    for command in commands:
        project = command.apply(project)
    assert report.missing == {}
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    by_kind = {effect.kind: effect.params for effect in camera.effects}
    directional = by_kind["light_directional"]
    assert _number(directional["latitude"]) == 20.0
    assert _number(directional["longitude"]) == -30.0
    assert _number(directional["brightness"]) == 60.0
    assert directional["shadow"] is False
    color = directional["color"]
    assert isinstance(color, tuple)
    assert color[:3] == (1.0, 0.0, 0.0)
    spot = by_kind["light_spot"]
    # 位置と目標の Y は上向きへ返す
    assert _number(spot["pos_y"]) == -20.0
    assert _number(spot["target_y"]) == -40.0
    assert _number(spot["range"]) == 30.0
    assert spot["shadow"] is True
    assert _number(by_kind["light_point"]["pos_y"]) == 30.0
    assert _number(by_kind["light_ambient"]["brightness"]) == 30.0
    assert _number(by_kind["light_bloom"]["spread"]) == 200.0
    assert _number(by_kind["camera_shake"]["amplitude"]) == 5.0
    assert _number(by_kind["camera_orbit"]["distance"]) == 100.0
    assert _number(by_kind["camera_dolly_zoom"]["amount"]) == 15.0


def test_material_and_option_go_on_the_shot_clip(tmp_path: Path) -> None:
    # 材質とカメラ制御オプションは撮られる物の効果 向きの選択肢は本体の中の文字列のまま読む
    # 壊れて読み落とすと、撮られる物の光沢（照り返し）が既定の 70 に戻り、カメラの方を向かせた
    # 板が向かずに置いた向きのまま写る 裏面を表示しない設定も効かない
    extra = (
        "[1.2]\neffect.name=材質設定(カメラ制御)\n光沢度=30\n"
        "[1.3]\neffect.name=カメラ制御オプション\nオブジェクトの向き=カメラの方を向く(横方向のみ)\n"
        "裏面を表示しない=1\n"
    )
    text = HEAD + _camera_object(0) + _text_object(1, layer=1) + extra
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    shot = next(clip for clip in _clips(project) if not clip.is_camera)
    by_kind = {effect.kind: effect.params for effect in shot.effects}
    assert _number(by_kind["material_3d"]["gloss"]) == 30.0
    assert by_kind["camera_option"]["facing"] == "yaw"
    assert by_kind["camera_option"]["cull"] is True


@pytest.mark.parametrize(
    ("name", "value", "counted"),
    [
        ("目標レイヤー", "あ", True),
        ("目標レイヤー", "0,0,瞬間移動,8|time", True),
        ("焦点レイヤー", "x", True),
        ("焦点レイヤー", "0", False),
    ],
)
def test_only_a_still_zero_is_left_out_of_the_report(
    tmp_path: Path, name: str, value: str, counted: bool
) -> None:
    # 0 から始まる参照式は時間で 0 でなくなる 読めない値は数にすると 0 になる どちらも写せて
    # いないのに処理済みにすると、記録から消えて違う絵に気付けない 動かない 0 だけを外す
    # （深度ぼけは写すので、参照式は値を読む所が数える）
    from sashimono.compat.aviutl.aup2 import load_aup2
    from sashimono.compat.aviutl.report import CompatibilityReport
    from sashimono.compat.looks import aup2_commands

    original = next(line for line in CAMERA.splitlines() if line.startswith(f"{name}="))
    text = (HEAD + _camera_object(0) + _text_object(1, layer=1)).replace(
        original, f"{name}={value}"
    )
    source = tmp_path / "項目.aup2"
    source.write_text(text, encoding="utf-8")
    report = CompatibilityReport()
    aup2_commands(
        load_aup2(source),
        source,
        project_with(LayerMode.MIXED),
        lambda _path: None,
        report=report,
    )
    assert any(f"カメラ制御の項目: {name}" in line for line in report.missing) is counted


@pytest.mark.parametrize(
    ("value", "layers", "counted"),
    [("x", 0, True), ("", 0, False), ("3", 3, False), ("-2", 0, False)],
)
def test_an_unreadable_reach_is_counted(
    tmp_path: Path, value: str, layers: int, counted: bool
) -> None:
    # 読めない対象レイヤー数は 0（手前の全部）にする 黙って 0 にすると、限った範囲の外の物まで
    # カメラで撮った絵になったことに気付けない
    from sashimono.compat.aviutl.aup2 import load_aup2
    from sashimono.compat.aviutl.report import CompatibilityReport
    from sashimono.compat.looks import aup2_commands

    text = (HEAD + _camera_object(0) + _text_object(1, layer=1)).replace(
        "対象レイヤー数=2", f"対象レイヤー数={value}"
    )
    source = tmp_path / "範囲.aup2"
    source.write_text(text, encoding="utf-8")
    report = CompatibilityReport()
    project = project_with(LayerMode.MIXED)
    _, commands = aup2_commands(
        load_aup2(source), source, project, lambda _path: None, report=report
    )
    for command in commands:
        project = command.apply(project)
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    assert camera.source is not None
    assert camera.source.params[CAMERA_LAYERS] == layers
    assert any("対象レイヤー数" in line for line in report.missing) is counted


@pytest.mark.parametrize("mode", [LayerMode.MIXED, LayerMode.SEPARATED])
def test_the_gap_to_what_the_camera_shoots_stays_on_a_busy_project(
    tmp_path: Path, mode: str
) -> None:
    # 対象 1 のカメラを元のレイヤー 2、文字を 4 に置き、3 を空ける 埋まった作品へ読むと手前の
    # 新しいトラックへ並べる 間を詰めると文字がカメラの隣へ来て、撮らないはずの文字まで撮る
    # 空の作品へ読んだときと同じ間隔を残す
    kind = TrackKind.MIXED if mode == LayerMode.MIXED else TrackKind.VIDEO
    busy = project_with(mode)
    for number in (1, 2, 3, 4):
        track = Track(kind, f"T{number}")
        busy = AddTrack(track).apply(busy)
        busy = AddClip(track.id, Clip(timeline_start=0, duration=60)).apply(busy)
    camera = _camera_object(0, layer=1).replace("対象レイヤー数=2", "対象レイヤー数=1")
    text = HEAD + camera + _text_object(1, layer=3)
    project = place(text, busy, tmp_path)
    tracks = project.timeline.picture_tracks()
    at = {
        ("camera" if clip.is_camera else "text"): index
        for index, track in enumerate(tracks)
        for clip in track.clips
        if clip.source is not None
    }
    assert at["text"] - at["camera"] == 2
    assert controlling_camera(tracks, tracks[at["text"]].id, 0) is None


def test_depth_and_tilts_are_read(tmp_path: Path) -> None:
    # X軸回転・Y軸回転は Sashimono の向きと逆（AviUtl2 に描かせて、どちらも符号を返すと重なった）
    text = HEAD + _text_object(0, layer=0, z=300.0, rx=30.0, ry=40.0)
    (clip,) = _clips(place(text, project_with(LayerMode.MIXED), tmp_path))
    params = _transform(clip)
    assert _number(params["pos_z"]) == 300.0
    assert _number(params["rotation_x"]) == -30.0
    assert _number(params["rotation_y"]) == -40.0
    # 3 軸を回すと、AviUtl2 は Y 軸から先に傾ける
    assert params["manner"] == "aviutl"


def test_the_centre_moves_the_picture(tmp_path: Path) -> None:
    # 中心 X 50 は回さなくても絵を 50 画素左へ寄せた（中心の点を位置へ置く）
    text = HEAD + _text_object(0, layer=0, cx=50.0, cy=20.0, cz=100.0)
    (clip,) = _clips(place(text, project_with(LayerMode.MIXED), tmp_path))
    params = _transform(clip)
    assert _number(params["anchor_x"]) == 50.0
    assert _number(params["anchor_y"]) == -20.0
    assert _number(params["anchor_z"]) == 100.0
    assert params["pivot_h"] == "center"
    assert params["pivot_v"] == "middle"
    assert params["move_to_pivot"] is True


def test_no_centre_keeps_the_screen_pivot(tmp_path: Path) -> None:
    # 中心を使わない物は今までどおり 置き方を変えると、ほかの効果の支点まで動く
    text = HEAD + _text_object(0, layer=0)
    (clip,) = _clips(place(text, project_with(LayerMode.MIXED), tmp_path))
    params = _transform(clip)
    assert params["pivot_h"] == "screen"
    assert params["move_to_pivot"] is False


def _shot_effects(tmp_path: Path, extra: str) -> dict[str, dict[str, object]]:
    text = HEAD + _camera_object(0) + _text_object(1, layer=1) + extra
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    shot = next(clip for clip in _clips(project) if not clip.is_camera)
    return {effect.kind: dict(effect.params) for effect in shot.effects}


def test_cube_and_sphere_are_read(tmp_path: Path) -> None:
    # 壊れると、読み込んだ立方体と球体の大きさが AviUtl2 と変わる（サイズはそのまま読み、拡大率が
    # サイズにも掛かる AviUtl2 の効き方を立てる）
    extra = (
        "[1.2]\neffect.name=立方体(カメラ制御)\nサイズ=150.00\n"
        "[1.3]\neffect.name=球体(カメラ制御)\nサイズ=80.00\n"
    )
    by_kind = _shot_effects(tmp_path, extra)
    assert _number(by_kind["shape_cube_3d"]["size"]) == 150.0
    assert by_kind["shape_cube_3d"]["manner"] == "aviutl"
    assert _number(by_kind["shape_sphere_3d"]["size"]) == 80.0


def test_deform_corners_flip_y(tmp_path: Path) -> None:
    # 壊れると、読み込んだ簡易変形の上下が逆になるか奥行きが消える（座標は左上・右上・右下・左下
    # Y は下向き正なので返す カメラ制御の物は Z も読む）
    extra = (
        "[1.2]\neffect.name=簡易変形(カメラ制御)\n時間経過=0.0\n分割数=10\n"
        "座標=-50,-60,1,50,-60,2,50,60,3,-50,60,4\n"
    )
    params = _shot_effects(tmp_path, extra)["deform_3d"]
    assert _number(params["corner0_y"]) == 60.0
    assert _number(params["corner2_x"]) == 50.0
    assert _number(params["corner3_z"]) == 4.0
    assert _number(params["divisions"]) == 10.0


def test_deform_with_a_wrong_count_does_nothing(tmp_path: Path) -> None:
    # 壊れると、AviUtl2 では変形しない絵が変形して読まれる（AviUtl2 は 2D で 8 個・カメラ制御で
    # 12 個のときだけ形を変えた）
    extra = "[1.2]\neffect.name=簡易変形\n時間経過=0.0\n分割数=30\n座標=1,2,3,4,5,6\n"
    assert "deform_3d" not in _shot_effects(tmp_path, extra)


def _placed_with_report(text: str, tmp_path: Path) -> tuple[Project, CompatibilityReport]:
    """読み込んだ作品と、写せなかった物の記録"""
    source = tmp_path / "試し.aup2"
    source.write_text(text, encoding="utf-8")
    report = CompatibilityReport()
    project = project_with(LayerMode.MIXED)
    _found, commands = aup2_commands(
        load_aup2(source),
        source,
        project,
        lambda _path: None,
        report=report,
    )
    return apply(project, commands), report


@pytest.mark.parametrize(
    "written", ["-50,-60,0,50,-60,0,50,60,0,-50,60,NaN", "-50,-60,0,50,-60,0,50,60,0,-50,60,あ"]
)
def test_deform_with_unreadable_coordinates_is_recorded(tmp_path: Path, written: str) -> None:
    # 壊れると、数でない座標の簡易変形が黙って消え、変形の無い絵が読めた物として残る
    # 数の違う時（AviUtl2 も何もしない）とは分けて記録する（#654 の CodeRabbit）
    extra = f"[1.2]\neffect.name=簡易変形(カメラ制御)\n時間経過=0.0\n分割数=30\n座標={written}\n"
    text = HEAD + _camera_object(0) + _text_object(1, layer=1) + extra
    project, report = _placed_with_report(text, tmp_path)
    shot = next(clip for clip in _clips(project) if not clip.is_camera)
    assert all(effect.kind != "deform_3d" for effect in shot.effects)
    assert report.missing.get("簡易変形(カメラ制御)の読めない座標") == 1


def _model_sources(project: Project) -> list[dict[str, object]]:
    return [
        dict(clip.source.params)
        for clip in _clips(project)
        if clip.source is not None and clip.source.kind == "model_3d"
    ]


def test_a_relative_model_is_found_beside_the_project(tmp_path: Path) -> None:
    # 壊れると、.aup2 の隣の models に置いたモデルが、アプリを起動したフォルダしだいで出ない
    # （#654 の CodeRabbit）
    (tmp_path / "models").mkdir()
    model_file = tmp_path / "models" / "a.obj"
    model_file.write_text("v 0 0 0\n", encoding="utf-8")
    model = "effect.name=モデルファイル\nファイル=models\\a.obj\n"
    project, report = _placed_with_report(HEAD + _source_object(0, model), tmp_path)
    (params,) = _model_sources(project)
    assert Path(str(params["file"])) == model_file.absolute()
    assert MISSING_MODEL not in report.missing


def test_a_missing_model_is_recorded_and_kept(tmp_path: Path) -> None:
    # 壊れると、見つからないモデルが黙って何も描かず、出ない訳を追えない 書いたパスは残して後から
    # 付け替えられるようにする（#654 の CodeRabbit）
    missing = tmp_path / "無い" / "a.obj"
    model = f"effect.name=モデルファイル\nファイル={missing}\n"
    project, report = _placed_with_report(HEAD + _source_object(0, model), tmp_path)
    (params,) = _model_sources(project)
    assert params["file"] == str(missing)
    assert report.missing.get(MISSING_MODEL) == 1


def _source_object(index: int, body: str) -> str:
    draw = DRAW.format(z="0.00", rx="0.00", ry="0.00", cx="0.00", cy="0.00", cz="0.00")
    return f"[{index}]\nlayer={index}\nframe=0,29\n[{index}.0]\n{body}[{index}.1]\n{draw}"


def test_props_and_model_become_sources(tmp_path: Path) -> None:
    # 壊れると、.aup2 の小物とモデルが読めずに消え、写せない所として数えられる
    props = (
        "effect.name=ランダム小物配置(カメラ制御)\n数=300.0\n範囲=2000.0\nサイズ=40.0\n"
        "回転速度=10.0\n色=ff0000\n形状=星型\nランダム色=1\n"
    )
    model = "effect.name=モデルファイル\nファイル=C:\\m\\a.obj\n座標系を調整=1\n"
    text = HEAD + _camera_object(0) + _source_object(1, props) + _source_object(2, model)
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    sources = {
        clip.source.kind: clip.source.params
        for clip in _clips(project)
        if clip.source is not None and not clip.is_camera
    }
    assert _number(sources["props_3d"]["count"]) == 300.0
    assert sources["props_3d"]["shape"] == "star"
    assert sources["props_3d"]["random_color"] is True
    assert sources["model_3d"]["file"] == "C:\\m\\a.obj"
    assert sources["model_3d"]["adjust"] is True


def _read_view(tmp_path: Path, camera: str, frame: int = 0) -> CameraView:
    text = HEAD + f"[0]\nlayer=0\nframe=0,29\n[0.0]\n{camera}" + _text_object(1, layer=1)
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    clip = next(clip for clip in _clips(project) if clip.is_camera)
    assert clip.source is not None
    return camera_view(clip.source.params, frame, (640, 360))


@pytest.mark.parametrize(
    ("x", "y", "blind"),
    [
        # AviUtl2 v2.1.6a に描かせた箱の見本（#664） 真上か真下をちょうど向けば何も描かない
        ("0.00", "0.01", True),  # c04
        ("0.00", "-1.00", True),
        ("0.01", "100.00", False),  # t01
        ("0.00", "0.00", False),  # c00 ちょうど重なれば奥を向いて描く
    ],
)
def test_a_read_camera_looking_straight_up_or_down_shows_nothing(
    tmp_path: Path, x: str, y: str, blind: bool
) -> None:
    # 壊れると、.aup2 から読んだ真上のカメラのコマに、AviUtl2 が描かない絵が出る
    camera = (
        CAMERA.replace("X=100.00", f"X={x}")
        .replace("Y=50.00", f"Y={y}")
        .replace("Z=-800.00", "Z=0.00")
        .replace("目標X=10.00", "目標X=0.00")
        .replace("目標Y=20.00", "目標Y=0.00")
        .replace("目標Z=30.00", "目標Z=0.00")
    )
    assert _read_view(tmp_path, camera).blind is blind


def test_a_camera_spun_through_the_vertical_shows_nothing(tmp_path: Path) -> None:
    # #592 の probe11 r04（カメラの Y と Z を 回転） AviUtl2 は 30 コマとも描かなかった Z は 回転 の
    # 組の 3 番目で 0 になり、カメラは目標の真上か真下を回る 29 コマ目は Y が 1 周して端数だけ
    # 残る所（前は目標と重なったと見て奥を描き、差 42.5） 0 コマ目は AviUtl2 の 回転 の端数の
    # 決まりが分からず合わない（docs/development.md の「カメラ制御」）
    camera = (
        CAMERA.replace("X=100.00", "X=0.00")
        .replace("Y=50.00", "Y=0.00,100.00,回転,0|360")
        .replace("Z=-800.00", "Z=-900.00,-400.00,回転,0|360")
        .replace("目標X=10.00", "目標X=0.00")
        .replace("目標Y=20.00", "目標Y=0.00")
        .replace("目標Z=30.00", "目標Z=0.00")
    )
    assert all(_read_view(tmp_path, camera, frame).blind for frame in range(1, 30))


@pytest.mark.parametrize(
    ("written", "read"),
    [
        # AviUtl2 は位置を小数 2 桁へ四捨五入して読んだ（#664 の r12 偶数へ丸めると 0.025 が 0.02）
        ("0.004", 0.0),
        ("0.005", 0.01),
        ("0.0149", 0.01),
        ("0.015", 0.02),
        ("0.025", 0.03),
        ("-0.005", -0.01),
        # 位置は ±100000 の端へ寄せて読んだ（r15 r16）
        ("150000.00", 100000.0),
        ("-250000.00", -100000.0),
    ],
)
def test_positions_are_read_like_aviutl2(tmp_path: Path, written: str, read: float) -> None:
    # 壊れると、手で書いた細かい値や大きな値で、AviUtl2 と違う所から撮る（Y 1000000 のカメラが
    # AviUtl2 では 100000 の所から箱を写したのに、何も写さなかった g02）
    text = (
        HEAD
        + _camera_object(0).replace("X=100.00", f"X={written}")
        + _text_object(1, layer=1, z=0.0).replace("Z=0.00", f"Z={written}")
    )
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    assert camera.source is not None
    assert _number(camera.source.params["pos_x"]) == read
    shot = next(clip for clip in _clips(project) if not clip.is_camera)
    assert _number(_transform(shot)["pos_z"]) == read


def test_a_value_too_long_to_round_is_noted_and_the_rest_reads(tmp_path: Path) -> None:
    # 壊れると、桁が多すぎて 2 桁へ丸められない値 1 つで、.aup2 の読み込み全体が例外で止まる
    # （PR #670 の CodeRabbit の指摘 前は数でない値として記録し、既定の値で残りを読んだ）
    text = (
        HEAD
        + _camera_object(0)
        + _text_object(1, layer=1).replace("Z軸回転=0.00", "Z軸回転=" + "9" * 310)
    )
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    assert any(not clip.is_camera for clip in _clips(project))


_EXO_CAMERA = """[exedit]
width=640
height=360
rate=30
scale=1
length=30
[0]
start=1
end=30
layer=1
camera=0
[0.0]
_name=カメラ制御
X=0.0
Y=100.0
Z=0.0
目標X=0.0
目標Y=0.0
目標Z=0.0
目標レイヤ=0
傾き=0.00
深度ぼけ=0.0
視野角=0.0
Zバッファ/シャドウマップを有効にする=1
"""


def test_an_aviutl1_camera_keeps_the_old_look() -> None:
    # 壊れると、AviUtl1 の .exo の真上のカメラが、AviUtl2 で測った決まりで何も写さなくなり、
    # 手前の限りも変わる（PR #670 の CodeRabbit の指摘 AviUtl1 では測っていない）
    from sashimono.compat.aviutl.exo import parse_exo
    from sashimono.compat.aviutl.mapping import map_exo
    from sashimono.core.model import ProjectSettings
    from sashimono.engine.camera3d import NEAR

    exo = parse_exo(_EXO_CAMERA)
    assert exo.generation == 1
    project = Project.create(ProjectSettings(width=640, height=360))
    project = apply(project, map_exo(exo, project, report=CompatibilityReport()))
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    assert camera.source is not None
    params = camera.source.params
    # 同じ奥行きを混ぜるのは今までどおり AviUtl に合わせる
    assert params["manner"] == "aviutl"
    view = camera_view(params, 0, (640, 360))
    assert view.eye == (0.0, 100.0, 0.0)
    assert not view.blind
    assert view.near == NEAR
    assert view.shot_depth(5.0) == 5.0
    # 向きは作った作品のカメラと同じ（上を選び直す）
    made = camera_view({**params, "manner": "native"}, 0, (640, 360))
    assert (view.basis() == made.basis()).all()


_SHAKE = "effect.name=手ぶれ\n振幅=50.0\n角度=5.00\n間隔=20.0\n"


def test_the_layer_picks_the_shake(tmp_path: Path) -> None:
    # AviUtl2 の揺れはレイヤーごとに違い、同じレイヤーなら開始のフレームやオブジェクトの番号に
    # よらず同じだった（#671 の r1 と r3） 種の欄にレイヤーの番号を入れないと、レイヤーの違う
    # カメラが全部同じ揺れになる
    text = (
        HEAD
        + _camera_object(0, layer=0, extra=f"[0.1]\n{_SHAKE}")
        + _camera_object(1, layer=3, extra=f"[1.1]\n{_SHAKE}")
        + _text_object(2, layer=5)
    )
    project = place(text, project_with(LayerMode.MIXED), tmp_path)
    seeds = [
        _number(effect.params["seed"])
        for clip in _clips(project)
        for effect in clip.effects
        if effect.kind == "camera_shake"
    ]
    assert sorted(seeds) == [0.0, 3.0]


def test_an_aviutl1_shake_keeps_its_seed() -> None:
    # 壊れると、AviUtl1 の .exo の手ぶれが前の版と違う揺れになる（AviUtl1 は測っていない）
    from sashimono.compat.aviutl.exo import parse_exo
    from sashimono.compat.aviutl.mapping import map_exo
    from sashimono.core.model import ProjectSettings

    shaken = _EXO_CAMERA.replace("layer=1", "layer=4")
    shake = "[0.1]\n_name=手ぶれ\n振幅=50.0\n角度=5.00\n間隔=20.0\n"
    exo = parse_exo(shaken + shake)
    project = Project.create(ProjectSettings(width=640, height=360))
    project = apply(project, map_exo(exo, project, report=CompatibilityReport()))
    camera = next(clip for clip in _clips(project) if clip.is_camera)
    (effect,) = [effect for effect in camera.effects if effect.kind == "camera_shake"]
    assert _number(effect.params["seed"]) == 0.0
