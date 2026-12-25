"""AviUtl2 のカメラ制御と描画の奥行きを読む（#592）

見本は手で組んだ小さな文字列 形は AviUtl2 v2.1.6a に保存させた物（``tools/aup2_probes.py``）
から写した 写し方の数（Y と回転の符号・傾ける順・中心の置き方）は、同じ物を AviUtl2 と
Sashimono に描かせて画素で突き合わせて決めた（PR に差の表）
"""

from __future__ import annotations

from pathlib import Path

import pytest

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
from tests.compat.test_aup2 import HEAD, TEXT, place, project_with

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
    assert params["manner"] == "aviutl"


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


def test_a_used_depth_blur_is_counted(tmp_path: Path) -> None:
    # 黙って捨てると、ぼけの無い絵が出たことに気付けない（深度ぼけは次の段で写す）
    from sashimono.compat.aviutl.aup2 import load_aup2
    from sashimono.compat.aviutl.report import CompatibilityReport
    from sashimono.compat.looks import aup2_commands

    text = (HEAD + _camera_object(0) + _text_object(1, layer=1)).replace(
        "深度ぼけ=0.00", "深度ぼけ=10.00"
    )
    source = tmp_path / "ぼけ.aup2"
    source.write_text(text, encoding="utf-8")
    report = CompatibilityReport()
    aup2_commands(
        load_aup2(source),
        source,
        project_with(LayerMode.MIXED),
        lambda _path: None,
        report=report,
    )
    assert any("深度ぼけ" in name for name in report.missing)


@pytest.mark.parametrize(
    ("name", "value", "counted"),
    [
        ("深度ぼけ", "0,0,瞬間移動,8|time", True),
        ("深度ぼけ", "0.00", False),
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
