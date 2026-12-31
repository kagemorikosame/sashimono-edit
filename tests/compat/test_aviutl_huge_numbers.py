"""桁外れの数が書かれた .aup2 でも、読み込みと描画が止まらない（#595）

``parse_motion`` は 1 つの数が有限なら通すので、掛けたり整数にしたりする所で初めて無限大になる
壊れたファイルや、わざと作られたファイルを開いただけで読み込みの全部が止まるのを防ぐ
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Iterator
from dataclasses import replace

import numpy as np
import pytest

from sashimono.compat.aviutl.aup2 import parse_aup2
from sashimono.compat.aviutl.mapping import MappedObject, map_objects
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.model import GROUP_AS_ONE, Project, ProjectSettings, Track, TrackKind
from sashimono.core.timebase import FrameRate
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer
from tests.platform_skips import SLOW, require_not_apple_software

RATE = FrameRate(30)
HEAD = (
    "[project]\nversion=2010601\n[scene.0]\nscene=0\nname=Root\n"
    "video.width=160\nvideo.height=90\nvideo.rate=30\nvideo.scale=1\naudio.rate=48000\n"
)

#: 数の項目と既定の値（AviUtl2 v2.1.6a が書いた名前） 足した種類は、ここへ項目ごと足す
ITEMS = {
    "雲": (
        "速度=8.0 方向=0.0 濃さ=50.0 傾き=0.0 空気遠近=100.0 形状=4.0 変化速度=4.0 "
        "解像度=30.0 位置補正=25.0"
    ),
    "雪": (
        "個数=1500.0 速度=8.0 方向=0.0 ゆらぎ幅=2.0 ゆらぎ速度=2.0 奥行き=15.0 サイズ=15.0 "
        "単一オブジェクト化=0"
    ),
    "雨": ("個数=1200.0 速度=4.0 方向=40.0 拡散=20.0 奥行き=10.0 長さ=4.0 単一オブジェクト化=0"),
    "水面": (
        "速度=5.0 方向=-120.0 波紋=30.0 傾き=0.0 波紋幅=5 波紋位置=300 波紋速度=20 "
        "水平境界ぼかし=5 解像度=50 位置補正=25"
    ),
    "フレア": (
        "サイズ=300.0 光芒長さ=85.0 光芒数=35.0 光芒強さ=0.50 光芒変化速度=0.2 水平光芒=800.0 "
        "水平光芒高さ=0.10 水平光芒数=1 点滅=0.0"
    ),
    "レンズフレア": (
        "方向X=350.0 方向Y=300.0 サイズ=230.0 光芒強さ=0.50 光芒長さ=1.3 光芒数=30 "
        "光芒拡大率=1.1 光芒変化速度=1.1 虹輪強さ=0.60 虹輪拡大率=1.2 虹輪開閉率=1.1 虹輪数=1 "
        "光輪強さ=0.15 光輪拡大率=1.0 点滅=0.20 形状角度=20.00 光輪ｽｸﾘｰﾝ合成=0"
    ),
    "走査線": ("濃さ=40.0 ライン幅=2.0 間隔補正=0.0 色=000000"),
    "周辺ボケ光量": (
        "ボケ=60.0 光量=90.0 半径=100.0 境界=150.0 光の強さ=8.0 色ずれ量=0.0 縦横比補正=0"
    ),
    "グループ制御": (
        "X=0.00 Y=0.00 Z=0.00 Group=1 X軸回転=0.00 Y軸回転=0.00 Z軸回転=0.00 "
        "拡大率=100.000 対象レイヤー数=0"
    ),
    "部分フィルタ": (
        "X=0 Y=0 Group=1 回転=0.00 サイズ=100 縦横比=0.00 ぼかし=0 シーンの長さを合わせる=0 "
        "マスクの反転=0"
    ),
    "画像合成(オブジェクト)": ("対象レイヤー数=0"),
    "フレームバッファ": ("アルファチャンネルを維持=1 フレームバッファをクリア=0"),
    "基本出力": ("X=0 Y=0 Group=1 拡大率=100.000 透明度=0.00"),
    "パーティクル出力": (
        "X=0.00 Y=0.00 Z=0.00 Group=1 出力頻度=20.0 出力速度=400.0 加速度=0.0 "
        "出力方向=0.00 拡散角度=30.00 透過率=0.00 透過速度=0.00 拡大率=100.000 "
        "拡大速度=0.000 回転角=0.00 回転速度=0.00 重力=0.00 生存時間=0.0 出力終了調整=0.0 "
        "移動範囲の座標からランダムに出力=0 出力方向の基準を移動方向にする=0 "
        "回転角の基準を移動方向にする=0 "
        "3Dランダム回転=0"
    ),
    "時間制御(オブジェクト)": ("位置=0.000 繰り返し=1 コマ落ち=1 対象レイヤー数=0"),
    "単色化": ("強さ=100.0 輝度を保持する=0"),
    "ぼかし": ("範囲=20 縦横比=0.00 光の強さ=0.0 サイズ固定=0"),
}

#: 数はファイルに小数で書かれる（``1e308`` の形は数として読まれない）
HUGE = f"{1e308:.0f}"
TINY = f"{5e-324:.1074f}"
#: GPU の float32 と 64 ビットの整数の境のあたり 1e308 と違い、読み込みの上限には掛からない
LARGE = "1" + "0" * 30
VALUES = {
    "huge": HUGE,
    "minus_huge": f"-{HUGE}",
    "large": LARGE,
    "minus_large": f"-{LARGE}",
    "tiny": TINY,
    "zero": "0",
    "minus_one": "-1",
    "long_integer": "9" * 400,
    "curve": f"-{HUGE},{HUGE},1,補間移動,0",
    "line": f"{TINY},{LARGE},0,直線移動,0",
    "turn": f"0,{HUGE},3,直線移動(回転),0",
}
SWITCHES = (
    "移動範囲の座標からランダムに出力",
    "出力方向の基準を移動方向にする",
    "回転角の基準を移動方向にする",
    "3Dランダム回転",
)


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _document(name: str, body: str) -> str:
    """``name`` の要素を、効く形に積んだ .aup2"""
    square = "図形\n図形の種類=四角形\nサイズ=40\nライン幅=4000\n色=ffffff"
    draw = "標準描画"
    made = f"{name}\n{body}"
    tint = "単色化\n強さ=100"
    layers: tuple[tuple[str, ...], ...]
    if name in ("パーティクル出力",):
        layers = ((square, made),)
    elif name in ("単色化", "ぼかし"):
        layers = ((square, made, draw),)
    elif name == "画像合成(オブジェクト)":
        # 自分の置き方を持つ独立した物 図形のフィルタとして積むと、読まれずに落とされる
        layers = ((made, draw), (square, draw))
    elif name == "グループ制御":
        layers = ((made,), (square, draw))
    elif name == "部分フィルタ":
        layers = ((square, draw), (made, tint))
    elif name == "基本出力":
        layers = ((square, draw), ("フレームバッファ", made))
    else:
        layers = ((square, draw), (made, draw))
    lines = [HEAD.rstrip()]
    for number, blocks in enumerate(layers):
        lines += [f"[{number}]", f"layer={number}", "frame=0,20,59"]
        for index, block in enumerate(blocks):
            lines += [f"[{number}.{index}]", f"effect.name={block}"]
    return "\n".join(lines) + "\n"


def _read(text: str) -> tuple[list[MappedObject], CompatibilityReport]:
    report = CompatibilityReport()
    items = map_objects(parse_aup2(text).root.as_exo(), RATE, report=report)
    assert items
    return items, report


#: 写った先の中身の種類 と、クリップに積まれるエフェクトの種類
MAPPED: dict[str, tuple[str, str | None]] = {
    "雲": ("clouds", None),
    "雪": ("snow", None),
    "雨": ("rain", None),
    "水面": ("water_surface", None),
    "フレア": ("flare", None),
    "レンズフレア": ("lens_flare", None),
    "走査線": ("scanlines", None),
    "周辺ボケ光量": ("filter", "vignette"),
    "グループ制御": ("group_control", None),
    "部分フィルタ": ("filter", "partial_filter"),
    "画像合成(オブジェクト)": ("group_control", None),
    "フレームバッファ": ("framebuffer", None),
    "基本出力": ("framebuffer", None),
    "パーティクル出力": ("shape", "particle_output"),
    "単色化": ("shape", "fill"),
    "ぼかし": ("shape", "blur"),
}


@pytest.mark.parametrize("name", ITEMS)
def test_the_tried_item_is_really_read(name: str) -> None:
    """狙った物が写らずに落とされていると、桁外れの数を試しても何も通らない"""
    plain = ITEMS[name].replace(" ", "\n")
    items, report = _read(_document(name, plain))
    if name == "時間制御(オブジェクト)":
        # 時刻を動かさない既定だけを受け取り、動かす物は写せない物として数える
        assert not report.missing
        _, moved = _read(_document(name, plain.replace("位置=0.000", "位置=50.000")))
        assert any(name in line for line in moved.missing)
        return
    kind, effect = MAPPED[name]
    found = [item.clip for item in items if item.clip.source and item.clip.source.kind == kind]
    assert found
    if effect is not None:
        assert effect in [each.kind for each in found[0].effects]
    if name == "画像合成(オブジェクト)":
        assert found[0].source is not None
        assert found[0].source.params[GROUP_AS_ONE] is True
    assert not any(name in line for line in report.missing)
    if name == "基本出力":
        # 置き方は中身の種類に出ない 数が効いた事で見る
        assert _placed(name, plain) != _placed(name, plain.replace("X=0", "X=30"))


def _placed(name: str, body: str) -> list[object]:
    items, _ = _read(_document(name, body))
    return [effect.params for item in items for effect in item.clip.effects]


def _draw(text: str, context: OffscreenGLContext) -> None:
    """読み込んで 1 枚描く"""
    items, _ = _read(text)
    project = Project.create(ProjectSettings(width=160, height=90, frame_rate=RATE))
    tracks = tuple(
        Track(TrackKind.VIDEO, f"V{index}", (item.clip,)) for index, item in enumerate(items)
    )
    project = replace(project, timeline=replace(project.timeline, tracks=tracks))
    renderer = FrameRenderer(project, context=context)
    try:
        assert renderer.render(40).shape == (90, 160, 4)
    finally:
        renderer.close()


@pytest.mark.parametrize("name", ITEMS)
def test_no_number_stops_the_reading_or_the_drawing(
    gl_context: OffscreenGLContext, name: str
) -> None:
    """1 つの項目に桁外れの数があるだけで、ほかの全部のオブジェクトまで開けなくなる"""
    # 桁外れの数では粒や重ねが上限いっぱいになる macOS の CPU の描き手では 1 種類に 2〜4 分
    # かかり、16 種類で組の時間のほとんどを使う 同じ CPU の llvmpipe（Linux の CI）は通しで見る
    require_not_apple_software(SLOW)
    plain = [line.partition("=")[::2] for line in ITEMS[name].split()]
    switches = [(key, "1") for key in SWITCHES] if name == "パーティクル出力" else []
    failed: list[str] = []
    for item, _ in plain:
        if item in SWITCHES:
            continue
        for label, value in VALUES.items():
            for extra in ([], switches) if switches else ([],):
                written = {**dict(plain), **dict(extra), item: value}
                body = "\n".join(f"{key}={number}" for key, number in written.items())
                tracemalloc.start()
                try:
                    with np.errstate(all="raise", under="ignore"):
                        _draw(_document(name, body), gl_context)
                except Exception as exc:
                    failed.append(f"{item} {label} {type(exc).__name__}: {exc}")
                finally:
                    peak = tracemalloc.get_traced_memory()[1]
                    tracemalloc.stop()
                if peak > 200_000_000:
                    failed.append(f"{item} {label} {peak / 1e6:.0f}MB")
    assert not failed


def test_too_many_particles_are_still_reported() -> None:
    """止まらなくなっても、上限を越えた記録まで消えると、欠けた粒に気付けない

    GL の無い機械でも読み込みが止まらない事を見るので、描かない
    """
    for rate in (LARGE, f"0,{HUGE},3,補間移動,0"):
        body = f"出力頻度={rate}\n出力速度=0.0"
        _, report = _read(_document("パーティクル出力", body))
        assert any("同時に居る粒の数" in line for line in report.missing)


@pytest.mark.parametrize("item", ["出力頻度", "生存時間", "出力終了調整"])
def test_a_number_replaced_by_the_default_is_reported(item: str) -> None:
    """描く側が黙って既定へ戻すと、書いた数と違う動きになった訳が分からない"""
    for value, noted in ((HUGE, True), ("20.0", False)):
        body = f"出力速度=0.0\n生存時間=1.0\n{item}={value}"
        _, report = _read(_document("パーティクル出力", body))
        assert any(f"{item}（桁外れ" in line for line in report.missing) is noted
