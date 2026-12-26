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
import stat
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np

from sashimono import native
from sashimono.core.model import AnimatedValue, Clip, Effect, ParamValue
from sashimono.core.model_scope import ModelScope, scope_now
from sashimono.effects.sources import MODEL_KIND, PROP_SHAPES, PROPS_KIND
from sashimono.effects.space import CUBE, DEFORM, SHAPES, SPHERE

__all__ = [
    "MAX_MODEL_BYTES",
    "MODEL_SCALE",
    "Model",
    "ModelFiles",
    "ModelStore",
    "authorize_model_file",
    "load_model",
    "model_dependencies",
    "model_files",
    "props_vertices",
    "read_model_file",
    "rewritten_mtl",
    "rewritten_obj",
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

#: 開く物の役目 ``model`` は OBJ そのもの ``library`` は MTL ``texture`` は材質の絵
Purpose = Literal["model", "library", "texture"]


@dataclass(frozen=True, slots=True, eq=False)
class Model:
    """読んだモデル 頂点は形の座標（Y 下向き 画素） ``parts`` は材質ごとの
    （拡散の絵のファイル 無ければ ``None``, 始めの頂点, 頂点の数）
    """

    vertices: np.ndarray
    parts: tuple[tuple[Path | None, int, int], ...]
    #: 読んだ（読もうとした）MTL と、その時の更新時刻と大きさ 変われば読み直す（#654 の CodeRabbit）
    libraries: tuple[tuple[Path, Signature], ...] = ()
    #: 開くのを断った MTL と絵（:func:`authorize_model_file` が断った物）
    refused: tuple[Path, ...] = ()


def _signature(path: Path) -> Signature:
    try:
        found = path.stat()
    except OSError:
        return None
    return (found.st_mtime_ns, found.st_size)


def _read_limited(path: Path) -> bytes | None:
    """普通のファイルだけを、上限の大きさまで読む 上限を超える・読めない物は ``None``

    大きさを見てから丸ごと読むと、大きさを 0 と言う特別なファイル（``/dev/zero`` など）で
    読み終わらず、画面ごと止まってメモリを使い切る（#654 の CodeRabbit） 開いた物で普通の
    ファイルかを確かめ、読む量にも上限を掛ける
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as reader:
            data = reader.read(MAX_MODEL_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return data if len(data) <= MAX_MODEL_BYTES else None


def read_model_file(path: Path) -> bytes | None:
    """モデルのファイル（:func:`authorize_model_file` を通した場所）を読む 読み方は描く時と同じ"""
    return _read_limited(path)


def _under(resolved: Path, folder: os.stat_result) -> bool:
    """解いた ``resolved`` が、``folder``（OBJ のフォルダの身元）の下か

    場所の文字ではなく、上のフォルダを 1 つずつ開いて身元（装置と番号）で比べる 名前の大文字と
    小文字をそろえて比べると、大文字と小文字を区別するフォルダ（Windows のフォルダごとの設定）の
    中の ``Models`` と ``models`` を同じと見て、兄弟のフォルダの MTL を中と見誤る（#654 の
    CodeRabbit）
    """
    for parent in resolved.parents:
        try:
            if os.path.samestat(parent.stat(), folder):
                return True
        except (OSError, ValueError):
            return False
    return False


def authorize_model_file(
    path: Path,
    purpose: Purpose,
    *,
    folder: os.stat_result | None = None,
    scope: ModelScope | None = None,
) -> Path | None:
    """モデルのファイルを開いてよいなら、解いた場所 だめなら ``None``（開かない）

    モデルのファイルを開く所は、編集の側（外の AI が置く時の :func:`model_dependencies`）も
    描く側（:func:`load_model`）も、開く前に必ずここを通す 決まりを 1 か所にまとめておかないと、
    置く時の記録と描く時の断りが食い違う（#654 の CodeRabbit の講評）

    - MTL と絵（``library`` ``texture``）は、いつも OBJ のフォルダ（``folder`` その身元）の下の
      物だけ 外を指す OBJ を渡されても、アプリの権限で別の場所や共有のフォルダを開かない
      持ち出し用パッケージから開いた作品も、OBJ は展開した先の中なので、その下だけを開く
    - ``scope`` は外の AI が置いたモデルの時だけ渡す OBJ も依存も、外の AI に使わせてよい場所
      （:class:`~sashimono.core.model_scope.ModelScope`）の中の物だけ

    解いた場所を返すので、確かめた後に名前を差し替えられても、確かめていない別の場所は開かない
    """
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if purpose != "model" and (folder is None or not _under(resolved, folder)):
        return None
    if scope is not None and not scope.allows(resolved):
        return None
    return resolved


@dataclass(frozen=True, slots=True)
class _Walked:
    """OBJ を読み、開いてよい MTL と絵を決めた結果（:func:`_walk`）"""

    obj: Path
    parsed: Any
    #: MTL の書かれた名前と、開いてよければ解いた場所
    libraries: tuple[tuple[str, Path | None], ...]
    #: 材質の名前 -> （色, 絵の書かれた名前）
    materials: dict[str, tuple[tuple[float, ...], str | None]]
    #: 絵の書かれた名前 -> 開いてよければ解いた場所
    textures: dict[str, Path | None]
    refused: tuple[Path, ...]


def _walk(path: Path, scope: ModelScope | None) -> _Walked | None:
    """OBJ と、それが指す MTL と絵の名前を、:func:`authorize_model_file` を通して読む

    描く時（:func:`load_model`）も、外の AI が置く時（:func:`model_dependencies`）も、持ち出し用
    パッケージに収める時（:func:`model_files`）も、これ 1 つで決める
    """
    obj = authorize_model_file(path, "model", scope=scope)
    if obj is None:
        return None
    data = _read_limited(obj)
    if data is None:
        return None
    try:
        parsed = native.mesh3d_parse_obj(data)
        folder = obj.parent.stat()
    except (ValueError, OSError):
        return None
    refused: list[Path] = []
    libraries: list[tuple[str, Path | None]] = []
    materials: dict[str, tuple[tuple[float, ...], str | None]] = {}
    textures: dict[str, Path | None] = {}

    def allowed(name: str, purpose: Purpose) -> Path | None:
        place = authorize_model_file(obj.parent / name, purpose, folder=folder, scope=scope)
        if place is None:
            refused.append(obj.parent / name)
        return place

    for library in parsed.libraries:
        place = allowed(library, "library")
        libraries.append((library, place))
        text = _read_limited(place) if place is not None else None
        if text is None:
            continue
        for name, color, texture in native.mesh3d_parse_mtl(text):
            materials.setdefault(name, (color, texture))
    for _color_value, texture in materials.values():
        if texture and texture not in textures:
            textures[texture] = allowed(texture, "texture")
    return _Walked(
        obj=obj,
        parsed=parsed,
        libraries=tuple(libraries),
        materials=materials,
        textures=textures,
        refused=tuple(dict.fromkeys(refused)),
    )


def model_dependencies(path: Path, scope: ModelScope) -> tuple[Path, ...]:
    """外の AI が置いた OBJ ``path`` が指す MTL と絵のうち、描く時に断る物（開かない）

    外の AI がモデルを置いた時に結果へ添える（``unread_model_files``） 描く時と同じ
    :func:`authorize_model_file` で決めるので、置けたのに描くと欠ける食い違いが無い OBJ そのものが
    範囲の外なら何も開かず空（置く所が断る）
    """
    walked = _walk(path, scope)
    return walked.refused if walked is not None else ()


@dataclass(frozen=True, slots=True)
class ModelFiles:
    """持ち出し用パッケージに収めるモデルのファイル（:func:`model_files`）

    ``libraries`` と ``textures`` は書かれた名前と解いた場所 開いてよい物だけ
    """

    obj: Path
    libraries: tuple[tuple[str, Path], ...]
    textures: tuple[tuple[str, Path], ...]


def model_files(path: Path) -> ModelFiles | None:
    """OBJ ``path`` と、描く時に読む MTL と絵（持ち出し用パッケージに収める物）"""
    walked = _walk(path, None)
    if walked is None:
        return None
    return ModelFiles(
        obj=walked.obj,
        libraries=tuple((name, place) for name, place in walked.libraries if place is not None),
        textures=tuple((name, place) for name, place in walked.textures.items() if place),
    )


def _lines(data: bytes) -> list[bytes]:
    return data.splitlines()


def rewritten_obj(data: bytes, names: Mapping[str, str]) -> bytes:
    """OBJ の ``mtllib`` を ``names``（書かれた名前 -> 収めた名前）へ書き換えた物

    収めない MTL の行と注釈は落とす 元の PC の場所（利用者の名前が入る）を人へ渡す
    パッケージに残さない（素材の場所を名前だけにするのと同じ）
    """
    out: list[bytes] = []
    for line in _lines(data):
        body = line.split(b"#", 1)[0]
        words = body.split()
        if words and words[0] == b"mtllib":
            name = b" ".join(words[1:]).decode("utf-8", "replace")
            packed = names.get(name)
            if packed is not None:
                out.append(b"mtllib " + packed.encode("utf-8"))
            continue
        if body.strip():
            out.append(body.rstrip())
    return b"\n".join(out) + b"\n"


#: MTL の、ファイルを指す行の頭（描くのは map_Kd だけ ほかは場所を残さないよう落とす）
_MTL_FILES = (b"map_", b"bump", b"disp", b"decal", b"refl", b"norm")


def rewritten_mtl(data: bytes, names: Mapping[str, str]) -> bytes:
    """MTL の ``map_Kd`` を ``names`` へ書き換えた物 ほかのファイルを指す行と注釈は落とす

    ``map_Kd`` の最後の語がファイルの名前（読む側 ``mesh3d_parse_mtl`` と同じ） 選択肢は描く時に
    使わないので落とす
    """
    out: list[bytes] = []
    for line in _lines(data):
        body = line.split(b"#", 1)[0]
        words = body.split()
        if not words:
            continue
        if words[0] == b"map_Kd":
            packed = names.get(words[-1].decode("utf-8", "replace")) if len(words) > 1 else None
            if packed is not None:
                out.append(b"map_Kd " + packed.encode("utf-8"))
            continue
        if words[0].startswith(_MTL_FILES):
            continue
        out.append(body.rstrip())
    return b"\n".join(out) + b"\n"


def load_model(path: Path, adjust: bool, *, scope: ModelScope | None = None) -> Model | None:
    """OBJ（と隣の MTL）を読む 読めない・壊れている・大きすぎる・開いてよくない物は ``None``

    開いてよいかは :func:`authorize_model_file` で決める MTL と絵は OBJ のフォルダの下の物だけで、
    外の物は開かず、読めない時と同じく材質は灰色・絵は白にする ``scope`` は外の AI が置いた
    モデルの時だけ渡す（外の AI に使わせてよい場所の外の物も開かない）
    """
    walked = _walk(path, scope)
    if walked is None:
        return None
    parsed = walked.parsed
    colors: list[tuple[float, float, float, float]] = [MODEL_GRAY]
    textures: list[Path | None] = [None]
    for name in parsed.materials:
        color, texture = walked.materials.get(name, (MODEL_GRAY, None))
        r, g, b, a = (float(c) for c in (*color, 1.0, 1.0, 1.0, 1.0)[:4])
        colors.append((r, g, b, a))
        textures.append(walked.textures.get(texture) if texture else None)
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
    seen = dict.fromkeys(place for _name, place in walked.libraries if place is not None)
    return Model(
        vertices=out,
        parts=parts,
        libraries=tuple((place, _signature(place)) for place in seen),
        refused=walked.refused,
    )


class ModelStore:
    """読んだモデルを覚えておく OBJ か、読んだ MTL の書き換えた日時と大きさが変われば読み直す"""

    def __init__(self) -> None:
        self._models: OrderedDict[tuple[object, ...], Model | None] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: Path, adjust: bool, *, outside: bool = False) -> Model | None:
        """``outside`` は外の AI が置いたモデル（今の範囲 :func:`scope_now` で開く物を決める）"""
        try:
            found = path.stat()
        except (OSError, ValueError):
            return None
        scope = scope_now() if outside else None
        # 範囲も鍵に入れる 素材ライブラリの登録を変えたら、外の AI の物は決まりを当て直す
        key = (str(path), found.st_mtime_ns, found.st_size, adjust, scope)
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
        model = load_model(path, adjust, scope=scope)
        with self._lock:
            self._models[key] = model
            while len(self._models) > _MODEL_CACHE:
                self._models.popitem(last=False)
        return model
