"""タイムラインをファイルへ書き出す

プレビューと同じ :class:`~sashimono.engine.render.FrameRenderer` と
:class:`~sashimono.engine.audio.AudioMixer` を使う 別経路にすると
「プレビューでは出るのに書き出すと出ない」が起きる
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, cast

import av
import av.audio.fifo
import av.audio.frame
import av.audio.stream
import av.codec
import av.container
import av.error
import av.video.codeccontext
import av.video.frame
import av.video.stream
import numpy as np
from OpenGL.error import Error as GLLibraryError

from sashimono.compat.aviutl.snapshot import ScriptSnapshot, take_snapshot
from sashimono.core.chapters import chapters_of
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import Project, SceneId, Timeline, TrackKind
from sashimono.engine.audio import AudioMixer
from sashimono.engine.audio.mixer import MAX_SCENE_DEPTH
from sashimono.engine.colorspace import (
    VideoReformatter,
    bt709_planes,
    tag_bt709,
    tag_frame_bt709,
    to_bt709,
)
from sashimono.engine.encode.formats import (
    CHAPTER_SUFFIXES,
    DEFAULT_FORMAT,
    VIDEO_WEB,
    ExportFormat,
    format_named,
    format_of,
)
from sashimono.engine.encoders import (
    PRIORITY_AUTO,
    PRIORITY_CPU,
    MonotonicProgress,
    encoder_options,
    encoder_vendor,
    order_by_priority,
    trouble_notice,
    usable_encoders,
    usable_encoders_now,
    verdict,
)
from sashimono.engine.gpu import OffscreenGLContext, ShaderError, Texture
from sashimono.engine.gpu.yuv import COLOR_TOLERANCE, YuvReadback, open_readback
from sashimono.engine.render import (
    DEFAULT_DECODE_THREADS,
    FULL_QUALITY,
    MAX_DECODE_THREADS,
    FrameRenderer,
)

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    # 型の宣言にしか無い（PyAV の .pyi） 実行時に読むと ImportError になる
    from av.container.core import Chapter

__all__ = [
    "CANCELLED_MESSAGE",
    "CHAPTER_SUFFIXES",
    "COLOR_OPTIONS",
    "DEFAULT_PIPELINE_DEPTH",
    "MAX_DECODE_THREADS",
    "MAX_PIPELINE_DEPTH",
    "MEASURED_DECODE_MS",
    "MEASURED_EXPORT_MS",
    "MEASURED_EXPORT_TOTAL_MS",
    "MEASURED_GPU_COLOR_MS",
    "WEB_AUTOMATIC_CODECS",
    "WEB_VIDEO_CODECS",
    "ExportError",
    "ExportSettings",
    "automatic_codecs",
    "available_video_codecs",
    "available_video_codecs_now",
    "available_web_codecs",
    "available_web_codecs_now",
    "export_candidates",
    "export_chapters",
    "export_project",
    "has_sound",
    "place_export",
    "scratch_beside",
    "write_chapters",
    "write_export",
]

#: 合成の先へ何枚ぶん進めてよいか（0 で直列）
#: 1 枚は画面 1 枚ぶんの RGBA（1080p で 8MB、4K で 33MB） 深くしても、
#: 合成と書き込みのどちらか遅い方より速くはならない 2 枚あれば片方の揺れを吸える
DEFAULT_PIPELINE_DEPTH = 2
#: 設定で選べる上限 これ以上はメモリを食うだけで速くならない
MAX_PIPELINE_DEPTH = 8

#: 1920x1080 を 3 枚重ねて 60 枚書き出したときの 1 枚あたりの内訳（ミリ秒）
#: 合成 / 読み戻し / 色変換 / エンコード + mux の順（NVENC・NVIDIA GPU）
#: 前の 2 つは GPU の側で、後ろの 2 つが別スレッドへ逃がせる分
#: 測り直すときは tools\bench_export.py
MEASURED_EXPORT_MS = (11.2, 2.7, 6.0, 0.7)

#: 同じ素材を書き出し切ったときの 1 枚あたりの実測（ミリ秒） 1 枚ずつ / 2 枚先まで
#: 内訳の差（6.7ms）ほど縮まないのは、色変換の前半（画素を PyAV へ写す所）が
#: GIL を握ったままで、合成の側の Python の処理と取り合うため
MEASURED_EXPORT_TOTAL_MS = (31.4, 28.5)

#: 色変換を CPU で行うときと GPU で行うとき（#372）の、書き出し 1 枚あたりの実測（ミリ秒）
#: 1920x1080 を 3 枚重ね・NVENC・先読みの深さ 2 で 60 枚を書き出し切った値（RTX 5060 Ti・
#: 駆動 610.88 書き出す前の試験の絵の確かめを含む） GPU の側は読み戻しも 1.5 byte/画素に
#: 減り、色変換が CPU から消える 同じ条件の 4K では 60.97 が 36.68 になった
#: 測り直すときは tools\bench_export.py --codec h264_nvenc --compare（4K は
#: --width 3840 --height 2160 を足す）
MEASURED_GPU_COLOR_MS = (17.26, 13.49)

#: 同じ素材の合成（デコードを含む GPU 合成）1 枚あたりの実測（ミリ秒）
#: 並べない（1 本ずつ）/ 4 本まで並べる の順 1920x1080 を 3 枚重ね
#: PyAV のデコードは GIL を解放するので、別の素材どうしなら本当に重なる
#: 測り直すときは tools\bench_export.py --decode-threads 1 と付けない場合を比べる
MEASURED_DECODE_MS = (15.9, 11.2)

#: 優先順に並べた映像コーデック 前にあるものから、使えるものを選ぶ
#: GPU のエンコーダは CPU をほとんど使わないので、長尺でも編集を続けながら書き出せる
#: AMD（AMF）は NVENC の後ろ、Intel（QSV）の前に置く NVENC を持たない AMD の機械で、
#: CPU や内蔵の Intel より先に AMD の GPU を使うため（#365） NVIDIA と AMD の両方がある
#: 機械では NVENC を先に使う 先に使う側は本人の設定
#: （:attr:`ExportSettings.encoder_priority`）で替えられる
VIDEO_CODEC_PREFERENCE = ("h264_nvenc", "h264_amf", "h264_qsv", "libx264")

#: WebM（#527）で選べる映像コーデック WebM の入れ物は VP8・VP9・AV1 しか受けない
#: VP9 を主にする（2026-11-24 利用者の決定） 再生できるソフトとブラウザが多い AV1 は速さ
#: （libsvtav1 は 1080p で 1 コマ 40 ms ほど）と再生できる所の差が大きいので、選べるだけにする
#: libaom-av1 は同梱の PyAV に入っていない
WEB_VIDEO_CODECS = ("libvpx-vp9", "libsvtav1", "av1_nvenc")
#: WebM でコーデックを名指ししないときに試す物 VP9 が開けなくても AV1 へは落とさない
#: 落とすと、VP9 のつもりで配った WebM が AV1 で、古い再生ソフトで開けないことに気付けない
WEB_AUTOMATIC_CODECS = ("libvpx-vp9",)

_LAYOUTS = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}

#: 色のタグを決めるコーデックのオプション名 :attr:`ExportSettings.options` には入れられない
COLOR_OPTIONS = frozenset({"color_primaries", "color_trc", "colorspace", "color_range"})

#: エンコーダ自身の設定をまとめて渡すオプション この中にも色の指定を書ける
_ENCODER_PARAM_OPTIONS = frozenset({"x264-params", "x264opts", "x265-params"})
#: まとめ書きの中で色のタグを決める名前（x264 と x265 で共通）
_ENCODER_COLOR_PARAMS = frozenset(
    {"colorprim", "transfer", "colormatrix", "range", "fullrange", "input-range"}
)


class ExportError(RuntimeError):
    """書き出しを開始できない、または途中で失敗した"""


# 書き出しの失敗の文は日本語のまま持ち（ログと AI へ返す文と同じ）、窓に出す所で tr_filled を通す
# 子のプロセスで作った文も親で照らせるよう、埋め込みのある形は読み込んだ時に覚えさせる
_UNKNOWN_SUFFIX = fill_later("書き出せない拡張子です: {name}")
_REPLACE_FAILED = fill_later("書き出したファイルを置き換えられない: {target} ({error})")
_OPEN_FAILED = fill_later("出力ファイルを開けない: {path} ({error})")
_AUDIO_CODEC_FAILED = fill_later("音声のエンコーダ {codec} を使えない ({error})")
_COLOR_TAGS_FIXED = fill_later(
    "色のタグは BT.709 に固定している オプションでは変えられない: {names}"
)
_DEPTH_RANGE = fill_later("先読みの深さは 0 から {limit} までの整数: {value}")
_THREADS_RANGE = fill_later("デコードの並列数は 1 から {limit} までの整数: {value}")
#: 書き出しを止めたときの文 呼ぶ側はこの文で中止を見分ける 訳すのは出す所だけ
CANCELLED_MESSAGE = tr_later("書き出しを中止した")
_SCRIPTS_REFUSED = fill_later(
    "書き出しに使う AviUtl の DLL が書き出しの始めと違う もう一度書き出してください: {reason}"
)
#: プレビューで使った台本と、書き出しが読む台本が違うときの文（書き出しの子も使う）
#: 台本を読み直しただけでは新しい絵を見たことにならないので、プレビューで描き直すまで断る
SCRIPTS_DIFFER = tr_later(
    "プレビューで確かめた後に AviUtl の台本か、GPU での描き方か DLL を読む設定が変わった"
    " 台本を読み直し（GPU や DLL の設定を変えたなら、そのまま）、変わった所をプレビューで描いてから"
    "書き出してください"
)


@dataclass(frozen=True, slots=True)
class ExportSettings:
    """書き出しの設定"""

    path: Path
    #: ``None`` なら :func:`available_video_codecs` の先頭を使う
    video_codec: str | None = None
    #: 映像のビットレート（bps） ``None`` ならコーデックの既定に任せる
    video_bitrate: int | None = 12_000_000
    #: 音声のコーデック ``None`` なら形式（名前の拡張子 :class:`ExportFormat`）の物
    #: 決め打ちの AAC にしないのは、WebM の入れ物が AAC を受けず、音のある作品だけ書けないため
    audio_codec: str | None = None
    #: 音声のビットレート（bps） 可逆の物（WAV・FLAC）には渡さない
    audio_bitrate: int = 192_000
    pixel_format: str = "yuv420p"
    #: 書き出すフレーム範囲 ``None`` なら全体
    frame_range: tuple[int, int] | None = None
    #: コーデックへ渡す追加オプション プリセットや品質指定を通す口
    #: 色のタグ（:data:`COLOR_OPTIONS`）は BT.709 に固定しているので受け付けない
    options: dict[str, str] = field(default_factory=dict)
    #: GPU の合成を、色変換・エンコード・mux の何枚ぶん先へ進めてよいか
    #: 0 なら 1 枚ずつ直列に処理する（スレッドを使わない）
    pipeline_depth: int = DEFAULT_PIPELINE_DEPTH
    #: 重ねたレイヤーのデコードを、いくつまで同時に走らせてよいか 1 なら並べない
    decode_threads: int = DEFAULT_DECODE_THREADS
    #: 動画用の色（BT.709 の YUV）への変換を GPU で行う（#372） 偽なら CPU（swscale）で行う
    #: GPU で行えるのは 8bit の 4:2:0（yuv420p・nv12）で縦横が偶数のときだけで、ほかは
    #: 真でも CPU で行う 結果の差は 8bit の丸めの 1 まで 本人の設定（Preferences）から渡す
    gpu_color: bool = True
    #: 前の音を読む音の効果の動く値を、区切りの中でもつなぐ（:class:`AudioMixer`）
    #: 再生と同じ音にするため、本人の設定（プレビューと同じ値）を渡す
    smooth_history: bool = True
    #: 名前の付いた目印をチャプターとして埋める（#330 2026-10-17 利用者の決定 既定は入）
    #: 効くのは :data:`CHAPTER_SUFFIXES` の入れ物だけ 本人の設定（Preferences）から渡す
    chapters: bool = True
    #: ``video_codec`` が ``None`` のとき、どの作り手のエンコーダを先に試すか（#365）
    #: :data:`~sashimono.engine.encoders.ENCODER_PRIORITIES` のどれか
    #: 本人の設定（Preferences）から渡す
    encoder_priority: str = PRIORITY_AUTO


#: 名前の拡張子が分からないときに候補を引く形式 今までどおり MP4 の候補
_STANDARD = format_named(DEFAULT_FORMAT)

#: 可逆の音声 ビットレートを渡しても量が決まらないので渡さない
_LOSSLESS_AUDIO = frozenset({"pcm_s16le", "flac"})


def _format(settings: ExportSettings) -> ExportFormat:
    """書き出す形式 名前の拡張子で決まる 知らない拡張子は :class:`ExportError`

    拡張子で決めるのは、FFmpeg も拡張子で入れ物を選ぶため 別に形式を持たせると、名前と
    食い違ったときに入れ物と中身が合わないファイルになる 知らない拡張子を通すと、作品の
    ファイル（.sme）や実行できるファイルの名前で書けてしまう
    """
    found = format_of(settings.path)
    if found is None:
        raise ExportError(_UNKNOWN_SUFFIX.format(name=settings.path.name))
    return found


def _audio_codec(settings: ExportSettings, chosen: ExportFormat) -> str:
    return settings.audio_codec or chosen.audio_codec


def _audio_rate(codec: str, rate: int) -> int:
    """``codec`` で書ける標本の速さ 作品の速さを受けなければ 48 kHz（無ければ受ける中の最大）

    Opus は 48 kHz などしか受けない 44.1 kHz の作品（YMM4 から読んだ物など）をそのまま渡すと
    エンコーダを開けずに書き出しが失敗する 速さを変えるのは PyAV のエンコーダの入口に任せる
    """
    try:
        rates = av.codec.Codec(codec, "w").audio_rates
    except (av.error.FFmpegError, ValueError):
        return rate
    if not rates or rate in rates:
        return rate
    return 48000 if 48000 in rates else max(rates)


def has_sound(project: Project) -> bool:
    """書き出したときに鳴る物があるか 音声の道を作るか・音声だけの書き出しを受けるかを決める

    ミキサ（``AudioMixer._render_timeline``）と同じ物を数える 聞こえる音声と混合のトラックの
    鳴らすクリップ（:meth:`Project.plays_sound`）と、映る映像トラックに置いたシーン 無効の
    クリップはミキサが飛ばすので数えない 置いたシーンは中まで見て、鳴る物があるときだけ数える
    ずれると、映像トラックのシーンの BGM だけが鳴る作品を音声だけで書き出せないか（PR #547 の
    指摘）、無効のクリップしか無いトラックで無音のファイルを書く 絵だけの混合トラックで音の
    道を作ると、今まで無音の道を持たなかった書き出しに黙った音声が付く
    """
    return _sounds(project, project.timeline, 0, {})


def _sounds(project: Project, timeline: Timeline, depth: int, seen: dict[SceneId, int]) -> bool:
    """``timeline`` に鳴る物があるか ``seen`` は中を見たシーンと、見た中でいちばん浅い深さ

    シーンの深さの上限はミキサと同じ（:data:`MAX_SCENE_DEPTH` より深いシーンは鳴らない）
    同じシーンを飛ばすのは、前に同じか浅い深さで見たときだけ 深い道で先に着いて上限で中を
    見切れなかったシーンも、浅い道からはもう 1 度見る（ミキサは浅い道で鳴らす PR #547 の指摘）
    同じシーンを各段に置いた作品でも、深さごとに 1 回しか見ない
    """
    tracks = [
        *timeline.active_sound_tracks(),
        *(track for track in timeline.active_picture_tracks() if track.kind is TrackKind.VIDEO),
    ]
    for track in tracks:
        for clip in track.clips:
            if not clip.enabled or not project.plays_sound(track, clip):
                continue
            if clip.scene_id is None:
                return True
            if depth >= MAX_SCENE_DEPTH or seen.get(clip.scene_id, MAX_SCENE_DEPTH + 1) <= depth:
                continue
            seen[clip.scene_id] = depth
            scene = project.find_scene(clip.scene_id)
            if scene is not None and _sounds(project, scene.timeline, depth + 1, seen):
                return True
    return False


def automatic_codecs(chosen: ExportFormat) -> tuple[str, ...]:
    """``chosen`` の形式でコーデックを名指ししないときに試す物（使えるかを確かめる前）

    MP4 などの並びはモジュールの物をその時に引く（試験が並びを差し替える）
    """
    if chosen.audio_only:
        return ()
    if chosen.video == VIDEO_WEB:
        return WEB_AUTOMATIC_CODECS
    return VIDEO_CODEC_PREFERENCE


def export_chapters(project: Project, frame_range: tuple[int, int], path: Path) -> list[Chapter]:
    """``path`` へ埋めるチャプター 時刻は書き出す範囲の頭から数えたフレーム

    入れ物が :data:`CHAPTER_SUFFIXES` に無ければ空 名前の無い目印と範囲の外の目印は入れない
    （:func:`~sashimono.core.chapters.chapters_of`）
    """
    if path.suffix.lower() not in CHAPTER_SUFFIXES:
        return []
    frame = project.rate.frame_duration
    found = chapters_of(project.timeline, frame_range)
    # 型の宣言を通して渡す PyAV 18 の宣言は time_base を Fraction、19 は AVRational と書くが、
    # どちらも実行時は Fraction を受ける（19.0.1 の CI で読み戻しの試験が通る）
    # 辞書のまま書くと、入る版によって mypy が片方で落ちる
    return [
        cast(
            "Chapter",
            {
                "id": index + 1,
                # 時刻はフレームの区切りに乗っているので、フレームの長さで割れば割り切れる
                "start": int(chapter.start / frame),
                "end": int(chapter.end / frame),
                "time_base": frame,
                "metadata": {"title": chapter.title},
            },
        )
        for index, chapter in enumerate(found.chapters)
    ]


def write_chapters(container: av.container.OutputContainer, chapters: list[Chapter]) -> None:
    """入れ物にチャプターを渡す 最初の多重化（ヘッダを書く）より前に呼ぶ

    後から渡すと、mkv は頭の Chapters の要素を書き終えていて、章が入らない
    """
    if chapters:
        container.set_chapters(chapters)


def available_video_codecs(priority: str = PRIORITY_AUTO) -> list[str]:
    """この環境で使える映像コーデックを、優先順に返す

    入っているだけでは数えない 実際に開けて 1 コマ書けたものだけを返す（#67 #365）
    QSV や AMF は FFmpeg に組み込まれていても、Intel や AMD の GPU や駆動が無い機械では開けない
    入っているかだけで選ぶと、開けない QSV や AMF が既定になって書き出しが失敗する

    ``priority`` の作り手のエンコーダを前へ寄せる
    （:func:`~sashimono.engine.encoders.order_by_priority`） 知らない値は ``ValueError``

    試し方と覚え方は控えの作成と同じ物を使う（:func:`~sashimono.engine.encoders.usable_encoders`）
    試すのは別のプロセスなので、駆動が壊れた機械でもアプリごと落ちない（#464）
    """
    return order_by_priority(usable_encoders(VIDEO_CODEC_PREFERENCE), priority)


def available_video_codecs_now(priority: str = PRIORITY_AUTO) -> list[str] | None:
    """:func:`available_video_codecs` と同じ ただしほかの確かめが走っている間は待たずに ``None``

    書き出しの窓が画面のスレッドで使う 確かめ直しの途中で待つと、固まった駆動を
    待ち切るまで窓が開かない（:func:`~sashimono.engine.encoders.usable_encoders_now`）
    """
    found = usable_encoders_now(VIDEO_CODEC_PREFERENCE)
    return None if found is None else order_by_priority(found, priority)


def available_web_codecs(priority: str = PRIORITY_AUTO) -> list[str]:
    """WebM（#527）で使える映像コーデック 確かめ方は :func:`available_video_codecs` と同じ"""
    return order_by_priority(usable_encoders(WEB_VIDEO_CODECS), priority)


