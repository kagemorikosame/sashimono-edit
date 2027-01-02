"""OpenGL の下回り シェーダ、フレームバッファ、テクスチャ、全画面四角形

合成もエフェクトも同じ道具を使う ここに集めておかないと、エフェクトを足すたびに
似たような GL 呼び出しの塊が増えていく

どれも「GL コンテキストが current な状態で使う」という前提を共有する
生成・使用・解放をすべて同じコンテキスト上で行うこと
"""

from __future__ import annotations

import functools
import re
from collections.abc import Sequence

import numpy as np
from OpenGL import GL

from sashimono.core.identifiers import unused_name
from sashimono.engine.gl_format import SHADER_VERSION_LINE
from sashimono.engine.gpu.current import follow_qt_context

__all__ = [
    "IDENTITY",
    "MAPPED_VERTEX_SHADER",
    "VERTEX_SHADER",
    "Framebuffer",
    "Program",
    "ScreenQuad",
    "Texture",
    "mapped_fragment",
    "placed_fragment",
]

# GL を使う所はどれもここを読むので、最初の描画より前に 1 度だけ直る
follow_qt_context()

#: 単位行列 変換を使わない描画のための既定値
IDENTITY: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)

#: 全画面四角形を描く頂点シェーダ フラグメント側だけ差し替えれば、どのエフェクトも
#: 同じ形で書ける ``u_rect`` で描画先の矩形を、``u_flip`` で上下反転を指定する
VERTEX_SHADER = """
layout(location = 0) in vec2 a_position;
out vec2 v_uv;
// 描画先の矩形 クリップ空間 (-1..1) で left, bottom, right, top
uniform vec4 u_rect;
// 素材の上下反転 デコードした画像は左上が原点、GL は左下が原点
uniform bool u_flip;
// 追加の変換 回転や拡大を掛けるときに使う 既定は単位行列
uniform mat3 u_transform;
void main() {
    vec2 unit = a_position * 0.5 + 0.5;
    vec2 position = mix(u_rect.xy, u_rect.zw, unit);
    vec3 transformed = u_transform * vec3(position, 1.0);
    gl_Position = vec4(transformed.xy / transformed.z, 0.0, 1.0);
    v_uv = vec2(unit.x, u_flip ? 1.0 - unit.y : unit.y);
}
"""

#: 任意の四角形へ貼る頂点シェーダ 射影変換（ホモグラフィ）を頂点で掛け、
#: 同次座標の w をそのまま GL に渡す w を割ってから渡すと、テクスチャ座標が
#: 画面上で直線的に補間され、傾けた板の模様が遠近に合わずに歪む
#:
#: ``u_rect`` は元の絵が占める矩形（画素、左・下・右・上 上下は画像の向き）、
#: ``u_homography`` はその画素座標からクリップ空間（同次）への 3x3 行列
#: ``u_use_uv`` が真なら、四隅のテクスチャ座標で絵の一部だけを貼る ``obj.drawpoly`` の切り出しに
#: 使う 座標は ``u_uv_homography``（四角形の 0..1 から絵の 0..1 への射影変換 画像の上が 0）で
#: 同次のまま渡し、画素ごとに割る（:func:`mapped_fragment`） 四隅を線形に混ぜると、切り出す
#: 形が平行四辺形でないときに 2 つの三角形の継ぎ目で絵が折れる 本体の 砕け散る(シーンチェンジ)
#: の破片で、並べたままの絵の中身がずれて見えた（#593）
MAPPED_VERTEX_SHADER = """
layout(location = 0) in vec2 a_position;
out vec3 v_uvh;
uniform vec4 u_rect;
uniform mat3 u_homography;
uniform bool u_flip;
uniform bool u_use_uv;
uniform mat3 u_uv_homography;
void main() {
    vec2 unit = a_position * 0.5 + 0.5;
    vec2 position = mix(u_rect.xy, u_rect.zw, unit);
    vec3 projected = u_homography * vec3(position, 1.0);
    gl_Position = vec4(projected.xy, 0.0, projected.z);
    if (u_use_uv) {
        v_uvh = u_uv_homography * vec3(unit.x, 1.0 - unit.y, 1.0);
    } else {
        v_uvh = vec3(unit.x, u_flip ? 1.0 - unit.y : unit.y, 1.0);
    }
}
"""


