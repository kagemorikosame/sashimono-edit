"""YUV と RGB の間の色の行列と、ファイルに付ける色のタグ

色の範囲は SDR の sRGB / Rec.709 と決めてある（#32） 合成は sRGB の値のまま行うので、
ここで扱うのは YUV との出入り口だけ

- 読むとき: 素材のタグに従う タグが無ければ大きさから当てる（HD は BT.709、SD は BT.601）
- 書くとき: 必ず BT.709 の行列・limited の範囲で変換し、同じ値をタグとして付ける

swscale は何も言わないと BT.601 で変換する 行列を指定しないまま HD を書き出すと、
赤が明るく緑が暗くずれ、タグも無いので再生側は推測で読む（#61）
"""

from __future__ import annotations

import threading
from collections import OrderedDict

import av
import av.video.frame
import av.video.stream
import numpy as np
from av.video.reformatter import (
    ColorPrimaries,
    ColorRange,
    Colorspace,
    ColorTrc,
    VideoReformatter,
)

__all__ = [
    "VideoReformatter",
    "bt709_planes",
    "color_tags",
    "reformatted",
    "source_matrix",
    "tag_bt709",
    "tag_frame_bt709",
    "to_bt709",
    "to_rgb_array",
]

#: AVColorSpace の「指定なし」と「予約」 PyAV は列挙型を出していないので値で持つ
#: どちらも行列が分からないという意味で、大きさから当てるしかない
_AVCOL_SPC_UNSPECIFIED = 2
_AVCOL_SPC_RESERVED = 3
_UNKNOWN_MATRICES = frozenset({_AVCOL_SPC_UNSPECIFIED, _AVCOL_SPC_RESERVED})

#: AVColorSpace の BT.709 コーデックの設定へ入れる値 :class:`Colorspace` は swscale 側の
#: 番号で、たまたま同じ 1 だが意味が違うので混ぜない
_AVCOL_SPC_BT709 = 1


def _has_matrix(pixel_format: av.VideoFormat) -> bool:
    """行列が意味を持つ書式か RGB・グレー・パレットには行列が無い

    RGB の素材（PNG など）にまで行列を指定すると、swscale が要らない変換を挟もうとする
    """
    return not pixel_format.is_rgb and len(pixel_format.components) >= 3


def source_matrix(frame: av.video.frame.VideoFrame) -> Colorspace | None:
    """素材のフレームを RGB に戻すときの行列 タグに任せてよいなら ``None``

    タグの無い素材は、mpv などの再生ソフトと同じく大きさで当てる 幅 1280 以上か
    高さ 577 以上なら HD とみなして BT.709、それより小さければ SD の BT.601
    当てずに swscale の既定へ任せると、タグの無い HD の素材がすべて BT.601 で読まれ、
    赤がくすみ緑が黄色へ寄る
    """
    if not _has_matrix(frame.format) or frame.colorspace not in _UNKNOWN_MATRICES:
        return None
    if frame.width >= 1280 or frame.height > 576:
        return Colorspace.ITU709
    return Colorspace.ITU601


#: 1 つのスレッドが持っておく変換の表の数 1 枚を読む間に使う組は、全体と右の端の切れ端の 2 つ
#: 素材を何本か重ねると大きさの違う組が交互に来るので、少し余らせる 表は組ごとに swscale の
#: スレッドも抱えるので、限り無くは持たない
_KEPT_TABLES = 6


class _Tables(threading.local):
    """スレッドごとの変換の表 表は 2 つのスレッドから同時に使えないので分ける"""

    def __init__(self) -> None:
        self.kept: OrderedDict[tuple[object, ...], VideoReformatter] = OrderedDict()


_tables = _Tables()


def reformatted(
    frame: av.video.frame.VideoFrame,
    *,
    width: int | None = None,
    height: int | None = None,
    pixel_format: str,
    src_colorspace: Colorspace | None = None,
    dst_colorspace: Colorspace | None = None,
    dst_color_range: ColorRange | None = None,
) -> av.video.frame.VideoFrame:
    """``frame.reformat`` と同じ絵を、変換の表をフレームをまたいで使い回して作る

    ``frame.reformat`` と ``frame.to_ndarray(format=...)`` は、配る版の PyAV 18.1.0 では
    フレームごとに swscale の表とスレッドを作り直す 1920x1080 の録画を 540p へ縮めるのに
    1 枚 2.9 ms 掛かり、使い回すと 0.17 ms 64 分の録画の控えが 22 分待ちになっていた
    （2027-01-02 本人の録画で測った PyAV 19 は中で使い回すので、手元の開発用では見えない）
    動画のコマを続けて変換する所は、フレームのメソッドではなくここを通す
    """
    key = (frame.width, frame.height, frame.format.name, width, height, pixel_format)
    kept = _tables.kept
    table = kept.pop(key, None) or VideoReformatter()
    kept[key] = table
    while len(kept) > _KEPT_TABLES:
        kept.popitem(last=False)
    return table.reformat(
        frame,
        width=width,
        height=height,
        format=pixel_format,
        src_colorspace=src_colorspace,
        dst_colorspace=dst_colorspace,
        dst_color_range=dst_color_range,
    )


