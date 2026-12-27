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
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np

from sashimono import native
from sashimono.core.model import AnimatedValue, Clip, Effect, ParamValue
from sashimono.core.model_scope import ModelScope, inside, scope_now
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
    "model_file_fits",
    "model_files",
    "props_vertices",
    "read_model_texture",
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

#: 1 つの OBJ が読む MTL の数と、その中身の合わせた大きさの上限 越えた残りは読まずに断った物
#: として記録へ出す（描く時は材質が灰色） 外の AI が置く時は編集を決める前に画面の筋で依存を
#: 確かめるので、範囲の中の物でも数に限りが無いと編集画面を長く止める（#654 の CodeRabbit の
#: 講評） 普通の OBJ の MTL は 1〜数個なので 64 個は十分に多く、合わせた大きさは 1 つの上限と同じ
MAX_MODEL_LIBRARIES = 64
MAX_MODEL_LIBRARY_BYTES = MAX_MODEL_BYTES
#: 1 つのモデルが使う材質の絵の数と、持ち出し用パッケージに収める時に読む絵の合わせた大きさの
#: 上限 越えた残りは開かずに断った物として記録へ出す（描く時は白） 絵は描く時に 1 枚ずつ読むが、
#: 置く時の確かめは 1 枚ずつ開き、パッケージは読んだ中身を書き終えるまで持つ 材質ごとに 1 枚なら
#: 256 枚は十分に多く、合わせて 512 MiB あれば 4K の絵を数十枚収められる 描く時は 1 枚ずつ読むので
#: この上限を越えても描けるが、パッケージには入らない 持ち出しの大きさと書き出しの時間の釣り合い
#: で決めた数で、入らなかった絵は ``withheld_model_files`` で知らせる
MAX_MODEL_TEXTURES = 256
MAX_MODEL_TEXTURE_BYTES = 512 * 1024 * 1024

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
    #: 読んだ OBJ の実体のフォルダ 絵を描く直前に、この下かを確かめ直す
    #: （:func:`read_model_texture`）
    folder: Path | None = None
    #: 外の AI が置いたモデルの時に当てた範囲 絵を読む時も同じ範囲で確かめ直す
    scope: ModelScope | None = None
    #: 書き出しの写しから組んだモデルの絵（実体の場所 -> 中身 :func:`freeze_outside_models`）
    #: これがあれば絵をファイルから読まない
    frozen: Mapping[Path, bytes] | None = None
    #: 外の AI が置いたモデルを描くのに使う物の実体の場所（OBJ・読んだ MTL・絵）
    #: 同じプロセスの書き出しが、描いた後に許しが失われたかを見る（:func:`recording_model_reads`）
    reads: tuple[Path, ...] = ()


def _signature(path: Path) -> Signature:
    try:
        found = path.stat()
    except (OSError, ValueError):
        # 0 の文字を含む名前は ValueError になる 読めない物と同じく材質を灰色にする
        return None
    return (found.st_mtime_ns, found.st_size)


if sys.platform == "win32":

    def _windows_final(descriptor: int) -> Path | None:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        final = kernel32.GetFinalPathNameByHandleW
        final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        final.restype = wintypes.DWORD
        size = 32768
        buffer = ctypes.create_unicode_buffer(size)
        length = final(msvcrt.get_osfhandle(descriptor), buffer, size, 0)
        if length == 0 or length >= size:
            return None
        text = buffer.value
        # 長い名前の頭を、Path.resolve と同じ書き方へ戻す（比べる相手は resolve で解いた場所）
        if text.startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
        return Path(text)


def _final_path(descriptor: int) -> Path | None:
    """開いた記述子が指す実体の場所（OS が答える 名前を解き直さない） 分からなければ ``None``"""
    try:
        if sys.platform == "win32":
            return _windows_final(descriptor)
        if sys.platform == "darwin":
            import fcntl

            raw = fcntl.fcntl(descriptor, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024)
            return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        return Path(f"/proc/self/fd/{descriptor}").readlink()
    except (OSError, ValueError):
        return None