def available_web_codecs_now(priority: str = PRIORITY_AUTO) -> list[str] | None:
    """:func:`available_web_codecs` と同じ ほかの確かめが走っている間は待たずに ``None``"""
    found = usable_encoders_now(WEB_VIDEO_CODECS)
    return None if found is None else order_by_priority(found, priority)


def _automatic_candidates(chosen: ExportFormat, priority: str) -> list[str]:
    """名指しが無いときに試す、確かめて書けた物を優先の順に"""
    if chosen.video == VIDEO_WEB:
        return order_by_priority(usable_encoders(WEB_AUTOMATIC_CODECS), priority)
    return available_video_codecs(priority)


class _EncoderError(ExportError):
    """エンコーダが使えなかった 書きかけを捨てて、別のコーデックで最初からやり直せる"""


class _EncoderOpenError(_EncoderError):
    """エンコーダを開けなかった まだ 1 コマも書いていない"""


class _EncoderWriteError(_EncoderError):
    """開けたエンコーダが途中で書けなくなった（駆動の失敗など）

    合成や多重化（mux）の失敗とは分ける そちらはコーデックを替えても直らないので、
    やり直すと同じ所でもう 1 度落ちるまで待たされる
    """


class _GpuColorError(ExportError):
    """GPU の色変換か読み戻しが、書き出しの途中で使えなくなった（#372）

    その場から CPU の道へ切り替えては続けられない 読み戻している途中のコマは GPU の
    バッファごと捨てるしかなく、絵と音の一部はもう入れ物へ書いてある 続けるとコマが欠けるか
    順が乱れるので、同じコーデックで頭から CPU の色変換で書き直す
    """