def _reformat(
    frame: av.video.frame.VideoFrame,
    reformatter: VideoReformatter | None,
    *,
    width: int | None = None,
    height: int | None = None,
    pixel_format: str,
    src_colorspace: Colorspace | None = None,
    dst_colorspace: Colorspace | None = None,
    dst_color_range: ColorRange | None = None,
) -> av.video.frame.VideoFrame:
    """``reformatter`` があればそれで、無ければスレッドごとの表（:func:`reformatted`）で変換する

    受ける項目はここで使う 6 つに絞る ``**options`` で素通しにすると、
    PyAV の引数が変わっても型検査に掛からない
    """
    if reformatter is None:
        return reformatted(
            frame,
            width=width,
            height=height,
            pixel_format=pixel_format,
            src_colorspace=src_colorspace,
            dst_colorspace=dst_colorspace,
            dst_color_range=dst_color_range,
        )
    return reformatter.reformat(
        frame,
        width=width,
        height=height,
        format=pixel_format,
        src_colorspace=src_colorspace,
        dst_colorspace=dst_colorspace,
        dst_color_range=dst_color_range,
    )


#: 端を直す書式 素材を読む所が頼むのは RGBA だけなので、確かめたのも RGBA だけ
_MENDED = frozenset({"rgba"})
#: swscale の速い道が 1 度に書く幅 書かれないのは、これで割り切れない右の端の分まで
_EDGE = 16


def to_rgb_array(frame: av.video.frame.VideoFrame, pixel_format: str) -> np.ndarray:
    """素材のフレームを RGB 系の配列へ 行列は :func:`source_matrix` で決める

    幅が 16 で割り切れない YUV 420・422 の素材を RGBA へ直すと、swscale（libswscale 10.1
    PyAV 19）は右の端の数画素を書かずに返すことがある（手元で幅 180・1170・1284・1366・2340
    など YUV 444 と RGB24 への変換では起きない） 書かれない所は前に使ったメモリのままなので、
    ごみの色の帯になる時と黒い帯になる時がある 縦撮りの素材ではその帯が回した後の上か下に
    出て、顔の検出が帯を拾った（#407 tests/engine 全体を並べたときだけ落ちた試験の原因）
    割り切れないときは、右の端の幅 16 の切れ端（割り切れるので書き漏らさない）を同じ行列で
    直し、割り切れない分の列だけを写す 全体を別の道でもう 1 度直すと、幅 1366 の素材の再生で
    1 枚ごとの変換が倍になる
    """
    matrix = source_matrix(frame)
    image = _reformat(frame, None, pixel_format=pixel_format, src_colorspace=matrix).to_ndarray()
    rest = frame.width % _EDGE
    if pixel_format not in _MENDED or rest == 0 or frame.width < _EDGE:
        return image
    if not frame.format.name.startswith("yuv") or frame.width % 2:
        return image
    piece = _right_strip(frame)
    if piece is None:
        return image
    strip = _reformat(piece, None, pixel_format=pixel_format, src_colorspace=matrix).to_ndarray()
    mended = np.array(image, copy=True)
    mended[:, -rest:] = strip[:, -rest:]
    return mended


def _right_strip(frame: av.video.frame.VideoFrame) -> av.video.frame.VideoFrame | None:
    """平面ごとに持つ YUV のフレームの、右の端の幅 :data:`_EDGE` の切れ端 作れなければ ``None``

    頭の列は偶数にする（色差を横に半分に縮めた書式で、色差の 1 列が輝度の 2 列に当たる）
    """
    start = frame.width - _EDGE
    size = _sample_bytes(frame)
    piece = av.video.frame.VideoFrame(_EDGE, frame.height, frame.format.name)
    piece.colorspace = frame.colorspace
    piece.color_range = frame.color_range
    for source, target in zip(frame.planes, piece.planes, strict=True):
        if source.width <= 0 or frame.width % source.width:
            return None
        step = frame.width // source.width
        first = start // step * size
        span = target.width * size
        rows = np.frombuffer(source, np.uint8).reshape(source.height, source.line_size)
        out = np.zeros((target.height, target.line_size), np.uint8)
        out[:, :span] = rows[: target.height, first : first + span]
        target.update(out.tobytes())
    return piece


def _sample_bytes(frame: av.video.frame.VideoFrame) -> int:
    """平面の 1 つの値のバイト数（8 bit までは 1、それより深い色は 2）"""
    return 2 if max(component.bits for component in frame.format.components) > 8 else 1