def authorize_model_file(
    path: Path,
    purpose: Purpose,
    *,
    folder: Path | None = None,
    scope: ModelScope | None = None,
) -> Path | None:
    """モデルのファイルを開いてよいなら、解いた場所 だめなら ``None``

    モデルのファイルを開く所は、編集の側（外の AI が置く時の :func:`model_dependencies`）も
    描く側（:func:`load_model` と :func:`read_model_texture`）も持ち出し用パッケージ
    （:func:`model_files`）も、ここと同じ決まり（:func:`_open_checked`）を通す 決まりを 1 か所に
    まとめておかないと、置く時の記録と描く時の断りと収める物が食い違う（#654 の CodeRabbit の講評）

    - MTL と絵（``library`` ``texture``）は、いつも ``folder``（読んだ OBJ の実体のフォルダ）の
      下の物だけ 外を指す OBJ を渡されても、アプリの権限で別の場所や共有のフォルダを開かない
      持ち出し用パッケージから開いた作品も、OBJ は展開した先の中なので、その下だけを開く
    - ``scope`` は外の AI が置いたモデルの時だけ渡す OBJ も依存も、外の AI に使わせてよい場所
      （:class:`~sashimono.core.model_scope.ModelScope`）の中の物だけ

    比べるのは区切りごとの名前で、大文字と小文字まで同じか（:func:`inside`） 解いた場所は
    ファイルシステムの本当の書き方なので、区別するフォルダの ``Models`` と ``models`` を同じと
    見ない ここは開く前の確かめで、開いた後にも実体の場所で確かめ直す（名前の差し替えに備える）
    """
    if purpose != "model" and (folder is None or not _written_inside(path, folder)):
        # 解く前に字句で断る 解くとリンクを辿るために名前の場所へ問い合わせるので、共有の
        # フォルダ（UNC）なら外の機械へつなぎ、Windows の認証を試みる（#654 の CodeRabbit）
        return None
    if scope is not None and not scope.written_allows(path):
        # 外の AI の物も、範囲の外と書き方で分かれば解かずに断る 範囲を取り消した後の共有の
        # フォルダへ問い合わせない（#654 の CodeRabbit の講評）
        return None
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if purpose != "model" and (folder is None or not inside(resolved, folder)):
        return None
    if scope is not None and not scope.allows(resolved):
        return None
    return resolved


def _written_inside(path: Path, folder: Path) -> bool:
    """``path`` が、書き方のままで ``folder`` の下か（解かない 0 の文字・``..``・別の根は外）

    MTL と絵の名前は OBJ の中身が決めるので、絶対の場所や共有のフォルダ（UNC）や ``..`` を
    書ける 解いてから比べると、比べる前に名前の場所へ問い合わせる 書き方で外と分かる物は
    ここで断り、残った物を解いて実体でも確かめる（:func:`authorize_model_file`）
    """
    if "\x00" in str(path):
        return False
    parts, root = path.parts, folder.parts
    if parts[: len(root)] != root:
        return False
    return ".." not in parts[len(root) :]


@dataclass(frozen=True, slots=True)
class _Opened:
    """:func:`_open_checked` の結果 ``refused`` は決まりで断った ``place`` は開いた実体の場所

    ``large`` は上限より大きいので中身を持たなかった ``spent`` は実際に読んだバイト数（大きすぎて
    捨てた分も数える 合わせた量の上限で読む量を抑えるため）
    """

    refused: bool = False
    place: Path | None = None
    data: bytes | None = None
    large: bool = False
    spent: int = 0


_MISSING = _Opened()
_REFUSED = _Opened(refused=True)


def _open_checked(
    path: Path,
    purpose: Purpose,
    *,
    folder: Path | None = None,
    scope: ModelScope | None = None,
    read: bool = True,
    limit: int | None = None,
) -> _Opened:
    """:func:`authorize_model_file` で確かめてから開き、開いた実体の場所でもう 1 度確かめて読む

    確かめた名前を後から開き直すと、その間に親のフォルダやファイルをリンクへ差し替えられた時、
    確かめていない範囲の外の実体を読む（#654 の CodeRabbit） 開いた記述子が指す実体の場所を
    OS に聞いて同じ決まりで確かめ、確かめた記述子のまま読む リンクそのものは断らず、
    行き先を確かめる（行き先が範囲の中なら読む）

    普通のファイルだけを、上限の大きさまで読む 大きさを見てから丸ごと読むと、大きさを 0 と言う
    特別なファイル（``/dev/zero`` や名前付きの管）で読み終わらず、画面ごと止まる ``limit`` は
    この 1 つに読んでよい大きさ（合わせた量の上限の残り） 開いた物の大きさが越えれば読まず、
    読んで越えれば捨てて ``large`` で返す 省けば 1 つの上限（:data:`MAX_MODEL_BYTES`）
    """
    if limit is None:
        limit = MAX_MODEL_BYTES
    first = authorize_model_file(path, purpose, folder=folder, scope=scope)
    if first is None:
        return _REFUSED
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(first, flags)
    except (OSError, ValueError):
        return _MISSING
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            return _MISSING
        place = _final_path(descriptor)
        if place is None:
            return _REFUSED
        if purpose != "model" and (folder is None or not inside(place, folder)):
            return _REFUSED
        if scope is not None and not scope.allows(place):
            return _REFUSED
        if not read:
            return _Opened(place=place)
        if status.st_size > limit:
            # 大きさで分かる物は読まない 読んでから捨てると、大きな物が続くだけで合わせた量の
            # 上限より多く読む（#654 の CodeRabbit）
            return _Opened(large=True)
        with os.fdopen(descriptor, "rb", closefd=False) as reader:
            data = reader.read(limit + 1)
    except OSError:
        return _MISSING
    finally:
        os.close(descriptor)
    if len(data) > limit:
        return _Opened(large=True, spent=len(data))
    return _Opened(place=place, data=data, spent=len(data))


