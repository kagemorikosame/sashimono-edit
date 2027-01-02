""".sme プロジェクトファイルの読み書き

JSON にしているのは、外部ツールと AI エージェントから素直に扱えるようにするため
バイナリにすると、AI がプロジェクトを直接読んで状況を把握することも、ユーザーが
壊れたファイルを手で直すこともできなくなる

秒は必ず ``"1001/30000"`` のような分数文字列で書き出す 浮動小数にすると保存と
読み込みを繰り返すだけで値が動く
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import stat
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO

from sashimono import native
from sashimono.core.i18n import tr
from sashimono.core.io.atomic import (
    CopiedOut,
    Expected,
    TargetChangedError,
    extended_acl,
    write_atomic,
)
from sashimono.core.io.bounded import read_bounded
from sashimono.core.io.folder_pin import is_pinned
from sashimono.core.model import (
    CAMERA_KIND,
    DEFAULT_NOTE_COLOR,
    AnimatedValue,
    AudioStreamInfo,
    Author,
    Blending,
    Clip,
    ClipId,
    Effect,
    EffectId,
    GeneratedSource,
    GroupId,
    Interpolation,
    Keyframe,
    LayerMode,
    Marker,
    MediaDefaults,
    MediaId,
    MediaItem,
    Note,
    NoteId,
    PackedSpan,
    ParamValue,
    Project,
    ProjectSettings,
    Scene,
    SceneId,
    SegmentId,
    Stroke,
    StrokeId,
    StyleGuide,
    SubtitleOrigin,
    Timeline,
    Track,
    TrackId,
    TrackKind,
    Transcript,
    TranscriptSegment,
    VideoStreamInfo,
    Word,
    new_note_id,
)
from sashimono.core.model.easing import CURVES
from sashimono.core.timebase import FrameRate

__all__ = [
    "AVIUTL2_FORMAT_VERSION",
    "FORMAT_NAME",
    "FORMAT_VERSION",
    "LEGACY_SUFFIXES",
    "NEWER_KINDS",
    "NEWER_PARAMS",
    "NEWER_PARAM_NEEDS",
    "NEWER_PARAM_RANGES",
    "NEWEST_FORMAT_VERSION",
    "NOTES_FORMAT_VERSION",
    "PRE_UPGRADE_SUFFIX",
    "ProjectFileError",
    "checked_older_format",
    "clip_from_json",
    "clip_to_json",
    "effect_from_json",
    "effect_to_json",
    "is_older_format",
    "json_text",
    "keep_pre_upgrade_copy",
    "load_project",
    "media_defaults_from_json",
    "media_defaults_to_json",
    "project_from_dict",
    "project_to_dict",
    "project_version",
    "save_project",
    "source_from_json",
    "source_to_json",
    "style_guide_from_json",
    "style_guide_to_json",
    "too_large_to_save",
    "uses_newer",
    "written_version",
]

#: 対になっていない代用符号 1 文字
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def json_text(value: Any, *, indent: int | None = 2, default: Any = None) -> str:
    r"""日本語を読めるまま JSON の文字にする 対になっていない代用符号だけは ``\uXXXX`` で書く

    AviUtl1 のダイアログの ``"\255"`` のように、UTF-8 で読めないバイトを持つ値は、
    そのバイトを ``surrogateescape`` の形（U+DC80〜U+DCFF の 1 文字）で文字の中に持つ
    ``ensure_ascii=False`` のまま UTF-8 で書くとそこで ``UnicodeEncodeError`` になり、
    プロジェクトごと保存できない ファイル全体を ``ensure_ascii=True`` にすると日本語が
    すべて ``\uXXXX`` になって読めなくなるので、その文字だけを逃がす
    ``json.loads`` は ``\udcff`` を同じ 1 文字へ戻すので、読み直すと元の値のまま
    （JSON の中で代用符号が出るのは文字の中だけなので、置き換えても形は崩れない）
    """
    text = json.dumps(value, ensure_ascii=False, indent=indent, default=default)
    return _LONE_SURROGATE.sub(lambda found: f"\\u{ord(found[0]):04x}", text)


FORMAT_NAME = "sashimono-project"
#: 2 でシーン（``scenes`` と ``Clip.scene_id``）とグループ（``Clip.group_id``）を足した
#: 1 の本体は 2 を開くと「更新してください」と言う（シーンを黙って捨てて開くと、
#: 置いたシーンが何も映らない穴になり、保存し直すとシーンごと消える）
#: 3 で重ね合わせの方法（``settings.blending``）を足した（Issue #65） 2 までの本体は項目を
#: 知らないので、sRGB で混ぜる作品をリニアで描き、保存し直すと項目ごと消えて見た目が変わる
#: 黙って変えるより「更新してください」で止める方がよいので、版を上げた
#: 4 で絵を止める時刻（``Clip.hold_at``）を足した（Issue #115） 3 までの本体は項目を
#: 知らないので、止めた絵が動き出す（素材の終わりの後は何も映らなくなる）うえ、保存し直すと
#: 項目ごと消える 3 と同じ理由で版を上げた 3 までのファイルは止めないクリップとして開く
#: 5 で素材の中の時刻を素材の頭から数えるようにした（Issue #123） 頭が 0 の素材は何も
#: 変わらない 頭が 0 より後ろの素材は、4 までは PTS そのままで数えていて、ふつうに置くと
#: 頭の絵が止まったまま音も鳴らなかった MP3（頭が 0.025 秒）の音は 25ms 早く鳴るようになる
#: 版を上げたのは映像の終わり（``VideoStreamInfo.end_time``）のため 4 のファイルの値は
#: PTS そのままで、頭 5 秒・長さ 2 秒の素材なら 7 秒と書いてある 版を分けないと、読む側が
#: どちらの数え方か見分けられず、テンプレートを置いたときに映像の終わりの後で絵を止めて
#: 何も映らなくなる 4 までのファイルは映像の終わりを持たない素材として開く（絵を止める
#: 所で素材を開き直して取る :func:`sashimono.compat.catalog.gather_media`）
#: ``source_in`` と ``hold_at`` はそのまま読む 直すには素材を開いて頭の時刻を知る必要があり、
#: ここ（コア層）では開けない 頭が 0 の素材ではもともと正しい 頭が 0 より後ろの素材で、
#: 手で素材の中の位置を頭の時刻ぶん後ろへずらして映るようにしていたクリップは、5 で開くと
#: その分だけ後ろを読む（ずらさずに置いたクリップは、ここで初めて正しく映る）
#: 6 でフィルタのクリップ（生成オブジェクト ``filter`` Issue #27）を足した 項目の形は
#: 変わらない（生成オブジェクトの種類の文字列が 1 つ増えただけ）が、5 までの本体は
#: 種類を知らないので、下の絵に掛かるはずのエフェクトを黙って描かず、何も無い所として
#: 扱う 3 と同じく「更新してください」で止める方がよいので版を上げた
#: 5 までのファイルはフィルタを持たないので、何も直さずにそのまま読める
#: 7 で混合トラック（トラックの種類 ``mixed``）と、そこで読むクリップの
#: ``audio_stream`` ``show_picture``、置き方の方式（``settings.layer_mode``）を足した
#: （Issue #27） 6 までの本体は種類を知らないので「未知のトラック種別」で開けないか、
#: 項目を捨てて音の鳴らないクリップにする 3 と同じく「更新してください」で止める
#: 6 までのファイルは混合トラックを持たないので、分ける方式のまま何も直さずに読める
#: 8 で字幕を音声ストリームごとに持つようにした（素材の ``transcripts`` 利用者の要望）
#: 7 までの本体は項目を知らず、字幕の無い素材として開いて、保存し直すと字幕が消える
#: 3 と同じく「更新してください」で止める 7 までのファイルの ``transcript`` は、1 本目の
#: 音声の字幕として読む（前は素材に 1 つで、起こしたのは 1 本目の音だったため）
#: 9 でテキストの縁取りの層（生成オブジェクトの ``strokes`` #272 #273）を足した 8 までの本体は
#: 項目を捨てて開くうえ、層へ移したテキストは前からの縁取りの太さを 0 にしてあるので、
#: 縁が 1 本も無い字になり、保存し直すと層ごと消える 3 と同じく「更新してください」で止める
#: 8 までのファイルは層を持たないので、何も直さずに読める（前からの項目のまま同じ絵で描く）
#: 10 でテキストの塗り・影・縁取りの層の色のグラデーション（中身の ``fill_*`` ``shadow_fill_*``
#: と層の ``fill_*`` #312）を足した 9 までの本体は項目を知らずに単色の色で描くので、
#: グラデーションの字が黙って 1 色になる（色の欄はグラデーションの間は画面に出ないので、
#: 何色になるかも本人には分からない） 3 と同じく「更新してください」で止める
#: 9 までのファイルは項目を持たないので、何も直さずに読める（単色のまま同じ絵で描く）
#: 同じ 10 で図形の塗りのグラデーション（中身の ``fill_*``）と、エフェクトの「グラデーション」
#: 「模様で塗る」の色のバーの並び（``gradient`` #364）も足した 10 はまだどの公開版も書いて
#: いない（0.2.2 までは 9）ので版を分けない 並びが空（既定）の間は前からの色の項目で描くので、
#: 9 までのファイルと読み込んだ作品は何も直さずに同じ絵で読める
#: 同じ 10 で編集の方針（``style_guide`` #343）も足した 同じ理由で版を分けない 9 までの本体は
#: 10 を「更新してください」で止めるので、方針を黙って捨てて保存し直すことは無い 方針は
#: 決めたときだけ書く 9 までのファイルと方針の無いファイルは、空の方針（決めていない）で読む
#: 同じ 10 で作った声の表記（``credits`` #335）も足した 同じ理由で版を分けない 声を作ったとき
#: だけ書く 9 までのファイルと表記の無いファイルは、表記なしで読む
#: 0.2.10 の AviUtl2 互換（#592〜#606）で足した物は、使った作品だけ :data:`AVIUTL2_FORMAT_VERSION`
#: で書く 使わない作品はこの 10 のまま書き、0.2.9 でも開ける 一律に上げると、通常の保存の
#: 控え・自動の退避・エイリアスまで前の版で開けなくなり、0.2.10 を試して戻る人の作品が
#: 前の版に戻れない（PR #643 の承認時の講評）
#: 使った物で決まる一番低い版で書く（:func:`written_version`）
FORMAT_VERSION = 10

#: 0.2.10 の AviUtl2 互換で足した物（:data:`NEWER_KINDS`・:data:`NEWER_PARAMS`）を使う作品の版
#: 足したのは効果の効き方（``manner``）とその効き方で使う欄・新しい効果と生成物（粒子化・
#: モーションブラー・ライト・風景・周辺ボケ光量・カメラ制御と 3D）・変形の奥行きと傾ける順・
#: 四隅の変形の AviUtl2 の読み方・反転の 透明度を反転・部分フィルタの縦の境目のぼかし・
#: グループ制御の対象から外す設定（``Clip.group_target``）など
#: 10 までの本体は欄を知らずに捨て、知らない種類を黙って描かないので、AviUtl2 から読んだ作品が
#: 違う見た目で開き、そのまま書き出せてしまう 3 と同じく「更新してください」で止める
#: 11 は 0.2.10 の作りかけの間に書いた番号で、公開版は書いていない 段を 1 つにまとめた後も
#: 読む（作りかけの版で保存した手元の作品を開けるように） 11 は 12 で足した物の一部しか持た
#: ないので、何も直さずに読める 10 までのファイルも何も直さずに読める
AVIUTL2_FORMAT_VERSION = 12

#: タイムラインのメモ（#690）を 1 つでも置いた作品の版 0.2.10 までの本体はメモの欄を知らずに
#: 捨てて開き、保存し直すとメモが全部消えるので「更新してください」で止める
#: メモの無い作品は今までの版（10 か 12）のまま書き、前の版でも開ける
#: 12 までのファイルはメモ無しで、何も直さずに読める
NOTES_FORMAT_VERSION = 13

#: この本体が読める一番新しい版 これより新しい物は断る
NEWEST_FORMAT_VERSION = NOTES_FORMAT_VERSION

#: 0.2.10 で足したエフェクトと生成物の種類 10 を読む本体は知らずに描かない
#: 名前は effects の物と同じ（コア層は effects を import しないので文字で持つ）
#: 0.2.9 の種類の一覧（``tests/fixtures/specs_0_2_9.json``）と今の一覧を試験で比べ、足した種類が
#: ここに無ければ落とす 手で並べるだけだと、足した効果を数え忘れて前の版へ黙って届く
NEWER_KINDS: frozenset[str] = frozenset(
    {
        # 粒子化（#600）・モーションブラー（#603）・#594 の本体のフィルタ
        "dissolve",
        "motion_blur",
        "light",
        "noise_reduction",
        "deinterlace",
        "offscreen",
        "lua_script",
        # 風景の生成物と周辺ボケ光量（#595）
        "snow",
        "rain",
        "clouds",
        "water_surface",
        "flare",
        "lens_flare",
        "scanlines",
        "vignette",
        # AviUtl2 の パーティクル出力（#595） 粒が生まれた時の値で動く
        "particle_output",
        # カメラ制御（#592） 10 を読む本体はカメラを知らず、受け持つ物を平らに並べて描く
        CAMERA_KIND,
        # 3D の光・ブルーム・カメラの動き・材質・カメラ制御オプション・立体と変形と、
        # ランダム小物配置・モデルファイル（#592） 10 を読む本体は知らず、光の無い平らな絵か
        # 何も無い所を黙って描く カメラ制御の無い作品でも、使えば 12 で書く（#654 の講評）
        "light_directional",
        "light_spot",
        "light_point",
        "light_ambient",
        "light_bloom",
        "camera_shake",
        "camera_orbit",
        "camera_dolly_zoom",
        "material_3d",
        "camera_option",
        "shape_cube_3d",
        "shape_sphere_3d",
        "deform_3d",
        "props_3d",
        "model_3d",
    }
)
#: 0.2.10 で前からある種類に足した欄と、10 を読む本体と同じ絵になる値（その欄の既定） 種類ごと
#: 既定の外の値を使う欄が 1 つでもあれば 12 で書く 既定のままの欄は前の本体でも同じ絵になる
#: 値は書いた JSON の形（数・真偽・色の並び） 選択の欄は選べる値の並びで、頭が既定 並びに無い
#: 文字は描く側が既定へ戻すので数えない（選択の欄は値の並びを持たないと、知らない効き方の名前
#: まで 12 で書く） 既定の効き方（``native``）は前の見た目なので、効き方の欄でそろえた見た目を
#: 変えない（保存済みの作品は前の絵のまま開く）
#: 0.2.9 の欄の一覧と試験で比べ、足した欄がここに無ければ落とす
#: 変形の奥行きと傾ける順は欄の組み合わせで決まるので、表とは別に見る（:func:`_uses_depth`）
#: 縦の境目のぼかしは境目のぼかしが効く時だけ数える（:data:`NEWER_PARAM_NEEDS`）
NEWER_PARAMS: dict[str, dict[str, object]] = {
    "audio_fade": {"manner": ("native", "aviutl")},
    "blur": {"aspect": 0.0},
    "color_key": {"manner": ("native", "aviutl"), "luma_range": 400.0, "chroma_range": 400.0},
    "color_shift": {
        "manner": ("native", "aviutl"),
        "pair": ("rg_a", "rb_a", "gb_a", "rg_b", "rb_b", "gb_b"),
    },
    "crash": {"manner": ("native", "aviutl")},
    "edge_detect": {
        "manner": ("native", "aviutl"),
        "threshold": 0.0,
        "luma_edges": True,
        "alpha_edges": False,
        "color": [1.0, 1.0, 1.0, 1.0],
    },
    "fill": {"manner": ("native", "aviutl")},
    "flip": {"alpha": False},
    "glow": {
        "manner": ("native", "aviutl_glow", "aviutl_light"),
        "shape": ("cross4", "normal", "cross6", "cross8", "cross10", "cross12", "line"),
        "angle": 25.0,
        "blur": 1.0,
        "spread": 50.0,
        "ratio": 100.0,
        "light_only": False,
    },
    "inout_blur": {"manner": ("native", "aviutl"), "spread": 0.0},
    "inout_getup": {"manner": ("native", "aviutl"), "force": 0.0},
    "lens_blur": {
        "manner": ("native", "aviutl"),
        "light": 0.0,
        "shape": ("circle", "square", "hexagon", "pentagon", "triangle", "star"),
    },
    "luminance_key": {"manner": ("native", "aviutl")},
    "mesh_deform": {"absolute": False, "amount": 100.0, "triangles": 0.0},
    "noise": {
        "manner": ("native", "aviutl"),
        "noise_type": ("type1", "type2", "type3", "type4", "type5", "type6"),
        "blend": ("alpha", "brightness"),
        "period_x": 1.0,
        "period_y": 1.0,
        "threshold": 0.0,
    },
    "partial_filter": {"feather_aspect": 100.0, "manner": ("native", "aviutl")},
    "polar": {"manner": ("native", "aviutl"), "zoom": 100.0, "rotation": 0.0},
    "random_move": {
        "manner": ("native", "aviutl", "aviutl_tremble"),
        "angle": 0.0,
        "period": 1.0,
        "random_strength": True,
    },
    "reel_spin": {"manner": ("native", "aviutl"), "blur": 0.0, "sideways": False},
    "region_blur": {"feather_aspect": 100.0, "manner": ("native", "aviutl")},
    "repeat_opacity": {
        "manner": ("native", "aviutl"),
        "rate": 1.0,
        "duty": 50.0,
        "rise": 100.0,
        "fall": 100.0,
    },
    # 変形の奥行きと傾ける順（#592） 組み合わせで見るので、この 3 つは :func:`_uses_depth` が数える
    "transform": {"manner": ("native", "aviutl"), "pos_z": 0.0, "anchor_z": 0.0},
    # カメラ制御の深度ぼけ（#653） カメラ制御は種類で 12 になるが、種類の表から外しても深度ぼけを
    # 使う作品を 10 で書かないよう欄でも数える
    CAMERA_KIND: {"depth_blur": 0.0},
}
#: 足した欄が絵に効くのに要る欄 この欄が 0 の間は、足した欄をどう動かしても絵は同じ
#: 縦の倍率は境目のぼかしの幅に掛かるので、ぼかしが 0 なら縦も横も 0 のまま 種類と値だけで
#: 決めると、ぼかし 0 の部分フィルタ（AviUtl2 から読んだ長方形でも縦横比から縦の倍率は入る）
#: まで前の版で読めなくなる
NEWER_PARAM_NEEDS: dict[str, str] = {"feather_aspect": "feather"}
#: 変形で、組み合わせで見る欄（:func:`_uses_depth`） 表の既定と比べると、AviUtl2 から読んだ
#: 傾けない変形（どれも ``aviutl`` を持つ）まで 12 になる
_TRANSFORM_DEPTH_FIELDS = frozenset({"manner", "pos_z", "anchor_z"})

#: 映像の終わり（``end_time``）を素材の頭から数え始めた版 これより前の値は捨てる
MEDIA_CLOCK_VERSION = 5

#: プロジェクトファイルの拡張子
SUFFIX = ".sme"

# 旧名を残す: ここから（名前の一括置換でも書き換えない 古い版のファイルを読むのに要る）
#: 読むときだけ受け付ける、昔の名前と拡張子
#:
#: 公開前に ``NovaEdit`` から、公開後に商標の都合で ``Kumiki`` から改名した
#: 手元に保存済みのものがあるので、**読む側だけ**受ける 書くときは常に新しい名前で
#: 書く ここから消すと、改名前に作った作品が「プロジェクトファイルではない」で開けなくなる
LEGACY_FORMAT_NAMES = ("kumiki-project", "novaedit-project")
LEGACY_SUFFIXES = (".kmk", ".nvep")
# 旧名を残す: ここまで


class ProjectFileError(Exception):
    """プロジェクトファイルが読めない、または想定した形をしていない"""


# --- 基本型 ---------------------------------------------------------------


def _fraction_to_json(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def _fraction_from_json(value: object, field: str) -> Fraction:
    """分数の項目を読む 書くのは常に ``"分子/分母"`` の文字、既定値だけ整数

    真偽値は ``int`` の仲間なので、断らないと ``true`` が 1（秒・倍・分の 1 秒）として
    読めてしまう こちらが真偽値を書くことは無く、どの分数の項目（時刻・速さ・長さ・
    時間の単位・フレームレート）でも壊れたファイルなので、読み替えずに断る
    """
    if isinstance(value, bool):
        raise ProjectFileError(f"{field} が分数ではない: {value!r}")
    if isinstance(value, str):
        try:
            return Fraction(value)
        except (ValueError, ZeroDivisionError) as exc:
            raise ProjectFileError(f"{field} が分数として読めない: {value!r}") from exc
    if isinstance(value, int):
        return Fraction(value)
    raise ProjectFileError(f"{field} が分数ではない: {value!r}")


def _rate_to_json(rate: FrameRate) -> str:
    return f"{rate.num}/{rate.den}"


def _rate_from_json(value: object, field: str) -> FrameRate:
    fraction = _fraction_from_json(value, field)
    return FrameRate(fraction.numerator, fraction.denominator)


def _require(data: object, field: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ProjectFileError(f"{field} がオブジェクトではない")
    return data


def _get_int(data: dict[str, Any], key: str, default: int | None = None) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ProjectFileError(f"{key} が整数ではない: {value!r}")
    return value


def _get_str(data: dict[str, Any], key: str, default: str = "") -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ProjectFileError(f"{key} が文字列ではない: {value!r}")
    return value


def _get_bool(data: dict[str, Any], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ProjectFileError(f"{key} が真偽値ではない: {value!r}")
    return value


def _get_float(data: dict[str, Any], key: str, default: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ProjectFileError(f"{key} が数値ではない: {value!r}")
    try:
        result = float(value)
    except OverflowError:
        # float に収まらない桁の整数 OverflowError のまま返すと、壊れたファイルとして
        # 断らずに開く所ごと落ちる
        raise ProjectFileError(f"{key} が大きすぎる数") from None
    if not math.isfinite(result):
        # JSON の読み込みは NaN と Infinity を受けてしまう 通すと描画や音の計算が壊れる
        raise ProjectFileError(f"{key} が有限の数ではない: {value!r}")
    return result


def _get_list(data: dict[str, Any], key: str) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise ProjectFileError(f"{key} が配列ではない: {value!r}")
    return value


# --- エフェクト -----------------------------------------------------------


#: 曲線の名前（``curve``）を持てる補間方法
_EASINGS = frozenset({Interpolation.EASE_IN, Interpolation.EASE_OUT, Interpolation.EASE_IN_OUT})


def _keyframe_to_json(keyframe: Keyframe) -> dict[str, Any]:
    data: dict[str, Any] = {
        "frame": keyframe.frame,
        "value": keyframe.value,
        "interpolation": keyframe.interpolation.value,
    }
    if keyframe.control_points is not None:
        data["control_points"] = list(keyframe.control_points)
    if keyframe.curve:
        # 空のときは書かない 曲線の無いキーフレームの形を、前の版の保存と同じに保つ
        data["curve"] = keyframe.curve
    return data


def _keyframe_from_json(raw: object) -> Keyframe:
    data = _require(raw, "keyframe")
    name = _get_str(data, "interpolation", Interpolation.LINEAR.value)
    try:
        interpolation = Interpolation(name)
    except ValueError as exc:
        raise ProjectFileError(f"未知の補間方法: {name!r}") from exc

    points_raw = data.get("control_points")
    control_points: tuple[float, float, float, float] | None = None
    if points_raw is not None:
        if not isinstance(points_raw, list) or len(points_raw) != 4:
            raise ProjectFileError(f"control_points は 4 要素の配列: {points_raw!r}")
        a, b, c, d = (float(v) for v in points_raw)
        if not all(math.isfinite(value) for value in (a, b, c, d)):
            # 非有限の制御点は補間を通して描画へ流れ、GL の値が壊れる
            raise ProjectFileError(f"control_points に扱えない数がある: {points_raw!r}")
        control_points = (a, b, c, d)

    curve = _get_str(data, "curve", "")
    if curve and curve not in CURVES:
        raise ProjectFileError(f"未知の曲線: {curve!r}")
    if curve and interpolation not in _EASINGS:
        raise ProjectFileError(f"曲線の名前はイージングの点にだけ付く: {name!r} に {curve!r}")

    return Keyframe(
        frame=_get_int(data, "frame"),
        value=_get_float(data, "value", 0.0),
        interpolation=interpolation,
        control_points=control_points,
        curve=curve,
    )


def _param_to_json(value: ParamValue) -> Any:
    if isinstance(value, AnimatedValue):
        # アニメーションしていない値は素の数値で書く プロジェクトファイルの
        # 大半はこちらなので、これだけでファイルサイズがかなり変わる
        if not value.is_animated:
            return {"static": value.static}
        return {
            "static": value.static,
            "keyframes": [_keyframe_to_json(k) for k in value.keyframes],
        }
    if isinstance(value, tuple):
        return list(value)
    return value


def _fits_float(value: int) -> bool:
    """float に収まる整数か 収まらない桁は float() が OverflowError を投げる"""
    try:
        float(value)
    except OverflowError:
        return False
    return True


def _param_from_json(raw: object) -> ParamValue:
    if isinstance(raw, dict):
        keyframes = tuple(_keyframe_from_json(k) for k in _get_list(raw, "keyframes"))
        return AnimatedValue(static=_get_float(raw, "static", 0.0), keyframes=keyframes)
    if isinstance(raw, list):
        try:
            values = tuple(float(v) for v in raw)
        except OverflowError:
            raise ProjectFileError("パラメータに大きすぎる数がある") from None
        if not all(math.isfinite(v) for v in values):
            raise ProjectFileError(f"パラメータに有限でない数がある: {raw!r}")
        return values
    if isinstance(raw, int) and not isinstance(raw, bool) and not _fits_float(raw):
        # 素の整数も float に収まらない桁なら断る 描く所で数の欄として読むと例外で止まる
        raise ProjectFileError("パラメータが大きすぎる数")
    if isinstance(raw, bool | int | str):
        return raw
    raise ProjectFileError(f"パラメータとして読めない値: {raw!r}")


def _params_to_json(params: dict[str, ParamValue]) -> dict[str, Any]:
    return {name: _param_to_json(value) for name, value in params.items()}


def _params_from_json(raw: object, field: str) -> dict[str, ParamValue]:
    if not isinstance(raw, dict):
        raise ProjectFileError(f"{field} がオブジェクトではない: {raw!r}")
    return {name: _param_from_json(value) for name, value in raw.items()}


def effect_to_json(effect: Effect) -> dict[str, Any]:
    """エフェクト 1 つを辞書へ プリセットの保存でも使う"""
    return {
        "id": effect.id,
        "kind": effect.kind,
        "enabled": effect.enabled,
        # 偽でも書く 項目が無いことを「印を知らない前の本体が書いた」の目印に使う
        # （:func:`_promote_placed_volume`） 版は上げない 前の本体は知らない項目を捨てて開く
        "fixed": effect.fixed,
        "params": _params_to_json(effect.params),
    }


def effect_from_json(raw: object) -> Effect:
    """:func:`effect_to_json` の逆"""
    data = _require(raw, "effect")
    return Effect(
        kind=_get_str(data, "kind"),
        params=_params_from_json(data.get("params", {}), "params"),
        enabled=_get_bool(data, "enabled", True),
        id=EffectId(_get_str(data, "id")),
        fixed=_get_bool(data, "fixed", False),
    )


#: 素材を置いたときに音声のクリップへ付く音量調整の種類
#: :data:`sashimono.core.commands.insert.VOLUME_EFFECT_KIND` と同じ値 読み書きの層から
#: 命令の層を読まないためにここへも書き、食い違わないことは試験で見る
_PLACED_VOLUME_KIND = "audio_volume"


def _promote_placed_volume(
    effects: tuple[Effect, ...], raw_effects: list[Any], *, media_clip: bool
) -> tuple[Effect, ...]:
    """前の本体が素材を置いたときに付けた音量調整を、固定の項目へ格上げする

    #145 から、素材を置くと音声のクリップの先頭へ音量調整が付く そのころは固定の印が
    無かったので、そのままだと外せるふつうのエフェクトとして開く 後で固定の音量調整が
    足されると同じ物が 2 つ並び、どちらが最初からある欄か分からなくなる

    見分け方は 音声トラックの素材のクリップで、先頭のエフェクトが音量調整で、その書き物に
    印の項目が無い（前の本体が書いた）こと 映像トラックのクリップには置いたときに何も
    付かないので、そこの音量調整は本人が足した物 格上げすると外せなくなる 値は見ない
    置いた後で音量を動かした物も、置いたときに付いた物に変わりはない
    #145 より前に音声のクリップの先頭へ自分で足した音量調整も格上げされるが、
    それもクリップの音量の欄として扱って困らない（無効にはできる）
    """
    if not media_clip or not effects or not raw_effects:
        return effects
    first, raw_first = effects[0], raw_effects[0]
    if first.kind != _PLACED_VOLUME_KIND or not isinstance(raw_first, dict):
        return effects
    if "fixed" in raw_first or any(e.fixed for e in effects):
        return effects
    return (replace(first, fixed=True), *effects[1:])


def source_to_json(source: GeneratedSource) -> dict[str, Any]:
    """生成オブジェクトを辞書へ プリセットとエイリアスの保存でも使う

    縁取りの層は持つときだけ書く 層の無いテキスト（ほとんどの作品）の書き物を前と同じにして、
    差分を見たときに関係の無い行が増えないようにする
    """
    written: dict[str, Any] = {"kind": source.kind, "params": _params_to_json(source.params)}
    if source.strokes:
        written["strokes"] = [_stroke_to_json(stroke) for stroke in source.strokes]
    return written


def source_from_json(raw: object) -> GeneratedSource:
    data = _require(raw, "source")
    return GeneratedSource(
        kind=_get_str(data, "kind"),
        params=_params_from_json(data.get("params", {}), "source.params"),
        # 版 8 までは項目が無い 層を持たないテキストは前からの縁取りの項目で描くので、
        # 何も移さずに読めば前と同じ絵になる
        strokes=tuple(_stroke_from_json(entry) for entry in _get_list(data, "strokes")),
    )


def _stroke_to_json(stroke: Stroke) -> dict[str, Any]:
    return {
        "id": stroke.id,
        "enabled": stroke.enabled,
        "params": _params_to_json(stroke.params),
        "effects": [effect_to_json(effect) for effect in stroke.effects],
    }


def _stroke_from_json(raw: object) -> Stroke:
    data = _require(raw, "stroke")
    stroke_id = _get_str(data, "id")
    return Stroke(
        params=_params_from_json(data.get("params", {}), "stroke.params"),
        enabled=_get_bool(data, "enabled", True),
        effects=tuple(effect_from_json(entry) for entry in _get_list(data, "effects")),
        # 手で書いたファイルで ID が無いときは振る 空の ID が 2 つあると、片方を消したつもりで
        # 両方消える
        **({"id": StrokeId(stroke_id)} if stroke_id else {}),
    )


# --- 字幕 -----------------------------------------------------------------


def _transcript_to_json(transcript: Transcript) -> dict[str, Any]:
    return {
        "language": transcript.language,
        "model": transcript.model,
        "segments": [
            {
                "id": segment.id,
                "start": _fraction_to_json(segment.start),
                "end": _fraction_to_json(segment.end),
                "text": segment.text,
                "speaker": segment.speaker,
                "edited": segment.edited,
                "words": [
                    {
                        "start": _fraction_to_json(word.start),
                        "end": _fraction_to_json(word.end),
                        "text": word.text,
                    }
                    for word in segment.words
                ],
            }
            for segment in transcript.segments
        ],
    }


def _transcript_from_json(raw: object) -> Transcript:
    data = _require(raw, "transcript")
    segments = []
    for entry in _get_list(data, "segments"):
        segment_data = _require(entry, "segment")
        speaker = segment_data.get("speaker")
        if speaker is not None and not isinstance(speaker, str):
            raise ProjectFileError(f"speaker が文字列ではない: {speaker!r}")
        words = tuple(
            Word(
                start=_fraction_from_json(_require(w, "word")["start"], "word.start"),
                end=_fraction_from_json(_require(w, "word")["end"], "word.end"),
                text=_get_str(_require(w, "word"), "text"),
            )
            for w in _get_list(segment_data, "words")
        )
        segments.append(
            TranscriptSegment(
                start=_fraction_from_json(segment_data.get("start"), "segment.start"),
                end=_fraction_from_json(segment_data.get("end"), "segment.end"),
                text=_get_str(segment_data, "text"),
                words=words,
                speaker=speaker,
                edited=_get_bool(segment_data, "edited", False),
                id=SegmentId(_get_str(segment_data, "id")),
            )
        )
    return Transcript(
        segments=tuple(segments),
        language=_get_str(data, "language"),
        model=_get_str(data, "model"),
    )


# --- 素材 -----------------------------------------------------------------


def _relative_place(path: Path, base: Path | None) -> dict[str, str]:
    """作品のフォルダから見た素材の場所（#447） 書けないときは空

    作品と素材をフォルダごと別の場所や別の PC へ移しても、同じ並びなら見つけられるように、
    絶対の場所と一緒に書く 別のドライブにある素材は相対の場所で表せないので書かない
    """
    if base is None or not path.is_absolute():
        return {}
    try:
        relative = os.path.relpath(path, base)
    except ValueError:
        return {}
    return {"relative": Path(relative).as_posix()}


def _media_to_json(item: MediaItem, base: Path | None = None) -> dict[str, Any]:
    return {
        "id": item.id,
        "path": str(item.path),
        **_relative_place(Path(item.path), base),
        "duration": _fraction_to_json(item.duration),
        "display_name": item.display_name,
        "video_streams": [
            {
                "index": stream.index,
                "width": stream.width,
                "height": stream.height,
                "frame_rate": _rate_to_json(stream.frame_rate),
                "time_base": _fraction_to_json(stream.time_base),
                "codec": stream.codec,
                "pixel_format": stream.pixel_format,
                "rotation": stream.rotation,
                "end_time": (
                    _fraction_to_json(stream.end_time) if stream.end_time is not None else None
                ),
                "color_transfer": stream.color_transfer,
                "color_primaries": stream.color_primaries,
            }
            for stream in item.video_streams
        ],
        "audio_streams": [
            {
                "index": stream.index,
                "sample_rate": stream.sample_rate,
                "channels": stream.channels,
                "time_base": _fraction_to_json(stream.time_base),
                "codec": stream.codec,
                "language": stream.language,
            }
            for stream in item.audio_streams
        ],
        "transcripts": [
            {"stream": index, "transcript": _transcript_to_json(transcript)}
            for index, transcript in item.transcripts
        ],
        # 持ち出し用パッケージで範囲だけを入れた素材のときだけ書く（#445） 前の本体は項目を
        # 知らずに捨てて開く（範囲の外を断らないだけで、絵と時刻は同じ） 版を上げて開けなく
        # するより、開けて編集できる方が困らない
        **(
            {
                "packed": [
                    [_fraction_to_json(span.start), _fraction_to_json(span.end)]
                    for span in item.packed
                ]
            }
            if item.packed
            else {}
        ),
        # 置き方の既定（#524）は覚えたときだけ書く 版は上げない 前の本体は項目を捨てて開き、
        # 絵も音も変わらない（次に置くときの初めの値が無くなるだけ） 版を上げて前の本体で
        # 開けなくするほどの損ではない
        **(
            {"defaults": media_defaults_to_json(item.defaults)}
            if item.defaults is not None and not item.defaults.is_empty
            else {}
        ),
    }


def media_defaults_to_json(defaults: MediaDefaults) -> dict[str, Any]:
    """置き方の既定（#524）を辞書へ 作品の素材と、本人の置き場（アプリ全体）の両方で使う"""
    written: dict[str, Any] = {
        "picture": [effect_to_json(effect) for effect in defaults.picture],
        "sounds": [
            {"stream": index, "effects": [effect_to_json(effect) for effect in effects]}
            for index, effects in defaults.sounds
        ],
    }
    if defaults.opacity is not None:
        written["opacity"] = defaults.opacity
    if defaults.native_size is not None:
        written["native_size"] = defaults.native_size
    if defaults.offset is not None:
        written["offset"] = _fraction_to_json(defaults.offset)
    return written