def mapped_fragment(source: str) -> str:
    """平らな矩形の断片シェーダを、四角形へ貼る描画（:data:`MAPPED_VERTEX_SHADER`）向けにする

    頂点からは同次のテクスチャ座標が来るので、``main`` の頭で割って ``v_uv`` にする
    断片シェーダの本文は平らな矩形と同じ物を使い回す 写しを 2 つ持つと片方だけ直して食い違う
    """
    head = "in vec2 v_uv;"
    if head not in source or "void main() {" not in source:  # pragma: no cover - 書き間違いの守り
        raise ValueError("断片シェーダに v_uv の入力か main が無い")
    return source.replace(head, "in vec3 v_uvh;\nvec2 v_uv;", 1).replace(
        "void main() {", "void main() {\n    v_uv = v_uvh.xy / v_uvh.z;", 1
    )


def placed_fragment(source: str) -> str:
    """平らな矩形の断片シェーダを、読む座標を自分の画素の場所から求める形にする

    頂点から補間で届く ``v_uv`` の細かさを GLSL は約束していない macOS のソフトウェアの描き手は
    640 画素の矩形の端で 0.1 画素ずれ、面取りの縁の段や切る境が隣の画素へ移った（#678）
    ``gl_FragCoord`` はどの描き手でも画素の真ん中ちょうどなので、置き方の逆をここで掛ける
    行列は :meth:`Program.place` が入れる 入れずに描くと、全部の画素が絵の左下の隅を読む
    行列の名前は、本文が使っていない物にする 台本の資源（``Texture2D u_uv_of_pixel``）と同じ名前に
    なると、型の違う宣言が 2 つ並んで組めない
    """
    head = "in vec2 v_uv;"
    if head not in source:
        return source  # 絵のどこを塗るかを見ないシェーダ
    if "void main() {" not in source:
        raise ShaderError("断片シェーダの main の書き方が違い、読む座標を入れられない")
    name = unused_name("u_uv_of_pixel", source)
    return source.replace(head, f"uniform mat3 {name};\nvec2 v_uv;", 1).replace(
        "void main() {",
        f"void main() {{\n    v_uv = ({name} * vec3(gl_FragCoord.xy, 1.0)).xy;",
        1,
    )


#: :func:`placed_fragment` が足した行列の名前
_PLACED = re.compile(r"^uniform mat3 (u_uv_of_pixel(?:_\d+)?);\nvec2 v_uv;$", re.M)


@functools.lru_cache(maxsize=256)
def _uv_of_pixel(
    rect: tuple[float, ...],
    flip: bool,
    viewport: tuple[int, ...],
    transform: tuple[float, ...],
) -> tuple[float, ...]:
    """描く先の画素から矩形の中の 0..1 への行列（行優先） 頂点シェーダの置き方の逆

    倍精度で求める 単精度で逆行列を取ると、大きく広げた絵で読む所が画素の何割もずれる
    1 コマに 200 パスを掛ける台本もあり、どのパスも同じ置き方なので覚えておく
    """
    x, y, width, height = (float(v) for v in viewport)
    left, bottom, right, top = (float(v) for v in rect)
    if width <= 0 or height <= 0 or left == right or bottom == top:
        return IDENTITY  # 面積の無い矩形は 1 画素も塗らない
    clip = np.array(
        [
            [2.0 / width, 0.0, -2.0 * x / width - 1.0],
            [0.0, 2.0 / height, -2.0 * y / height - 1.0],
            [0.0, 0.0, 1.0],
        ]
    )
    unit = np.array(
        [
            [1.0 / (right - left), 0.0, -left / (right - left)],
            [0.0, 1.0 / (top - bottom), -bottom / (top - bottom)],
            [0.0, 0.0, 1.0],
        ]
    )
    if transform != IDENTITY:
        placed = np.asarray(transform, dtype=np.float64).reshape(3, 3)
        if abs(np.linalg.det(placed)) < 1e-300:
            return IDENTITY  # 線に潰れた矩形も同じ
        unit = unit @ np.linalg.inv(placed)
    matrix = unit @ clip
    if flip:
        matrix[1] = matrix[2] - matrix[1]
    return tuple(float(v) for v in matrix.reshape(-1))


_QUAD = np.array([-1.0, -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, 1.0], dtype=np.float32)

#: 描画先いっぱいに広げる矩形 エフェクトのように全面を塗るときに使う
FULL_RECT = (-1.0, -1.0, 1.0, 1.0)