@dataclass(frozen=True, slots=True)
class _Walked:
    """OBJ を読み、開いてよい MTL と絵を決めた結果（:func:`_walk`）"""

    obj: Path
    data: bytes
    parsed: Any
    #: MTL の書かれた名前と、開いてよければ実体の場所と中身
    libraries: tuple[tuple[str, Path | None, bytes | None], ...]
    #: 材質の名前 -> （色, 絵の書かれた名前）
    materials: dict[str, tuple[tuple[float, ...], str | None]]
    #: 絵の書かれた名前 -> 開いてよければ実体の場所 無い物は書かれた場所（後で現れたら読む）
    textures: dict[str, Path | None]
    refused: tuple[Path, ...]
    #: 開いてよいが今は無い MTL の場所 後で現れたら読み直す
    absent: tuple[Path, ...] = ()


#: 書き出しの写しが持つ解いた材質の合わせた数の上限（:func:`freeze_models`）
#: 解いた材質 1 つは名前・色・絵の名前を持つ Python の物で、数百バイトを使う MTL の合わせた
#: 上限（:data:`MAX_FROZEN_MODEL_BYTES`）は中身のバイトしか数えないので、短い ``newmtl`` の行を
#: 並べた MTL だと、本文の何十倍もの量を解いた材質として持ち続ける（#654 の CodeRabbit の講評）
#: 描く側の材質の数としては十分に多く、持つ量が数十 MB に収まる数にした 越える作品は
#: :class:`ModelFreezeError` で子を使わない同じプロセスの書き出しへ戻す（描く側は持ち続けない）
MAX_FROZEN_MATERIALS = 65536


@dataclass(slots=True)
class _Libraries:
    """書き出しの写しで読んだ MTL（:func:`freeze_models` が OBJ の間で使い回す）

    ``bodies`` は実体の場所ごとの中身と解いた材質 ``names`` は OBJ のフォルダから書いた名前
    （``フォルダ / 名前``）ごとの実体の場所 同じ書き出しの中で、2 つ目の OBJ を読む前に共有の
    MTL を消されても、1 つ目で持った本文を使い回す 使い回さないと、同じ MTL を使う OBJ の片方
    だけが材質を失い、書き出しの中でモデルの見た目が食い違う（#654 の CodeRabbit）
    ``materials`` は持った解いた材質の合わせた数（:data:`MAX_FROZEN_MATERIALS`）
    """

    bodies: dict[Path, tuple[bytes, list[tuple[str, tuple[float, ...], str | None]]]] = field(
        default_factory=dict
    )
    names: dict[Path, Path] = field(default_factory=dict)
    materials: int = 0

    def keep(
        self,
        written: Path,
        place: Path,
        data: bytes,
        entries: list[tuple[str, tuple[float, ...], str | None]],
    ) -> None:
        """読んだ MTL を覚える 解いた材質の合わせた数が上限を越えれば :class:`ModelFreezeError`"""
        self.materials += len(entries)
        if self.materials > MAX_FROZEN_MATERIALS:
            raise ModelFreezeError(place, MAX_FROZEN_MATERIALS)
        self.bodies[place] = (data, entries)
        self.names[written] = place


