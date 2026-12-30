r"""AviUtl2 の音のグループ制御とオーディオバッファの効き方を、AviUtl2 に音を書き出させて測る（#595）

    .venv\Scripts\python.exe tools\aviutl_sound_probes.py --work .work\aviutl-595-sound build
    .venv\Scripts\python.exe tools\aviutl2_export.py --format avi ^
        --project .work\aviutl-595-sound\sound.aup2 ^
        --output .work\aviutl-595-sound\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
    .venv\Scripts\python.exe tools\aviutl_sound_probes.py --work .work\aviutl-595-sound measure

絵の見本（``tools/aviutl_generator_probes.py``）では音が分からない ここでは高さの違う 2 つの
正弦波（440Hz と 1000Hz）を並べ、書き出した音から高さごと・左右ごとの大きさを読む
高さで分けるので、2 つを同時に鳴らしても、どちらがどれだけ変わったかが分かる

Sashimono の側は同じ .aup2 を本物の読み込み（:func:`~sashimono.compat.looks.aup2_commands`）で
置き、ミキサに混ぜさせる 混合の方式と分ける方式の両方で並べる（音のクリップの置き場が違う）
見本の音と動画はその場で作る物だけで、配布物は使わない
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import wave
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import aviutl_compare  # noqa: E402

from sashimono.compat.aviutl.report import CompatibilityReport  # noqa: E402
from sashimono.core.timebase import FrameRate  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

#: 音だけを見るので絵は小さくする 非圧縮の AVI は絵の大きさで膨らむ
WIDTH, HEIGHT, FPS = 160, 90, 30
RATE = 48000
#: 見本 1 つの長さと、見本の間（フレーム）
LENGTH = 30
GAP = 10
#: 2 つの正弦波の高さと山の高さ 音量 200 でも割れない高さにする
TONES = (440, 1000)
LEVEL = 0.2
#: 非表示にするレイヤー（0 始まり） ほかの見本は使わない
HIDDEN = 6

type Blocks = list[list[str]]


@dataclass(frozen=True)
class Item:
    """置く物 1 つ ``frames`` は見本の中のフレーム（始まり・中間点・終わり）"""

    layer: int
    blocks: Blocks
    frames: tuple[int, ...] = (0, LENGTH - 1)
    header: tuple[str, ...] = ()
    scene: int = 0


@dataclass(frozen=True)
class SoundProbe:
    name: str
    items: tuple[Item, ...]


def block(name: str, **values: object) -> list[str]:
    return [f"effect.name={name}", *(f"{key}={value}" for key, value in values.items())]


def playback(volume: object = 100, pan: object = 0) -> list[str]:
    return block("音声再生", 音量=volume, 左右=pan)


def group(volume: object = 100, pan: object = 0, layers: int = 0) -> list[str]:
    return block("グループ制御(音声)", 音量=volume, 左右=pan, 対象レイヤー数=layers)


def picture_group(layers: int = 0) -> list[str]:
    return block(
        "グループ制御",
        X="0.00",
        Y="0.00",
        Z="0.00",
        Group=1,
        X軸回転="0.00",
        Y軸回転="0.00",
        Z軸回転="0.00",
        拡大率="100.000",
        対象レイヤー数=layers,
    )


def media(name: str, path: Path, **values: object) -> list[str]:
    return block(
        name,
        再生位置="0.000,0.000,再生範囲,0",
        再生速度="100.00",
        ファイル=path.resolve(),
        トラック=0,
        ループ再生=0,
        **values,
    )


def movie_draw(volume: object = 100, pan: object = 0) -> list[str]:
    return block(
        "映像再生",
        X="0.00",
        Y="0.00",
        Z="0.00",
        拡大率="100.000",
        透明度="0.00",
        合成モード="通常",
        音量=volume,
        左右=pan,
    )


def probes(folder: Path) -> tuple[SoundProbe, ...]:
    def low(*, volume: object = 100, pan: object = 0) -> Blocks:
        return [media("音声ファイル", folder / "low.wav"), playback(volume, pan)]

    def high() -> Blocks:
        return [media("音声ファイル", folder / "high.wav"), playback()]

    movie = [media("動画ファイル", folder / "movie.mp4", 音声付き=1, fps調整=0), movie_draw()]
    scene = [
        block(
            "シーン",
            再生位置="0.000,0.000,再生範囲,0",
            再生速度="100.00",
            シーン=1,
            ループ再生=0,
        ),
        movie_draw(),
    ]
    found = [SoundProbe("base", (Item(0, low()), Item(1, high())))]

    def one(name: str, control: Blocks, sound: Blocks | None = None) -> None:
        found.append(SoundProbe(name, (Item(0, control), Item(1, sound or low()))))

    for volume in (0, 25, 50, 150, 200, 500):
        one(f"volume_{volume}", [group(volume)])
    for pan in (-100, -50, 50, 100):
        one(f"pan_{pan}", [group(100, pan)])
    # クリップ自身の値との重なり方 足すのか掛けるのか
    one("both_volume", [group(50)], low(volume=50))
    one("both_pan_against", [group(100, -50)], low(pan=50))
    one("both_pan_along", [group(100, 50)], low(pan=50))
    # 受け持つレイヤーの数え方 空のレイヤーも数えるか・奥（上）は動かないか
    found += [
        SoundProbe("reach_1", (Item(0, [group(50, 0, 1)]), Item(1, low()), Item(2, high()))),
        SoundProbe("reach_gap_1", (Item(0, [group(50, 0, 1)]), Item(2, low()))),
        SoundProbe("reach_gap_2", (Item(0, [group(50, 0, 2)]), Item(2, low()))),
        SoundProbe("reach_above", (Item(0, low()), Item(1, [group(50)]), Item(2, high()))),
        SoundProbe("nested", (Item(0, [group(50)]), Item(1, [group(50)]), Item(2, low()))),
        SoundProbe(
            "nested_reach_1",
            (Item(0, [group(50, 0, 1)]), Item(1, [group(50, 0, 1)]), Item(2, low())),
        ),
        # 時間の一部だけを受け持つ・受け持つ物より前から始まる
        SoundProbe("part", (Item(0, [group(50)], (10, 19)), Item(1, low()))),
        SoundProbe("moving", (Item(0, [group("0,100,直線移動,0")]), Item(1, low()))),
        SoundProbe(
            "moving_early", (Item(0, [group("0,100,直線移動,0")]), Item(1, low(), (15, 29)))
        ),
        SoundProbe(
            "off_target", (Item(0, [group(50)]), Item(1, low(), header=("group.control=0",)))
        ),
    ]
    # 音のグループに積んだ音のフィルタ
    one("filter_volume", [group(), block("音量調整", 音量=50, 左右=0)])
    one("filter_fade", [group(), block("音量フェード", イン="0.50", アウト="0.00")])
    # 左だけの音で、混ぜる・左右を振る・グループの順を見分ける
    left = [media("音声ファイル", folder / "left.wav"), playback()]
    left_panned = [media("音声ファイル", folder / "left.wav"), playback(100, 100)]
    mono = block("モノラル化", 比率="0.00")
    # 比率ごとの左右の混ざり方 音が左だけの物と右だけの物（高い音）を同時に鳴らす
    for ratio in ("-100.00", "-50.00", "0.00", "25.00", "50.00", "100.00"):
        blend = block("モノラル化", 比率=ratio)
        right = [media("音声ファイル", folder / "right.wav"), playback()]
        found.append(
            SoundProbe(
                f"mono_clip_{float(ratio):.0f}", (Item(0, [*left, blend]), Item(1, [*right, blend]))
            )
        )
    one("mono_group", [group(), mono], left)
    one("mono_group_half", [group(), block("モノラル化", 比率="50.00")], left)
    one("mono_group_clip_pan", [group(), mono], left_panned)
    one("mono_group_own_pan", [group(100, 100), mono], left)
    found += [
        SoundProbe(
            "mono_outer_inner_pan",
            (Item(0, [group(), mono]), Item(1, [group(100, 100)]), Item(2, left)),
        ),
        SoundProbe(
            "mono_inner_outer_pan",
            (Item(0, [group(100, 100)]), Item(1, [group(), mono]), Item(2, left)),
        ),
        SoundProbe("mono_part", (Item(0, [group(), mono], (10, 19)), Item(1, left))),
        # 外のグループが内のグループだけに届き、内のグループが 2 本受け持つ
        SoundProbe(
            "nested_chain",
            (
                Item(0, [group(50, 0, 1)]),
                Item(1, [group(100, 0, 2)]),
                Item(2, low()),
                Item(3, high()),
            ),
        ),
        # 内のグループが対象から外れている
        SoundProbe(
            "nested_off",
            (
                Item(0, [group(50)]),
                Item(1, [group(50)], header=("group.control=0",)),
                Item(2, low()),
            ),
        ),
        # 非表示のレイヤー（5）のグループ
        SoundProbe("hidden_group", (Item(HIDDEN, [group(50)]), Item(HIDDEN + 1, low()))),
    ]
    found += [
        # 音のグループと受け持つ物の頭がずれたときのフェードの起点
        SoundProbe(
            "filter_fade_late",
            (
                Item(0, [group(), block("音量フェード", イン="0.50", アウト="0.00")]),
                Item(1, low(), (10, 29)),
            ),
        ),
        SoundProbe(
            "filter_fade_both",
            (
                Item(0, [group(), block("音量フェード", イン="0.30", アウト="0.30")], (3, 26)),
                Item(1, low()),
            ),
        ),
        SoundProbe(
            "filter_fade_crossed",
            (
                Item(0, [group(), block("音量フェード", イン="0.50", アウト="0.90")], (3, 26)),
                Item(1, low()),
            ),
        ),
        # 音を持つほかの中身と、絵のグループ制御（音のフィルタを積むと AviUtl2 が読み込みで捨てた）
        SoundProbe("movie", (Item(0, [group(50)]), Item(1, movie))),
        SoundProbe("scene", (Item(0, [group(50)]), Item(1, scene))),
        SoundProbe("scene_own", (Item(0, [scene[0], movie_draw(50, 50)]),)),
        SoundProbe(
            "own_fade",
            (Item(0, [*low(), block("音量フェード", イン="0.50", アウト="0.30")]),),
        ),
        SoundProbe("own_500", (Item(0, low(volume=500)),)),
        SoundProbe("movie_filter", (Item(0, [*movie, block("音量調整", 音量=50, 左右=0)]),)),
        SoundProbe("picture_group", (Item(0, [picture_group()]), Item(1, low()))),
        # オーディオバッファ 上のレイヤーまでに混ぜた音の写し クリアすると元の音は消えるか
        SoundProbe(
            "buffer_clear",
            (
                Item(0, low()),
                Item(1, [block("オーディオバッファ", オーディオバッファをクリア=1), playback(50)]),
                Item(2, high()),
            ),
        ),
        SoundProbe(
            "buffer_keep",
            (
                Item(0, low()),
                Item(1, [block("オーディオバッファ", オーディオバッファをクリア=0), playback(50)]),
                Item(2, high()),
            ),
        ),
        SoundProbe(
            "buffer_grouped",
            (
                Item(0, [group(50)]),
                Item(1, low()),
                Item(2, [block("オーディオバッファ", オーディオバッファをクリア=1), playback()]),
            ),
        ),
        SoundProbe(
            "buffer_part",
            (
                Item(0, low()),
                Item(
                    1,
                    [block("オーディオバッファ", オーディオバッファをクリア=1), playback(50, 100)],
                    (10, 19),
                ),
            ),
        ),
        SoundProbe(
            "buffer_fade",
            (
                Item(0, low()),
                Item(
                    1,
                    [
                        block("オーディオバッファ", オーディオバッファをクリア=1),
                        playback(),
                        block("音量フェード", イン="0.50", アウト="0.30"),
                    ],
                ),
            ),
        ),
        SoundProbe(
            "buffer_twice",
            (
                Item(0, low()),
                Item(1, [block("オーディオバッファ", オーディオバッファをクリア=1), playback(50)]),
                Item(2, high()),
                Item(3, [block("オーディオバッファ", オーディオバッファをクリア=1), playback(50)]),
            ),
        ),
    ]
    # 動くフェード 秒の欄にも移動方法を付けられる その時々の値で掛かるか、先頭の値で止まるか
    slower, longer = "0.10,1.00,直線移動,0", "0.10,0.90,直線移動,0"
    for name, fade in (
        ("in", block("音量フェード", イン=slower, アウト="0.00")),
        ("in_back", block("音量フェード", イン="1.00,0.10,直線移動,0", アウト="0.00")),
        ("out", block("音量フェード", イン="0.00", アウト=longer)),
        ("both", block("音量フェード", イン=slower, アウト=longer)),
    ):
        found += [
            SoundProbe(f"fade_moves_{name}", (Item(0, [*low(), fade]),)),
            SoundProbe(f"fade_moves_{name}_group", (Item(0, [group(), fade]), Item(1, low()))),
            SoundProbe(
                f"fade_moves_{name}_late", (Item(0, [group(), fade]), Item(1, low(), (10, 29)))
            ),
        ]
    # 左右 100 の物をグループのモノラル化 0 で混ぜる順 混ぜてから振れば右から鳴り、振ってから
    # 混ぜれば、左だけの音は消える 左右を持つ欄（音声再生・映像再生・音量調整）ごとに見る
    left_movie = media("動画ファイル", folder / "movie_left.mp4", 音声付き=1, fps調整=0)
    left_scene = [*scene[0][:-2], "シーン=2", "ループ再生=0"]
    mix = [group(), mono]
    one("mono_group_movie", mix, [left_movie, movie_draw()])
    one("mono_group_movie_pan", mix, [left_movie, movie_draw(100, 100)])
    one("mono_group_scene", mix, [left_scene, movie_draw()])
    one("mono_group_scene_pan", mix, [left_scene, movie_draw(100, 100)])
    one("mono_group_filter_pan", mix, [*left, _panned()])
    one("mono_group_movie_filter_pan", mix, [left_movie, movie_draw(), _panned()])
    one("mono_group_scene_filter_pan", mix, [left_scene, movie_draw(), _panned()])
    one("mono_scene_pan", [group()], [left_scene, movie_draw(100, 100), mono])
    # 音量調整 の左右と モノラル化 の順は、同じ物の中で並びの通りか、いつも混ぜた後か
    one("order_clip_pan", [group()], [*left, _panned()])
    one("order_clip_pan_mono", [group()], [*left, _panned(), mono])
    one("order_clip_mono_pan", [group()], [*left, mono, _panned()])
    one("order_group_pan_mono", [group(), _panned(), mono], left)
    one("order_group_mono_pan", [group(), mono, _panned()], left)
    found += [
        SoundProbe(
            "order_inner_filter_pan",
            (Item(0, [group(), mono]), Item(1, [group(), _panned()]), Item(2, left)),
        ),
        SoundProbe(
            "order_buffer_filter_pan",
            (Item(0, [*left, _panned()]), Item(1, [block("オーディオバッファ"), playback(), mono])),
        ),
        SoundProbe(
            "order_buffer_scene_pan",
            (
                Item(0, [left_scene, movie_draw(100, 100)]),
                Item(1, [block("オーディオバッファ"), playback(), mono]),
            ),
        ),
    ]
    # 中間点のある 補間移動 をグループの項目に使う 受け持つ物の頭がずれた物も見る
    mid, early = (0, 10, 29), low()
    for name, control in (
        ("volume", [group("0,150,50,補間移動,0")]),
        ("volume_back", [group("50,200,0,補間移動,0")]),
        ("pan", [group(100, "-100,100,0,補間移動,0")]),
        ("filter", [group(), block("音量調整", 音量="0,150,50,補間移動,0", 左右=0)]),
        ("mono", [group(), block("モノラル化", 比率="-100.00,100.00,0.00,補間移動,0")]),
        ("fade", [group(), block("音量フェード", イン="0.20,0.90,0.40,補間移動,0", アウト="0.00")]),
    ):
        heard = left if name == "mono" else early
        found += [
            SoundProbe(f"curve_{name}", (Item(0, control, mid), Item(1, heard))),
            SoundProbe(f"curve_{name}_late", (Item(0, control, mid), Item(1, heard, (6, 24)))),
        ]
    # モノラル化 と、量が動く物の順 AviUtl2 の音のフィルタは 音量調整・音量フェード・
    # モノラル化 の 3 つだけで、コンプレッサーのように音の大きさで効き方が変わる物は無い
    loud = block("音量調整", 音量="0,500,直線移動,0", 左右="-100,100,直線移動,0")
    fade = block("音量フェード", イン="0.50", アウト="0.00")
    turning = block("モノラル化", 比率="-100.00,100.00,直線移動,0")
    for name, filters in (
        ("loud_fade_mono", [loud, fade, turning]),
        ("mono_fade_loud", [turning, fade, loud]),
        ("fade_mono_loud", [fade, turning, loud]),
    ):
        one(f"mix_clip_{name}", [group()], [*left, *filters])
        one(f"mix_group_{name}", [group(), *filters], left)
    # 項目の行が無いときの既定
    one("none_clip_fade", [group()], [*low(), block("音量フェード")])
    found += [
        SoundProbe(
            "none_reach",
            (Item(0, [group(50)[:-1]]), Item(1, low()), Item(3, high())),
        ),
        SoundProbe(
            "none_nested_reach",
            (Item(0, [group(50)[:-1]]), Item(1, [group(100, 0, 1)]), Item(2, low())),
        ),
        SoundProbe(
            "none_levels",
            (Item(0, [block("グループ制御(音声)", 対象レイヤー数=0)]), Item(1, low())),
        ),
        SoundProbe("none_mono", (Item(0, [group(), block("モノラル化")]), Item(1, left))),
        SoundProbe("none_filter_volume", (Item(0, [group(), block("音量調整")]), Item(1, low()))),
        SoundProbe("none_filter_fade", (Item(0, [group(), block("音量フェード")]), Item(1, low()))),
        SoundProbe("none_playback", (Item(0, [low()[0], block("音声再生")]),)),
        SoundProbe(
            "none_buffer", (Item(0, low()), Item(1, [block("オーディオバッファ"), playback(50)]))
        ),
    ]
    return tuple(found)


def _panned() -> list[str]:
    return block("音量調整", 音量=100, 左右=100)


def tone(hertz: int, seconds: float) -> np.ndarray:
    """左右で同じ正弦波（-1〜1）"""
    at = np.arange(int(seconds * RATE)) / RATE
    one: np.ndarray = LEVEL * np.sin(2.0 * np.pi * hertz * at)
    both: np.ndarray = np.repeat(one[:, None], 2, axis=1)
    return both


def _pcm(samples: np.ndarray) -> np.ndarray:
    pcm: np.ndarray = np.round(samples * 32767.0).astype(np.int16)
    return pcm


def write_wave(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(_pcm(samples).tobytes())


def write_materials(folder: Path) -> None:
    seconds = 2.0
    for name, hertz in zip(("low", "high"), TONES, strict=True):
        write_wave(folder / f"{name}.wav", tone(hertz, seconds))
    # 片側だけの音 左は低い音、右は高い音
    for name, hertz, sides in (("left", TONES[0], (1.0, 0.0)), ("right", TONES[1], (0.0, 1.0))):
        write_wave(folder / f"{name}.wav", tone(hertz, seconds) * np.array(sides))
    # 非圧縮の AVI にすると、書き出しの途中で AviUtl2 v2.1.6a が落ちた（2026-12-28） mp4 にする
    both = tone(TONES[0], seconds)
    for name, samples in (("movie", both), ("movie_left", both * np.array((1.0, 0.0)))):
        _write_movie(folder / f"{name}.mp4", samples, seconds)


def _write_movie(path: Path, samples: np.ndarray, seconds: float) -> None:
    import av

    with av.open(str(path), "w") as container:
        picture = container.add_stream("libx264", rate=Fraction(FPS))
        picture.width, picture.height, picture.pix_fmt = 64, 48, "yuv420p"
        sound = container.add_stream("aac", rate=RATE)
        sound.layout = "stereo"
        for _ in range(int(seconds * FPS)):
            shown = av.VideoFrame.from_ndarray(np.zeros((48, 64, 3), np.uint8), format="bgr24")
            container.mux(picture.encode(shown))
        packed = _pcm(samples).reshape(1, -1)
        heard = av.AudioFrame.from_ndarray(packed, format="s16", layout="stereo")
        heard.sample_rate = RATE
        container.mux(sound.encode(heard))
        container.mux(picture.encode(None))
        container.mux(sound.encode(None))


def project_text(target: Path, chosen: tuple[SoundProbe, ...], folder: Path) -> str:
    """見本を並べた .aup2 シーン 1 には低い音、2 には左だけの音を置く（シーンの音の見本が映す）"""
    header = aviutl_compare._HEADER.format(
        file=target, width=WIDTH, height=HEIGHT, rate=FPS, audio_rate=RATE
    )
    out = [header.rstrip("\n")]
    number = 0

    def put(item: Item, at: int) -> None:
        nonlocal number
        out.append(f"[{number}]")
        if item.scene:
            out.append(f"scene={item.scene}")
        out.append(f"layer={item.layer}")
        out.append(f"frame={','.join(str(at + frame) for frame in item.frames)}")
        out.extend(item.header)
        for index, lines in enumerate(item.blocks):
            out.append(f"[{number}.{index}]")
            out.extend(lines)
        number += 1

    for index, probe in enumerate(chosen):
        for item in probe.items:
            put(item, index * (LENGTH + GAP))
    out.append(f"[layer.0]\nscene=0\nlayer={HIDDEN}\nhide=1")
    for scene, name in ((1, "low"), (2, "left")):
        out.append(
            f"[scene.{scene}]\nscene={scene}\nname=シーン{scene}\nvideo.width={WIDTH}\n"
            f"video.height={HEIGHT}\nvideo.rate={FPS}\nvideo.scale=1\naudio.rate={RATE}"
        )
        sound = [media("音声ファイル", folder / f"{name}.wav"), playback()]
        put(Item(0, sound, scene=scene), 0)
    return "\n".join(out) + "\n"


def command_build(work: Path) -> int:
    folder = work / "materials"
    folder.mkdir(parents=True, exist_ok=True)
    write_materials(folder)
    chosen = probes(folder)
    target = work / "sound.aup2"
    target.write_text(project_text(target, chosen, folder), encoding="utf-8")
    print(f"{len(chosen)} 本を並べた {target}")
    return 0


# --- 測る ---


def level(samples: np.ndarray, hertz: int) -> list[float]:
    """左右それぞれの ``hertz`` の山の高さを、元の正弦波の高さとの比で"""
    at = np.arange(len(samples)) / RATE
    wave_at = np.exp(-2j * np.pi * hertz * at)
    return [
        round(float(2.0 * abs(np.mean(samples[:, side] * wave_at)) / LEVEL), 3) for side in (0, 1)
    ]


def read_sound(path: Path) -> np.ndarray:
    import av

    pieces: list[np.ndarray] = []
    with av.open(str(path)) as container:
        resampler = av.AudioResampler(format="flt", layout="stereo", rate=RATE)
        for frame in container.decode(audio=0):
            for part in resampler.resample(frame):
                pieces.append(part.to_ndarray().reshape(-1, 2).copy())
        for part in resampler.resample(None):
            pieces.append(part.to_ndarray().reshape(-1, 2).copy())
    return np.concatenate(pieces)


def windows() -> Iterator[tuple[int, int]]:
    """見本の中で大きさを読む所（フレーム） 0.1 秒ずつ 440Hz も 1000Hz も整数の周期が入る"""
    for start in range(0, LENGTH, 3):
        yield start, start + 3


def needed_samples(count: int) -> int:
    """``count`` 本の見本を測るのに要る標本の数 最後の見本の後ろの間は、AviUtl2 が書き出さない"""
    return max(0, count * (LENGTH + GAP) - GAP) * (RATE // FPS)


def rows(samples: np.ndarray, count: int) -> list[dict[str, list[list[float]]]]:
    per_frame = RATE // FPS
    found = []
    for index in range(count):
        head = index * (LENGTH + GAP)
        found.append(
            {
                str(hertz): [
                    level(samples[(head + a) * per_frame : (head + b) * per_frame], hertz)
                    for a, b in windows()
                ]
                for hertz in TONES
            }
        )
    return found


def ours(work: Path, *, layered: bool) -> tuple[np.ndarray, CompatibilityReport]:
    """同じ .aup2 を Sashimono で読んで混ぜた音"""
    from sashimono.compat.aviutl.aup2 import load_aup2
    from sashimono.compat.looks import aup2_commands
    from sashimono.core.model import LayerMode, Project, ProjectSettings
    from sashimono.engine.audio.mixer import AudioMixer

    settings = ProjectSettings(
        width=WIDTH,
        height=HEIGHT,
        frame_rate=FrameRate(FPS),
        sample_rate=RATE,
        layer_mode=LayerMode.MIXED if layered else LayerMode.SEPARATED,
    )
    project = Project.create(settings)
    report = CompatibilityReport()
    source = work / "sound.aup2"
    _, commands = aup2_commands(
        load_aup2(source), source, project, aviutl_compare._probe_or_none, report=report
    )
    for command in commands:
        project = command.apply(project)
    mixer = AudioMixer(project)
    try:
        total = len(probes(work / "materials")) * (LENGTH + GAP)
        return mixer.render_frames(0, total), report
    finally:
        mixer.close()


def command_measure(work: Path) -> int:
    chosen = probes(work / "materials")
    path = work / "aviutl" / "frame.avi"
    if not path.is_file():
        print(f"{path} がありません 先に aviutl2_export.py --format avi で書き出してください")
        return 1
    reference_sound = read_sound(path)
    needed = needed_samples(len(chosen))
    if len(reference_sound) < needed:
        # 足りないまま測ると、空の区間の大きさが NaN になり、測れていない差を結果として残す
        print(f"{path} の音が短い（{len(reference_sound)} / {needed} 標本） 書き出し直してください")
        return 1
    sides: dict[str, list[dict[str, list[list[float]]]]] = {
        "aviutl": rows(reference_sound, len(chosen))
    }
    missing = []
    for name, layered in (("layered", True), ("split", False)):
        samples, report = ours(work, layered=layered)
        sides[name] = rows(samples, len(chosen))
        missing.append(report.summary())
    result: dict[str, Any] = {}
    for index, probe in enumerate(chosen):
        picked = {side: values[index] for side, values in sides.items()}
        reference = np.array([picked["aviutl"][str(hertz)] for hertz in TONES])
        gaps = {
            side: round(
                float(np.abs(np.array([picked[side][str(h)] for h in TONES]) - reference).max()),
                3,
            )
            for side in ("layered", "split")
        }
        result[probe.name] = {**picked, "diff": gaps}
        middle = [reference[tone_index][5].tolist() for tone_index in range(len(TONES))]
        print(f"{probe.name:22} AviUtl2 {middle} 差の最大 {gaps}")
    (work / "measure.json").write_text(
        json.dumps({"cases": result, "missing": missing}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"写せない所: {missing[0] or 'なし'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="作業フォルダ")
    parser.add_argument("command", choices=("build", "measure"))
    arguments = parser.parse_args(argv)
    work: Path = arguments.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    return command_build(work) if arguments.command == "build" else command_measure(work)


if __name__ == "__main__":
    raise SystemExit(main())
