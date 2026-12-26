"""カメラ制御（#592）で撮る立体の形 GL を使わない

立方体・球体・簡易変形はクリップの絵を立体に貼る効果、ランダム小物配置とモデルファイルは
自分で形を持つ生成オブジェクト ここでは効果や欄の値から頂点の列を作る（数の重い所は Rust
:mod:`sashimono.native` の ``mesh3d_*``） 描くのは :mod:`sashimono.engine.gpu.scene3d`

決まりは AviUtl2 v2.1.6a に描かせて測った

- 立方体のサイズは 1 辺の半分、球体のサイズは半径 どちらも貼る絵の大きさに依らない
- 立方体の面の絵の向きは、その面を正面へ回したときに絵のまま 上の面だけ 180 度回る
- 球体は正面が絵の左右の端の継ぎ目で、右へ回ると絵の 1/4、後ろが絵の真ん中
- 簡易変形は 座標 に四隅（左上・右上・右下・左下）の画素を並べる カメラ制御の物は X・Y・Z、
  そうでない物は X・Y で、数が合わなければ何もしない 分割数 1 は三角形 2 枚に割った形
- モデルファイルは OBJ の 1 を 100 画素とし、Y を返す（OBJ は上が正） 座標系を調整は Z も返す
  材質が無ければ灰色（127） 絵の位置（vt）の v は絵の上が 0（返さない） 面の向き（vn）の無い
  OBJ を AviUtl2 は描かなかったが、こちらは 3 点から向きを求めて描く
- カメラ制御の外に置いても立体に描く（既定のカメラで撮った絵）
"""

from __future__ import annotations

import math
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from sashimono import native
from sashimono.core.model import AnimatedValue, Clip, Effect, ParamValue
from sashimono.effects.sources import MODEL_KIND, PROP_SHAPES, PROPS_KIND
from sashimono.effects.space import CUBE, DEFORM, SHAPES, SPHERE

__all__ = [
    "MAX_MODEL_BYTES",
    "MODEL_SCALE",
    "Model",
    "ModelStore",
    "load_model",
    "model_dependencies",
    "props_vertices",
    "shape_of",
    "shape_vertices",
    "solid_kind",
    "stands_in_3d",
]

#: 球の細かさ（経度と緯度の分け目） 画面いっぱいの球でも縁の角が見えない細かさ
SPHERE_SEGMENTS = 96
SPHERE_RINGS = 48

#: OBJ の座標 1 を何画素として置くか（AviUtl2 で測った）
MODEL_SCALE = 100.0

#: 材質の無い OBJ の色（AviUtl2 で 127 の灰色だった）
MODEL_GRAY = (127.0 / 255.0, 127.0 / 255.0, 127.0 / 255.0, 1.0)

#: 読む OBJ と MTL の大きさの上限（バイト） 越える物は読まずに描かない 利用者が置いた物を
#: そのまま読むので、誤って巨大なファイルを選んでもメモリを使い切らない
MAX_MODEL_BYTES = 256 * 1024 * 1024

#: 覚えておくモデルの数 同じファイルをコマごとに読み直さない
_MODEL_CACHE = 8


def _number(params: Mapping[str, ParamValue], name: str, frame: int, default: float) -> float:
    value = params.get(name)
    if isinstance(value, AnimatedValue):
        result = value.at(frame)
    elif isinstance(value, bool) or not isinstance(value, int | float):
        return default
    else:
        result = float(value)
    return result if math.isfinite(result) else default


def shape_of(effects: Sequence[Effect]) -> Effect | None:
    """クリップの絵を貼る立体の効果（立方体・球体・簡易変形） 無ければ ``None``

    いくつも積んであれば最初の物だけを使う（立体は 1 つの絵に 1 つ）
    """
    return next((e for e in effects if e.enabled and e.kind in SHAPES), None)


def solid_kind(clip: Clip) -> str | None:
    """自分で形を持つ生成オブジェクト（ランダム小物配置・モデルファイル）なら種類"""
    if clip.source is not None and clip.source.kind in (PROPS_KIND, MODEL_KIND):
        return clip.source.kind
    return None


def stands_in_3d(clip: Clip) -> bool:
    """カメラ制御が無くても立体として撮るクリップか"""
    return solid_kind(clip) is not None or shape_of(clip.effects) is not None


def _size(effect: Effect, frame: int, placing: Sequence[Effect]) -> float:
    """立方体・球体のサイズ 効き方が AviUtl2 と同じなら、クリップの変形の拡大率も掛ける"""
    size = max(0.0, _number(effect.params, "size", frame, 100.0))
    if effect.params.get("manner") == "aviutl" and placing:
        size *= max(0.0, _number(placing[0].params, "scale", frame, 100.0)) / 100.0
    return size