def media_defaults_from_json(raw: object) -> MediaDefaults:
    """:func:`media_defaults_to_json` の逆 形の違う物は :class:`ProjectFileError`

    中のエフェクトの値の形の違い（数の欄に配列など）で出る :class:`ValueError` と
    :class:`TypeError` もここでまとめて直す 出したままだと、作品を開く側が既定だけを
    捨てられずに作品ごと開けなくなる
    """
    try:
        return _media_defaults(raw)
    except ProjectFileError:
        raise
    except (ValueError, TypeError) as error:
        raise ProjectFileError(f"置き方の既定が壊れている: {error}") from error


def _media_defaults(raw: object) -> MediaDefaults:
    data = _require(raw, "defaults")
    sounds = []
    for entry in _get_list(data, "sounds"):
        pair = _require(entry, "sound")
        effects = tuple(effect_from_json(effect) for effect in _get_list(pair, "effects"))
        sounds.append((_get_int(pair, "stream"), effects))
    opacity = data.get("opacity")
    if opacity is not None and (isinstance(opacity, bool) or not isinstance(opacity, int | float)):
        raise ProjectFileError(f"opacity が数ではない: {opacity!r}")
    native_size = data.get("native_size")
    if native_size is not None and not isinstance(native_size, bool):
        raise ProjectFileError(f"native_size が真偽ではない: {native_size!r}")
    offset = data.get("offset")
    return MediaDefaults(
        picture=tuple(effect_from_json(effect) for effect in _get_list(data, "picture")),
        opacity=None if opacity is None else float(opacity),
        native_size=native_size,
        sounds=tuple(sorted(sounds, key=lambda pair: pair[0])),
        offset=None if offset is None else _fraction_from_json(offset, "offset"),
    )


