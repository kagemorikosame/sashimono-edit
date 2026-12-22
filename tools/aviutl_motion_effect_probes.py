r"""粒子化と動きの効果の効き方を AviUtl2 に描かせて測る（#600 #604）

    .venv\Scripts\python.exe tools\aviutl_motion_effect_probes.py --work .work\aviutl-600 build
    .venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-600\compare.aup2 ^
        --output .work\aviutl-600\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
    .venv\Scripts\python.exe tools\aviutl_motion_effect_probes.py --work .work\aviutl-600 measure

測るもの

- 点滅 の 速さ・点滅割合・点灯速度・消灯速度（白い四角の明るさの合計をフレームごとに）
- 振動 の 周期・ランダムに強さを変える と 震える の 振幅・角度・間隔（ずれと傾きの統計）
- 砕け散る の破片の落ち方（重力・ランダム回転・ランダム方向・再生速度）
- リール回転 の回り方とブラー（4 色の升の絵で、色の並びがどこまでずれたか）
- エッジ抽出 の 輝度エッジ と 透明度エッジ（升の絵・白い点・H の字）
- 粒子化 の崩れ方（穴の広がり・明るさの合計・粒の行き先）

乱数で動く物は画素ではなく統計で比べる
（docs/development.md の「乱数ものは画素ではなく統計で合わせる」）
見本の並べ方と書き出しの読み方は ``tools/aviutl_filter_probes.py`` の物を借りる 5 回目の見本と
混ぜないのは、ほかの効果を合わせる作業と見本の名前や引数がぶつからないようにするため
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import aviutl_compare  # noqa: E402
import aviutl_filter_probes as base  # noqa: E402
from aviutl_filter_probes import FIFTH_DEFAULTS as D  # noqa: E402
from aviutl_filter_probes import Probe, _with, draw, image, single, square, text  # noqa: E402

from sashimono.compat.aviutl.report import CompatibilityReport  # noqa: E402
from sashimono.core.timebase import FrameRate  # noqa: E402

#: 4 色の升 左上 白・右上 赤・左下 緑・右下 青 リール回転のずれを色の並びで読む
QUAD_COLOURS = ((255, 255, 255), (255, 0, 0), (0, 255, 0), (0, 0, 255))
#: 升の絵の一辺
QUAD = 100


def quad_png() -> bytes:
    half = QUAD // 2
    pixels = np.zeros((QUAD, QUAD, 3), np.uint8)
    pixels[:half, :half] = QUAD_COLOURS[0]
    pixels[:half, half:] = QUAD_COLOURS[1]
    pixels[half:, :half] = QUAD_COLOURS[2]
    pixels[half:, half:] = QUAD_COLOURS[3]
    rows = [b"\x00" + pixels[y].tobytes() for y in range(QUAD)]
    return base._png(QUAD, QUAD, b"".join(rows))


def bar_png(width: int = 300, height: int = 20) -> bytes:
    """白い横長の棒 震える の傾きを、長い辺の傾きから読む"""
    row = b"\x00" + b"\xff" * (width * 3)
    return base._png(width, height, row * height)


def probes(folder: Path) -> tuple[Probe, ...]:
    quad = (folder / "quad.png").resolve()
    bar = (folder / "bar.png").resolve()
    patches = (folder / "patches.png").resolve()
    dot = (folder / "dot.png").resolve()
    found: list[Probe] = []

    def add(name: str, subject: list[str], block: list[str], length: int) -> None:
        found.append(Probe(name, single(subject, block, draw()), length))

    blink = D["点滅"]
    add(
        "m6bl01_speed2", square(100), _with(blink, 速さ="2.00", 点灯速度="0.0", 消灯速度="0.0"), 120
    )
    add(
        "m6bl02_ratio25",
        square(100),
        _with(blink, 点滅割合="25.0", 点灯速度="50.0", 消灯速度="50.0"),
        120,
    )
    add(
        "m6bl03_ratio75",
        square(100),
        _with(blink, 点滅割合="75.0", 点灯速度="0.0", 消灯速度="100.0"),
        120,
    )
    add("m6bl04_default", square(100), blink, 120)

    shake = D["振動"]
    add("m6sh01_period4", square(100), _with(shake, 周期="4"), 60)
    add("m6sh02_fixed", square(100), _with(shake, ランダムに強さを変える="0"), 60)
    add("m6sh03_fixed4", square(100), _with(shake, 周期="4", ランダムに強さを変える="0"), 60)
    add("m6sh04_complex", square(100), _with(shake, 複雑に振動="1"), 60)
    add("m6sh05_default", square(100), shake, 60)

    tremble = D["震える"]
    add("m6tr01_angle30", image(bar), _with(tremble, 振幅="0.0", 角度="30.0"), 60)
    add("m6tr02_interval3", square(100), _with(tremble, 角度="0.0", 間隔="3.0"), 60)
    add("m6tr03_amp20", square(100), _with(tremble, 振幅="20.0", 角度="0.0"), 60)
    add("m6tr04_default", image(bar), tremble, 60)
    # 間隔のあるときに、選んだ点と間の位置・角度が整数の画素・度かを見る（#645 のレビュー）
    add("m6tr05_interval1", square(100), _with(tremble, 角度="0.0", 間隔="1.0"), 60)
    add(
        "m6tr06_angle_interval3",
        image(bar),
        _with(tremble, 振幅="0.0", 角度="30.0", 間隔="3.0"),
        60,
    )

    crash = D["砕け散る"]
    add("m6cr01_default", square(200), crash, 120)
    add("m6cr02_nogravity", square(200), _with(crash, 重力="0.0"), 120)
    add("m6cr03_norandom", square(200), _with(crash, ランダム回転="0.0", ランダム方向="0.0"), 120)
    add("m6cr04_speed2", square(200), _with(crash, 再生速度="2.00"), 120)
    add("m6cr05_size25", square(200), _with(crash, 破片サイズ="25.0"), 120)
    add("m6cr06_nospeed", square(200), _with(crash, 速度="0.0", ランダム方向="0.0"), 120)

    reel = D["リール回転"]
    add("m6re01_noblur", image(quad), _with(reel, ブラー="0.0"), 60)
    add("m6re02_twice", image(quad), _with(reel, 回転数="2", ブラー="0.0"), 120)
    add("m6re03_blur", image(quad), reel, 60)
    add("m6re04_side", image(quad), _with(reel, 横回転="1", ブラー="0.0"), 60)

    edge = D["エッジ抽出"]
    add("m6ed01_patches", image(patches), edge, 6)
    add("m6ed02_dot", image(dot), edge, 6)
    add(
        "m6ed03_text_alpha", text("H"), _with(edge, 輝度エッジを抽出="0", 透明度エッジを抽出="1"), 6
    )
    add("m6ed04_text_luma", text("H"), edge, 6)
    add("m6ed05_threshold", image(patches), _with(edge, しきい値="50.00"), 6)
    add("m6ed06_strength", image(patches), _with(edge, 強さ="50.0"), 6)
    add("m6ed07_quad", image(quad), edge, 6)

    particles = D["粒子化"]
    add("m6pa01_default", square(100), particles, 240)
    add("m6pa02_front100", square(100), _with(particles, 速度="100.0"), 240)
    add("m6pa03_play2", square(100), _with(particles, 再生速度="2.00"), 240)
    add("m6pa04_fly3", square(100), _with(particles, 速度="100.0", 粒子速度="3.00"), 240)
    add("m6pa05_grow3", square(100), _with(particles, 速度="100.0", 拡大速度="3.00"), 240)
    add(
        "m6pa06_clean",
        square(100),
        _with(particles, 速度="100.0", ゆらぎ="0", ゆがみ="0", ぼかし="0"),
        240,
    )
    add("m6pa07_angle90", square(100), _with(particles, 速度="100.0", 角度="90.0"), 240)
    add("m6pa08_origin", square(100), _with(particles, 速度="100.0", 起点X="50.0"), 240)
    add("m6pa09_start", square(100), _with(particles, 速度="100.0", 開始時間="1.00"), 240)
    return tuple(found)


def command_build(work: Path, only: str) -> int:
    folder = work / "probes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "quad.png").write_bytes(quad_png())
    (folder / "bar.png").write_bytes(bar_png())
    (folder / "patches.png").write_bytes(base.patches_png())
    (folder / "dot.png").write_bytes(base.dots_png(200, 200, 200, 6))
    picked = base.chosen(probes(folder), only)
    if not picked:
        print(f"--only {only} に当たる見本がありません")
        return 1
    manifest = base.write_project(work, picked)
    print(f"{len(picked)} 本を並べた（{base.frame_count(manifest)} フレーム）")
    print(
        f"AviUtl2 で {work / 'compare.aup2'} を開き、{work / aviutl_compare.PNG_FOLDER} へ書き出す"
    )
    return 0


def stats(image: np.ndarray) -> list[float]:
    """1 フレームの数 明るい所の真ん中（右と上が正）・面積・明るさの合計・外形の幅と高さ・下端"""
    lit = image.max(axis=2) >= 64
    height, width = image.shape[:2]
    total = round(float(image.astype(float).sum() / 255.0), 1)
    if not lit.any():
        return [0.0, 0.0, 0.0, total, 0.0, 0.0, 0.0]
    ys, xs = np.nonzero(lit)
    return [
        round(float(xs.mean()) - width / 2, 1),
        round(height / 2 - float(ys.mean()), 1),
        float(lit.sum()),
        total,
        float(xs.max() - xs.min() + 1),
        float(ys.max() - ys.min() + 1),
        round(height / 2 - float(ys.max()), 1),
    ]


def command_measure(work: Path, only: str = "") -> int:
    """見本ごとに、AviUtl2 と Sashimono のフレームごとの数を並べて ``measure.json`` へ書く

    絵そのものは見本の真ん中と 4 分の 1 ごとのフレームだけ ``measure.npz`` に残す
    """
    from sashimono.core.model import ProjectSettings
    from sashimono.engine.render import FrameRenderer

    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = manifest["cases"]
    heads = tuple(head.strip() for head in only.split(",") if head.strip())
    if heads:
        cases = [case for case in cases if str(case["name"]).startswith(heads)]
        if not cases:
            # 名前を打ち間違えると空の結果を書いて 0 で終わり、測った物と区別できない
            print(f"--only {only} に当たる見本がありません")
            return 1
    spans = {
        str(case["name"]): range(int(case["start"]), int(case["start"]) + int(case["length"]))
        for case in cases
    }
    kept = {
        span.start + (len(span) - 1) * part // 4 for span in spans.values() for part in range(5)
    }
    wanted = {frame for span in spans.values() for frame in span}
    stream = aviutl_compare.each_reference_frame(work, wanted)
    if stream is None:
        print(f"{work / aviutl_compare.PNG_FOLDER} に書き出しがありません 先に書き出してください")
        return 1
    theirs: dict[int, list[float]] = {}
    pictures: dict[str, np.ndarray] = {}
    for index, picture in stream:
        rgb = np.asarray(picture)[..., :3]
        theirs[index] = stats(rgb)
        if index in kept:
            pictures[f"f{index}_aviutl"] = rgb
    for name, span in spans.items():
        missing = sorted(set(span) - set(theirs))
        if missing:
            print(f"{name}: 書き出しにフレーム {missing[0]} がありません（欠け {len(missing)} 枚）")
            return 1
    settings = ProjectSettings(
        width=aviutl_compare.WIDTH,
        height=aviutl_compare.HEIGHT,
        frame_rate=FrameRate(aviutl_compare.FPS),
        sample_rate=aviutl_compare.AUDIO_RATE,
    )
    report = CompatibilityReport()
    scratch = work / "objects"
    scratch.mkdir(exist_ok=True)
    rows: list[dict[str, object]] = []
    renderer: FrameRenderer | None = None
    try:
        for case in cases:
            name = str(case["name"])
            objects = base.layer_objects(case, scratch, settings.frame_rate, report)
            project, lacking = aviutl_compare.placed_project(objects, settings, int(case["start"]))
            if lacking:
                # 素材の無い絵を比べると、差だけ大きい測りを正しい結果として残してしまう
                print(aviutl_compare.lacking_note(name, lacking))
                return 1
            if renderer is None:
                renderer = FrameRenderer(project)
            else:
                renderer.set_project(project)
            ours: list[list[float]] = []
            diffs: list[float] = []
            for frame in spans[name]:
                rgb = np.asarray(renderer.render(frame))[..., :3]
                ours.append(stats(rgb))
                if frame in kept:
                    pictures[f"f{frame}_sashimono"] = rgb
                    reference = pictures[f"f{frame}_aviutl"]
                    diffs.append(float(np.abs(reference.astype(int) - rgb.astype(int)).mean()))
            rows.append(
                {
                    "name": name,
                    "start": spans[name].start,
                    "aviutl": [theirs[frame] for frame in spans[name]],
                    "sashimono": ours,
                    "diff": round(float(np.mean(diffs)), 3),
                }
            )
            print(f"{name}  差 {rows[-1]['diff']}")
    finally:
        if renderer is not None:
            renderer.close()
    # 絞って測ったときは名前を分け、全部を測った結果を上書きしない（絵も同じ名前で分ける）
    stem = "measure" if not heads else f"measure_{'_'.join(heads)}"
    (work / f"{stem}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")
    arrays: dict[str, Any] = dict(pictures)
    np.savez_compressed(work / f"{stem}.npz", **arrays)
    for line in report.lines():
        print(f"  記録: {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="作業フォルダ")
    parser.add_argument("command", choices=("build", "measure"))
    parser.add_argument("--only", default="", help="並べる見本の名前の頭（, で区切る）")
    arguments = parser.parse_args(argv)
    # 記録の文言には cp932 に無い字（— など）が混ざる 黙って落ちると測った数を書いた後で失敗に見える
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
    work: Path = arguments.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if arguments.command == "build":
        return command_build(work, arguments.only)
    return command_measure(work, arguments.only)


if __name__ == "__main__":
    raise SystemExit(main())