def export_candidates(settings: ExportSettings) -> list[str]:
    """試す順のコーデック 名指しが無ければ確かめて書けた物を優先の順に

    名指しした GPU のエンコーダも確かめる（別のプロセスで） 確かめで子ごと落ちた物を
    このプロセスで開くと、今度はアプリごと落ちる（#464） そのときは名指しを捨てて、
    自動の候補で書き出す 書き出しそのものを断るより、CPU で書けた方が編集を失わずに済む
    名指しが CPU の物か、ただ開けないだけの物は確かめずに渡す 開けない理由は
    書き出しの失敗としてそのまま伝わる
    自動の候補は形式（名前の拡張子）で変わる WebM に H.264 の候補を渡すと入れ物に断られる
    知らない拡張子は自動の候補を MP4 と同じにする（書き出しそのものは :func:`_format` が断る）
    """
    chosen = format_of(settings.path) or _STANDARD
    named = settings.video_codec
    if not named:
        return _automatic_candidates(chosen, settings.encoder_priority)
    if encoder_vendor(named) == PRIORITY_CPU:
        return [named]
    # 書けるかと理由は同じ時点で取る 別々に問うと、間に確かめ直しが割り込んで理由だけ消え、
    # 落ちた物をこのプロセスで開きにいく
    ok, trouble = verdict(named)
    if not ok and trouble is not None:
        return _automatic_candidates(chosen, settings.encoder_priority)
    return [named]


def _probe_notice(settings: ExportSettings, used: str) -> str | None:
    """確かめで落ちたか固まった GPU のエンコーダを飛ばして書いたときの知らせ

    優先の並びで、使った物より前にあった物だけを数える CPU を先にと選んだ人には、
    後ろの NVENC が落ちていても書き出しには関わらない 名指しした物で書けたときも出さない
    名指しで libx264 を選んだ人に GPU の不調を知らせても、書き出しは何も変わっていない
    """
    named = settings.video_codec
    if named == used:
        return None
    chosen = format_of(settings.path) or _STANDARD
    try:
        ordered = order_by_priority(list(automatic_codecs(chosen)), settings.encoder_priority)
    except ValueError:
        return None
    if named:
        ordered = [named, *ordered]
    skipped = ordered[: ordered.index(used)] if used in ordered else ordered
    return trouble_notice(skipped)


def _fallback_notice(
    refused: list[tuple[str, _EncoderError]], used: str, gpu_failure: _GpuColorError | None
) -> str:
    """書き直して書き上げたときの知らせ 何で書いたかと、前の試みが使えなかった理由

    エンコーダを替えたことと GPU の色変換をやめたことは、1 つにまとめて知らせる
    分けると、1 回の書き出しで窓に知らせが 2 度出て、どちらが最後の状態か迷う
    """
    parts: list[str] = []
    if refused:
        reasons = " / ".join(str(error) for _codec, error in refused)
        names = "、".join(codec for codec, _error in refused)
        parts.append(
            f"{names} では書き出せなかったので、{used} で最初から書き出し直した（{reasons}）"
        )
    if gpu_failure is not None:
        parts.append(f"色変換を CPU に替えて最初から書き出し直した（{gpu_failure}）")
    return " ".join(parts)


def _video_options(codec: str, settings: ExportSettings) -> dict[str, str]:
    """エンコーダへ渡す選択肢 既定（AMF の品質と上限のビットレート #365）に本人の指定を重ねる

    本人の指定（:attr:`ExportSettings.options`）を後から重ねて勝たせる 既定を後にすると、
    品質を名指しした人の指定が黙って消える
    まとめ書きの ``x264-params`` は中の項目を並べて重ねる 丸ごと置き換えると、本人が別の項目
    （キーフレームの間隔など）を足しただけで既定の項目が消える 同じ項目は後の物が勝つ
    ``x264opts`` は FFmpeg が ``x264-params`` より先に当てるので、そこで本人が使う命令を選んだ時は
    既定の指定を足さない 足すと本人の指定が黙って消える（PR #675 のレビュー）
    """
    options = encoder_options(codec, settings.video_bitrate)
    keys = _param_keys(settings.options.get("x264opts", ""))
    # x264 は頭の no と no- を「切る」と読むので、noasm も no-asm も asm の指定
    if any(key.removeprefix("no").removeprefix("-") == "asm" for key in keys):
        options.pop("x264-params", None)
    ours, theirs = options.get("x264-params"), settings.options.get("x264-params")
    if ours and theirs:
        return {**options, **settings.options, "x264-params": f"{ours}:{theirs}"}
    return {**options, **settings.options}