class Program:
    """コンパイル済みのシェーダ

    渡す本文に ``#version`` は書かない 組むときに ``version_line`` を頭へ付ける 本体のシェーダは
    どの機械でも同じ物が通るよう既定のまま使い、変えるのは台本から移した本文だけ

    uniform の位置を初回に引いて覚える 描画のたびに ``glGetUniformLocation`` を
    呼ぶと、エフェクトを重ねたときに無視できない回数の問い合わせになる
    """

    def __init__(
        self,
        vertex_source: str,
        fragment_source: str,
        *,
        version_line: str = SHADER_VERSION_LINE,
    ) -> None:
        # 途中で失敗したら、それまでに取った物を消してから投げる 外から移したシェーダ
        # （obj.pixelshader #593）は通らない物が毎コマ組み直されるので、残すと積もる
        vertex = _compile(GL.GL_VERTEX_SHADER, vertex_source, version_line)
        try:
            fragment = _compile(GL.GL_FRAGMENT_SHADER, fragment_source, version_line)
        except BaseException:
            GL.glDeleteShader(vertex)
            raise

        self.handle = int(GL.glCreateProgram())
        try:
            GL.glAttachShader(self.handle, vertex)
            GL.glAttachShader(self.handle, fragment)
            GL.glLinkProgram(self.handle)
            if not GL.glGetProgramiv(self.handle, GL.GL_LINK_STATUS):
                log = _decode(GL.glGetProgramInfoLog(self.handle))
                raise ShaderError(f"シェーダのリンクに失敗: {log}")
        except BaseException:
            GL.glDeleteProgram(self.handle)
            self.handle = 0
            raise
        finally:
            GL.glDeleteShader(vertex)
            GL.glDeleteShader(fragment)
        placed = _PLACED.search(fragment_source)
        #: 読む座標を求める行列の名前 使わない本文では None 台本の資源が同じ名前の事があり、
        #: 名前だけで入れると、絵を貼る所へ行列を入れて GL の誤りになる
        self._uv_of_pixel = placed.group(1) if placed else None
        self._locations: dict[str, int] = {}
        #: 最後に入れた uniform の値 同じ値をもう 1 度入れる GL の呼び出しを省く（#593）
        #: エフェクトの 1 パスは 30 を越える uniform を入れ直し、ほとんどは前のパスと同じ値
        #: 本体の 図形で隠す(シーンチェンジ) は 1 コマに 200 パスを掛け、PyOpenGL が呼び出し
        #: ごとに誤りを確かめる分（glCheckError）だけで 1 コマ 30ms を越えていた uniform の値は
        #: プログラムごとに GL が持ち続けるので、このプログラムの値として覚えてよい
        self._values: dict[str, tuple[object, ...]] = {}

        # uniform の初期値は 0 なので、行列は単位行列に入れ直しておく
        # 入れ忘れると、変換を使わない描画が全部潰れて何も出なくなる
        self.use()
        self.set_mat3("u_transform", IDENTITY)

    def use(self) -> None:
        GL.glUseProgram(self.handle)

    def location(self, name: str) -> int:
        """uniform の位置 無い名前は -1 で、GL 側が黙って無視する"""
        cached = self._locations.get(name)
        if cached is None:
            cached = int(GL.glGetUniformLocation(self.handle, name))
            self._locations[name] = cached
        return cached

    def _changed(self, name: str, value: tuple[object, ...]) -> int:
        """入れる必要があれば uniform の位置、無ければ -1

        シェーダに無い名前（位置が -1）も入れない GL は黙って無視するが、PyOpenGL の
        呼び出しと誤りの確かめの手間は掛かる
        """
        location = self.location(name)
        if location < 0 or self._values.get(name) == value:
            return -1
        self._values[name] = value
        return location

    def set_float(self, name: str, value: float) -> None:
        number = float(value)
        location = self._changed(name, (number,))
        if location >= 0:
            GL.glUniform1f(location, number)

    def set_int(self, name: str, value: int) -> None:
        number = int(value)
        location = self._changed(name, (number,))
        if location >= 0:
            GL.glUniform1i(location, number)

    def set_bool(self, name: str, value: bool) -> None:
        self.set_int(name, 1 if value else 0)

    def set_vec2(self, name: str, values: Sequence[float]) -> None:
        numbers = tuple(float(v) for v in values[:2])
        location = self._changed(name, numbers)
        if location >= 0:
            GL.glUniform2f(location, *numbers)

    def set_ivec2(self, name: str, values: Sequence[int]) -> None:
        numbers = tuple(int(v) for v in values[:2])
        location = self._changed(name, numbers)
        if location >= 0:
            GL.glUniform2i(location, *numbers)

    def set_vec4(self, name: str, values: Sequence[float]) -> None:
        numbers = tuple(float(v) for v in values[:4])
        location = self._changed(name, numbers)
        if location >= 0:
            GL.glUniform4f(location, *numbers)

    def set_vec2_array(self, name: str, values: Sequence[tuple[float, float]]) -> None:
        """``vec2`` の配列を渡す ``name`` は配列の名前（``u_uv`` など）"""
        location = self.location(name)
        if location < 0:
            # 実装によっては配列の名前だけでは位置が引けず、先頭の要素名が要る
            location = self.location(f"{name}[0]")
        if location < 0:
            return
        flat = np.asarray(values, dtype=np.float32).reshape(-1)
        GL.glUniform2fv(location, len(values), flat)

    def set_vec4_array(self, name: str, values: Sequence[Sequence[float]]) -> None:
        """``vec4`` の配列を渡す 位置の引き方は :meth:`set_vec2_array` と同じ"""
        location = self._array_location(name)
        if location < 0 or not values:
            return
        flat = np.asarray(values, dtype=np.float32).reshape(-1)
        GL.glUniform4fv(location, len(values), flat)

    def set_float_array(self, name: str, values: Sequence[float]) -> None:
        """``float`` の配列を渡す 位置の引き方は :meth:`set_vec2_array` と同じ"""
        location = self._array_location(name)
        if location < 0 or not values:
            return
        GL.glUniform1fv(location, len(values), np.asarray(values, dtype=np.float32))

    def _array_location(self, name: str) -> int:
        location = self.location(name)
        if location < 0:
            # 実装によっては配列の名前だけでは位置が引けず、先頭の要素名が要る
            location = self.location(f"{name}[0]")
        return location

    def place(
        self,
        rect: Sequence[float],
        viewport: Sequence[int],
        *,
        flip: bool = False,
        transform: Sequence[float] = IDENTITY,
    ) -> None:
        """矩形の置き方を入れる 頂点の置き方と、断片が読む座標の求め方を 1 度に決める

        別々に入れると、片方だけ前の描画の置き方が残って絵がずれる
        ``viewport`` は ``glViewport`` へ渡した物（左・下・幅・高さ）
        """
        # 描く範囲の外は塗らないので、四角もそこで切る 読む座標は切る前の四角から求めるので
        # 絵は変わらない 画面よりずっと大きい四角（4000 画素の図形など）を、大きさしだいで
        # 丸ごと落とす描き手がある（#678）
        upright = tuple(transform) == IDENTITY
        self.set_vec4("u_rect", [min(max(v, -1.0), 1.0) for v in rect] if upright else rect)
        self.set_bool("u_flip", flip)
        self.set_mat3("u_transform", transform)
        if self._uv_of_pixel is not None:
            placing = _uv_of_pixel(tuple(rect), flip, tuple(viewport), tuple(transform))
            self.set_mat3(self._uv_of_pixel, placing)

    def set_mat3(self, name: str, values: Sequence[float]) -> None:
        """3x3 行列を渡す 並びは行優先で 9 個"""
        location = self.location(name)
        if location < 0:
            return
        numbers = tuple(float(v) for v in values)
        if self._values.get(name) == numbers:
            return
        self._values[name] = numbers
        matrix = np.asarray(values, dtype=np.float32).reshape(3, 3)
        # GL は列優先で読むので転置して渡す
        GL.glUniformMatrix3fv(location, 1, GL.GL_TRUE, matrix)

    def bind_texture(self, name: str, handle: int, unit: int = 0) -> None:
        GL.glActiveTexture(GL.GL_TEXTURE0 + unit)
        GL.glBindTexture(GL.GL_TEXTURE_2D, handle)
        self.set_int(name, unit)

    def release(self) -> None:
        if self.handle:
            GL.glDeleteProgram(self.handle)
            self.handle = 0