def _media_place(
    data: dict[str, Any], base: Path | None, relative_first: bool, exists: Callable[[Path], bool]
) -> Path:
    """素材の場所 絶対の場所と、作品のフォルダから見た相対の場所（#447）のうち、ある方

    どちらも無ければ絶対の場所（見つからない素材の知らせに、元の場所として出す）
    相対の場所を先に見るかは本人の設定（``Preferences.media_relative_first``） 既定は前と同じ
    絶対の場所が先 作品のフォルダを写して別の作品にした人は、写した先の素材を指してほしい
    ことがあり、人によって答えが違う
    """
    absolute = Path(_get_str(data, "path"))
    relative = data.get("relative")
    if base is None or not isinstance(relative, str) or not relative:
        return absolute
    near = Path(os.path.normpath(base / relative))
    order = (near, absolute) if relative_first else (absolute, near)
    for place in order:
        if exists(place):
            return place
    return absolute


def _media_from_json(
    raw: object,
    version: int,
    base: Path | None = None,
    relative_first: bool = False,
    exists: Callable[[Path], bool] = Path.is_file,
) -> MediaItem:
    data = _require(raw, "media")
    video_streams = []
    for s in _get_list(data, "video_streams"):
        stream_data = _require(s, "video_stream")
        # 項目が無いのは、映像の終わりを覚える前に取り込んだ素材 コンテナの長さで代わりにする
        # 版 4 の値は PTS そのままの数え方（:data:`MEDIA_CLOCK_VERSION`） 頭が 0 より後ろの
        # 素材では今の数え方と頭の時刻ぶん違い、どの素材がそうかはファイルからは分からないので、
        # 覚える前の素材と同じ扱いにする 使う所（絵を止める時刻を決める所）が開き直して取る
        end_raw = stream_data.get("end_time") if version >= MEDIA_CLOCK_VERSION else None
        video_streams.append(
            VideoStreamInfo(
                index=_get_int(stream_data, "index"),
                width=_get_int(stream_data, "width"),
                height=_get_int(stream_data, "height"),
                frame_rate=_rate_from_json(stream_data.get("frame_rate"), "frame_rate"),
                time_base=_fraction_from_json(stream_data.get("time_base"), "time_base"),
                codec=_get_str(stream_data, "codec"),
                pixel_format=_get_str(stream_data, "pixel_format"),
                rotation=_get_int(stream_data, "rotation", 0),
                end_time=(
                    _fraction_from_json(end_raw, "end_time") if end_raw is not None else None
                ),
                # 項目が無いのは、色の印を覚える前に取り込んだ素材 印が無い物として読む
                # 描き方は印に関係なく同じなので、絵は変わらない（HDR の印が出ないだけ）
                color_transfer=_get_str(stream_data, "color_transfer"),
                color_primaries=_get_str(stream_data, "color_primaries"),
            )
        )

    audio_streams = []
    for s in _get_list(data, "audio_streams"):
        stream_data = _require(s, "audio_stream")
        language = stream_data.get("language")
        if language is not None and not isinstance(language, str):
            raise ProjectFileError(f"language が文字列ではない: {language!r}")
        audio_streams.append(
            AudioStreamInfo(
                index=_get_int(stream_data, "index"),
                sample_rate=_get_int(stream_data, "sample_rate"),
                channels=_get_int(stream_data, "channels"),
                time_base=_fraction_from_json(stream_data.get("time_base"), "time_base"),
                codec=_get_str(stream_data, "codec"),
                language=language,
            )
        )

    item = MediaItem(
        path=_media_place(data, base, relative_first, exists),
        duration=_fraction_from_json(data.get("duration", 0), "duration"),
        video_streams=tuple(video_streams),
        audio_streams=tuple(audio_streams),
        display_name=_get_str(data, "display_name"),
        id=MediaId(_get_str(data, "id")),
        packed=_packed_from_json(data),
        defaults=_defaults_or_none(data.get("defaults")),
    )
    # 7 までは素材に 1 つ（1 本目の音声の字幕） 8 からは音声ストリームごと
    legacy = data.get("transcript")
    if legacy is not None:
        item = item.with_transcript(_transcript_from_json(legacy))
    for entry in _get_list(data, "transcripts"):
        pair = _require(entry, "transcript")
        item = item.with_transcript(
            _transcript_from_json(pair.get("transcript")), _get_int(pair, "stream")
        )
    return item