def _encode_frame(
    video: av.video.stream.VideoStream, frame: av.video.frame.VideoFrame | None
) -> list[av.Packet[Any]]:
    """1 コマ（``None`` なら残り）をエンコードする 失敗したら :class:`_EncoderWriteError`

    多重化（mux）はここに入れない エンコーダの失敗だけを、次の候補へ移れる失敗として拾う
    """
    try:
        return video.encode(frame)
    except av.error.FFmpegError as exc:
        name = video.codec_context.name
        raise _EncoderWriteError(f"映像のエンコーダ {name} が途中で書けなくなった ({exc})") from exc


def _param_keys(text: str) -> list[str]:
    """まとめ書きのオプション（``x264-params`` など）の中の項目の名前

    x264 と同じく ``_`` は ``-`` と同じに見る
    """
    # 項目の区切りは ``:`` 、名前と値は ``=`` x264opts だけは ``,`` で区切った書き方も通る
    return [
        item.split("=", 1)[0].strip().lower().replace("_", "-")
        for item in text.replace(",", ":").split(":")
        if item
    ]


def _color_options_in(options: dict[str, str]) -> list[str]:
    """``options`` のうち、色のタグを変えてしまう指定の名前

    x264 / x265 はまとめ書きのオプション（``x264-params`` など）の中でも色を指定できる
    こちらはビットストリームの VUI だけを書き換え、MP4 の colr は BT.709 のまま残るので、
    コンテナとビットストリームでタグが食い違ったファイルになる（再生側によって読み方が変わる）
    """
    found = sorted(COLOR_OPTIONS & options.keys())
    for name in sorted(_ENCODER_PARAM_OPTIONS & options.keys()):
        for key in _param_keys(options[name]):
            if key in _ENCODER_COLOR_PARAMS:
                # 言語に寄らない書き方にする 「の」でつなぐと、子のプロセスから文字で届く
                # 断りを英語にしても名前の所に日本語が残る（PR #617 のレビュー）
                found.append(f"{name}:{key}")
    return found


def export_project(
    project: Project,
    settings: ExportSettings,
    *,
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    notice: Callable[[str], None] | None = None,
    scripts: ScriptSnapshot | None = None,
) -> Path:
    """プロジェクトを 1 本の動画（音声だけの形式なら音声）ファイルへ書き出す

    ``should_cancel`` が真を返したら、書きかけのファイルを消して
    :class:`ExportError` を投げる 中途半端なファイルを残すと、書き出せたのか
    どうかが分からなくなる

    書き出し先の隣の仮のファイル（:func:`scratch_beside`）へ書き（:func:`write_export`）、
    書き上げてから名前を付け替える（:func:`place_export` PR #547 の指摘） 書き出し先へ直に
    書くと、開いた所で前のファイルが空になり、中止や失敗で消すと前に書き出した物まで失う
    別のプロセスの書き出し（``export_job``）も同じ 3 つを使う 親が仮の名前を決めて子に
    :func:`write_export` で書かせ、子が落ちても親が知っている仮のファイルを消せる
    子の中でもう 1 つ仮のファイルを作ると、子が落ちたときに親の知らない書きかけが残る
    """
    target = settings.path
    # 知らない拡張子は仮のファイルを作る前に断る 仮の名前で断ると、どの名前が悪いのか分からない
    _format(settings)
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch = scratch_beside(target)
    try:
        write_export(
            project,
            replace(settings, path=scratch),
            progress=progress,
            should_cancel=should_cancel,
            notice=notice,
            scripts=scripts,
        )
        place_export(scratch, target, should_cancel)
    except BaseException:
        scratch.unlink(missing_ok=True)
        raise
    return target


def scratch_beside(target: Path) -> Path:
    """書き出しの仮のファイル 書き出し先と同じフォルダに、同じ拡張子で置く

    同じフォルダに置くのは、置き換えをドライブを跨がない名前の付け替えで済ませるため
    拡張子を残すのは、入れ物の形とチャプターを埋めるかを拡張子で決めているため
    名前に毎回違う印を入れ、同じフォルダの別の書き出しの仮のファイルと取り合わない
    """
    return target.with_name(f".{target.stem}.{uuid.uuid4().hex[:8]}.writing{target.suffix}")


def place_export(scratch: Path, target: Path, should_cancel: Callable[[], bool] | None) -> None:
    """書き上げた仮のファイルを書き出し先の名前へ付け替える 付け替える直前にも中止を見る

    書き出しの終わりの吐き出し（エンコーダに溜まった分）の間に押された中止を見ないと、
    中止したのに前のファイルが新しい物に置き換わり「書き出しました」とも出ない（PR #547 の指摘）
    中止や付け替えられないときは :class:`ExportError` 仮のファイルを消すのは呼んだ側
    """
    if should_cancel is not None and should_cancel():
        raise ExportError(CANCELLED_MESSAGE)
    try:
        scratch.replace(target)
    except OSError as exc:
        raise ExportError(_REPLACE_FAILED.format(target=target, error=exc)) from exc


def export_snapshot(project: Project, frame_range: tuple[int, int] | None = None) -> ScriptSnapshot:
    """書き出しが描く台本の写しを取る（:mod:`sashimono.compat.aviutl.snapshot`）

    プレビューで走らせた時の物と違えば（プレビューの後に台本やモジュールを書き換えた）、
    確かめた絵と別の絵を書き出すことになるので、ここで 1 度だけ比べて断る 描く間はこの写しだけで
    描くので、途中で台本や設定が変わっても書き出しの絵は混ざらない
    ここで断るのは、書き出す範囲（``frame_range`` 省けば作品の全体）で描くと分かっている台本が
    違う時 範囲の外の台本を、切り替えの前の場面や残像のために描く時は、描く側が走らせる所で
    断る（:meth:`ScriptSnapshot.note_drawn`） どちらにも当たらない台本の書き換えでは断らない
    """
    # plan は書き出しの部品を頭で読むので、使う所で読む（輪にしない）
    from sashimono.engine.package.plan import drawn_script_kinds

    span = frame_range or (0, project.duration)
    snapshot = take_snapshot(drawn_script_kinds(project))
    # 欄の Lua を走らせるかは描く側と同じく、作品の値と写しを取った時の許す設定で決める
    # （:meth:`~sashimono.engine.render.scripts.ScriptStage._field_lua_held`） 走らない欄は断る
    # 目安に入れない 写しには入れたままにする 入れても走らないので読まれない
    runs = not project.field_lua_held or snapshot.field_lua_allowed
    if snapshot.differs_from_preview(drawn_script_kinds(project, span, field_lua=runs)):
        raise ExportError(SCRIPTS_DIFFER)
    return snapshot


def _raise_if_stopped(snapshot: ScriptSnapshot) -> None:
    """描く間に、書き上げずに断ると決まったら（:meth:`ScriptSnapshot.stopped`）断る"""
    if snapshot.refused is not None:
        # 読む前に比べた DLL が写しと違い、読まずに描いた
        raise ExportError(_SCRIPTS_REFUSED.format(reason=snapshot.refused))
    if snapshot.differed is not None:
        # プレビューと違う台本を描こうとした
        raise ExportError(SCRIPTS_DIFFER)