class ShaderError(RuntimeError):
    """シェーダをコンパイルまたはリンクできない"""


class ScreenQuad:
    """全画面四角形 すべての描画がこれ 1 つを使い回す"""

    def __init__(self) -> None:
        self._vao = int(GL.glGenVertexArrays(1))
        self._vbo = int(GL.glGenBuffers(1))
        GL.glBindVertexArray(self._vao)
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self._vbo)
        GL.glBufferData(GL.GL_ARRAY_BUFFER, _QUAD.nbytes, _QUAD, GL.GL_STATIC_DRAW)
        GL.glEnableVertexAttribArray(0)
        GL.glVertexAttribPointer(0, 2, GL.GL_FLOAT, GL.GL_FALSE, 0, None)
        GL.glBindVertexArray(0)

    def draw(self) -> None:
        GL.glBindVertexArray(self._vao)
        GL.glDrawArrays(GL.GL_TRIANGLE_STRIP, 0, 4)
        GL.glBindVertexArray(0)

    def draw_instanced(self, count: int) -> None:
        """同じ四角を ``count`` 枚描く 頂点シェーダが ``gl_InstanceID`` で置き場所を決める

        欠片ごとに描く呼び出しを分けると、4 画素の欠片で 1080p を割ったときに 13 万回になる
        """
        if count <= 0:
            return
        GL.glBindVertexArray(self._vao)
        GL.glDrawArraysInstanced(GL.GL_TRIANGLE_STRIP, 0, 4, count)
        GL.glBindVertexArray(0)

    def release(self) -> None:
        if self._vao:
            GL.glDeleteVertexArrays(1, [self._vao])
            GL.glDeleteBuffers(1, [self._vbo])
            self._vao = 0
            self._vbo = 0