def _defaults_or_none(raw: object) -> MediaDefaults | None:
    """素材の置き方の既定（#524） 無いか壊れていれば ``None``

    壊れていても作品は開く 既定は次に置くときの初めの値でしかなく、そのために作品ごと
    開けなくすると、編集したクリップまで触れなくなる
    """
    if raw is None:
        return None
    try:
        return media_defaults_from_json(raw)
    except ProjectFileError:
        return None


def _packed_from_json(data: dict[str, Any]) -> tuple[PackedSpan, ...]:
    """持ち出し用パッケージに入っている区間（#445） 無ければ空（素材の全体がある）"""
    spans = []
    for raw in _get_list(data, "packed"):
        if not isinstance(raw, list) or len(raw) != 2:
            raise ProjectFileError(f"packed の区間の形が違う: {raw!r}")
        spans.append(
            PackedSpan(_fraction_from_json(raw[0], "packed"), _fraction_from_json(raw[1], "packed"))
        )
    return tuple(spans)


# --- タイムライン ---------------------------------------------------------


def clip_to_json(clip: Clip) -> dict[str, Any]:
    written: dict[str, Any] = {
        "id": clip.id,
        "timeline_start": clip.timeline_start,
        "duration": clip.duration,
        "media_id": clip.media_id,
        "source": source_to_json(clip.source) if clip.source is not None else None,
        "source_in": _fraction_to_json(clip.source_in),
        "stream_index": clip.stream_index,
        "speed": _fraction_to_json(clip.speed),
        "hold_at": _fraction_to_json(clip.hold_at) if clip.hold_at is not None else None,
        "opacity": _param_to_json(clip.opacity),
        "blend_mode": clip.blend_mode,
        "link_group": clip.link_group,
        "scene_id": clip.scene_id,
        "group_id": clip.group_id,
        "clip_to_below": clip.clip_to_below,
        "audio_stream": clip.audio_stream,
        "show_picture": clip.show_picture,
        "enabled": clip.enabled,
        "effects": [effect_to_json(e) for e in clip.effects],
        "after_effects": [effect_to_json(e) for e in clip.after_effects],
    }
    if clip.native_size:
        # 真のときだけ書く 項目が無いことを「画面に収めて描いていた前の版」の目印にする
        # 版は上げない 前の本体は知らない項目を捨てて開き、画面に収めて描く（見た目は
        # 変わるが開ける） 版を上げると、前の本体では開くことさえできなくなる
        written["native_size"] = True
    if not clip.group_target:
        # 外したときだけ書く 前の本体は項目を捨てて動かしてしまうので、書いた作品は新しい版に
        # する（:func:`_leaves_groups`） 使わない作品の版は変わらない
        written["group_target"] = False
    if clip.subtitle_origin is not None:
        # あるときだけ書く 版は上げない 前の本体は知らない項目を捨てて開き、ただの
        # テキストとして扱う（字幕の誤植の直しで一緒に直らないだけ）
        origin = clip.subtitle_origin
        written["subtitle_origin"] = {
            "media_id": origin.media_id,
            "stream": origin.stream,
            "segment_id": origin.segment_id,
        }
    return written


def _subtitle_origin_from_json(raw: object) -> SubtitleOrigin | None:
    """:func:`clip_to_json` の ``subtitle_origin`` 無ければ ``None``（手で置いた物と前の版）"""
    if raw is None:
        return None
    data = _require(raw, "subtitle_origin")
    media_id = data.get("media_id")
    if media_id is not None and not isinstance(media_id, str):
        raise ProjectFileError(f"subtitle_origin.media_id が文字列ではない: {media_id!r}")
    return SubtitleOrigin(
        media_id=MediaId(media_id) if media_id is not None else None,
        stream=_get_int(data, "stream", 0),
        segment_id=SegmentId(_get_str(data, "segment_id")),
    )


def clip_from_json(raw: object, *, on_audio_track: bool = False) -> Clip:
    """:func:`clip_to_json` の逆

    ``on_audio_track`` は置かれているトラックが音声トラックか 前の本体が素材を置いたときに
    付けた音量調整を見分けるのに使う（:func:`_promote_placed_volume`） トラックの外で読む
    エイリアスでは偽のまま
    """
    data = _require(raw, "clip")
    media_id = data.get("media_id")
    if media_id is not None and not isinstance(media_id, str):
        raise ProjectFileError(f"media_id が文字列ではない: {media_id!r}")
    link_group = data.get("link_group")
    if link_group is not None and not isinstance(link_group, str):
        raise ProjectFileError(f"link_group が文字列ではない: {link_group!r}")
    scene_id = data.get("scene_id")
    if scene_id is not None and not isinstance(scene_id, str):
        raise ProjectFileError(f"scene_id が文字列ではない: {scene_id!r}")
    group_id = data.get("group_id")
    if group_id is not None and not isinstance(group_id, str):
        raise ProjectFileError(f"group_id が文字列ではない: {group_id!r}")

    opacity = _param_from_json(data.get("opacity", {"static": 1.0}))
    if not isinstance(opacity, AnimatedValue):
        raise ProjectFileError(f"opacity がアニメーション値ではない: {opacity!r}")

    source_raw = data.get("source")
    # 版 3 までは項目が無い そのころは絵を止める仕組みが無かったので、止めないで開く
    hold_raw = data.get("hold_at")
    # 版 6 までは項目が無い 混合トラックが無く、どちらも読まれないので既定で開く
    audio_stream = data.get("audio_stream")
    if audio_stream is not None and (
        not isinstance(audio_stream, int) or isinstance(audio_stream, bool)
    ):
        raise ProjectFileError(f"audio_stream が整数ではない: {audio_stream!r}")
    raw_effects = _get_list(data, "effects")
    effects = _promote_placed_volume(
        tuple(effect_from_json(e) for e in raw_effects),
        raw_effects,
        media_clip=on_audio_track
        and media_id is not None
        and source_raw is None
        and scene_id is None,
    )
    return Clip(
        timeline_start=_get_int(data, "timeline_start"),
        duration=_get_int(data, "duration"),
        media_id=MediaId(media_id) if media_id is not None else None,
        source=source_from_json(source_raw) if source_raw is not None else None,
        source_in=_fraction_from_json(data.get("source_in", 0), "source_in"),
        stream_index=_get_int(data, "stream_index", 0),
        speed=_fraction_from_json(data.get("speed", 1), "speed"),
        hold_at=_fraction_from_json(hold_raw, "hold_at") if hold_raw is not None else None,
        effects=effects,
        after_effects=tuple(effect_from_json(e) for e in _get_list(data, "after_effects")),
        opacity=opacity,
        blend_mode=_get_str(data, "blend_mode", "normal"),
        link_group=GroupId(link_group) if link_group is not None else None,
        scene_id=SceneId(scene_id) if scene_id is not None else None,
        group_id=GroupId(group_id) if group_id is not None else None,
        clip_to_below=_get_bool(data, "clip_to_below", False),
        audio_stream=audio_stream,
        show_picture=_get_bool(data, "show_picture", True),
        enabled=_get_bool(data, "enabled", True),
        id=ClipId(_get_str(data, "id")),
        # 項目が無ければ画面に収める（:func:`clip_to_json`）
        native_size=_get_bool(data, "native_size", False),
        subtitle_origin=_subtitle_origin_from_json(data.get("subtitle_origin")),
        group_target=_get_bool(data, "group_target", True),
    )


def _track_to_json(track: Track) -> dict[str, Any]:
    return {
        "id": track.id,
        "kind": track.kind.value,
        "name": track.name,
        "locked": track.locked,
        "muted": track.muted,
        "solo": track.solo,
        "height": track.height,
        "volume_db": track.volume_db,
        "pan": track.pan,
        "effects": [effect_to_json(e) for e in track.effects],
        "clips": [clip_to_json(c) for c in track.clips],
    }