def write_export(
    project: Project,
    settings: ExportSettings,
    *,
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    notice: Callable[[str], None] | None = None,
    scripts: ScriptSnapshot | None = None,
) -> Path:
    """``settings.path`` へ直に書き出す 普通は :func:`export_project` を使う

    ``scripts`` は描く台本の写し（:func:`export_snapshot`） 省けばここで取る

    ``settings.path`` は呼んだ側が用意した仮のファイル（:func:`scratch_beside`）
    中止や失敗のときは書きかけを消してから投げる 書き上げた物の付け替えは呼んだ側
    （:func:`place_export`）

    コーデックを名指ししない書き出しで、候補のエンコーダが開けなかったり途中で書けなく
    なったりしたら、次の候補で最初から書き出し直す 書き上げたら、何で書いたかを ``notice``
    へ知らせる（#365） 黙って替えると、GPU で書いたつもりの人が遅さや画の違いの理由を探せない
    GPU の色変換（#372）が途中で使えなくなったときは、同じコーデックで色変換を CPU にして
    頭から書き直し、同じ知らせにまとめて伝える
    """
    start, end = settings.frame_range or (0, project.duration)
    total = end - start
    if total <= 0:
        raise ExportError(tr_later("書き出す範囲が空"))
    chosen = _format(settings)
    if chosen.audio_only:
        # 映像を描かない GL も描く係も作らないので、長い作品でも音を混ぜる時間だけで済む
        return _export_audio(project, settings, chosen, start, end, progress, should_cancel)

    # 指定が無ければ、開けた候補を前から試す 試しに開けても、実際の大きさでは
    # 断られることがある（NVENC の H.264 は幅 4096 を超える画を開けない）
    # そのときに書き出しごと失敗させず、最後は libx264 まで落とす
    try:
        codecs = export_candidates(settings)
    except ValueError as exc:
        # 知らない優先を黙って自動にすると、選んだ物が効かない理由が分からない
        raise ExportError(exc.args[0] if len(exc.args) == 1 else str(exc)) from exc
    if not codecs:
        raise ExportError(tr_later("使える映像コーデックが見つからない"))

    # 色のタグは options で上書きできてしまう（コーデックを開くときに options が後から効く）
    # 画素は必ず BT.709 / limited で変換するので、別のタグを通すと中身と食い違う
    # 黙って捨てると頼んだ指定が効かない理由が分からないので、始める前に断る
    conflicting = _color_options_in(settings.options)
    if conflicting:
        raise ExportError(_COLOR_TAGS_FIXED.format(names=", ".join(conflicting)))

    # 深さは合成済みの絵を何枚抱えるかで、4K なら 1 枚 33MB 大きい値をそのまま通すと
    # 長い書き出しの途中でメモリを使い切る 設定画面の側は範囲を見ているので、
    # ここを素通しにすると API から直に呼んだときだけ守られない形になる
    # 整数かどうかも見る 2.5 のような値は範囲の確認だけなら通ってしまい、
    # 席やキューの数として半端な値が奥まで流れる（失敗しても ExportError にならない）
    depth = settings.pipeline_depth
    if (
        not isinstance(depth, int)
        or isinstance(depth, bool)
        or not 0 <= depth <= MAX_PIPELINE_DEPTH
    ):
        raise ExportError(_DEPTH_RANGE.format(limit=MAX_PIPELINE_DEPTH, value=repr(depth)))

    # デコードのスレッド数も同じ理由で見る 0 や負の数を素通しにすると、スレッドを
    # 1 本も作らない走り係になり、最初の先読みで書き出しが止まったまま返らない
    threads = settings.decode_threads
    if (
        not isinstance(threads, int)
        or isinstance(threads, bool)
        or not 1 <= threads <= MAX_DECODE_THREADS
    ):
        raise ExportError(_THREADS_RANGE.format(limit=MAX_DECODE_THREADS, value=repr(threads)))

    settings.path.parent.mkdir(parents=True, exist_ok=True)
    # 描く台本の写しを取り、描く間はそれだけで描く（:func:`export_snapshot`） 別のプロセスの
    # 子は親が取った写しを受け取る GL や描く係を作るより前に取る 一覧の読み込みで落ちたとき、
    # 作った物を片付けずに抜けない
    snapshot = scripts if scripts is not None else export_snapshot(project, (start, end))
    context = OffscreenGLContext()
    renderer = FrameRenderer(
        project,
        context=context,
        quality=FULL_QUALITY,
        decode_threads=threads,
        scripts=snapshot,
    )
    mixer = AudioMixer(project, smooth_history=settings.smooth_history)
    #: 書けなかったコーデックと理由 次の候補で書き上げたときに、何で書いたかと一緒に知らせる
    refused: list[tuple[str, _EncoderError]] = []
    #: 途中で使えなくなった GPU の色変換 CPU で書き直したときに、エンコーダの話と一緒に知らせる
    gpu_failure: _GpuColorError | None = None
    # 書き直しても進み具合を戻さない（#365 戻ると窓のバーや AI の export_status が下がる）
    shown = MonotonicProgress(progress) if progress is not None else None

    def stop() -> bool:
        # 断ると決まったら残りを描かずに止める 書き上げない物を最後まで描くと、長い書き出しで
        # 断られるまで待たされる 止めた理由は下で断る文にする（中止の文にしない）
        return snapshot.stopped() or (should_cancel is not None and should_cancel())

    try:
        index = 0
        while True:
            codec = codecs[index]
            try:
                _encode(
                    project,
                    settings,
                    codec,
                    start,
                    end,
                    renderer,
                    mixer,
                    shown.report if shown is not None else None,
                    stop,
                )
            except _GpuColorError as exc:
                # 同じコーデックのまま、色変換だけ CPU にして頭から書き直す（#372）
                # CPU で書き直しても同じ所で落ちる物ではないので、候補は進めない
                # gpu_color を切ってから書き直すので、2 度目はここへ来ない
                settings.path.unlink(missing_ok=True)
                if not settings.gpu_color:
                    raise
                gpu_failure = exc
                settings = replace(settings, gpu_color=False)
            except _EncoderError as exc:
                # 書きかけの入れ物を消して次へ移る 候補が尽きたら理由をそのまま伝える
                settings.path.unlink(missing_ok=True)
                if index == len(codecs) - 1:
                    raise
                refused.append((codec, exc))
                index += 1
                if not isinstance(exc, _EncoderWriteError):
                    # 開く前に断られた まだ何も描いていないので、描く側をそのまま使える
                    if shown is not None:
                        shown.start_again()
                    continue
            except ExportError:
                # 断ると決まって止めた（上の stop）なら、中止ではなく断る理由を返す
                # 書き直しの候補（上の 2 つ）より後に受ける 先に受けると書き直さなくなる
                _raise_if_stopped(snapshot)
                raise
            else:
                # 書き上げない
                _raise_if_stopped(snapshot)
                if notice is not None:
                    told = _probe_notice(settings, codec)
                    if refused or gpu_failure is not None:
                        told = " ".join(
                            filter(None, [told, _fallback_notice(refused, codec, gpu_failure)])
                        )
                    if told:
                        notice(told)
                break
            if shown is not None:
                shown.start_again()
            # 途中まで描いて音も進めた 描く側と混ぜる側は前の音や絵を覚えている
            # （音の効果の残り・軌跡など）ので、作り直して最初から書き出し直す
            # 使い回すと、書き直した頭に前の試みの途中の音や絵が混ざる
            renderer.close()
            mixer.close()
            # 書き直しも同じ写しで描く 一覧から取り直すと、前の候補で描いた絵と台本が変わりうる
            renderer = FrameRenderer(
                project,
                context=context,
                quality=FULL_QUALITY,
                decode_threads=threads,
                scripts=snapshot,
            )
            mixer = AudioMixer(project, smooth_history=settings.smooth_history)
    except BaseException:
        # 例外でもキャンセルでも、書きかけを残さない
        settings.path.unlink(missing_ok=True)
        raise
    finally:
        renderer.close()
        mixer.close()
        context.release()

    return settings.path