class Texture:
    """GPU 上の 1 枚の画像

    ``srgb`` が真なら ``GL_SRGB8_ALPHA8`` で作る 素材は sRGB で符号化されて
    いるので、シェーダから読んだ時点でリニアに戻っていてほしい エフェクトの
    途中結果はすでにリニアなので、そちらは偽にする
    """

    def __init__(self, width: int, height: int, *, srgb: bool = True) -> None:
        self.width = max(1, width)
        self.height = max(1, height)
        self._internal_format = GL.GL_SRGB8_ALPHA8 if srgb else GL.GL_RGBA8
        self.handle = int(GL.glGenTextures(1))

        GL.glBindTexture(GL.GL_TEXTURE_2D, self.handle)
        _set_sampling()
        GL.glTexImage2D(
            GL.GL_TEXTURE_2D,
            0,
            self._internal_format,
            self.width,
            self.height,
            0,
            GL.GL_RGBA,
            GL.GL_UNSIGNED_BYTE,
            None,
        )
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)

    @classmethod
    def from_array(cls, image: np.ndarray, *, srgb: bool = True) -> Texture:
        """``(高さ, 幅, 4)`` の uint8 配列からテクスチャを作る"""
        height, width = image.shape[:2]
        texture = cls(width, height, srgb=srgb)
        texture.upload(image)
        return texture

    def upload(self, image: np.ndarray) -> None:
        """画素を書き込む 大きさが違えば作り直す"""
        if image.ndim != 3 or image.shape[2] != 4 or image.dtype != np.uint8:
            raise ValueError(f"RGBA uint8 の配列が必要: shape={image.shape}, dtype={image.dtype}")

        height, width = image.shape[:2]
        data = np.ascontiguousarray(image)
        GL.glBindTexture(GL.GL_TEXTURE_2D, self.handle)
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)
        if (width, height) != (self.width, self.height):
            GL.glTexImage2D(
                GL.GL_TEXTURE_2D,
                0,
                self._internal_format,
                width,
                height,
                0,
                GL.GL_RGBA,
                GL.GL_UNSIGNED_BYTE,
                data,
            )
            self.width, self.height = width, height
        else:
            GL.glTexSubImage2D(
                GL.GL_TEXTURE_2D,
                0,
                0,
                0,
                width,
                height,
                GL.GL_RGBA,
                GL.GL_UNSIGNED_BYTE,
                data,
            )
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)

    def release(self) -> None:
        if self.handle:
            GL.glDeleteTextures([self.handle])
            self.handle = 0