def to_bt709(
    frame: av.video.frame.VideoFrame,
    pixel_format: str,
    *,
    width: int | None = None,
    height: int | None = None,
    reformatter: VideoReformatter | None = None,
) -> av.video.frame.VideoFrame:
    """BT.709 / limited の YUV へ変換し、そのタグを付けたフレームを返す

    ``width`` / ``height`` を渡すと、縮めるのと行列の変換を 1 回で済ませる
    RGB の書式を頼まれたら行列もタグも関係ないので、書式だけ変える

    ``reformatter`` を渡すと、swscale の変換表をフレームをまたいで使い回す
    渡さなければスレッドごとの表（:func:`reformatted`）を使う 毎フレーム作り直すと
    1920x1080 で 1 枚 10ms ほどで、使い回すと 1ms を切る
    （書き出しの色変換 15.6ms のうち 10ms 近くがこれだった） 出る画素は同じ
    """
    if not _has_matrix(av.VideoFormat(pixel_format)):
        return _reformat(frame, reformatter, width=width, height=height, pixel_format=pixel_format)
    converted = _reformat(
        frame,
        reformatter,
        width=width,
        height=height,
        pixel_format=pixel_format,
        src_colorspace=source_matrix(frame),
        dst_colorspace=Colorspace.ITU709,
        dst_color_range=ColorRange.MPEG,
    )
    # 色域と転送特性は値を変えずにタグだけ付ける reformat の dst_color_trc などに
    # 渡すと swscale が曲線の変換を試み、未対応の組み合わせでは失敗する
    tag_frame_bt709(converted)
    return converted


def tag_frame_bt709(frame: av.video.frame.VideoFrame) -> None:
    """BT.709 / limited で変換済みの YUV のフレームに、そのタグを付ける

    :func:`to_bt709` の出すフレームと同じタグにする GPU で変換したフレーム（#372）は
    タグが空のまま届くので、付けないと 2 つの道でエンコーダへ渡るフレームが食い違い、
    エンコーダの側で行列を当て直す変換が挟まりうる
    """
    frame.colorspace = Colorspace.ITU709
    frame.color_range = ColorRange.MPEG
    frame.color_primaries = ColorPrimaries.BT709
    frame.color_trc = ColorTrc.BT709


def bt709_planes(image: np.ndarray, pixel_format: str) -> np.ndarray:
    """RGBA の ``(高さ, 幅, 4)`` uint8 を、書き出しと同じ CPU の変換で YUV の面の配列へ

    GPU の変換（#372）を確かめる物差し 形は PyAV の ``to_ndarray`` が返すもの
    （yuv420p と nv12 なら ``(高さ x 1.5, 幅)``）
    """
    frame = av.video.frame.VideoFrame.from_ndarray(image, format="rgba")
    return to_bt709(frame, pixel_format).to_ndarray()


def color_tags(stream: av.video.stream.VideoStream) -> tuple[str, str]:
    """素材の映像の伝達特性と原色の印 FFmpeg の名前（``smpte2084`` ``bt2020`` など）

    印が無い（指定なし）・PyAV が知らない番号のときは空 HDR の素材を見分けて知らせる
    ために読む（:attr:`~sashimono.core.model.VideoStreamInfo.color_outside_sdr`）
    名前は FFmpeg（ffprobe）と同じ綴りにする 列挙型の名前の ``_`` を ``-`` に替えれば揃う
    """
    context = stream.codec_context
    return _tag_name(ColorTrc, context.color_trc), _tag_name(
        ColorPrimaries, context.color_primaries
    )


def _tag_name(kind: type[ColorTrc] | type[ColorPrimaries], value: object) -> str:
    try:
        tag = kind(int(value))  # type: ignore[call-overload]  # PyAV の型は int を返すと書いていない
    except (TypeError, ValueError):
        return ""
    if tag.name == "UNSPECIFIED":
        return ""
    return tag.name.lower().replace("_", "-")


def tag_bt709(stream: av.video.stream.VideoStream) -> None:
    """書き出すストリームに BT.709 / limited の色のタグを付ける

    タグはフレームではなくコーデックの設定に付ける エンコーダ（libx264・NVENC・AMF・QSV）が
    ビットストリームの VUI へ書くのも、MP4 の colr へ写されるのも、開く前の設定の値
    フレームにだけ付けても、ファイルには残らない

    転送特性は sRGB（iec61966-2-1）ではなく BT.709 と書く 合成が作るのは sRGB で
    符号化された値で、厳密には sRGB だが、H.264 で sRGB と書いたファイルはブラウザや
    テレビ・スマホの再生支援で無視されたり、別の曲線で読まれたりする SDR の動画では
    sRGB の値を BT.709 と書いてそのまま渡すのが一般的なやり方で、YouTube の推奨も BT.709
    再生側は BT.709 と書かれた SDR をおおむね sRGB と同じ曲線で表示するので、見た目も揃う

    RGB で書くストリームには付けない 行列の無い絵に行列を書くと、読む側が YUV として
    変換し直して色が崩れる ``pix_fmt`` を決めてから呼ぶこと
    """
    context = stream.codec_context
    if context.format is None or not _has_matrix(context.format):
        return
    context.color_primaries = ColorPrimaries.BT709
    context.color_trc = ColorTrc.BT709
    context.colorspace = _AVCOL_SPC_BT709
    context.color_range = ColorRange.MPEG