def _walk(
    path: Path, scope: ModelScope | None, libraries_read: _Libraries | None = None
) -> _Walked | None:
    """OBJ と、それが指す MTL と絵を、:func:`_open_checked` を通して読む

    描く時（:func:`load_model`）も、外の AI が置く時（:func:`model_dependencies`）も、持ち出し用
    パッケージに収める時（:func:`model_files`）も、これ 1 つで決める 絵も開いて実体の場所を
    確かめる（中は読まない） 置く時の記録と描く時の断りを同じにするため
    """
    opened = _open_checked(path, "model", scope=scope)
    if opened.place is None or opened.data is None:
        return None
    obj, data = opened.place, opened.data
    try:
        parsed = native.mesh3d_parse_obj(data)
    except ValueError:
        return None
    folder = obj.parent
    refused: list[Path] = []
    absent: list[Path] = []
    libraries: list[tuple[str, Path | None, bytes | None]] = []
    materials: dict[str, tuple[tuple[float, ...], str | None]] = {}
    textures: dict[str, Path | None] = {}

    def checked(name: str, purpose: Purpose, *, read: bool, limit: int | None = None) -> _Opened:
        found = _open_checked(
            folder / name, purpose, folder=folder, scope=scope, read=read, limit=limit
        )
        if found.refused:
            refused.append(folder / name)
        return found

    def library_of(
        name: str, allowed: int
    ) -> tuple[_Opened, list[tuple[str, tuple[float, ...], str | None]] | None]:
        """MTL を読んで材質を解く ``libraries_read`` があれば、同じ実体の場所の物は前に読んだ
        中身と解いた結果を使い回す（いくつもの OBJ が使う MTL を 1 度だけ読み、写しの中身と
        依存を同じ本文から決める）
        """
        written = folder / name
        if libraries_read is not None:
            peek = checked(name, "library", read=False)
            if peek.refused:
                # 今の決まりで断る物は、前に持った本文があっても使わない
                return peek, None
            # 今は無い（同じ書き出しの中で消された）物は、書いた名前から前に読んだ実体を引く
            place = peek.place or libraries_read.names.get(written)
            known = libraries_read.bodies.get(place) if place is not None else None
            if place is not None and known is not None:
                content, parsed_entries = known
                if len(content) > allowed:
                    return _Opened(place=place, large=True, spent=len(content)), None
                return _Opened(place=place, data=content, spent=len(content)), parsed_entries
            if peek.place is None:
                return peek, None
        found = checked(name, "library", read=True, limit=allowed)
        if found.data is None:
            return found, None
        entries = list(native.mesh3d_parse_mtl(found.data))
        if libraries_read is not None and found.place is not None:
            libraries_read.keep(written, found.place, found.data, entries)
        return found, entries

    read = 0
    for index, library in enumerate(parsed.libraries):
        left = MAX_MODEL_LIBRARY_BYTES - read
        if index >= MAX_MODEL_LIBRARIES or left <= 0:
            # 上限を越えた残りは開かない 断った物として出す 合わせた量で断った物は見張る（前の
            # MTL を縮めると読める 見張らないと、変えても前の読み込みのまま）
            refused.append(folder / library)
            libraries.append((library, None, None))
            # 見張るのは開いてよい名前だけ 確かめずに見張ると、描くたびに範囲の外の名前（共有の
            # フォルダなど）へ stat を打つ（#654 の CodeRabbit）
            if index < MAX_MODEL_LIBRARIES and authorize_model_file(
                folder / library, "library", folder=folder, scope=scope
            ):
                absent.append(folder / library)
            continue
        # 1 つの上限と、合わせた量の残りの小さい方まで読む 読み終えてから合わせた量を見ると、
        # 上限の手前で大きな物を読み、上限をまたいで持つ（#654 の CodeRabbit）
        allowed = min(MAX_MODEL_BYTES, left)
        found, parsed_library = library_of(library, allowed)
        read += found.spent
        if found.large and allowed < MAX_MODEL_BYTES:
            # 合わせた量の残りに収まらない 断った物として出す（1 つの上限を越えた物は前と同じく
            # 読めない物） 縮めれば読めるので見張る 見張らないと、その MTL だけを縮めても
            # 覚えたモデルが前の材質のまま返り、描く物とパッケージの中身が食い違う（#654 の
            # CodeRabbit）
            refused.append(folder / library)
            libraries.append((library, None, None))
            absent.append(folder / library)
            continue
        libraries.append((library, found.place, found.data))
        if found.data is None:
            if not found.refused:
                # 開いてよいが今は無い 後から置かれたら読み直すので場所を覚える
                absent.append(folder / library)
            continue
        for name, color, texture in parsed_library or ():
            materials.setdefault(name, (color, texture))
    # 数えるのは OBJ が使う材質の絵だけ MTL の定義を全部数えると、使わない材質の絵で上限を使い
    # 切り、使う材質の絵まで断る（#654 の CodeRabbit）
    for used in parsed.materials:
        _color_value, texture = materials.get(used, (MODEL_GRAY, None))
        if texture and texture not in textures:
            if len(textures) >= MAX_MODEL_TEXTURES:
                refused.append(folder / texture)
                textures[texture] = None
                continue
            found = checked(texture, "texture", read=False)
            # 今は無い絵も書かれた場所を残す 残さないと、後から絵を置いても描き直しで白のまま
            # 読む時は :func:`read_model_texture` がその都度確かめる（#654 の CodeRabbit）
            textures[texture] = found.place or (None if found.refused else folder / texture)
    return _Walked(
        obj=obj,
        data=data,
        parsed=parsed,
        libraries=tuple(libraries),
        materials=materials,
        textures=textures,
        refused=tuple(dict.fromkeys(refused)),
        absent=tuple(dict.fromkeys(absent)),
    )