def _track_from_json(raw: object) -> Track:
    data = _require(raw, "track")
    kind_name = _get_str(data, "kind")
    try:
        kind = TrackKind(kind_name)
    except ValueError as exc:
        raise ProjectFileError(f"未知のトラック種別: {kind_name!r}") from exc

    return Track(
        kind=kind,
        name=_get_str(data, "name"),
        clips=tuple(
            clip_from_json(c, on_audio_track=kind is TrackKind.AUDIO)
            for c in _get_list(data, "clips")
        ),
        effects=tuple(effect_from_json(e) for e in _get_list(data, "effects")),
        locked=_get_bool(data, "locked", False),
        muted=_get_bool(data, "muted", False),
        solo=_get_bool(data, "solo", False),
        height=_get_int(data, "height", 60),
        volume_db=_get_float(data, "volume_db", 0.0),
        pan=_get_float(data, "pan", 0.0),
        id=TrackId(_get_str(data, "id")),
    )


def _timeline_to_json(timeline: Timeline) -> dict[str, Any]:
    return {
        "rate": _rate_to_json(timeline.rate),
        "tracks": [_track_to_json(t) for t in timeline.tracks],
        "markers": [
            {"frame": m.frame, "label": m.label, "color": m.color} for m in timeline.markers
        ],
        "work_area": list(timeline.work_area) if timeline.work_area is not None else None,
        # 置いたときだけ書く メモを使わない作品のファイルは前と同じ中身のまま
        **({"notes": [_note_to_json(note) for note in timeline.notes]} if timeline.notes else {}),
    }


def _note_to_json(note: Note) -> dict[str, Any]:
    return {
        "id": note.id,
        "frame": note.frame,
        "duration": note.duration,
        "text": note.text,
        "color": note.color,
        "ai_readable": note.ai_readable,
        "author": note.author.value,
    }


def _notes_from_json(data: dict[str, Any]) -> tuple[Note, ...]:
    """メモを読む 位置・色・長さの中身は確かめない（目印と同じ 確かめるのは変えるとき）

    ID が無いか重なる物（手で写して増やした作品）には新しい ID を付ける そのまま持つと、
    1 つを消したつもりで同じ ID のメモが全部消える
    """
    notes: list[Note] = []
    taken: set[NoteId] = set()
    for raw in _get_list(data, "notes"):
        entry = _require(raw, "note")
        note_id = NoteId(_get_str(entry, "id"))
        if not note_id or note_id in taken:
            note_id = new_note_id()
        taken.add(note_id)
        try:
            author = Author(_get_str(entry, "author", Author.PERSON.value))
        except ValueError:
            # 知らない作者の 1 つのために作品ごと開けなくしない
            author = Author.PERSON
        notes.append(
            Note(
                frame=_get_int(entry, "frame"),
                duration=max(0, _get_int(entry, "duration", 0)),
                text=_get_str(entry, "text"),
                color=_get_str(entry, "color", DEFAULT_NOTE_COLOR),
                ai_readable=_get_bool(entry, "ai_readable", True),
                author=author,
                id=note_id,
            )
        )
    return tuple(sorted(notes, key=lambda note: note.frame))


def _timeline_from_json(raw: object) -> Timeline:
    data = _require(raw, "timeline")
    work_area_raw = data.get("work_area")
    work_area: tuple[int, int] | None = None
    if work_area_raw is not None:
        if not isinstance(work_area_raw, list) or len(work_area_raw) != 2:
            raise ProjectFileError(f"work_area は 2 要素の配列: {work_area_raw!r}")
        work_area = (int(work_area_raw[0]), int(work_area_raw[1]))

    markers = tuple(
        Marker(
            frame=_get_int(_require(m, "marker"), "frame"),
            label=_get_str(_require(m, "marker"), "label"),
            color=_get_str(_require(m, "marker"), "color", "#ffcc00"),
        )
        for m in _get_list(data, "markers")
    )
    return Timeline(
        rate=_rate_from_json(data.get("rate"), "rate"),
        tracks=tuple(_track_from_json(t) for t in _get_list(data, "tracks")),
        markers=markers,
        work_area=work_area,
        notes=_notes_from_json(data),
    )


# --- プロジェクト ---------------------------------------------------------


def style_guide_to_json(guide: StyleGuide) -> dict[str, Any]:
    """編集の方針（#343）を JSON にできる辞書へ 本人の設定（新しい作品の方針）も同じ形で書く"""
    return {
        "fonts": list(guide.fonts),
        "colors": list(guide.colors),
        "subtitles": guide.subtitles,
        "tempo": guide.tempo,
        "effects": list(guide.effects),
        "notes": guide.notes,
    }


def style_guide_from_json(raw: object) -> StyleGuide:
    """:func:`style_guide_to_json` の出力から方針を戻す 形が違えば :class:`ProjectFileError`

    中身（色の書き方・長さ）は確かめない 確かめるのは変えるとき（:class:`SetStyleGuide`）
    読むときに断ると、手で書き換えた 1 色のために作品ごと開けなくなる（目印の色と同じ扱い）
    """
    data = _require(raw, "style_guide")

    def names(key: str) -> tuple[str, ...]:
        items = _get_list(data, key)
        if not all(isinstance(item, str) for item in items):
            raise ProjectFileError(f"style_guide の {key} に文字列でない物がある")
        return tuple(items)

    return StyleGuide(
        fonts=names("fonts"),
        colors=names("colors"),
        subtitles=_get_str(data, "subtitles"),
        tempo=_get_str(data, "tempo"),
        effects=names("effects"),
        notes=_get_str(data, "notes"),
    )


def project_to_dict(project: Project, *, base: Path | None = None) -> dict[str, Any]:
    """プロジェクトを JSON にできる辞書へ ``base`` は作品のファイルを置くフォルダ

    ``base`` を渡すと、素材ごとにそこから見た相対の場所も書く（#447）
    """
    settings = project.settings
    extra: dict[str, Any] = {}
    if not project.style_guide.empty:
        # 決めたときだけ書く 方針を使わない作品のファイルは前と同じ中身のまま
        extra["style_guide"] = style_guide_to_json(project.style_guide)
    if project.credits:
        # 表記（#335）も作ったときだけ書く 声を作らない作品のファイルは前と同じ中身のまま
        extra["credits"] = list(project.credits)
    written: dict[str, Any] = {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "name": project.name,
        "settings": {
            "width": settings.width,
            "height": settings.height,
            "frame_rate": _rate_to_json(settings.frame_rate),
            "sample_rate": settings.sample_rate,
            "channels": settings.channels,
            "color_space": settings.color_space,
            "blending": settings.blending,
            "layer_mode": settings.layer_mode,
        },
        "media": [_media_to_json(m, base) for m in project.media],
        "timeline": _timeline_to_json(project.timeline),
        "scenes": [
            {"id": scene.id, "name": scene.name, "timeline": _timeline_to_json(scene.timeline)}
            for scene in project.scenes
        ],
        **extra,
    }
    written["version"] = written_version(written)
    return written


def _json_number(raw: object) -> list[float]:
    """書いた欄の値（素の数・真偽・``{"static", "keyframes"}``）が描くときに取る数

    キーがあれば静止の値は使われないのでキーの値だけ 真偽は描く側と同じく 1 と 0
    """
    if isinstance(raw, bool | int | float):
        return [float(raw)]
    if isinstance(raw, dict):
        keys = raw.get("keyframes")
        if isinstance(keys, list) and keys:
            return [
                float(key["value"])
                for key in keys
                if isinstance(key, dict) and isinstance(key.get("value"), int | float)
            ]
        static = raw.get("static")
        if isinstance(static, int | float):
            return [float(static)]
    return []


#: 0.2.10 で描くようになった変形の欄（#592） 0 でなければ 10 までの本体と違う絵になる
_DEPTH_PARAMS = ("pos_z", "anchor_z")


def _nonzero(value: ParamValue | None) -> bool:
    """数の欄が 0 でない値を持つか キーフレームがあれば静止の値は使われないので見ない

    素の値は描く側（:meth:`~sashimono.effects.spec.TrackSpec.coerce`）と同じく数へ直して見る
    真偽は 1 と 0 で、真偽を外すと ``pos_z: true``（描く側は Z = 1）を 10 の版で書き、10 までの
    本体で奥行きの無い絵になる（#650 の CodeRabbit） float に収まらない整数は描く側が既定（0）
    へ戻すので数えない
    """
    if isinstance(value, AnimatedValue):
        if value.keyframes:
            return any(keyframe.value != 0.0 for keyframe in value.keyframes)
        return value.static != 0.0
    if not isinstance(value, bool | int | float):
        return False
    try:
        return float(value) != 0.0
    except OverflowError:
        return False


def _uses_depth(params: dict[str, Any]) -> bool:
    """書いた変形の欄（``params``）が、0.2.10 で描くようになった欄（:data:`_DEPTH_PARAMS` と傾ける
    順）を既定の外で使うか（#592） 書いた辞書から :func:`written_version` が呼ぶ

    切った効果も数える 10 までの本体で開いて入れ直すと、奥行きを無視した絵になる
    傾ける順（``manner``）は X 軸と Y 軸の両方で**同時に**傾けるときだけ絵を変えるので、
    そのときだけ数える AviUtl2 から読んだ物はどれも ``aviutl`` を持ち、傾けない物まで 12 に
    すると、10 を読む版で同じ絵になる作品まで開けなくなる 両方の欄がどこかで 0 でないだけで
    数えると、X で傾けてから戻し、その後に Y で傾ける動き（どの時刻も 1 軸だけ）まで 12 になる
    """
    # 書いた値を読む時と同じ形（キーフレームの曲線・瞬間移動）へ戻してから見る 書いた辞書の
    # 数だけで見ると、瞬間移動で 1 軸ずつ傾ける動きまで 2 軸で傾くと数える 読めない値は
    # 読む所が断るので、ここでは数えない
    values: dict[str, ParamValue] = {}
    for name in (*_DEPTH_PARAMS, "rotation_x", "rotation_y"):
        if name in params:
            try:
                values[name] = _param_from_json(params[name])
            except ProjectFileError:
                continue
    if any(_nonzero(values.get(name)) for name in _DEPTH_PARAMS):
        return True
    manner = params.get("manner")
    return (
        isinstance(manner, str)
        and manner != "native"
        and _both_nonzero(values.get("rotation_x"), values.get("rotation_y"))
    )


def _both_nonzero(first: ParamValue | None, second: ParamValue | None) -> bool:
    """2 つの数の欄が同じ時刻に両方 0 でないことがあるか

    両方のキーフレームの位置で区切り、区切りの点と、点の間（どちらの欄も 1 つの区間の中）を
    1 つずつ見る 点の間の値は区間の両端の値から決まる 間で 0 を横切る曲線は 0 でないと見る
    （横切る 1 点だけ 1 軸になっても、その前後は 2 軸なので数えて困らない）
    区切りは前から 1 度だけなめ、各軸の今いる区間も一緒に進める 区切りごとに値を先頭から
    引くと、キーの多い作品で保存と自動退避のたびに 2 乗の時間が掛かる
    """
    if not (_nonzero(first) and _nonzero(second)):
        return False
    frames = sorted(
        {
            keyframe.frame
            for value in (first, second)
            if isinstance(value, AnimatedValue)
            for keyframe in value.keyframes
        }
    )
    if not frames:
        return True
    one, other = _Axis(first), _Axis(second)
    for index, frame in enumerate(frames):
        one.reach(frame)
        other.reach(frame)
        if one.at(frame) != 0.0 and other.at(frame) != 0.0:
            return True
        if index + 1 < len(frames):
            following = frames[index + 1]
            if one.between(frame, following) and other.between(frame, following):
                return True
    return False