class Framebuffer:
    """描画先 カラーテクスチャ 1 枚を持つ

    既定は ``RGBA16F`` エフェクトを重ねるとリニア値が 0..1 に収まらないことが
    あり（グローの加算など）、8bit だとそこで潰れて後段のエフェクトに渡らない
    """

    def __init__(self, width: int, height: int, *, internal_format: int = GL.GL_RGBA16F) -> None:
        self.width = max(1, width)
        self.height = max(1, height)
        self._internal_format = internal_format
        self.color = 0
        self.handle = 0
        self._create()

    def _create(self) -> None:
        """作れなかったら、途中まで取った GL 資源を返してから投げ直す

        返さずに投げると、掴んだまま誰からも辿れないテクスチャが残る
        メモリが足りなくて失敗したときに、そのぶんまで食い潰す
        """
        try:
            self._build()
        except Exception:
            self.release()
            raise

    def _build(self) -> None:
        self.color = int(GL.glGenTextures(1))
        GL.glBindTexture(GL.GL_TEXTURE_2D, self.color)
        _set_sampling()
        GL.glTexImage2D(
            GL.GL_TEXTURE_2D,
            0,
            self._internal_format,
            self.width,
            self.height,
            0,
            GL.GL_RGBA,
            GL.GL_FLOAT if self._internal_format == GL.GL_RGBA16F else GL.GL_UNSIGNED_BYTE,
            None,
        )

        self.handle = int(GL.glGenFramebuffers(1))
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self.handle)
        GL.glFramebufferTexture2D(
            GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT0, GL.GL_TEXTURE_2D, self.color, 0
        )
        status = GL.glCheckFramebufferStatus(GL.GL_FRAMEBUFFER)
        if status != GL.GL_FRAMEBUFFER_COMPLETE:
            raise ShaderError(f"フレームバッファを構成できない: 0x{status:x}")
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def resize(self, width: int, height: int) -> None:
        # 同じ大きさでも、作り直しに失敗して資源が無い（``handle`` が 0）なら作り直す 大きさだけで
        # 省くと、失敗した後に同じ大きさで頼まれるたびに、作れていない物を使い回して黙って描かない
        # （仕上げの写しとブルームの置き場 #653 の CodeRabbit）
        if (max(1, width), max(1, height)) == (self.width, self.height) and self.handle:
            return
        self.release()
        self.width, self.height = max(1, width), max(1, height)
        self._create()

    @property
    def viewport(self) -> tuple[int, int, int, int]:
        """:meth:`bind` が当てる描く範囲"""
        return (0, 0, self.width, self.height)

    def bind(self, *, clear: tuple[float, float, float, float] | None = None) -> None:
        """描画先にする ``clear`` を渡すとその色で塗り潰す"""
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self.handle)
        GL.glViewport(*self.viewport)
        if clear is not None:
            GL.glClearColor(*clear)
            GL.glClear(GL.GL_COLOR_BUFFER_BIT)

    def release(self) -> None:
        if self.handle:
            GL.glDeleteFramebuffers(1, [self.handle])
            self.handle = 0
        if self.color:
            GL.glDeleteTextures([self.color])
            self.color = 0


def _set_sampling() -> None:
    """拡大縮小は線形、端は繰り返さずに引き伸ばす

    端を繰り返すと、ぼかしの際に反対側の色が回り込む
    """
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)


def _compile(kind: int, source: str, version_line: str = SHADER_VERSION_LINE) -> int:
    if "#version" in source:
        # 頭に付ける行と 2 つ並ぶと、GL は 2 つ目を誤りとして断る 描き手ごとに違う文の誤りを
        # 読ませるより、ここで何が悪いかを言う
        raise ShaderError("シェーダの本文に #version を書かない 版は gl_format の 1 か所で決める")
    source = f"{version_line}\n{source}"
    shader = int(GL.glCreateShader(kind))
    GL.glShaderSource(shader, source)
    GL.glCompileShader(shader)
    if not GL.glGetShaderiv(shader, GL.GL_COMPILE_STATUS):
        log = _decode(GL.glGetShaderInfoLog(shader))
        # 通らなかったシェーダも GL の名前を持つ 消さずに投げると残る
        GL.glDeleteShader(shader)
        raise ShaderError(f"シェーダのコンパイルに失敗: {log}\n{_numbered(source)}")
    return shader


def _numbered(source: str) -> str:
    """エラー箇所を探せるよう、行番号を付けて返す"""
    return "\n".join(f"{index:3d}| {line}" for index, line in enumerate(source.splitlines(), 1))


def _decode(log: bytes | str) -> str:
    return log.decode("utf-8", "replace") if isinstance(log, bytes) else str(log)