def _encode(
    project: Project,
    settings: ExportSettings,
    codec: str,
    start: int,
    end: int,
    renderer: FrameRenderer,
    mixer: AudioMixer,
    progress: Callable[[float], None] | None,
    should_cancel: Callable[[], bool] | None,
) -> None:
    rate = project.rate
    width, height = project.settings.resolution
    has_audio = has_sound(project)

    try:
        container = av.open(str(settings.path), mode="w")
    except (av.error.FFmpegError, OSError) as exc:
        raise ExportError(_OPEN_FAILED.format(path=settings.path, error=exc)) from exc

    with container:
        # 入っていない名前やコンテナが受けないコーデックは、開く前のここで断られる
        # 開けないときと同じく次の候補へ移れるようにする 素の例外のまま出すと、
        # 指定なしの書き出しでも libx264 まで落ちずに失敗する
        try:
            stream = container.add_stream(codec, rate=Fraction(rate.num, rate.den))
        except (av.error.FFmpegError, ValueError) as exc:
            raise _EncoderOpenError(f"映像のエンコーダ {codec} を使えない ({exc})") from exc
        # add_stream は種類の union を返す 以降は映像として扱うので、ここで型を確定させる
        video = cast("av.video.stream.VideoStream", stream)
        video.width = width
        video.height = height
        video.pix_fmt = settings.pixel_format
        # 付けないと再生側が行列を推測する HD なら BT.709 と当てる再生ソフトが多いが、
        # ブラウザや編集ソフトの一部は BT.601 で読み、書いた値と違う色になる
        tag_bt709(video)
        if settings.video_bitrate:
            video.bit_rate = settings.video_bitrate
        options = _video_options(codec, settings)
        if options:
            video.options = dict(options)

        audio = None
        fifo = None
        if has_audio:
            audio = _add_audio(
                container, _audio_codec(settings, _format(settings)), settings, mixer
            )
            fifo = av.audio.fifo.AudioFifo()

        if settings.chapters:
            write_chapters(container, export_chapters(project, (start, end), settings.path))

        # 最初の mux に任せず、ここで開く 任せると開けない失敗が FFmpeg の例外のまま
        # 途中から飛び出し、別のコーデックへやり直せるかどうかを呼び出し側が区別できない
        try:
            video.codec_context.open()
        except av.error.FFmpegError as exc:
            raise _EncoderOpenError(f"映像のエンコーダ {codec} を開けない ({exc})") from exc

        # フレームの時刻の刻み ストリームの time_base を毎回読み直してはいけない
        # 多重化が始まった時点でコンテナ側の値（MP4 なら 1/15360）に書き換わるので、
        # 読み直すと 2 フレーム目以降の PTS がほぼ 0 に潰れる
        frame_time_base = Fraction(rate.den, rate.num)

        total = end - start
        writer = _FrameWriter(
            container=container,
            video=video,
            audio=audio,
            fifo=fifo,
            mixer=mixer,
            frame_time_base=frame_time_base,
            pixel_format=settings.pixel_format,
            total=total,
            progress=progress,
        )

        # 色変換は GPU で行えるならそちらで行う（#372） 作れない形式や駆動では CPU に残る
        source = _FrameSource(
            renderer, settings.pixel_format if settings.gpu_color else None, width, height
        )
        try:
            # 書き込み（色変換・エンコード・mux）は別スレッドへ逃がす 渡す順序は
            # そのままなので、出来上がるファイルは直列のときと 1 バイトも変わらない
            with _WritePipeline(writer.write, settings.pipeline_depth) as pipeline:
                for index, frame_number in enumerate(range(start, end)):
                    if should_cancel is not None and should_cancel():
                        raise ExportError(CANCELLED_MESSAGE)
                    # 書き込み側が落ちていたら、そこで合成をやめる 続けても捨てられるだけで、
                    # 本当の失敗（閉じるときに投げ直す）が後ろへ遠ざかる
                    if pipeline.failed:
                        break
                    # 席は絵を手元へ出す直前に取る（:meth:`_FrameSource.frame` が呼ぶ）
                    # 描いてから待つと、キューの上限に加えて手元の 1 枚が余分に残り、
                    # 選んだ枚数より多く抱える（4K なら 1 枚 33MB）
                    for item in source.frame(index, frame_number, pipeline.reserve):
                        pipeline.submit(*item)
                # GPU で読み戻している途中のコマを受け取る ここを忘れると末尾のコマが欠ける
                # 書き込み側が落ちていれば受け取っても捨てられるだけなので、閉じて投げ直させる
                if not pipeline.failed:
                    for item in source.drain(pipeline.reserve):
                        pipeline.submit(*item)
        except BaseException:
            # 中止や失敗で抜けたときも、読み戻しのバッファを返す 書き込みのスレッドは
            # 上の with が終わらせてあり、もう GPU の配列を待っている者はいない
            # 返すのに駆動が断っても、元の失敗を上げる 返す側の GL のエラーに差し替わると、
            # 書き直しの合図（_GpuColorError）やエンコーダの失敗・中止が見分けられなくなり、
            # CPU でなら書ける書き出しまで丸ごと失敗する
            _release_quietly(source)
            raise
        # 書き終えた後に返すのを駆動が断ったら、CPU の色変換で頭から書き直す（_GpuColorError）
        # 失敗として上げると、書けていたかもしれない動画ごと捨てて書き出しが失敗する
        # そのまま使わないのは、片付けで断った駆動が、それまでの読み戻しでも黙って壊れた面を
        # 返していないとは言えないため 書き直しは 1 回だけで、CPU の道に読み戻しは無い
        with _gpu_color_failures():
            source.release()

        # 最後の 1 枚を渡した後、書き込みが終わるまでの間に押された中止もここで拾う
        # 見ないと、中止したのに「書き出しました」と出てファイルも残る
        if should_cancel is not None and should_cancel():
            raise ExportError(CANCELLED_MESSAGE)

        # エンコーダに溜まっている分を吐き出す これを忘れると末尾が欠ける
        # ここへ来るのは書き込みスレッドが終わった後だけ（`with` が待って join する）
        if audio is not None and fifo is not None:
            _flush_audio(container, audio, fifo)
        container.mux(_encode_frame(video, None))


class _FrameWriter:
    """合成済みの 1 枚を、色変換してエンコードし mux する

    音声もここで流す 音声と映像の mux は同じコンテナへの書き込みで、
    別のスレッドから触ると FFmpeg の側で順序が壊れる 片側だけ逃がさない
    """

    def __init__(
        self,
        *,
        container: av.container.OutputContainer,
        video: av.video.stream.VideoStream,
        audio: av.audio.stream.AudioStream | None,
        fifo: av.audio.fifo.AudioFifo | None,
        mixer: AudioMixer,
        frame_time_base: Fraction,
        pixel_format: str,
        total: int,
        progress: Callable[[float], None] | None,
    ) -> None:
        self._container = container
        self._video = video
        self._audio = audio
        self._fifo = fifo
        self._mixer = mixer
        self._frame_time_base = frame_time_base
        self._pixel_format = pixel_format
        self._total = total
        self._progress = progress
        #: 音声の書き込み位置 出力レートでの通し番号で、そのまま PTS になる
        self._audio_cursor = 0
        # swscale の変換表を書き出しの間ずっと使い回す 毎フレーム作り直すと
        # 1920x1080 で 1 枚 10ms ほど増える（色変換 15.6ms のうち 10ms 近く）
        # 大きさも書式も書き出しの間は変わらないので、1 つで足りる
        self._reformatter = VideoReformatter()

    def write(self, index: int, frame_number: int, image: np.ndarray) -> None:
        # 音声を先に流す AAC は先頭にプライミングを持つため最初のパケットの
        # DTS が負になり、映像を先に入れると多重化の順序が逆転して弾かれる
        if self._audio is not None and self._fifo is not None:
            self._audio_cursor = _write_audio(
                self._container,
                self._audio,
                self._fifo,
                self._mixer,
                frame_number,
                self._audio_cursor,
            )

        if image.ndim == 2:
            # GPU で変換済みの面（#372） 並びは書き出す画素形式そのもので、変換は要らない
            # タグだけ CPU の道と同じに付ける 写さずに配列をそのまま包む（from_ndarray で
            # 写すと 4K で 1 枚 7ms 掛かり、GPU へ移して浮いた時間の 3 分の 1 が消える）
            # 配列は読み戻しがコマごとに新しく作るので、包んだまま後で上書きされることは無い
            frame = av.video.frame.VideoFrame.from_numpy_buffer(image, format=self._pixel_format)
            tag_frame_bt709(frame)
        else:
            # 合成結果は RGBA のまま渡す rgb24 へ詰め直すと、飛び飛びの読み出しで
            # 6MB を写す手間が増えるだけ（1920x1080 で 1 枚 3ms）
            # swscale は RGBA の A を捨てるので、出る画素は rgb24 から変換したものと同じ
            frame = av.video.frame.VideoFrame.from_ndarray(image, format="rgba")
            frame = to_bt709(frame, self._pixel_format, reformatter=self._reformatter)
        frame.pts = index
        frame.time_base = self._frame_time_base
        self._container.mux(_encode_frame(self._video, frame))

        # 進み具合は**書けた枚数**で出す 合成した枚数で出すと、パイプラインの
        # 深さのぶんだけ先へ進んで見え、100% になってから実際の書き込みを待つ
        if self._progress is not None:
            self._progress((index + 1) / self._total)


#: 書き込みへ渡す 1 コマ 通し番号・タイムラインのフレーム・絵
#: 絵は RGBA の ``(高さ, 幅, 4)`` か、GPU で変換済みの YUV の面 ``(高さ x 1.5, 幅)``
_Frame = tuple[int, int, np.ndarray]