class _Axis:
    """:func:`_both_nonzero` が区切りを前から進めながら見る 1 つの欄

    ``reach`` で今の区切りを含む区間（左のキー）まで進める 戻らないので、区切りは小さい順に渡す
    """

    def __init__(self, value: ParamValue | None) -> None:
        self._value = value
        self._keys = value.keyframes if isinstance(value, AnimatedValue) else ()
        self._left = 0

    def reach(self, frame: int) -> None:
        keys = self._keys
        while self._left + 1 < len(keys) and keys[self._left + 1].frame <= frame:
            self._left += 1

    def at(self, frame: int) -> float:
        """区切り ``frame`` での値（:meth:`AnimatedValue.at` と同じ値）"""
        keys = self._keys
        if not keys:
            return _value_at(self._value, frame)
        if frame <= keys[0].frame:
            return keys[0].value
        if frame >= keys[-1].frame:
            return keys[-1].value
        # 挟む 2 つだけの値にして引く 先頭から区間を探し直さない
        pair = AnimatedValue(0.0, (keys[self._left], keys[self._left + 1]))
        return pair.at(frame)

    def between(self, start: int, end: int) -> bool:
        """``start`` と ``end`` の間（両端を除く 間にキーは無い）で 0 でない値を取りうるか

        瞬間移動の区間は左の値のまま 動く区間は両端が 0 のときだけ間も 0（どの曲線も両端の
        差を掛けて動く）
        """
        keys = self._keys
        if not keys:
            return _value_at(self._value, start) != 0.0
        if end <= keys[0].frame:
            return keys[0].value != 0.0
        if start >= keys[-1].frame:
            return keys[-1].value != 0.0
        left, right = keys[self._left], keys[self._left + 1]
        if left.interpolation is Interpolation.HOLD:
            return left.value != 0.0
        return left.value != 0.0 or right.value != 0.0


def _value_at(value: ParamValue | None, frame: int) -> float:
    """数の欄の ``frame`` での値 数でない物は 0

    素の値は :func:`_nonzero` と同じく描く側（``TrackSpec.coerce``）と同じ数へ直す 真偽は 1 と 0
    真偽を 0 と見ると、``rotation_x: true``（描く側は 1 度）と Y の傾きを同時に使う作品を 11 で
    書く（#650 の CodeRabbit） float に収まらない整数は描く側が既定（0）へ戻す
    """
    if isinstance(value, AnimatedValue):
        return value.at(frame)
    if isinstance(value, bool | int | float):
        try:
            return float(value)
        except OverflowError:
            return 0.0
    return 0.0


def _uses_newer(entry: dict[str, Any]) -> bool:
    """書いた辞書 1 つ（エフェクトか生成物）が 0.2.10 で足した物を使うか"""
    kind = entry.get("kind")
    if not isinstance(kind, str):
        return False
    # 風景を描く内部のエフェクト（``scenery.`` で始まる）は描くときに外すが、書かれていれば
    # 10 を読む本体はそのまま描きうる
    if kind in NEWER_KINDS or kind.startswith("scenery."):
        return True
    params = entry.get("params")
    if not isinstance(params, dict):
        return False
    # 変形の奥行きと傾ける順（#592）は欄の組み合わせで決まるので、表とは別に見る
    if kind == "transform" and _uses_depth(params):
        return True
    for name, plain in NEWER_PARAMS.get(kind, {}).items():
        if kind == "transform" and name in _TRANSFORM_DEPTH_FIELDS:
            continue
        if not _differs_from(params.get(name), plain, NEWER_PARAM_RANGES.get((kind, name))):
            continue
        needed = NEWER_PARAM_NEEDS.get(name)
        if needed is None or any(value != 0.0 for value in _json_number(params.get(needed))):
            return True
    return False


def _differs_from(
    raw: object, plain: object, limits: tuple[float, float, bool] | None = None
) -> bool:
    """書いた欄の値 ``raw`` が、前の本体と同じ絵になる値 ``plain`` と違う絵を描くか

    描く側の仕様（``coerce``）と同じ読み方で見る 書き方（``"amount": 50`` と ``50.0``・
    ``"absolute": "1"`` と ``true``）で版が変わると、前の版へ違う絵が黙って届く 読めない値は
    描く側が既定へ戻すので数えない 欄が無ければ既定のまま
    ``limits`` は数の欄の範囲（:data:`NEWER_PARAM_RANGES`） 素の数は描く側と同じくこの範囲へ
    収めてから比べる
    """
    if raw is None:
        return False
    if isinstance(plain, bool):
        return _checked(raw) != plain
    if isinstance(plain, tuple):
        # 選択の欄 文字の時だけ照らす 並びに無い文字・辞書（アニメーションの値）・数は描く側が
        # 既定へ戻すので前と同じ絵 集合へ照らすと hash できない値で保存ごと落ちる
        return isinstance(raw, str) and raw in plain[1:]
    if isinstance(plain, int | float):
        return _number_differs(raw, float(plain), limits)
    return raw != plain


def _number_differs(raw: object, plain: float, limits: tuple[float, float, bool] | None) -> bool:
    """数の欄の書いた値 ``raw`` が、前の本体と同じ絵になる ``plain`` と違う絵を描くか

    素の数は描く側（``TrackSpec.coerce`` ``ValueSpec.coerce``）と同じ順で直してから比べる
    （:func:`_plain_number`） 直す前に既定へ戻る大きさで外すと、``amount: -2e30``（描く側は範囲の
    下の 0 に収める）を既定と同じと見て前の版で書く（#666 の CodeRabbit の 2 回目）
    アニメーションの値（``{"static"}``）は、整数の欄（``ValueSpec``）では描く側が受け付けずに既定へ
    戻すので数えない 数の欄では描く側が範囲へ収めないので、既定へ戻す大きさ（無限・GPU の float に
    収まらない ``TrackSpec.scaled_at``）だけを外して比べる
    キーの値が違えば、キーの間に既定と違う値が必ず出る（``2e30`` から ``-2e30`` へ動くと間で 0 を
    通る） 既定へ戻る大きさのキーを外すと、間の値を数え落とす（#666 の CodeRabbit） 値が 1 つに
    そろったキーは、曲線によらず間もその値なので静止と同じに見る
    """
    if isinstance(raw, bool | int | float):
        value = _plain_number(raw, limits)
        return value is not None and value != plain
    if limits is not None and limits[2]:
        return False
    numbers = _json_number(raw)
    if not numbers:
        return False
    if len(set(numbers)) > 1:
        return True
    (value,) = set(numbers)
    if not math.isfinite(value) or abs(value) > _GPU_FLOAT_LIMIT:
        return False
    return value != plain


def _plain_number(
    raw: bool | int | float, limits: tuple[float, float, bool] | None
) -> float | None:
    """素の数 ``raw`` を描く側が使う数へ直す 既定へ戻る時は ``None``

    整数の欄（``ValueSpec.coerce``）は整数へ切り捨ててから範囲へ収める 数の欄
    （``TrackSpec.coerce`` と ``scaled_at``）は float へ直して範囲へ収め、壊れた数と GPU の float に
    収まらない大きさを既定へ戻す 範囲の分からない欄は収めずに同じく見る
    """
    if limits is not None and limits[2]:
        low, high, _whole = limits
        try:
            whole = int(raw)
        except (OverflowError, ValueError):
            return None
        return float(min(max(whole, low), high))
    try:
        number = float(raw)
    except OverflowError:
        return None
    if limits is not None:
        low, high, _whole = limits
        number = min(max(number, low), high)
    if not math.isfinite(number) or abs(number) > _GPU_FLOAT_LIMIT:
        return None
    return number


#: :data:`NEWER_PARAMS` の数の欄の範囲（下・上・整数へ切り捨てるか） 素の数は描く側が収めるので
#: 収めてから比べる（:func:`_number_differs`） コア層は効果の仕様を読まないので同じ数を持ち、
#: 試験で効果の仕様と突き合わせる 効果として登録していない欄（カメラの制御の ``depth_blur``）は
#: 範囲で収めないので載せない
NEWER_PARAM_RANGES: dict[tuple[str, str], tuple[float, float, bool]] = {
    ("blur", "aspect"): (-100.0, 100.0, False),
    ("color_key", "luma_range"): (0.0, 4096.0, False),
    ("color_key", "chroma_range"): (0.0, 4096.0, False),
    ("edge_detect", "threshold"): (0.0, 100.0, False),
    ("glow", "angle"): (-3600.0, 3600.0, False),
    ("glow", "blur"): (0.0, 200.0, False),
    ("glow", "spread"): (0.0, 1000.0, False),
    ("glow", "ratio"): (0.0, 100.0, False),
    ("inout_blur", "spread"): (-10.0, 10.0, False),
    ("inout_getup", "force"): (-10.0, 10.0, False),
    ("lens_blur", "light"): (0.0, 60.0, False),
    ("mesh_deform", "amount"): (0.0, 100.0, False),
    ("mesh_deform", "triangles"): (0.0, 100.0, True),
    ("noise", "period_x"): (0.0, 100.0, False),
    ("noise", "period_y"): (0.0, 100.0, False),
    ("noise", "threshold"): (0.0, 100.0, False),
    ("partial_filter", "feather_aspect"): (0.0, 1000000.0, False),
    ("polar", "zoom"): (0.0, 1000.0, False),
    ("polar", "rotation"): (-3600.0, 3600.0, False),
    ("random_move", "angle"): (0.0, 360.0, False),
    ("random_move", "period"): (0.0, 600.0, False),
    ("reel_spin", "blur"): (0.0, 100.0, False),
    ("region_blur", "feather_aspect"): (0.0, 1000000.0, False),
    ("repeat_opacity", "rate"): (0.0, 60.0, False),
    ("repeat_opacity", "duty"): (0.0, 100.0, False),
    ("repeat_opacity", "rise"): (0.0, 100.0, False),
    ("repeat_opacity", "fall"): (0.0, 100.0, False),
    ("transform", "pos_z"): (-100000.0, 100000.0, False),
    ("transform", "anchor_z"): (-100000.0, 100000.0, False),
}

#: 描く側が壊れた数と同じに既定へ戻す大きさ（:data:`sashimono.effects.spec.GPU_FLOAT_LIMIT`）
#: コア層は効果の仕様を読まないので、同じ数を持つ 変えるときは両方そろえる（試験で突き合わせる）
_GPU_FLOAT_LIMIT = 1e30