def shape_vertices(effect: Effect, frame: int, placing: Sequence[Effect] = ()) -> np.ndarray:
    """立体の効果の頂点（形の座標 Y 下向き 中心が原点） ``placing`` は固定の変形（近い物から）"""
    params = effect.params
    if effect.kind == CUBE:
        return native.mesh3d_cube(_size(effect, frame, placing))
    if effect.kind == SPHERE:
        return native.mesh3d_sphere(_size(effect, frame, placing), SPHERE_SEGMENTS, SPHERE_RINGS)
    if effect.kind == DEFORM:
        defaults = ((-100.0, 100.0), (100.0, 100.0), (100.0, -100.0), (-100.0, -100.0))
        corners = tuple(
            (
                _number(params, f"corner{index}_x", frame, defaults[index][0]),
                # 欄は Y が上向き 形の座標は下向きなので返す
                -_number(params, f"corner{index}_y", frame, defaults[index][1]),
                _number(params, f"corner{index}_z", frame, 0.0),
            )
            for index in range(4)
        )
        divisions = round(_number(params, "divisions", frame, 30.0))
        return native.mesh3d_patch(
            (corners[0], corners[1], corners[2], corners[3]), max(1, min(100, divisions))
        )
    raise ValueError(f"立体の効果ではない: {effect.kind}")


def _color(value: ParamValue | None) -> tuple[float, float, float, float]:
    if isinstance(value, tuple) and len(value) >= 3:
        r, g, b = (float(c) for c in value[:3])
        return (r, g, b, 1.0)
    return (1.0, 1.0, 1.0, 1.0)


#: 小物の数の上限 欄の上限と同じ 1 万個の球で頂点は 432 万（約 200 MB）
MAX_PROPS = 10000