def model_dependencies(path: Path, scope: ModelScope) -> tuple[Path, ...]:
    """外の AI が置いた OBJ ``path`` が指す MTL と絵のうち、描く時に断る物（開かない）

    外の AI がモデルを置いた時に結果へ添える（``unread_model_files``） 描く時と同じ
    :func:`_open_checked` で決めるので、置けたのに描くと欠ける食い違いが無い OBJ そのものが
    範囲の外なら何も開かず空（置く所が断る）
    """
    walked = _walk(path, scope)
    return walked.refused if walked is not None else ()


def read_model_texture(model: Model, path: Path) -> bytes | None:
    """モデルの材質の絵を読む 読む直前に、読んだ OBJ のフォルダと範囲で確かめ直す

    覚えておいたモデルの絵の場所は読んだ時に確かめた物 後でその場所をリンクへ差し替えられると、
    次に描き直す時に範囲の外の画像を読む（#654 の CodeRabbit） 読むたびに確かめ、だめなら
    ``None``（白で描く）
    """
    if model.frozen is not None:
        # 書き出しの写しから組んだモデルは、写しの絵だけを使う（:func:`freeze_outside_models`）
        return model.frozen.get(path)
    if model.folder is None:
        return None
    found = _open_checked(path, "texture", folder=model.folder, scope=model.scope)
    if model.scope is not None and found.place is not None and found.data is not None:
        # 外の AI のモデルは、実際に読んだ実体の場所も書き出しの見張りへ足す 読んだ時に覚えた
        # 場所だけを見ると、後で絵をほかの許した場所へのリンクに替えられた時、読んだ先の許しを
        # 取り消しても気付かず置く（#654 の CodeRabbit の講評） 本人の物は範囲で決めないので
        # 足さない（足すと外の AI の範囲の外として、本人の物を描いた書き出しを止める）
        _note_places((found.place,))
    return found.data


@dataclass(frozen=True, slots=True)
class ModelFiles:
    """持ち出し用パッケージに収めるモデルのファイル（:func:`model_files`）

    どれも確かめた記述子のまま読んだ中身を持つ（名前で開き直さない） ``libraries`` と
    ``textures`` は（書かれた名前, 実体の場所, 中身） 開いてよい物だけ ``refused`` は
    描く時に断るので収めない物
    """

    obj: Path
    data: bytes
    libraries: tuple[tuple[str, Path, bytes], ...]
    textures: tuple[tuple[str, Path, bytes], ...]
    refused: tuple[Path, ...]


def model_file_fits(path: Path, scope: ModelScope | None = None) -> bool:
    """OBJ ``path`` を :func:`model_files` が読みうるか（開いてよく、普通のファイルで、上限の
    大きさまで） 中は読まない

    持ち出し用パッケージが容量を見積もる前に、読めないと決まっている OBJ を外すため 外さずに
    見積もると、読まずに外す大きな OBJ の分まで空きを求め、書ける書き出しを断る（#654 の
    CodeRabbit） 読めるかの最後の決め手は :func:`model_files`（開いた実体で確かめ直す）
    """
    if authorize_model_file(path, "model", scope=scope) is None:
        return False
    try:
        status = path.stat()
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(status.st_mode) and status.st_size <= MAX_MODEL_BYTES