def _checked(value: object) -> bool:
    """``CheckSpec.coerce`` と同じ読み方の真偽 読めない値は偽（既定）"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _leaves_groups(entry: dict[str, Any]) -> bool:
    """書いた辞書 1 つが、グループ制御の対象から外したクリップか（#595）

    0.2.9 は項目を知らずに捨て、外したはずの物をグループ制御で動かして描く クリップの形
    （始まりと長さを持つ）だけを見る 中身や効果の同じ名前の欄とは取り違えない
    """
    return entry.get("group_target") is False and "timeline_start" in entry and "duration" in entry


def uses_newer(written: object) -> bool:
    """書いた中身（JSON にする辞書）が 0.2.10 で足した物（:data:`NEWER_KINDS`・
    :data:`NEWER_PARAMS`）を 1 つでも使うか

    作品・エイリアスのクリップ・プリセットの版は、どれもこの 1 つで決める 所ごとに表と判定を
    持つと、片方だけ足して、作品かプリセットの一方が前の版へ黙って届く
    書いた辞書をたどって探す モデルをたどると、エフェクトを持つ所（シーン・縁取りの層・後の
    場面）を足した時に数え忘れ、10 を読む本体が黙って欠けた絵で開く
    """
    stack = [written]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            if _uses_newer(value) or _leaves_groups(value):
                return True
            # 効果と生成物の欄（``params``）の中はたどらない 欄の値（ParamValue）は効果を持たない
            # たどると、台本の欄 ``{"kind": "snow"}`` を風景の種類と取り違え、新しい物を使って
            # いないのに新しい版で書く（#666 の CodeRabbit）
            entry = isinstance(value.get("kind"), str) and isinstance(value.get("params"), dict)
            stack.extend(item for key, item in value.items() if not (entry and key == "params"))
        elif isinstance(value, list):
            stack.extend(value)
    return False


def written_version(written: object) -> int:
    """書いた中身（JSON にする辞書）を読める一番低い版

    メモを置いた作品は :data:`NOTES_FORMAT_VERSION`、0.2.10 で足した物を使えば
    （:func:`uses_newer`） :data:`AVIUTL2_FORMAT_VERSION`、どちらも使わなければ
    :data:`FORMAT_VERSION`
    """
    if _has_notes(written):
        return NOTES_FORMAT_VERSION
    return AVIUTL2_FORMAT_VERSION if uses_newer(written) else FORMAT_VERSION


def _has_notes(written: object) -> bool:
    """書いた作品のメインかシーンのタイムラインに、メモが 1 つでもあるか

    タイムラインの決まった所だけを見る 欄の名前で全体をたどると、編集の方針の ``notes`` や
    スクリプトの同じ名前の欄まで数え、メモの無い作品を前の版で開けなくする
    """
    if not isinstance(written, dict):
        return False
    scenes = written.get("scenes")
    holders = [written, *(scenes if isinstance(scenes, list) else ())]
    return any(
        isinstance(holder, dict)
        and isinstance(holder.get("timeline"), dict)
        and bool(holder["timeline"].get("notes"))
        for holder in holders
    )


def project_version(project: Project) -> int:
    """``project`` を書く版（:func:`project_to_dict` が書く ``version``）

    保存の前に、上書きする作品が書く版より古いかを見る所（:func:`keep_pre_upgrade_copy`）も
    これで比べる 一番低い版（:data:`FORMAT_VERSION`）とだけ比べると、10 の作品に風景を足して
    12 で上書きするときに前の版で開ける写しを取らない
    """
    version = project_to_dict(project)["version"]
    return version if isinstance(version, int) else FORMAT_VERSION


#: 型を 1 つずつ確かめる検査をすり抜けた壊れた値が、モデルの検査や数の変換で出す例外
#: 作品・プリセット・エイリアスの読み込みは、どれもこれを ProjectFileError に変える
#: 所ごとに一覧を持つと、片方だけ足りずに壊れた 1 つで一覧全体が出なくなる（#515 で
#: プリセットに足りなかった）
BROKEN_VALUE_ERRORS: tuple[type[Exception], ...] = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    ZeroDivisionError,
    RecursionError,
)


def project_from_dict(
    data: object, *, base: Path | None = None, relative_first: bool = False
) -> Project:
    """:func:`project_to_dict` の出力からプロジェクトを復元する

    ``base`` は作品のファイルのあるフォルダ 渡すと素材の相対の場所（#447）も見る

    壊れた値はどの段で見つかっても :class:`ProjectFileError` にして返す 型を 1 つずつ
    確かめる検査をすり抜けた値は、モデルの検査（ValueError）や数の変換（TypeError
    など）で止まる 開く側は ProjectFileError しか受けないので、素のまま漏らすと
    壊れたファイル 1 つで起動ごと落ちる
    """
    try:
        return _project_from_dict(data, base, relative_first)
    except ProjectFileError:
        raise
    except BROKEN_VALUE_ERRORS as exc:
        raise ProjectFileError(f"壊れた値がある: {exc}") from exc


def _project_from_dict(data: object, base: Path | None, relative_first: bool) -> Project:
    root = _require(data, "プロジェクト")

    format_name = _get_str(root, "format")
    if format_name not in (FORMAT_NAME, *LEGACY_FORMAT_NAMES):
        raise ProjectFileError(f"Sashimono のプロジェクトファイルではない: format={format_name!r}")
    version = _get_int(root, "version", 0)
    if version > NEWEST_FORMAT_VERSION:
        # 壊れているのではなく、こちらが古い 直す手立てを言う
        # 自動更新を入れたあとは、ここが「更新してください」の入口になる
        raise ProjectFileError(
            f"新しい形式のプロジェクトファイル (version {version})"
            f"このバージョンが対応しているのは {NEWEST_FORMAT_VERSION} までです"
            "Sashimono を新しい版に更新してください"
        )

    settings_data = _require(root.get("settings"), "settings")
    settings = ProjectSettings(
        width=_get_int(settings_data, "width", 1920),
        height=_get_int(settings_data, "height", 1080),
        frame_rate=_rate_from_json(settings_data.get("frame_rate", "30/1"), "frame_rate"),
        sample_rate=_get_int(settings_data, "sample_rate", 48000),
        channels=_get_int(settings_data, "channels", 2),
        color_space=_get_str(settings_data, "color_space", "rec709"),
        # 版 2 までは項目が無い 重ね合わせを選べるようになる前のファイルで、そのころは
        # リニアで混ぜていたので、リニアで開く 新規作成の既定（sRGB）で開くと、
        # 半透明の文字やフェードが保存したときより暗くなる
        # 版 3 は必ず書くので、無ければ壊れたファイル リニアで補うと sRGB の作品が
        # 黙って明るくなるので、空の値として断る（モデルの検査が ProjectFileError にする）
        blending=_get_str(settings_data, "blending", Blending.LINEAR if version <= 2 else ""),
        # 版 6 までは項目が無い そのころは分ける方式しか無かった
        layer_mode=_get_str(settings_data, "layer_mode", LayerMode.SEPARATED),
    )

    timeline = _timeline_from_json(root.get("timeline", {"rate": "30/1"}))
    if timeline.rate != settings.frame_rate:
        raise ProjectFileError(
            "タイムラインとプロジェクト設定のフレームレートが食い違っている: "
            f"{timeline.rate} と {settings.frame_rate}"
        )

    try:
        # シーンの中のクリップも、長さ 0 などで ValueError を投げる try の外に置くと、
        # 開く側が ProjectFileError しか受けないので、壊れたファイルで落ちる
        scenes = tuple(_scene_from_json(raw) for raw in _get_list(root, "scenes"))
        return Project(
            settings=settings,
            timeline=timeline,
            media=tuple(
                _media_from_json(m, version, base, relative_first) for m in _get_list(root, "media")
            ),
            name=_get_str(root, "name", "無題"),
            scenes=scenes,
            # 9 までのファイルと、方針を決めていない作品には項目が無い 空の方針で開く
            style_guide=(
                style_guide_from_json(root["style_guide"])
                if "style_guide" in root
                else StyleGuide()
            ),
            credits=_credits_from_json(root),
        )
    except ValueError as exc:
        # シーンの入れ子が自分へ戻っている、など 壊れたファイルとして伝える
        raise ProjectFileError(str(exc)) from exc


def _credits_from_json(root: dict[str, Any]) -> tuple[str, ...]:
    """表記（#335） 項目の無いファイル（9 まで・声を作っていない作品）は空で読む

    文字でない物があれば壊れたファイルとして断る 黙って捨てると、規約が求める表記を
    書き出しのときに知らせ漏らす
    """
    items = _get_list(root, "credits")
    if not all(isinstance(item, str) for item in items):
        raise ProjectFileError("credits に文字列でない物がある")
    return tuple(items)


def _scene_from_json(raw: object) -> Scene:
    data = _require(raw, "scene")
    return Scene(
        name=_get_str(data, "name", "シーン"),
        timeline=_timeline_from_json(data.get("timeline", {"rate": "30/1"})),
        id=SceneId(_get_str(data, "id")),
    )


def save_project(
    project: Project,
    path: Path,
    *,
    expect: Expected | None = None,
    relative: bool = True,
    relative_to: Path | None = None,
    make_parents: bool = True,
) -> OSError | None:
    """プロジェクトをファイルへ書き出す 置いた名前をフォルダごと書き切れなかった理由を返す

    一時ファイルへ書いてから差し替える 書き込み中に落ちても、既存のプロジェクト
    ファイルは無傷で残る 編集作業をまるごと失うのが一番痛い失敗なので、
    ここは常に atomic にする ``expect`` は :func:`~sashimono.core.io.atomic.write_atomic` と同じ
    （AI の保存が、許した後に書く先が変わっていないかを照らす #327）
    ``relative`` が真なら素材の相対の場所も書く（#447） 作品と関係の無い場所へ書く物
    （自動の退避）は偽 退避のフォルダから数えた場所は、開き直したときに別の物を指しうる
    relative_to は相対の場所を数えるフォルダ 省けば書く先のフォルダ 仮のフォルダへ書いて
    から動かす物（パッケージの展開）は動かした先を渡す 仮のフォルダから数えると
    ../作品/media/… になり、展開したフォルダの名前を変えると素材を見失う
    ``make_parents`` が偽なら、無い親フォルダを作らない（無ければ ``FileNotFoundError``）
    AI の保存は確かめて押さえた既存のフォルダにだけ書く 名前の道筋で親を作り直すと、押さえた
    後に上のフォルダの行き先を差し替えられたとき、許した範囲の外にフォルダを作る
    （PR #638 の CodeRabbit の指摘）
    返すのは :func:`~sashimono.core.io.atomic.write_atomic` と同じく、置けたがフォルダを書き切れ
    なかった理由（書き切れたら ``None``） 置けなかった時は今までどおり ``OSError`` を投げる
    """
    path = Path(path)
    if make_parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    base: Path | None = None
    if relative:
        if relative_to is None and is_pinned(path.parent):
            # 押さえたフォルダへ書く（AI の保存） 素材の相対の場所は、押さえたときに確かめた
            # 書く先の場所の文字から数える（os.path.relpath） ここで名前を解き直すと、解く間だけ
            # 親の行き先を差し替えられたとき、正しいフォルダに別の基準で数えた作品を置き、開き
            # 直したときに素材を見失うか別の物を拾う（PR #638 の CodeRabbit の指摘）
            base = path.parent
        else:
            base = (relative_to or path.parent).resolve()
    text = json_text(project_to_dict(project, base=base))
    size = len(text.encode("utf-8", "surrogatepass"))
    if size > PROJECT_SIZE_LIMIT:
        # 開くときの上限を超える作品を書くと、保存は通っても次に開けない 置き換えるので前に
        # 保存した版も残らず、作品を失う 書く前に断り、前のファイルには触らない（#563 の
        # CodeRabbit の指摘） 書けないときの約束（OSError）に合わせる
        raise OSError(
            errno.EFBIG,
            f"作品が大きすぎるので保存しません（{PROJECT_SIZE_LIMIT >> 20} MB まで"
            f"、この作品は {size >> 20} MB） 開くときの上限を超えると、次に開けなくなります",
            str(path),
        )
    return write_atomic(path, text, durable=True, expect=expect)


def too_large_to_save(project: Project, *, saved_at: Path | None = None) -> bool | None:
    """作品が保存の上限（:data:`PROJECT_SIZE_LIMIT`）を越えて、:func:`save_project` が断るか

    測れなかったときは ``None`` 測るのは置き終えた後の知らせのためで、測るのに失敗して
    （メモリが足りない など）例外を投げると、置けたのに完了の知らせもクリップの ID も返らず、
    やり直すと二重に置く（PR #647 の CodeRabbit の指摘） 置いた結果は壊さずに、測れなかったと返す

    ``saved_at`` は作品のファイルの場所 通常の保存と同じく、そこから見た素材の相対の場所も
    足した形で数える 足さないと、上限の近くで「収まる」と答えた作品が保存で断られる
    （PR #647 の CodeRabbit の指摘） まだ名前の無い作品は保存先が分からないので足さない
    書き出す文字を作って数えるので、作品の大きさに比例して時間が掛かる 大きく増えうる所
    （AviUtl の回る動きや補間移動の曲線を足した読み込み）の後でだけ呼ぶ
    """
    try:
        base = saved_at.parent.resolve() if saved_at is not None else None
        text = json_text(project_to_dict(project, base=base))
        return len(text.encode("utf-8", "surrogatepass")) > PROJECT_SIZE_LIMIT
    except Exception:
        # どの失敗でも、置いた結果を返す方を採る
        return None


#: 形式を上げる前の写しに足す尻（``名前.sme.bak``）
PRE_UPGRADE_SUFFIX = ".bak"


def is_older_format(path: Path, writing: int = FORMAT_VERSION) -> bool:
    """``path`` が ``writing`` の版より古い形式の作品か 読めない・大きすぎる・作品でない物は偽"""
    try:
        return checked_older_format(path, writing)
    except OSError:
        return False


def checked_older_format(path: Path, writing: int = FORMAT_VERSION) -> bool:
    """``path`` が書く版 ``writing``（:func:`project_version`）より古い形式の作品か
    作品でない物（JSON でない など）は偽

    書く版で比べる 一番低い版（:data:`FORMAT_VERSION`）とだけ比べると、10 の作品に風景を
    足して 12 で上書きするときに前の版で開ける写しを取らない 10 のまま書くときは 10 の作品を
    古いとみなさない（前に上げたときの写しを、上げない保存で潰さない）

    読めなければ ``OSError``、作品の上限（:data:`PROJECT_SIZE_LIMIT`）を超えていれば
    ``OSError``（EFBIG） 読めないのを「古くない」と読むと、AI の保存が前の版で開ける写しを
    取らずに古い形式の作品を上書きする 上限まで読んで止める 止めないと、作品と名乗る巨大な
    ファイルの形式を確かめるだけでメモリを使い切る（PR #638 の CodeRabbit の指摘）
    """
    path = Path(path)
    with open_regular(path) as reader:
        raw = read_bounded(reader, PROJECT_SIZE_LIMIT)
    return older_format_in(raw, path, writing)


def open_regular(path: Path, *, follow: bool = True) -> BinaryIO:
    """``path`` を待たずに（``O_NONBLOCK``）読むために開き、普通のファイルでなければ ``OSError``

    名前で普通に開くと、作品の場所が書き手のいない FIFO のとき、書き手が現れるまで開く所で
    止まり、画面の保存が戻らない（承認付きの保存は押さえたフォルダから同じく待たずに開く
    :mod:`sashimono.core.io.pre_upgrade`） リンクは辿る（画面の保存はリンクの先の中身を写す）
    Windows には名前の付いた FIFO を置けないので、待たない印は無くてよい
    ``follow`` が偽なら、最後の名前がリンクの時は辿らずに断る（Linux と macOS の ``O_NOFOLLOW``
    Windows は呼ぶ側が開いた手の身元を名前と照らす）
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    if not follow:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    number = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(number).st_mode):
            raise OSError(errno.EINVAL, "普通のファイルではないので読みません", str(path))
        return os.fdopen(number, "rb")
    except BaseException:
        os.close(number)
        raise