def _seed(value: object) -> int:
    """乱数の種を Rust の 64 ビットの符号無しへ 負の数や大きな数でも落ちないように畳む"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value & 0xFFFFFFFFFFFFFFFF
    return 0


def props_vertices(params: Mapping[str, ParamValue], frame: int, seconds: float) -> np.ndarray:
    """ランダム小物配置の頂点（空間の座標 Y 下向き 置いた位置が原点）"""
    count = int(max(0.0, min(MAX_PROPS, _number(params, "count", frame, 1000.0))))
    shape = params.get("shape")
    names = [name for name, _label in PROP_SHAPES]
    index = names.index(shape) if isinstance(shape, str) and shape in names else 0
    seed = params.get("seed")
    return native.mesh3d_props(
        count,
        max(0.0, _number(params, "range", frame, 4000.0)),
        max(0.0, _number(params, "size", frame, 20.0)),
        _number(params, "spin", frame, 50.0),
        seconds,
        index,
        _color(params.get("color")),
        params.get("random_color") is True,
        _seed(seed),
    )


#: ファイルの更新時刻と大きさ 無いか見られなければ ``None``（後から作られたら読み直す）
Signature = tuple[int, int] | None


@dataclass(frozen=True, slots=True, eq=False)
class Model:
    """読んだモデル 頂点は形の座標（Y 下向き 画素） ``parts`` は材質ごとの
    （拡散の絵のファイル 無ければ ``None``, 始めの頂点, 頂点の数）
    """

    vertices: np.ndarray
    parts: tuple[tuple[Path | None, int, int], ...]
    #: 読んだ（読もうとした）MTL と、その時の更新時刻と大きさ 変われば読み直す（#654 の CodeRabbit）
    libraries: tuple[tuple[Path, Signature], ...] = ()
    #: OBJ のフォルダの外なので開かなかった MTL と絵（``confined`` の時だけ）
    refused: tuple[Path, ...] = ()


def _signature(path: Path) -> Signature:
    try:
        found = path.stat()
    except OSError:
        return None
    return (found.st_mtime_ns, found.st_size)


def _read_limited(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > MAX_MODEL_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _within(path: Path, folder: Path) -> bool:
    """解いた ``path`` が、解いた ``folder`` の中か

    区切りごとに、大文字と小文字を OS の決まりで比べる
    """
    child = [os.path.normcase(part) for part in path.parts]
    root = [os.path.normcase(part) for part in folder.parts]
    return len(child) > len(root) and child[: len(root)] == root


def _dependency(obj: Path, name: str, folder: Path | None) -> Path | None:
    """OBJ が指す MTL や絵の場所 ``folder``（OBJ のフォルダを解いた物）を渡すと、リンクと ``..`` を
    解いた先がその中の時だけ返し、外なら ``None``（開かない） 解いた場所を返すので、確かめた後に
    名前を差し替えられても、確かめていない別の場所は開かない
    """
    candidate = obj.parent / name
    if folder is None:
        return candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    return resolved if _within(resolved, folder) else None


def model_dependencies(path: Path, allowed: Callable[[Path], bool]) -> tuple[Path, ...]:
    """OBJ ``path`` が指す MTL と絵のうち、``allowed`` が許さない物（解いた場所）

    許さない物は開かない

    外の AI がモデルを置く時に、範囲の外の依存を開かずに記録へ出す（#654 の CodeRabbit の講評）
    OBJ そのものは呼ぶ側が範囲で確かめてある 読めない OBJ は依存も無いと見る
    """
    data = _read_limited(path)
    if data is None:
        return ()
    try:
        parsed = native.mesh3d_parse_obj(data)
    except ValueError:
        return ()
    outside: list[Path] = []

    def checked(name: str) -> Path | None:
        try:
            resolved = (path.parent / name).resolve()
        except (OSError, RuntimeError):
            return None
        if allowed(resolved):
            return resolved
        outside.append(resolved)
        return None

    for library in parsed.libraries:
        place = checked(library)
        text = _read_limited(place) if place is not None else None
        if text is None:
            continue
        for _name, _color, texture in native.mesh3d_parse_mtl(text):
            if texture:
                checked(texture)
    return tuple(dict.fromkeys(outside))


def load_model(path: Path, adjust: bool, *, confined: bool = False) -> Model | None:
    """OBJ（と隣の MTL）を読む 読めない・壊れている・大きすぎる物は ``None``

    ``confined`` なら、MTL と絵は OBJ のフォルダの中の物だけを開く（外の AI が置いたモデル）
    外の物は開かず、読めない時と同じく材質は灰色・絵は白にする 外の AI が範囲の中に置いた OBJ に
    範囲の外の MTL や絵を書かせると、描く時にアプリの権限で開いてしまう（#654 の CodeRabbit の講評）
    """
    data = _read_limited(path)
    if data is None:
        return None
    try:
        parsed = native.mesh3d_parse_obj(data)
    except ValueError:
        return None
    folder: Path | None = None
    if confined:
        try:
            folder = path.resolve().parent
        except (OSError, RuntimeError):
            return None
    refused: list[Path] = []
    libraries: list[tuple[Path, Signature]] = []
    materials: dict[str, tuple[tuple[float, ...], str | None]] = {}
    for library in parsed.libraries:
        place = _dependency(path, library, folder)
        if place is None:
            refused.append(path.parent / library)
            continue
        libraries.append((place, _signature(place)))
        text = _read_limited(place)
        if text is None:
            continue
        for name, color, texture in native.mesh3d_parse_mtl(text):
            materials.setdefault(name, (color, texture))
    colors: list[tuple[float, float, float, float]] = [MODEL_GRAY]
    textures: list[Path | None] = [None]
    for name in parsed.materials:
        color, texture = materials.get(name, (MODEL_GRAY, None))
        r, g, b, a = (float(c) for c in (*color, 1.0, 1.0, 1.0, 1.0)[:4])
        colors.append((r, g, b, a))
        image = _dependency(path, texture, folder) if texture else None
        if texture and image is None:
            refused.append(path.parent / texture)
        textures.append(image)
    out = np.empty((parsed.triangles * 3, native.MESH_STRIDE), dtype=np.float32)
    axes = (MODEL_SCALE, -MODEL_SCALE, -MODEL_SCALE if adjust else MODEL_SCALE)
    try:
        ranges = parsed.fill(colors, axes, out)
    except ValueError:
        return None
    parts = tuple(
        (texture, first, count)
        for texture, (first, count) in zip(textures, ranges, strict=True)
        if count > 0
    )
    return Model(
        vertices=out,
        parts=parts,
        libraries=tuple(libraries),
        refused=tuple(dict.fromkeys(refused)),
    )


class ModelStore:
    """読んだモデルを覚えておく OBJ か、読んだ MTL の書き換えた日時と大きさが変われば読み直す"""

    def __init__(self) -> None:
        self._models: OrderedDict[tuple[str, int, int, bool, bool], Model | None] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: Path, adjust: bool, *, confined: bool = False) -> Model | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (str(path), stat.st_mtime_ns, stat.st_size, adjust, confined)
        with self._lock:
            if key in self._models:
                cached = self._models[key]
                # MTL だけを書き換えても OBJ の日時は変わらない MTL の日時と大きさも見て、
                # 変わっていれば材質と頂点の色を読み直す（#654 の CodeRabbit）
                if cached is None or all(
                    _signature(place) == seen for place, seen in cached.libraries
                ):
                    self._models.move_to_end(key)
                    return cached
                del self._models[key]
        model = load_model(path, adjust, confined=confined)
        with self._lock:
            self._models[key] = model
            while len(self._models) > _MODEL_CACHE:
                self._models.popitem(last=False)
        return model