class _FrameSource:
    """合成した絵を、書き込みへ渡す形で出す GPU の色変換（#372）の出入り口

    GPU で変換できるときは、合成した絵を GPU の上で YUV へ変換し、PBO で読み戻す
    読み戻しは 1 コマ遅れて出てくる（次のコマを合成している間に運ぶ） 出る順は合成した
    順のまま :meth:`drain` で最後の分を受け取る

    書き出しを始める前に、決まった試験の絵（:func:`_check_picture`）を GPU と CPU の両方で
    変換して比べ、差が :data:`COLOR_TOLERANCE` を超えたら GPU を使わずに CPU の道で書く
    手元で確かめられたのは NVIDIA だけで、AMD や Intel の駆動で変換が食い違ったときに、
    色のずれた動画を黙って書かないため 比べるのは 1 枚ぶんの CPU の変換（1080p で 7 ms ほど）
    合成した最初のコマで比べないのは、書き出しが暗転や単色で始まることが多いため 単色の絵では
    色差の間引きの重み・端の扱い・U と V の面の境目が違っても差が 0 になり、食い違いを見逃す

    使えないとき（形式・奇数の大きさ・駆動が断った・食い違った・本人が切った）は、今までどおり
    :meth:`FrameRenderer.render` の RGBA を渡し、書き込みの側で CPU が変換する
    """

    def __init__(
        self, renderer: FrameRenderer, pixel_format: str | None, width: int, height: int
    ) -> None:
        self._renderer = renderer
        self._readback: YuvReadback[tuple[int, int]] | None = None
        if pixel_format is not None:
            # ここは _encode の try より前で、駆動の断りが素の GL のエラーのまま出ると、書き直しの
            # 合図にもならずに書き出しが始まる前に失敗する どの GL の呼び出しも、断られたら
            # CPU の道へ倒す open_readback と _agrees は中で受ける 残りは捨てるときの release
            with renderer.context:
                readback: YuvReadback[tuple[int, int]] | None = open_readback(
                    width, height, pixel_format
                )
                if readback is not None and not _agrees(readback, pixel_format, width, height):
                    # 食い違ったか確かめる途中で断られた GPU の変換は捨てる
                    # どのコマも CPU で変換する
                    _discard_quietly(readback)
                    readback = None
                self._readback = readback

    @property
    def on_gpu(self) -> bool:
        """色変換を GPU で行っているか 始める前に比べて食い違ったら偽"""
        return self._readback is not None

    def frame(self, index: int, frame_number: int, reserve: Callable[[], None]) -> list[_Frame]:
        """``frame_number`` を合成し、渡せるようになったコマを返す（0 か 1 枚）

        ``reserve`` は書き込みの席を取る 絵を手元へ出す直前に呼ぶ
        """
        readback = self._readback
        if readback is None:
            reserve()
            return [(index, frame_number, self._renderer.render(frame_number))]
        with self._renderer.context:
            self._renderer.compose(frame_number)
            texture = self._renderer.compositor.resolved_texture()
            with _gpu_color_failures():
                readback.push(texture, (index, frame_number))
            if not readback.full:
                return []
            reserve()
            with _gpu_color_failures():
                (done, number), image = readback.pop()
        return [(done, number, image)]

    def drain(self, reserve: Callable[[], None]) -> Iterator[_Frame]:
        """読み戻している途中のコマを、合成した順に出す"""
        while self._readback is not None and self._readback.pending:
            reserve()
            with self._renderer.context, _gpu_color_failures():
                (index, frame_number), image = self._readback.pop()
            yield index, frame_number, image

    def release(self) -> None:
        """読み戻しのバッファを返す 何度呼んでもよい 返した後は CPU の道で書く"""
        readback, self._readback = self._readback, None
        if readback is not None:
            with self._renderer.context:
                readback.release()


@contextmanager
def _gpu_color_failures() -> Iterator[None]:
    """書き出しの途中で GPU の色変換や読み戻しを駆動が断ったら :class:`_GpuColorError` にする

    素の GL の例外のまま出すと、CPU でなら書ける書き出しが丸ごと失敗する
    """
    try:
        yield
    except (ShaderError, GLLibraryError) as exc:
        raise _GpuColorError(f"GPU の色変換が書き出しの途中で使えなくなった ({exc})") from exc


def _release_texture_quietly(texture: Texture) -> None:
    """確かめに使ったテクスチャを返す 返すのを駆動が断っても、記録に残すだけにする

    比べた結果はもう出ている 返せなかっただけで GPU をやめると、確かめに通った機械でも
    遅い CPU の道になる
    """
    try:
        texture.release()
    except (ShaderError, GLLibraryError):
        _log.warning("GPU の色変換を確かめたテクスチャを返せなかった", exc_info=True)


def _discard_quietly(readback: YuvReadback[tuple[int, int]]) -> None:
    """使わないと決めた読み戻しを返す 返すのを駆動が断っても、記録に残すだけにする

    もう CPU の道で書くと決めた後なので、返せなくても書き出しは続けられる 投げると、
    CPU でなら書けた書き出しが始まる前に素の GL のエラーで失敗する
    """
    try:
        readback.release()
    except (ShaderError, GLLibraryError):
        _log.warning("使わない GPU の読み戻しを返せなかった", exc_info=True)


def _release_quietly(source: _FrameSource) -> None:
    """失敗で抜ける途中に読み戻しを返す 返すのを駆動が断っても、記録に残すだけにする

    投げると、抜ける理由になった元の失敗がこの GL のエラーに差し替わる
    """
    try:
        source.release()
    except (ShaderError, GLLibraryError):
        _log.warning("書き出しの後片付けで GPU の読み戻しを返せなかった", exc_info=True)


#: GPU の変換を確かめるときの読み戻しの印 合成したコマの印（通し番号は 0 から）と重ならない
_CHECK_TAG = (-1, -1)