def model_files(path: Path, scope: ModelScope | None = None) -> ModelFiles | None:
    """OBJ ``path`` と、描く時に読む MTL と絵（持ち出し用パッケージに収める物）

    ``scope`` は外の AI が置いたモデルの時に渡す 描く時と同じ範囲で決めるので、描く時に断る
    MTL と絵はパッケージにも入らない（#654 の CodeRabbit の講評）
    """
    walked = _walk(path, scope)
    if walked is None:
        return None
    folder = walked.obj.parent
    refused = list(walked.refused)
    textures: list[tuple[str, Path, bytes]] = []
    read = 0
    for name, place in walked.textures.items():
        if place is None:
            continue
        left = MAX_MODEL_TEXTURE_BYTES - read
        if left <= 0:
            # 読んだ絵の合わせた大きさが上限に達した 残りは読まずに収めない物として出す
            refused.append(place)
            continue
        allowed = min(MAX_MODEL_BYTES, left)
        found = _open_checked(place, "texture", folder=folder, scope=scope, limit=allowed)
        # 大きすぎて捨てた分も数える 数えないと、断られる大きな絵が続くだけで上限より多く読む
        read += found.spent
        if found.large:
            refused.append(place)
            continue
        if found.refused:
            refused.append(place)
        elif found.place is not None and found.data is not None:
            textures.append((name, found.place, found.data))
    return ModelFiles(
        obj=walked.obj,
        data=walked.data,
        libraries=tuple(
            (name, place, data)
            for name, place, data in walked.libraries
            if place is not None and data is not None
        ),
        textures=tuple(textures),
        refused=tuple(dict.fromkeys(refused)),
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
    built = _assemble(walked.parsed, walked.materials, walked.textures, adjust)
    if built is None:
        return None
    out, parts = built
    seen = dict.fromkeys(place for _name, place, _data in walked.libraries if place is not None)
    used = (walked.obj, *seen, *(place for place in walked.textures.values() if place is not None))
    # 今は無い MTL も見張る 現れたら材質を読み直す
    seen.update(dict.fromkeys(walked.absent))
    return Model(
        vertices=out,
        parts=parts,
        libraries=tuple((place, _signature(place)) for place in seen),
        refused=walked.refused,
        folder=walked.obj.parent,
        scope=scope,
        reads=tuple(dict.fromkeys(used)) if scope is not None else (),
    )


def _assemble(
    parsed: Any,
    materials: Mapping[str, tuple[tuple[float, ...], str | None]],
    textures: Mapping[str, Path | None],
    adjust: bool,
) -> tuple[np.ndarray, tuple[tuple[Path | None, int, int], ...]] | None:
    """読んだ OBJ と材質から頂点と材質ごとの区切りを組む（ファイルは開かない）

    組めなければ ``None``
    """
    colors: list[tuple[float, float, float, float]] = [MODEL_GRAY]
    pictures: list[Path | None] = [None]
    for name in parsed.materials:
        color, texture = materials.get(name, (MODEL_GRAY, None))
        r, g, b, a = (float(c) for c in (*color, 1.0, 1.0, 1.0, 1.0)[:4])
        colors.append((r, g, b, a))
        pictures.append(textures.get(texture) if texture else None)
    out = np.empty((parsed.triangles * 3, native.MESH_STRIDE), dtype=np.float32)
    axes = (MODEL_SCALE, -MODEL_SCALE, -MODEL_SCALE if adjust else MODEL_SCALE)
    try:
        ranges = parsed.fill(colors, axes, out)
    except ValueError:
        return None
    parts = tuple(
        (texture, first, count)
        for texture, (first, count) in zip(pictures, ranges, strict=True)
        if count > 0
    )
    return out, parts


def model_from_files(files: ModelFiles, adjust: bool) -> Model | None:
    """読み終えた中身（:func:`model_files`）だけからモデルを組む ファイルは開かない

    書き出しの子が、始めた時に親が読んだ写しで描くため（:func:`freeze_outside_models`）
    """
    try:
        parsed = native.mesh3d_parse_obj(files.data)
    except ValueError:
        return None
    by_name = {name: data for name, _place, data in files.libraries}
    materials: dict[str, tuple[tuple[float, ...], str | None]] = {}
    for library in parsed.libraries:
        data = by_name.get(library)
        if data is None:
            continue
        for name, color, texture in native.mesh3d_parse_mtl(data):
            materials.setdefault(name, (color, texture))
    textures = {name: place for name, place, _data in files.textures}
    built = _assemble(parsed, materials, textures, adjust)
    if built is None:
        return None
    out, parts = built
    return Model(
        vertices=out,
        parts=parts,
        refused=files.refused,
        folder=files.obj.parent,
        frozen={place: data for _name, place, data in files.textures},
    )


#: 書き出しの子が描く外の AI のモデルの写し（欄の値 -> 始めた時に読んだ中身 読めなければ ``None``）
#: ``None`` は写しを使わない（画面と、子を使わない書き出し）
_frozen: Mapping[str, ModelFiles | None] | None = None
_frozen_lock = threading.Lock()


def freeze_outside_models(models: Mapping[str, ModelFiles | None] | None) -> None:
    """書き出しの子が描く外の AI のモデルを、親が始めた時に読んだ写しに固める ``None`` で外す

    子は書き出しの間、外の AI のモデルのファイルを開かない 始めた時の範囲で読み直すと、始めた
    後に MTL へ足された絵や、始めた時に無く後から現れた OBJ を、取り消した後の範囲でも開く
    親はその場所の許しを見張れない（#654 の CodeRabbit の講評） 台本の写しと同じく、始めた時の
    中身だけで描く 写しに無い物は描かない
    """
    global _frozen
    with _frozen_lock:
        _frozen = dict(models) if models is not None else None


def _frozen_now() -> Mapping[str, ModelFiles | None] | None:
    with _frozen_lock:
        return _frozen


def frozen_places(models: Sequence[tuple[str, ModelFiles | None]]) -> tuple[Path, ...]:
    """写した中身の実体の場所（OBJ と MTL と絵） 子が描く物は、この場所から始めた時に読んだ物だけ"""
    places: list[Path] = []
    for _value, files in models:
        if files is None:
            continue
        places.append(files.obj)
        places.extend(place for _name, place, _data in files.libraries)
        places.extend(place for _name, place, _data in files.textures)
    return tuple(dict.fromkeys(places))


#: 書き出しの子へ渡す外の AI のモデルの中身の合わせた上限（実体の場所ごとに 1 度だけ数える）
#: 親が持ち、子へ送る間にもう 1 つ写し、子も持つので、使う量はおよそこの 3 倍になる 1 つの上限
#: （:data:`MAX_MODEL_BYTES`）の 4 つ分にした 越える作品は、絵を落として続けると完成した動画だけ
#: 白い材質になるので、どれで越えたかを示して始める前に止める（#654 の CodeRabbit の講評）
MAX_FROZEN_MODEL_BYTES = 4 * MAX_MODEL_BYTES


class ModelFreezeError(Exception):
    """書き出しのモデルの写しが上限を越える ``place`` は越えた物 ``limit`` は越えた上限

    上限は合わせた量（:data:`MAX_FROZEN_MODEL_BYTES` バイト）か、解いた材質の合わせた数
    （:data:`MAX_FROZEN_MATERIALS`）
    """

    def __init__(self, place: Path, limit: int) -> None:
        super().__init__(str(place))
        self.place = place
        self.limit = limit


class ModelFreezeStoppedError(Exception):
    """書き出しのモデルの写しを読む途中で、呼ぶ側が止めた

    :func:`freeze_models` の ``should_stop`` が真を返した時
    """


def freeze_models(
    values: Sequence[str],
    scope: ModelScope,
    *,
    limit: int | None = None,
    should_stop: Callable[[tuple[Path, ...]], bool] | None = None,
) -> tuple[tuple[str, ModelFiles | None], ...]:
    """外の AI のモデルの欄の値 ``values`` を、範囲 ``scope`` で描く時と同じ決まりで読んだ写し
    （:func:`freeze_outside_models` へ渡す物） OBJ を読めない物は ``None``（子では描かない）

    依存の集まりと 1 つの上限は描く側（:func:`load_model` と :func:`read_model_texture`）と同じ
    持ち出し用パッケージの絵の合わせた上限（:data:`MAX_MODEL_TEXTURE_BYTES`）は当てない 当てると、
    プレビューで読める絵が書き出しでだけ白になる 同じ実体の場所の物は 1 度だけ読んで同じ中身を
    使い回す（いくつものモデルが同じ大きな絵を使う時に、何度も持たない） MTL は中身と解いた材質を
    実体の場所ごとに持ち、2 つ目の OBJ からはその本文から依存を決める 読み直すと、途中で MTL を
    書き換えられた時に、収める MTL の本文と、その本文に無い絵の依存が食い違う（#654 の
    CodeRabbit） 同じ OBJ も 1 度だけ読む 合わせた量が ``limit``（省けば
    :data:`MAX_FROZEN_MODEL_BYTES`）を越えれば :class:`ModelFreezeError`
    ``should_stop`` は OBJ ごとの境界で、それまでに持った物の実体の場所を渡して呼ぶ 真なら
    :class:`ModelFreezeStoppedError`（読んでいる間に範囲を取り消された時に、残りを読まずに止める）
    """
    if limit is None:
        limit = MAX_FROZEN_MODEL_BYTES
    held: dict[Path, bytes] = {}
    libraries_read = _Libraries()
    by_obj: dict[Path, ModelFiles] = {}
    spent = 0

    def keep(place: Path, data: bytes) -> bytes:
        nonlocal spent
        known = held.get(place)
        if known is not None:
            return known
        spent += len(data)
        if spent > limit:
            raise ModelFreezeError(place, limit)
        held[place] = data
        return data

    frozen: list[tuple[str, ModelFiles | None]] = []
    # 鍵は描く側が引く形（``Path`` を通した文字）にそろえる 書いてあるままの文字だと、区切りの
    # 向きなどが違う時に描く側が写しを見つけられず、描かない
    for key in dict.fromkeys(str(Path(value)) for value in values):
        if should_stop is not None and should_stop(tuple(held)):
            raise ModelFreezeStoppedError(key)
        peek = _open_checked(Path(key), "model", scope=scope, read=False)
        if peek.place is not None and peek.place in by_obj:
            frozen.append((key, by_obj[peek.place]))
            continue
        walked = _walk(Path(key), scope, libraries_read)
        if walked is None:
            frozen.append((key, None))
            continue
        if walked.obj in by_obj:
            frozen.append((key, by_obj[walked.obj]))
            continue
        folder = walked.obj.parent
        # 読んだ順（OBJ・MTL・絵）に数える 越えた時に示す物が、読んだ時の順と合う
        data = keep(walked.obj, walked.data)
        libraries = tuple(
            (name, place, keep(place, content))
            for name, place, content in walked.libraries
            if place is not None and content is not None
        )
        textures: list[tuple[str, Path, bytes]] = []
        for name, place in walked.textures.items():
            if place is None:
                continue
            known = held.get(place)
            if known is not None:
                textures.append((name, place, known))
                continue
            # 描く時に読むのと同じく、読む直前に OBJ のフォルダと範囲で確かめ直して読む
            found = _open_checked(place, "texture", folder=folder, scope=scope)
            if found.place is not None and found.data is not None:
                textures.append((name, found.place, keep(found.place, found.data)))
        files = ModelFiles(
            obj=walked.obj,
            data=data,
            libraries=libraries,
            textures=tuple(textures),
            refused=walked.refused,
        )
        by_obj[walked.obj] = files
        frozen.append((key, files))
    return tuple(frozen)


class ModelReads:
    """同じプロセスの書き出しが描くのに使った、外の AI が置いたモデルの物の実体の場所

    描く側（:class:`ModelStore`）が、書き出しのスレッドで外の AI のモデルを引くたびに足す
    書き出しが描き終えた後、置く前（画面の側が写す前も）に、このどれかの許しが失われたかを見る
    （#654 の CodeRabbit） 足すのと見るのが別のスレッドになりうるので錠で守る
    """

    def __init__(self) -> None:
        self._places: dict[Path, None] = {}
        self._lock = threading.Lock()

    def add(self, places: Sequence[Path]) -> None:
        with self._lock:
            self._places.update(dict.fromkeys(places))

    def places(self) -> tuple[Path, ...]:
        with self._lock:
            return tuple(self._places)


_recording = threading.local()


@contextmanager
def recording_model_reads(reads: ModelReads) -> Iterator[None]:
    """この中で、このスレッドの描く側が引いた外の AI のモデルの物を ``reads`` へ足す

    スレッドごとにする 書き出しは呼んだスレッドで描き、画面のプレビューは別のスレッドで描くので、
    プレビューが読んだ物を書き出しの見張りに混ぜない
    """
    before = getattr(_recording, "reads", None)
    _recording.reads = reads
    try:
        yield
    finally:
        _recording.reads = before


def _note_reads(model: Model | None) -> None:
    if model is not None and model.reads:
        _note_places(model.reads)


def _note_places(places: Sequence[Path]) -> None:
    """このスレッドが書き出しの見張りの中なら、読んだ実体の場所 ``places`` を足す"""
    reads: ModelReads | None = getattr(_recording, "reads", None)
    if reads is not None:
        reads.add(places)


class ModelStore:
    """読んだモデルを覚えておく OBJ か、読んだ MTL の書き換えた日時と大きさが変われば読み直す"""

    def __init__(self) -> None:
        self._models: OrderedDict[tuple[object, ...], Model | None] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: Path, adjust: bool, *, outside: bool = False) -> Model | None:
        """``outside`` は外の AI が置いたモデル（今の範囲 :func:`scope_now` で開く物を決める）"""
        if outside:
            frozen = _frozen_now()
            if frozen is not None:
                return self._frozen(path, adjust, frozen)
        scope = scope_now() if outside else None
        # 外の AI の物は、日時を見る前に今の範囲を当てる 先に stat を打つと、範囲を取り消した後の
        # 共有のフォルダへも問い合わせる（#654 の CodeRabbit の講評）
        if scope is not None and authorize_model_file(path, "model", scope=scope) is None:
            return None
        try:
            found = path.stat()
        except (OSError, ValueError):
            return None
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
                    _note_reads(cached)
                    return cached
                del self._models[key]
        model = load_model(path, adjust, scope=scope)
        self._keep(key, model)
        _note_reads(model)
        return model

    def _frozen(
        self, path: Path, adjust: bool, frozen: Mapping[str, ModelFiles | None]
    ) -> Model | None:
        """書き出しの写しから組む ファイルは開かず、見張らず、読み直さない 写しに無い物は描かない"""
        files = frozen.get(str(path))
        if files is None:
            return None
        key: tuple[object, ...] = ("写し", str(path), adjust, id(files))
        with self._lock:
            if key in self._models:
                self._models.move_to_end(key)
                return self._models[key]
        model = model_from_files(files, adjust)
        self._keep(key, model)
        return model

    def _keep(self, key: tuple[object, ...], model: Model | None) -> None:
        with self._lock:
            self._models[key] = model
            while len(self._models) > _MODEL_CACHE:
                self._models.popitem(last=False)
