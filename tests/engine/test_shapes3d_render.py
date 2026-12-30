"""カメラ制御の立体を描く（#592 の 3 本目）

立方体・球体・簡易変形・ランダム小物配置・モデルファイル

形の決まりは AviUtl2 に描かせて測った（:mod:`sashimono.engine.shapes3d` の冒頭）
ここでは形の大きさと向き、壊れた入力で落ちない事だけを確かめる
llvmpipe でも同じに出るよう、縁から離れた所の画素で比べる
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from sashimono import native
from sashimono.core.model import (
    AnimatedValue,
    Blending,
    Clip,
    Effect,
    GeneratedSource,
    MediaItem,
)
from sashimono.effects import registry
from sashimono.effects.sources import MODEL, PREVIOUS_OBJECT, PROPS
from sashimono.engine import shapes3d
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render.renderer import FrameRenderer
from tests.engine.test_camera_render import (
    _at,
    _camera,
    _image,
    _object,
    _placed,
    _project,
    _render,
    _screen_copier,
)
from tests.platform_skips import APPLE_HUGE_SHAPES, assert_same_picture, require_not_apple_software

BACKGROUND = 10


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


@pytest.fixture
def red(tmp_path: Path) -> MediaItem:
    return _image(tmp_path, "赤.png", (255, 0, 0))


def _effect(kind: str, **values: float) -> Effect:
    definition = registry.get(kind)
    assert definition is not None
    params = definition.default_params()
    for name, value in values.items():
        params[name] = AnimatedValue(value)
    return Effect(kind=kind, params=params)


def _with(clip: Clip, *effects: Effect) -> Clip:
    return replace(clip, effects=(*effects, *clip.effects))


def _drawn(picture: np.ndarray) -> int:
    return int((picture[:, :, :3].max(axis=2) > BACKGROUND).sum())


def test_a_cube_shows_its_side_when_turned(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # 壊れると、立方体が板のまま描かれ、回しても横の面が見えない
    flat = _render(
        gl_context, (red,), _camera(), _with(_object(red), _effect("shape_cube_3d", size=30.0))
    )
    turned = _render(
        gl_context,
        (red,),
        _camera(),
        _with(_object(red, rotation_x=30.0, rotation_y=30.0), _effect("shape_cube_3d", size=30.0)),
    )
    # サイズは 1 辺の半分 正面から見ると 60 画素の四角（板の 40 画素より大きい）
    assert _at(flat, 160 + 27, 90)[0] >= 200
    assert _at(flat, 160 + 34, 90)[0] <= BACKGROUND
    # 回すと横と上の面が加わり、正面から見た四角より広く描かれる
    assert _drawn(turned) > _drawn(flat) * 1.2


def test_the_previous_object_redraws_a_screen_with_the_shapes_shot_before_it(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 直前オブジェクトが画面を写すスクリプトの物を描き直すとき、その物を撮る前に置いた立体も
    # 画面に入れる 立体は板と別の一覧に積むので、板の数だけで画面を作り直すと立方体が抜ける
    with _screen_copier() as copier:
        copy = _placed(
            Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
        )
        cube = _with(_object(red, pos_x=-100.0), _effect("shape_cube_3d", size=30.0))
        alone = _render(gl_context, (red,), _camera(), cube, copier)
        seen = _render(gl_context, (red,), _camera(), cube, copier, copy)

    # 左 100 の立方体は左寄りに描かれ、写す物が写した立方体もそこへ重なる 写しはそれを右へ
    # 100 ずらすので、真ん中より右に立方体の赤が出る（写す物だけの時は右に何も無い）
    def red_right(picture: np.ndarray) -> int:
        right = picture[:, picture.shape[1] // 2 - 40 :]
        return int(((right[:, :, 0] > 100) & (right[:, :, 1] < 80)).sum())

    assert red_right(alone) == 0
    assert red_right(seen) > 100


def test_a_sphere_is_round(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # 壊れると、球体の四隅が欠けず四角のまま出るか、半径が直径として扱われる
    seen = _render(
        gl_context, (red,), _camera(), _with(_object(red), _effect("shape_sphere_3d", size=30.0))
    )
    assert _at(seen, 160, 90)[0] >= 200
    assert _at(seen, 160 + 27, 90)[0] >= 150
    # 半径 30 の円の外（四角なら塗られる斜めの角）は空
    assert _at(seen, 160 + 25, 90 + 25)[0] <= BACKGROUND


def test_a_shape_draws_without_a_camera(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # AviUtl2 はカメラ制御が無くても立方体を描いた 壊れると、カメラを置くまで板のまま
    seen = _render(gl_context, (red,), _with(_object(red), _effect("shape_cube_3d", size=30.0)))
    assert _at(seen, 160 + 27, 90)[0] >= 200


def test_the_deform_moves_the_corners(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # 壊れると、四隅を指定しても絵が元の四角のまま
    deform = _effect(
        "deform_3d",
        corner0_x=-10.0,
        corner0_y=10.0,
        corner1_x=60.0,
        corner1_y=10.0,
        corner2_x=60.0,
        corner2_y=-10.0,
        corner3_x=-10.0,
        corner3_y=-10.0,
    )
    seen = _render(gl_context, (red,), _camera(), _with(_object(red), deform))
    # 右へ伸び、上下は縮む（Y は上が正）
    assert _at(seen, 160 + 50, 90)[0] >= 200
    assert _at(seen, 160, 90 - 15)[0] <= BACKGROUND


def _props_clip(seed: int) -> Clip:
    source = PROPS.create()
    for name, value in (("count", 200.0), ("range", 300.0), ("size", 30.0), ("spin", 0.0)):
        source = source.with_param(name, AnimatedValue(value))
    source = source.with_param("seed", seed)
    return _placed(Clip(timeline_start=0, duration=10, source=source))


def test_props_repeat_with_the_seed(gl_context: OffscreenGLContext) -> None:
    # 壊れると、描くたびに小物の置き場が変わり、書き出しとプレビューで絵が違う
    first = _render(gl_context, (), _camera(), _props_clip(1))
    again = _render(gl_context, (), _camera(), _props_clip(1))
    other = _render(gl_context, (), _camera(), _props_clip(2))
    assert _drawn(first) > 500
    assert_same_picture(first, again)
    assert not np.array_equal(first, other)


def _obj(tmp_path: Path, *, normals: bool = True) -> Path:
    (tmp_path / "m.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    face = "f 1//1 2//1 3//1 4//1" if normals else "f 1 2 3 4"
    text = (
        "mtllib m.mtl\nv -0.3 -0.3 0\nv 0.3 -0.3 0\nv 0.3 0.3 0\nv -0.3 0.3 0\n"
        f"vn 0 0 -1\nusemtl red\n{face}\n"
    )
    path = tmp_path / "四角.obj"
    path.write_text(text, encoding="utf-8")
    return path


def _two_clear_squares(tmp_path: Path, *, near_first: bool) -> Path:
    """半透明の 2 枚の四角を重ねた OBJ 手前（z=-0.2）の赤と奥（z=0.2）の青を、``near_first`` なら
    手前から、そうでなければ奥から材質の順に書く
    """
    folder = tmp_path / ("手前から" if near_first else "奥から")
    folder.mkdir()
    (folder / "m.mtl").write_text(
        "newmtl red\nKd 1 0 0\nd 0.5\nnewmtl blue\nKd 0 0 1\nd 0.5\n", encoding="utf-8"
    )
    near = (-0.2, "red")
    far = (0.2, "blue")
    lines = ["mtllib m.mtl", "vn 0 0 -1"]
    for index, (z, material) in enumerate((near, far) if near_first else (far, near)):
        lines += [f"v {x} {y} {z}" for x, y in ((-0.3, -0.3), (0.3, -0.3), (0.3, 0.3), (-0.3, 0.3))]
        first = index * 4
        lines += [f"usemtl {material}", "f " + " ".join(f"{first + k}//1" for k in (1, 2, 3, 4))]
    path = folder / "重ね.obj"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_clear_faces_of_one_model_overlap_in_depth_order(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    """同じモデルの中の半透明の面は、材質の並びに依らず奥から手前へ重なる（#654 の Codex P2）

    材質の順に描くと、奥の面を後に書いた材質だけが手前の面に重なり、ファイルの書き方で色が変わる
    """
    seen = [
        _render(
            gl_context, (), _camera(), _model_clip(_two_clear_squares(tmp_path, near_first=first))
        )
        for first in (True, False)
    ]
    near_first, far_first = (np.asarray(_at(picture, 160, 90)) for picture in seen)
    # 両方の色が混ざって見える（片方が隠れていない）
    assert near_first[0] > 40 and near_first[2] > 40
    # 手前の赤が上に重なる 奥の青を後に重ねる逆の順でも、どちらの書き方でも同じ絵になり、上の
    # 突き合わせだけでは見落とす（#666 の CodeRabbit）
    assert near_first[0] > near_first[2]
    assert np.abs(near_first - far_first).max() <= 2


def _model_clip(path: Path) -> Clip:
    source = GeneratedSource(kind=MODEL.kind, params={**MODEL.default_params(), "file": str(path)})
    return _placed(Clip(timeline_start=0, duration=10, source=source))


def test_a_model_draws_its_material_colour(gl_context: OffscreenGLContext, tmp_path: Path) -> None:
    # OBJ の 1 は 100 画素 MTL の Kd が色になる 壊れると、モデルが灰色か小さく出る
    seen = _render(gl_context, (), _camera(), _model_clip(_obj(tmp_path)))
    # 赤だけが強い 白で描かれても R だけ見れば通ってしまう（#654 の CodeRabbit）
    for x, y in ((160, 90), (160 + 25, 90 - 25)):
        r, g, b = _at(seen, x, y)
        assert r >= 200 and g <= 60 and b <= 60
    assert _at(seen, 160 + 36, 90)[0] <= BACKGROUND


def _later(path: Path) -> None:
    """書き換えた物の更新時刻を確かに進める（刻みの粗い所で同じ時刻にならないよう）"""
    found = path.stat()
    os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns + 2_000_000_000))


def test_a_changed_mtl_is_read_again(tmp_path: Path) -> None:
    # MTL だけを書き換えても OBJ の日時と大きさは変わらない 壊れると、材質の色を変えても前の
    # 色のまま描き続け、新しく開いた画面とだけ違う（#654 の CodeRabbit）
    path = _obj(tmp_path)
    store = shapes3d.ModelStore()
    first = store.get(path, False)
    assert first is not None and float(first.vertices[0, 8]) == pytest.approx(1.0)
    mtl = tmp_path / "m.mtl"
    mtl.write_text("newmtl red\nKd 0 1 0\n", encoding="utf-8")
    _later(mtl)
    again = store.get(path, False)
    assert again is not None
    assert float(again.vertices[0, 8]) == pytest.approx(0.0)
    assert float(again.vertices[0, 9]) == pytest.approx(1.0)


def _textured(tmp_path: Path, colour: tuple[int, int, int, int]) -> Path:
    """絵を貼った四角の OBJ（絵は 1 色 ``colour``）"""
    _picture(tmp_path / "絵.png", colour)
    (tmp_path / "t.mtl").write_text("newmtl pic\nKd 1 1 1\nmap_Kd 絵.png\n", encoding="utf-8")
    text = (
        "mtllib t.mtl\nv -0.3 -0.3 0\nv 0.3 -0.3 0\nv 0.3 0.3 0\nv -0.3 0.3 0\n"
        "vt 0 1\nvt 1 1\nvt 1 0\nvt 0 0\nvn 0 0 -1\nusemtl pic\nf 1/1/1 2/2/1 3/3/1 4/4/1\n"
    )
    path = tmp_path / "絵の四角.obj"
    path.write_text(text, encoding="utf-8")
    return path


def _picture(path: Path, colour: tuple[int, int, int, int]) -> None:
    from PySide6.QtGui import QImage

    pixels = np.ascontiguousarray(np.full((8, 8, 4), colour, dtype=np.uint8))
    image = QImage(pixels.tobytes(), 8, 8, 8 * 4, QImage.Format.Format_RGBA8888)
    assert image.save(str(path))


def test_a_replaced_material_picture_is_read_again(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 同じ場所の絵を差し替えても、覚えた絵を使い続けると前の絵のまま描く（#654 の CodeRabbit）
    path = _textured(tmp_path, (255, 0, 0, 255))
    renderer = FrameRenderer(_project((), (_camera(), _model_clip(path))), context=gl_context)
    renderer.set_camera_view(True)
    try:
        first = renderer.render(0).astype(np.int16)
        _picture(tmp_path / "絵.png", (0, 255, 0, 255))
        _later(tmp_path / "絵.png")
        again = renderer.render(0).astype(np.int16)
    finally:
        renderer.close()
    assert _at(first, 160, 90)[0] >= 200
    r, g, _b = _at(again, 160, 90)
    assert g >= 200 and r <= 60


def test_a_material_picture_that_appears_later_is_drawn(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 読んだ時に無かった絵の場所を捨てると、後から絵を置いても描き直しで白のまま
    # （#654 の CodeRabbit）
    path = _textured(tmp_path, (255, 0, 0, 255))
    (tmp_path / "絵.png").unlink()
    renderer = FrameRenderer(_project((), (_camera(), _model_clip(path))), context=gl_context)
    renderer.set_camera_view(True)
    try:
        first = renderer.render(0).astype(np.int16)
        _picture(tmp_path / "絵.png", (0, 255, 0, 255))
        again = renderer.render(0).astype(np.int16)
    finally:
        renderer.close()
    r, g, b = _at(first, 160, 90)
    assert r >= 200 and g >= 200 and b >= 200
    r, g, _b = _at(again, 160, 90)
    assert g >= 200 and r <= 60


def test_an_mtl_that_appears_later_is_read(tmp_path: Path) -> None:
    # 読んだ時に無かった MTL も見張らないと、後から置いても灰色のまま
    path = _obj(tmp_path)
    (tmp_path / "m.mtl").unlink()
    store = shapes3d.ModelStore()
    first = store.get(path, False)
    assert first is not None and float(first.vertices[0, 8]) != pytest.approx(1.0)
    (tmp_path / "m.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    again = store.get(path, False)
    assert again is not None and float(again.vertices[0, 8]) == pytest.approx(1.0)


def test_a_material_picture_moved_outside_is_drawn_white(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 描き直す時に、覚えた絵の場所の名前で読むと、その間に絵のフォルダを範囲の外を指すリンクへ
    # 差し替えられた時、外の画像を読んで描く（#654 の CodeRabbit） 読む直前に確かめ直し、
    # だめなら白で描く
    from tests.engine.test_model_access import _link_folder

    models, outside = tmp_path / "models", tmp_path / "外"
    (models / "tex").mkdir(parents=True)
    outside.mkdir()
    _picture(models / "tex" / "絵.png", (255, 0, 0, 255))
    _picture(outside / "絵.png", (0, 255, 0, 255))
    (models / "t.mtl").write_text("newmtl pic\nKd 1 1 1\nmap_Kd tex/絵.png\n", encoding="utf-8")
    path = models / "絵の四角.obj"
    path.write_text(_textured_text(), encoding="utf-8")
    renderer = FrameRenderer(_project((), (_camera(), _model_clip(path))), context=gl_context)
    renderer.set_camera_view(True)
    try:
        first = renderer.render(0).astype(np.int16)
        (models / "tex").rename(models / "tex-前")
        _link_folder(models / "tex", outside)
        again = renderer.render(0).astype(np.int16)
    finally:
        renderer.close()
    r, g, b = _at(first, 160, 90)
    assert r >= 200 and g <= 60
    r, g, b = _at(again, 160, 90)
    assert r >= 200 and g >= 200 and b >= 200


def _textured_text() -> str:
    return (
        "mtllib t.mtl\nv -0.3 -0.3 0\nv 0.3 -0.3 0\nv 0.3 0.3 0\nv -0.3 0.3 0\n"
        "vt 0 1\nvt 1 1\nvt 1 0\nvt 0 0\nvn 0 0 -1\nusemtl pic\nf 1/1/1 2/2/1 3/3/1 4/4/1\n"
    )


def test_a_half_clear_material_is_not_darkened_in_linear_blending(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # リニアで重ねる作品では、半分透ける白の絵は黒の上でリニアの 0.5（sRGB で約 188）になる
    # sRGB の値に透明度を掛けてから GPU に戻させると 0.22（約 128）になり、材質の絵が暗くなる
    # （#654 の CodeRabbit）
    path = _textured(tmp_path, (255, 255, 255, 128))
    project = _project((), (_camera(), _model_clip(path)))
    project = replace(project, settings=replace(project.settings, blending=Blending.LINEAR))
    renderer = FrameRenderer(project, context=gl_context)
    renderer.set_camera_view(True)
    try:
        seen = renderer.render(0).astype(np.int16)
    finally:
        renderer.close()
    assert 170 <= _at(seen, 160, 90)[0] <= 205


def test_normals_are_made_when_missing(tmp_path: Path) -> None:
    # AviUtl2 は vn の無い面を描かないが、こちらは面の向きから作って描く（違いは PR に書いた）
    model = shapes3d.load_model(_obj(tmp_path, normals=False), adjust=False)
    assert model is not None
    normals = model.vertices[:, 3:6]
    assert np.allclose(np.abs(normals[:, 2]), 1.0)


def test_broken_and_huge_models_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 利用者の渡したファイル 壊れた物・大きすぎる物で落ちたりメモリを食い尽くしたりしない
    broken = tmp_path / "壊れ.obj"
    broken.write_text("v 0 0 0\nf 1 2 3\n", encoding="utf-8")
    assert shapes3d.load_model(broken, adjust=False) is None
    assert shapes3d.load_model(tmp_path / "無い.obj", adjust=False) is None
    path = _obj(tmp_path)
    monkeypatch.setattr(shapes3d, "MAX_MODEL_BYTES", 16)
    assert shapes3d.load_model(path, adjust=False) is None


def test_garbage_lines_are_skipped() -> None:
    # 読めない行は飛ばす 1 行でも壊れていると全部描けないと、手で直したファイルが使えない
    parsed = native.mesh3d_parse_obj(
        b"v 0 0 0\nv 1 0 0\nv x y z\nv 0 1 0\nf 1 2 3\n# c\n\xff\xfe\n"
    )
    assert parsed.triangles == 1


@pytest.mark.parametrize(("manner", "half"), [("native", 100.0), ("aviutl", 50.0)])
def test_the_aviutl_manner_zooms_the_size_too(manner: str, half: float) -> None:
    # AviUtl2 は拡大率 50 の立方体を、置いたときの縮みに加えてサイズでも 1/2 にした（#592）
    # 標準は拡大率どおりに 1 回だけ縮むので、形の大きさはサイズのまま
    transform = registry.get("transform")
    assert transform is not None
    placing = (transform.create(scale=50.0),)
    cube = Effect("shape_cube_3d", params={"size": AnimatedValue(100.0), "manner": manner})
    vertices = shapes3d.shape_vertices(cube, 0, placing)
    assert float(np.abs(vertices[:, :3]).max()) == pytest.approx(half)


def _green_model(tmp_path: Path) -> Clip:
    """緑の 60 画素の四角のモデル（真ん中に置く）"""
    folder = tmp_path / "緑"
    folder.mkdir(exist_ok=True)
    (folder / "m.mtl").write_text("newmtl green\nKd 0 1 0\n", encoding="utf-8")
    path = folder / "四角.obj"
    path.write_text(
        "mtllib m.mtl\nv -0.3 -0.3 0\nv 0.3 -0.3 0\nv 0.3 0.3 0\nv -0.3 0.3 0\n"
        "vn 0 0 -1\nusemtl green\nf 1//1 2//1 3//1 4//1\n",
        encoding="utf-8",
    )
    return _model_clip(path)


def _changed(picture: np.ndarray, base: np.ndarray) -> np.ndarray:
    """``base`` から変わった画素の印（縦 x 横）"""
    return np.asarray(np.abs(picture.astype(int) - base.astype(int))[:, :, :3].max(axis=2) > 30)


@pytest.mark.parametrize("kind", ["shape", "props", "model"])
def test_a_solid_without_a_camera_is_cut_by_the_clip_below(
    gl_context: OffscreenGLContext, red: MediaItem, tmp_path: Path, kind: str
) -> None:
    # カメラ制御の無い立体を下のクリップで切り抜くと、切った立体が下の形の中にだけ出る 相手を
    # 渡さずに撮ると、下に絵があっても立体ごと消える（#654 の CodeRabbit）
    blue = _image(tmp_path, "青.png", (0, 0, 255))
    solid = {
        "shape": _with(_object(blue), _effect("shape_cube_3d", size=30.0)),
        "props": _props_clip(1),
        "model": _green_model(tmp_path),
    }[kind]
    # 下は左半分を覆う大きな赤の四角（右端は画面の真ん中）
    below = _object(red, scale=400.0, pos_x=-80.0)
    alone = _render(gl_context, (red, blue), below)
    cut = _render(gl_context, (red, blue), below, replace(solid, clip_to_below=True))
    changed = _changed(cut, alone)
    assert changed[:, : 160 - 4].sum() > 100
    assert changed[:, 160 + 4 :].sum() == 0


def test_the_previous_object_redraws_a_model(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 直前オブジェクトはすぐ下のモデルを写す いつもの絵の道で描き直すと、モデルは生成の絵を
    # 持たないので写しが透明になる（#654 の CodeRabbit）
    copy = _placed(
        Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
    )
    model = replace(
        _green_model(tmp_path), effects=_placed(_green_model(tmp_path), pos_x=-100.0).effects
    )
    seen = _render(gl_context, (), model, copy)
    r, g, b = _at(seen, 160 + 100, 90)
    assert g >= 200 and r <= 60 and b <= 60


def test_the_previous_object_redraws_a_cube_as_a_cube(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 立方体の写しも立方体のまま 平らな絵の道で描き直すと、元の 40 画素の板に戻る
    copy = _placed(
        Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
    )
    cube = _with(_object(red, pos_x=-100.0), _effect("shape_cube_3d", size=30.0))
    seen = _render(gl_context, (red,), cube, copy)
    row = seen[90, 160:, 0]
    assert int((row > 200).sum()) >= 56


@pytest.mark.parametrize("camera", [False, True])
def test_a_model_takes_its_picture_effects(
    gl_context: OffscreenGLContext, tmp_path: Path, camera: bool
) -> None:
    # 赤いモデルに色反転を足すと水色になる 頂点で置くだけでは効果を黙って捨て、赤いまま
    # 出る（#654 の CodeRabbit） カメラ制御の中でも外でも効く
    inverted = _with(_model_clip(_obj(tmp_path)), _effect("invert"))
    clips = (_camera(), inverted) if camera else (inverted,)
    seen = _render(gl_context, (), *clips)
    r, g, b = _at(seen, 160, 90)
    assert r <= 60 and g >= 200 and b >= 200


def test_a_model_below_cuts_the_clip_above(
    gl_context: OffscreenGLContext, red: MediaItem, tmp_path: Path
) -> None:
    # 上のクリップを下のモデルの形で切り抜く 形をいつもの絵の道で描くと、モデルは生成の絵を
    # 持たないので形が透明になり、上のクリップが全て消える（#654 の CodeRabbit）
    model = _green_model(tmp_path)
    above = replace(_object(red, scale=400.0), clip_to_below=True)
    seen = _render(gl_context, (red,), model, above)
    r, g, b = _at(seen, 160, 90)
    assert r >= 200 and g <= 60 and b <= 60
    # モデル（60 画素の四角）の外は切られて何も無い
    assert max(_at(seen, 160 + 50, 90)) <= BACKGROUND


def test_picture_effects_count_from_the_model_start_in_a_camera(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # カメラより後に始まるモデルの撮った絵の効果は、モデルの始まりから数える カメラの時刻で
    # 数えると、フェードで登場が始まりの所で登場し終えた後の値になる（#654 の CodeRabbit）
    camera = replace(_camera(), duration=60)
    model = replace(
        _with(_model_clip(_obj(tmp_path)), _effect("inout_fade")), timeline_start=30, duration=30
    )
    first = _render(gl_context, (), camera, model, frame=30)
    # 終わりの所は退場で消えるので、登場し終えた中ほどを見る
    later = _render(gl_context, (), camera, model, frame=45)
    assert _at(first, 160, 90)[0] <= 60
    assert _at(later, 160, 90)[0] >= 200


def test_a_model_with_picture_effects_keeps_its_perspective(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 撮った絵の効果を付けたモデルも、付けないモデルと同じ大きさに写る 撮った絵をいつもの板に
    # すると、同じカメラの遠近がもう一度掛かり、近いカメラではさらに大きく写る（#654 の
    # CodeRabbit）
    camera = _camera(pos_z=-512.0)
    plain = _render(gl_context, (), camera, _model_clip(_obj(tmp_path)))
    shot = _render(gl_context, (), camera, _with(_model_clip(_obj(tmp_path)), _effect("invert")))
    assert _drawn(plain) > 1000
    assert abs(_drawn(shot) - _drawn(plain)) <= _drawn(plain) * 0.05


def test_a_shape_turns_around_the_same_container_as_a_plane(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 立体（立方体）の支点も板と同じ入れ物で決める 左半分を切った四角を真ん中を支点に 180 度
    # 回すと、板は元の四角の真ん中の周りで回って左へ移る 中身の範囲で支点を決めると、立方体だけ
    # 残った右半分の真ん中の周りで回って右に残る（#654 の CodeRabbit）
    crop = registry.require("crop").create(left=AnimatedValue(20.0))
    cut = _object(red, pivot_h="center", pivot_v="middle", rotation=180.0)
    cut = replace(cut, effects=(crop, *cut.effects))

    def middle(picture: np.ndarray) -> float:
        columns = np.nonzero(picture[:, :, 0] > 100)[1]
        assert len(columns) > 50
        return float(columns.mean())

    plane = _render(gl_context, (red,), _camera(), cut)
    cube = _render(gl_context, (red,), _camera(), _with(cut, _effect("shape_cube_3d", size=5.0)))
    assert abs(middle(plane) - 150) <= 2
    # 立方体（残った右半分の真ん中 x=170 に置く 10 画素）も同じ点の周りで回り、150 へ移る
    assert abs(middle(cube) - 150) <= 2


def test_a_model_with_picture_effects_is_blurred_by_depth_only_once(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 撮った絵の効果を付けたモデルは、撮る時にカメラの深度ぼけが掛かる 撮った絵の板にもう一度
    # 奥行きでぼけを掛けると、付けないモデルより広くぼける（#654 の CodeRabbit）
    def edge(blur: float, *effects: Effect) -> int:
        source = GeneratedSource(
            kind=MODEL.kind, params={**MODEL.default_params(), "file": str(_obj(tmp_path))}
        )
        clip = _placed(Clip(timeline_start=0, duration=10, source=source), pos_z=600.0)
        seen = _render(gl_context, (), _camera(depth_blur=blur), _with(clip, *effects))
        row = seen[90, :, :3].max(axis=1)
        return int(((row > 20) & (row < 235)).sum())

    plain = edge(20.0)
    assert plain > edge(0.0) + 6
    assert abs(edge(20.0, _effect("invert")) - plain) <= 4


def test_a_shot_behind_does_not_stop_the_blur_of_a_plane_in_front(
    gl_context: OffscreenGLContext, tmp_path: Path, red: MediaItem
) -> None:
    # 撮った絵の板の所を、ぼけ用の奥行きで焦点に置き換えると、その板より手前でも焦点より奥の
    # 物の奥行きまで置き換わり、手前の物のぼけが消える（#654 の CodeRabbit） 前後は奥行きの
    # まま決め、撮った絵の板の所だけを印で外す
    def edge(*behind: Clip) -> int:
        front = _object(red, scale=40.0, pos_z=300.0)
        seen = _render(gl_context, (red,), _camera(depth_blur=20.0), *behind, front)
        row = seen[90, :, 0]
        return int(((row > 20) & (row < 235)).sum())

    source = GeneratedSource(
        kind=MODEL.kind, params={**MODEL.default_params(), "file": str(_obj(tmp_path))}
    )
    back = _placed(Clip(timeline_start=0, duration=10, source=source), pos_z=600.0, scale=800.0)
    alone = edge()
    assert alone > 6
    assert edge(_with(back, _effect("invert"))) >= alone * 0.7


def test_a_shot_on_a_plane_at_the_same_depth_is_blurred_only_once(
    gl_context: OffscreenGLContext, tmp_path: Path, red: MediaItem
) -> None:
    # 深度ぼけ用の印を色と違う順と比べ方で描くと、同じ奥行きの普通の板の上に後のレイヤーの撮った
    # 絵の板を重ねた時、色は撮った絵の板なのに印は普通の板の物になり、撮った絵へぼけを掛け直す
    # （#654 の CodeRabbit）
    source = GeneratedSource(
        kind=MODEL.kind, params={**MODEL.default_params(), "file": str(_obj(tmp_path))}
    )
    shot = _with(
        _placed(Clip(timeline_start=0, duration=10, source=source), pos_z=600.0), _effect("invert")
    )

    def edge(*below: Clip) -> int:
        seen = _render(gl_context, (red,), _camera(depth_blur=20.0), *below, shot)
        # 反転した赤（水色）の緑だけを見る 下の赤い板は緑を持たない
        row = seen[90, :, 1]
        return int(((row > 20) & (row < 235)).sum())

    alone = edge()
    below = _object(red, scale=800.0, pos_z=600.0)
    assert abs(edge(below) - alone) <= 4


def test_an_added_model_in_a_normal_camera_is_cut_as_before(
    gl_context: OffscreenGLContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 通常のカメラの中の加算のモデルは、撮った絵へ掛ける効果の越えた分を前と同じく切る（#648）
    # 撮った絵はカメラの合成（通常）で板へ描くので、モデルの合成を見ないと越える色を受け取る
    # 重ね方を選び、回す台本の一時の画面で越えた分が残って後ろの露出 5% の後も明るく残る
    # 赤と黒だけの絵では、1 で切った B は A と同じ絵になる
    from sashimono.compat.aviutl import catalog as catalog_module
    from sashimono.compat.aviutl.catalog import ScriptCatalog
    from sashimono.effects.retouch import OFFSCREEN_KIND

    catalog = ScriptCatalog(roots=())
    monkeypatch.setattr(catalog_module, "_catalog", catalog)
    turn = catalog.add_text("aviutl:試験/回す.anm:0", "obj.rz = 180")
    path = _obj(tmp_path)

    def shot(pair: str) -> np.ndarray:
        shift = Effect(
            kind="color_shift",
            params={
                **registry.require("color_shift").default_params(),
                "shift": AnimatedValue(10.0),
                "angle": AnimatedValue(90.0),
                "manner": "aviutl",
                "pair": pair,
            },
        )
        model = _with(
            _model_clip(path),
            Effect(kind=turn.identifier, params={}),
            shift,
            registry.require(OFFSCREEN_KIND).create(),
            _effect("exposure", amount=5.0),
        )
        return _render(gl_context, (), _camera(), replace(model, blend_mode="add"))

    cut, plain = shot("rg_b"), shot("rg_a")
    assert _drawn(plain) > 500
    assert np.abs(cut - plain).max() <= 2


_FAR_AWAY = [
    (0.0, 0.0, -37.7),
    (100000.0, 0.0, 0.0),
    (0.0, -100000.0, 0.0),
    (0.0, 0.0, 100000.0),
    (-100000.0, 100000.0, -100000.0),
    (99999.3, -54321.7, 77777.7),
]


# 斜めの面の奥行き 9 ちょうどは、限りの線が真ん中の画素の縁（x 320）を通るので、どちらに付くかは
# GPU の塗り分けの決まりで変わる（Mesa だけ板と立体が分かれた） 斜めは 9.01 と 8.99 だけ見る
# 写る・消えるは AviUtl2 v2.1.6a に赤い四角を描かせた絵の値（x 314 と 326 の画素）
# カメラへ正対する面（tilt が -turn）は、面の全部がいっぺんに写るか消える 傾いた面は、
# カメラに近い左だけが限りより手前に入って消える
_NEAR_CASES: list[tuple[float, float, float, tuple[bool, bool]]] = [
    (0.0, 0.0, 9.0, (True, True)),
    (0.0, 0.0, 9.01, (True, True)),
    (0.0, 0.0, 8.99, (False, False)),
    *((turn, -turn, 9.01, (True, True)) for turn in (30.0, -50.0)),
    *((turn, -turn, 8.99, (False, False)) for turn in (30.0, -50.0)),
    *((turn, turn, ahead, (False, True)) for turn in (30.0, -50.0) for ahead in (9.01, 8.99)),
]


@pytest.mark.parametrize("shift", _FAR_AWAY)
@pytest.mark.parametrize(("turn", "tilt", "ahead", "shown"), _NEAR_CASES)
def test_a_shape_at_the_aviutl2_near_limit_matches_a_picture(
    gl_context: OffscreenGLContext,
    tmp_path: Path,
    shift: tuple[float, float, float],
    turn: float,
    tilt: float,
    ahead: float,
    shown: tuple[bool, bool],
) -> None:
    # 壊れると、AviUtl2 と同じ効き方の手前の限りちょうどの面が、板では写るのに立体だけ単精度の
    # 丸めで消える（高さ 360 視野角 90 の限りは 9 カメラ Z -37.7 で起きた PR #670 の CodeRabbit）
    # 丸めは座標が原点から遠いほど大きいので、±100000 まで離した所と斜めの向きでも見る
    # 面が丸ごと写る時だけ、画面の何十倍もの四角になる 傾いた面と消える面は macOS でも見る
    if shown == (True, True):
        require_not_apple_software(APPLE_HUGE_SHAPES)
    import math

    from sashimono.core.commands import AddClip, AddMedia, AddTrack
    from sashimono.core.model import Project, ProjectSettings, Track, TrackKind
    from sashimono.core.timebase import FrameRate

    x, y, z = shift
    side, front = math.sin(math.radians(turn)), math.cos(math.radians(turn))
    red = _image(tmp_path, "赤.png", (255, 0, 0))
    camera = _camera(
        pos_x=x,
        pos_y=y,
        pos_z=z,
        target_x=x + 500.0 * side,
        target_y=y,
        target_z=z + 500.0 * front,
        fov=90.0,
        manner="aviutl2",
    )
    at = {"pos_x": x + ahead * side, "pos_y": y, "pos_z": z + ahead * front, "rotation_y": tilt}
    seen = []
    for clip in (_placed(_model_clip(_obj(tmp_path)), **at), _object(red, **at)):
        project = Project.create(ProjectSettings(width=640, height=360, frame_rate=FrameRate(30)))
        project = AddMedia(red).apply(project)
        for index, each in enumerate((camera, clip)):
            track = Track(kind=TrackKind.VIDEO, name=f"V{index + 1}")
            project = AddClip(track.id, each).apply(AddTrack(track).apply(project))
        renderer = FrameRenderer(project, context=gl_context)
        try:
            picture = renderer.render(0).astype(np.int16)
        finally:
            renderer.close()
        seen.append(tuple(bool(_at(picture, column, 180)[0] > 200) for column in (314, 326)))
    assert seen == [shown, shown]