def _check_picture(width: int, height: int) -> np.ndarray:
    """GPU の変換を確かめる ``width`` x ``height`` の RGBA 毎回同じ絵

    上半分は 1 行おき・1 列おきの縞 縦の間引きの重みと端の扱いが違うと、ここでずれる
    下半分は隣と関係の無い色 色差の間引き方や係数が違うと、ここがいちばん大きくずれる
    大きさを書き出しと同じにするのは、yuv420p の U と V の面の境目が大きさで動くため
    小さな絵で確かめると、境目の位置を間違える駆動を見逃す
    """
    image = np.random.default_rng(372).integers(0, 256, (height, width, 4), dtype=np.uint8)
    top = image[: height // 2]
    top[...] = 0
    top[0::2, :, 0] = 255
    top[1::2, :, 1] = 255
    top[:, 0::2, 2] = 200
    image[..., 3] = 255
    return image


def _agrees(
    readback: YuvReadback[tuple[int, int]], pixel_format: str, width: int, height: int
) -> bool:
    """``readback`` の変換が、CPU の変換と :data:`COLOR_TOLERANCE` まで揃うか

    GL コンテキストが current な状態で呼ぶ 駆動がここで断ったときも偽を返す
    書き出しごと失敗させると、今まで CPU で書き出せていた機械で書けなくなる
    """
    picture = _check_picture(width, height)
    try:
        texture = Texture(width, height, srgb=False)
    except (ShaderError, GLLibraryError):
        return False
    # 作ってから上げる from_array で一度に作ると、上げる所で断られたときに作った 1 枚が
    # 手元に残らず返せない 書き出すたびに GPU のメモリが 1 枚ぶん（4K で 33MB）ずつ減る
    # GL のコンテキストを返すときに一緒に消えるかは駆動しだいなので、それには頼らない
    try:
        texture.upload(picture)
        readback.push(texture.handle, _CHECK_TAG)
        tag, planes = readback.pop()
    except (ShaderError, GLLibraryError):
        return False
    finally:
        _release_texture_quietly(texture)
    expected = bt709_planes(picture, pixel_format)
    if tag != _CHECK_TAG or planes.shape != expected.shape:
        return False
    difference = np.abs(planes.astype(np.int16) - expected.astype(np.int16))
    return int(difference.max()) <= COLOR_TOLERANCE


#: 書き込みスレッドへ渡す品物 ``None`` は「もう来ない」の合図
_Item = _Frame | None


class _WritePipeline:
    """GPU の合成と、CPU の書き込みを別のスレッドで重ねる

    書き出しの内訳は :data:`MEASURED_EXPORT_MS` を見る 前の 2 つ（合成・読み戻し）が
    GPU を待つ所で、後ろの 2 つ（色変換・エンコード + mux）が CPU の所
    直列にすると、CPU が動いている間ずっと GPU が遊んでいる

    ``depth`` が 0 なら、スレッドを作らずその場で書く（設定で切れるようにするため）
    1 以上なら、**書き込み中の 1 枚に加えて ``depth`` 枚**まで手元に置く
    席（:meth:`reserve`）で数えるので、合成の側が描いてから渡すまでの間も含まれる

    失敗したときに**黙って取りこぼさない**のがこの作りの肝
    - 書き込みスレッドが投げた例外は覚えておき、:meth:`close` で投げ直す
    - 失敗した後も品物を受け取り続ける 受け取りをやめると、合成の側が
      いっぱいのキューへ ``put`` したまま永久に止まる
    - 席は書き終わったかどうかに関わらず返す 返さないと、失敗した後に
      :meth:`reserve` で止まる
    """

    def __init__(self, write: Callable[[int, int, np.ndarray], None], depth: int) -> None:
        self._write = write
        self._depth = max(0, depth)
        self._error: BaseException | None = None
        # 席は「書き込み中の 1 枚」ぶん多く用意する depth と同じにすると、
        # 深さ 1 が実質直列（書き終わるまで次を描けない）になる
        self._slots = threading.Semaphore(self._depth + 1) if self._depth else None
        self._queue: queue.Queue[_Item] = queue.Queue(maxsize=self._depth + 2)
        self._thread: threading.Thread | None = None

    @property
    def failed(self) -> bool:
        """書き込み側が失敗したか 真なら合成を続けても意味が無い"""
        return self._error is not None

    def __enter__(self) -> _WritePipeline:
        if self._depth > 0:
            self._thread = threading.Thread(
                target=self._run, name="sashimono-export-writer", daemon=True
            )
            self._thread.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        # 合成の側が中止や例外で抜けたときも、必ずスレッドを終わらせてから戻る
        # 終わらせないと、書きかけのファイルを消す側とスレッドが同じコンテナを
        # 取り合い、FFmpeg の中で落ちる
        self.close(reraise=kind is None)

    def reserve(self) -> None:
        """合成を始める前に、1 枚ぶんの席を取る 空くまで待つ

        描いてから :meth:`submit` で待つ作りにすると、キューに入っている分と
        書き込み中の分に加えて、手元の 1 枚が余分に残る 4K では 1 枚 33MB あり、
        設定した枚数より多く抱えることになる
        """
        if self._slots is not None:
            self._slots.acquire()

    def submit(self, index: int, frame_number: int, image: np.ndarray) -> None:
        if self._thread is None:
            self._write(index, frame_number, image)
            return
        # 席は :meth:`reserve` で取ってある ここで待つことは普通は無い
        self._queue.put((index, frame_number, image))

    def close(self, *, reraise: bool = True) -> None:
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join()
            self._thread = None
        if reraise and self._error is not None:
            error = self._error
            self._error = None
            raise error

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                # すでに失敗していれば捨てるだけ 受け取りは続ける（上の説明のとおり）
                if self._error is None:
                    self._write(*item)
            except BaseException as error:
                self._error = error
            finally:
                # 席は必ず返す 失敗したときに返さないと、合成の側が reserve で止まる
                if self._slots is not None:
                    self._slots.release()


def _add_audio(
    container: av.container.OutputContainer,
    codec: str,
    settings: ExportSettings,
    mixer: AudioMixer,
) -> av.audio.stream.AudioStream:
    """音声の道を作る 作れなければ :class:`ExportError`

    映像のエンコーダの失敗（次の候補へ移れる）とは分ける 音のエンコーダが使えないのは
    映像のコーデックを替えても直らないので、やり直すと同じ所でもう 1 度落ちるまで待たされる
    """
    try:
        stream = cast(
            "av.audio.stream.AudioStream",
            container.add_stream(codec, rate=_audio_rate(codec, mixer.sample_rate)),
        )
    except (av.error.FFmpegError, ValueError) as exc:
        raise ExportError(_AUDIO_CODEC_FAILED.format(codec=codec, error=exc)) from exc
    if codec not in _LOSSLESS_AUDIO:
        stream.bit_rate = settings.audio_bitrate
    return stream


#: 音声だけの書き出しで 1 度に混ぜるフレームの数の目安（秒） 1 コマずつ混ぜると、呼ぶたびの
#: 手間（トラックとクリップをたどる）が音の長さより重くなる 長くすると中止と進み具合が遅れる
_AUDIO_BLOCK_SECONDS = 1


def _export_audio(
    project: Project,
    settings: ExportSettings,
    chosen: ExportFormat,
    start: int,
    end: int,
    progress: Callable[[float], None] | None,
    should_cancel: Callable[[], bool] | None,
) -> Path:
    """音声だけを書き出す（#527） 描く係も GL も作らず、ミキサだけで書く

    鳴る物が無ければ断る 無音のファイルを書き上げると、書き出せたと思って配ってしまう
    音は映像付きの書き出しと同じミキサ・同じ出力段（:func:`_to_audio_frame` のクリッピング）を通る
    別に組むと、音声だけ書き出した BGM と動画の音が違う
    """
    if not has_sound(project):
        raise ExportError(
            tr_later(
                "鳴る物が無いので、音声だけの形式では書き出せない"
                " 音のクリップを置くか、映像の形式を選ぶ"
            )
        )
    codec = _audio_codec(settings, chosen)
    total = end - start
    # 混ぜる単位はフレームの区切りに合わせる 映像付きと同じ区切りで混ぜ、時刻を同じ式で出す
    step = max(1, round(float(project.rate.fps) * _AUDIO_BLOCK_SECONDS))
    settings.path.parent.mkdir(parents=True, exist_ok=True)
    mixer = AudioMixer(project, smooth_history=settings.smooth_history)
    try:
        try:
            container = av.open(str(settings.path), mode="w")
        except (av.error.FFmpegError, OSError) as exc:
            raise ExportError(_OPEN_FAILED.format(path=settings.path, error=exc)) from exc
        with container:
            audio = _add_audio(container, codec, settings, mixer)
            fifo = av.audio.fifo.AudioFifo()
            cursor = 0
            for first in range(start, end, step):
                if should_cancel is not None and should_cancel():
                    raise ExportError(CANCELLED_MESSAGE)
                count = min(step, end - first)
                cursor = _write_audio(container, audio, fifo, mixer, first, cursor, count)
                if progress is not None:
                    progress((first + count - start) / total)
            if should_cancel is not None and should_cancel():
                raise ExportError(CANCELLED_MESSAGE)
            _flush_audio(container, audio, fifo)
    except BaseException:
        # 例外でもキャンセルでも、書きかけを残さない
        settings.path.unlink(missing_ok=True)
        raise
    finally:
        mixer.close()
    return settings.path


def _write_audio(
    container: av.container.OutputContainer,
    stream: av.audio.stream.AudioStream,
    fifo: av.audio.fifo.AudioFifo,
    mixer: AudioMixer,
    frame_number: int,
    cursor: int,
    frames: int = 1,
) -> int:
    """``frames`` フレーム分の音声を FIFO へ流し、エンコーダが要求する粒度で切り出す

    AAC は 1024 サンプル単位でしか受け取らない 映像のフレーム境界とは
    一致しないので、FIFO を挟んで詰め替える 戻り値は次の書き込み位置
    """
    block = mixer.render_frames(frame_number, frames)
    if len(block) == 0:
        return cursor

    frame = _to_audio_frame(block, mixer.sample_rate, mixer.channels)
    # PTS を付けないと、エンコーダが時刻を持たないパケットを出して多重化に失敗する
    frame.time_base = Fraction(1, mixer.sample_rate)
    frame.pts = cursor
    fifo.write(frame)

    frame_size = stream.codec_context.frame_size or 1024
    while True:
        chunk = fifo.read(frame_size)
        if chunk is None:
            break
        container.mux(stream.encode(chunk))
    return cursor + len(block)


def _flush_audio(
    container: av.container.OutputContainer,
    stream: av.audio.stream.AudioStream,
    fifo: av.audio.fifo.AudioFifo,
) -> None:
    remainder = fifo.read()
    if remainder is not None:
        container.mux(stream.encode(remainder))
    container.mux(stream.encode(None))


def _to_audio_frame(
    samples: np.ndarray, sample_rate: int, channels: int
) -> av.audio.frame.AudioFrame:
    """``(サンプル数, チャンネル数)`` の float32 を PyAV のフレームへ

    出力段でここだけクリッピングする 合成の途中で頭打ちにすると、後段の
    調整で潰れた音しか扱えなくなる
    """
    clipped = np.clip(samples, -1.0, 1.0).astype(np.float32)
    planar = np.ascontiguousarray(clipped.T)
    frame = av.audio.frame.AudioFrame.from_ndarray(planar, format="fltp", layout=_LAYOUTS[channels])
    frame.sample_rate = sample_rate
    return frame