def older_format_in(
    raw: bytes, path: Path, writing: int = FORMAT_VERSION, *, limit: int | None = None
) -> bool:
    """読んだ作品の中身（``raw`` 上限の 1 バイト先まで）が書く版 ``writing`` より古い形式か

    :func:`checked_older_format` の中身の判定 開き方を呼ぶ側が選べるよう分けてある（承認付きの
    保存は押さえたフォルダから、待たずに普通のファイルだけを開く
    :mod:`sashimono.core.io.pre_upgrade`） ``path`` は断りの文に入れるだけ ``limit`` は読んだ
    上限（読む所と同じ値を渡す 省けば :data:`PROJECT_SIZE_LIMIT`）
    """
    if limit is None:
        limit = PROJECT_SIZE_LIMIT
    if len(raw) > limit:
        raise OSError(
            errno.EFBIG,
            f"作品が大きすぎるので形式を確かめません（{limit >> 20} MB まで）",
            str(path),
        )
    try:
        root = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return False
    if not isinstance(root, dict) or root.get("format") not in (FORMAT_NAME, *LEGACY_FORMAT_NAMES):
        return False
    # 版の番号が無い作品は、開く所（:func:`_project_from_dict`）と同じく版 0 として読む
    # 整数が書いてあるときだけ古いとみなすと、版の番号の無い作品を AI が上書きしたときに
    # 前の版で開ける写しを取らずに今の形式で置き、前の版へ戻した人が開けなくなる（#639）
    version = root.get("version", 0)
    return isinstance(version, int) and not isinstance(version, bool) and version < writing


def keep_pre_upgrade_copy(
    path: Path,
    source: Path | None = None,
    *,
    writing: int = FORMAT_VERSION,
    expect: Expected | None = None,
) -> Path | None:
    """上書きしようとしているファイルが書く版 ``writing`` より古い形式なら、横に
    ``名前.sme.bak`` として写しを残す ``writing`` は書く作品の版（:func:`project_version`）

    写した場所を返す 古い形式でない・無い（新しく保存する）なら何もしない
    既にあるのに読めない（権限が無い・作品の上限を超える など）なら ``OSError`` で、呼ぶ側は
    上書きを止める 読めないのを「古くない」と読むと、10 の作品を開いた後に読む権限を失ったまま
    12 で上書きし、前の版で開ける中身をどこにも残さない（フォルダへ書ければ置き換えは通る）
    自動更新で新しい版にしたあと、前の版へ戻した人のため 古い版は新しい形式を開けない
    （「更新してください」で止まる）ので、上げる前の写しが無いと、保存し直した作品へ戻る道が無い
    写しは上げるたびに書き直す 上げる前の最後の中身が要るので、前に上げたときの写しは古すぎる

    ``source`` を渡すと、中身はそこから取る（写しの名前は ``path`` から作る） AI の保存は
    置き換えた後に、人が許した前のファイル（残した物）から写す（#327） 置き換える前に
    ``path`` から写すと、照らす前に外のアプリが書き換えた中身で前の写しを潰す
    """
    path = Path(path)
    # 画面の普通の保存は、中身を取る所にも書く先そのもの（``source=path``）を渡す 別の写しから
    # 取るのではないので、渡さなかった時と同じく扱う 分けると、書く先が別のフォルダを指すリンクでも
    # 写しの権限を絞らず、元のフォルダへ入れない人がリンクの隣の写しを読める（#652 の CodeRabbit
    # の指摘） 別の写し（AI の保存の残した物）から取る時は、今まで通りその物を写す
    if source is not None and Path(source) == path:
        source = None
    origin = Path(source) if source is not None else path
    # リンクなら行き先を 1 度だけ解き、その行き先から中身・権限・アクセス制御を読み、隣へ置く写しの
    # 権限を絞るかもその行き先で決める 決める所で名前を読み直すと、その間だけ同じフォルダの囮へ
    # 差し替えられたとき、絞るべき写しを元の権限のまま置く（#652 の CodeRabbit の指摘 #646 も同じ）
    linked = source is None and path.is_symlink()
    target = resolve_link(path) if linked else origin
    try:
        # 解いた行き先は辿り直さない 解いた後に行き先の名前を別のリンクへ替えられた時に辿ると、
        # 権限を決めたのとは別のフォルダの作品を写し、同じフォルダの写しとして広く置く（#652 の
        # CodeRabbit の講評） 開いた手の身元が、名前の今の実体（リンクでない物）と同じかも照らす
        with open_regular(target, follow=not linked) as reader:
            status = os.fstat(reader.fileno())
            if linked:
                now = target.stat(follow_symlinks=False)
                if stat.S_ISLNK(now.st_mode) or (now.st_dev, now.st_ino) != (
                    status.st_dev,
                    status.st_ino,
                ):
                    raise OSError(f"リンクの行き先を確かめた後に替わったので写しません: {path}")
            raw = read_bounded(reader, PROJECT_SIZE_LIMIT)
            older = older_format_in(raw, origin, writing)
            # 読んだのと同じ手から読める人も覚える（Windows のアクセス制御 ほかの OS は None）
            # 問い合わせるのは版を上げて写しが要る時だけ いつも問い合わせると、アクセス制御の
            # 問い合わせを受けない所（SMB の一部など）で、写しの要らない保存まで止まる
            # （#646 と同じ）
            access = native.safe_io_read_access(reader.fileno()) if older else None
            extended = extended_acl(reader) if older else False
    except FileNotFoundError:
        # 新しく保存する先・行き先の無いリンク 上書きする物が無いので写しは要らない 置く前に
        # 行き先が現れていれば、本体の保存が断る（``expect.pointed``）
        if expect is not None and linked:
            expect.pointed[:] = [None]
        return None
    found = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
    if expect is not None:
        # 版を確かめた物の身元を、本体を置く所へ渡す 渡さないと、写しが要らないと見た後に
        # 書く先やリンクの行き先が古い形式へ替わっても、写し無しで置き換える（承認付きと同じ照らし）
        if linked:
            expect.pointed[:] = [found]
        elif source is None and found != expect.identity:
            raise TargetChangedError(f"確かめた後に書く先が変わったので保存しません: {path}")
    if not older:
        return None
    # 書く先が別のフォルダを指すリンクなら、承認付きの保存と同じく読める人を広げない
    elsewhere = linked and target_elsewhere(path, target)
    like = CopiedOut(
        b"",
        LINKED_COPY.mode if elsewhere else status.st_mode,
        status.st_uid,
        status.st_gid,
        None if elsewhere else access,
        extended,
    )
    # 循環を避けてここで読む（pre_upgrade はこのモジュールの版の照合を使う）
    from sashimono.core.io.pre_upgrade import place_read_copy

    # 置き方は承認付きの保存と同じ 人が残した .bak を上書きせず、別の中身なら新しい名前へ置き、
    # 同じ中身で広すぎない写しは使い回す 写しの名前の先（元の素材へのハードリンクや外へのリンク）
    # へは書かない 時刻は元に合わせる（写しがいつの中身かを、ファイルの時刻で見分けられるように）
    # 保存の始めに覚えたフォルダの身元も渡し、写しを置く所がそのフォルダかを照らす（CLI と同じ）
    return place_read_copy(raw, status, path, like, folder=expect.folder if expect else None)


#: 別のフォルダを指すリンクの隣へ置く写しの権限の元（持ち主の読み書きだけ）
#: :func:`~sashimono.core.io.atomic.placed_mode` は持ち主とグループが違っても持ち主の分だけを
#: 残すので、どちらでもこの権限になる
LINKED_COPY = CopiedOut(b"", stat.S_IFREG | stat.S_IRUSR | stat.S_IWUSR)


def resolve_link(path: Path, *, strict: bool = False) -> Path:
    """``path`` のリンクを解く 循環したリンクは ``OSError``（``ELOOP``）

    Python 3.12 の :meth:`Path.resolve` は循環したリンクで ``RuntimeError`` を上げる（3.13 から
    ``OSError``） そのまま通すと、保存の所の ``OSError`` の受け止めを抜けて、断る理由を出さずに
    画面や CLI ごと落ちる（PR #646 の CodeRabbit の指摘）
    3.13 からの解き方（``strict`` が偽）は、循環でも上げずに解けた所までを返す 返した物がまだ
    リンクなら循環として断る Windows はリンクを辿らずに開く所（:meth:`Folder.open_read`）が
    リンクそのもの（中身の無い物）を読むので、断らないと古い形式かを空の中身で決めてしまい、
    写しを作らずにリンクを置き換える
    """
    try:
        found = path.resolve(strict=strict)
    except RuntimeError as exc:
        raise OSError(errno.ELOOP, f"リンクが循環しています: {exc}", str(path)) from exc
    if found.is_symlink():
        raise OSError(errno.ELOOP, f"リンクが循環しています: {found}", str(path))
    return found


def target_elsewhere(link: Path, target: Path) -> bool:
    """リンク（``link``）の解いた行き先 ``target`` が、リンクと別のフォルダにあるか そうなら
    前の版で開ける写しは持ち主だけに絞る

    写しはリンクの隣に置くので、行き先のフォルダの権限（通れる人を絞る など）が効かない 元の
    ファイルの権限をそのまま付けると、元のフォルダを通れなかった人が写しを読める Windows は
    行き先のフォルダが受け継がせていた許しまでは写せないので、読める人を元と同じに絞れない
    そこで ``OSError`` で写しを断り、呼ぶ側は上書きを止める 行き先は呼ぶ側が 1 度だけ解いて、
    中身を読んだのと同じ物を渡す（ここでリンクを読み直さない）
    """
    if target.parent == resolve_link(Path(link).parent, strict=True):
        return False
    if os.name == "nt":
        raise OSError(
            errno.EPERM,
            tr(
                "リンクの指す先が別のフォルダにあり、前の版で開ける写しを読める人を元と同じに"
                "絞れません: {target}",
                target=target,
            ),
        )
    return True


#: 作品のファイルの大きさの上限 作品はまるごと読んで JSON にするので、上限が無いと
#: 作品と名乗る巨大なファイル（拡張子を付け替えた動画など）を開くだけでメモリを使い切って落ちる
#: 持ち出し用パッケージの中の作品も同じ上限で照らす（#515） 字幕と語の時刻を何時間分も
#: 持つ作品でも数十 MB なので、手で作った作品が届く値ではない
PROJECT_SIZE_LIMIT = 512 << 20


def load_project(path: Path, *, relative_first: bool = False) -> Project:
    """プロジェクトファイルを読み込む ``relative_first`` は :func:`_media_place` を見る

    ファイルの側の事情で読めない物は、どれも :class:`ProjectFileError` にして返す
    起動のときに渡された作品を開く所（``app.py``）は ProjectFileError しか受けないので、
    ほかの例外が漏れると、壊れた作品をダブルクリックしただけでソフトが起動しない
    """
    path = Path(path)
    limit = PROJECT_SIZE_LIMIT
    try:
        with path.open("rb") as reader:
            # 大きさは先に見ず、上限の 1 つ先までだけ読む（:mod:`.bounded`）
            raw = read_bounded(reader, limit)
    except OSError as exc:
        raise ProjectFileError(f"プロジェクトファイルを開けない: {path}") from exc
    if len(raw) > limit:
        raise ProjectFileError(f"プロジェクトファイルが大きすぎる（{limit >> 20} MB まで）: {path}")
    try:
        data = json.loads(raw.decode("utf-8"))
    # UTF-8 でない並び（UnicodeDecodeError）と 4300 桁を超える数は、JSONDecodeError ではない
    # ValueError で来る（#515 で見つけた） 深すぎる入れ子は RecursionError
    except (ValueError, RecursionError) as exc:
        raise ProjectFileError(f"JSON として読めない: {path} ({exc})") from exc

    project = project_from_dict(data, base=path.parent.resolve(), relative_first=relative_first)
    # ファイル名をプロジェクト名の既定にする 名前が入っていない古いファイル対策
    if not project.name or project.name == "無題":
        project = replace(project, name=path.stem)
    return project
