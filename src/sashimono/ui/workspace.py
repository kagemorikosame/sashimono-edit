"""画面配置とショートカットの保存先

どちらも「その人の使い方」で、プロジェクトではなく本人に付く ``%APPDATA%\\Sashimono``
に置くのはそのため（キャッシュや退避と違い、消えると作り直せない）

Qt の既定の保存先（Windows ではレジストリ）は使わない 自動更新で本体を入れ替えても
残ること、手で消したり他の機械へ持っていったりできることを優先して、ファイルにする
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Collection
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import QByteArray, QSettings, Qt
from PySide6.QtWidgets import QMainWindow, QTabWidget

from sashimono.ai.budget import (
    DEFAULT_DAY_IMAGES,
    DEFAULT_DAY_TOKENS,
    DEFAULT_IMAGE_EDGE,
    DEFAULT_TURN_IMAGES,
    DEFAULT_TURN_MINUTES,
    DEFAULT_TURN_TOKENS,
    IMAGE_EDGES,
    LimitAction,
    Limits,
)
from sashimono.ai.fixes import FIX_ROUNDS_RANGE
from sashimono.ai.models import DEFAULT_EFFORT as DEFAULT_AI_EFFORT
from sashimono.ai.models import DEFAULT_MODEL as DEFAULT_AI_MODEL
from sashimono.ai.models import EFFORTS as AI_EFFORTS
from sashimono.ai.models import MODELS as AI_MODELS
from sashimono.ai.outbound import Outbound, SendChoice
from sashimono.asr.backend import DEFAULT_MODEL as DEFAULT_ASR_MODEL
from sashimono.asr.backend import MODELS as ASR_MODELS
from sashimono.compat.subtitle_looks import LookRules
from sashimono.core import userdirs
from sashimono.core.commands.preset import PresetOptions
from sashimono.core.direction_recipes import (
    DEFAULT_GENRE,
    DEFAULT_STRENGTH,
    GENRES,
    STRENGTHS,
    DirectionTaste,
)
from sashimono.core.emphasis import (
    DEFAULT_EMPHASIS_EASING,
    DEFAULT_EMPHASIS_PAN_PX,
    DEFAULT_EMPHASIS_POP_PERCENT,
    DEFAULT_EMPHASIS_RAMP_MS,
    DEFAULT_EMPHASIS_SHAKE_PX,
    DEFAULT_EMPHASIS_ZOOM_PERCENT,
    EMPHASIS_EASINGS,
    EMPHASIS_PAN_PX_RANGE,
    EMPHASIS_POP_PERCENT_RANGE,
    EMPHASIS_RAMP_MS_RANGE,
    EMPHASIS_SHAKE_PX_RANGE,
    EMPHASIS_ZOOM_PERCENT_RANGE,
    EmphasisStyle,
)
from sashimono.core.i18n import SOURCE_LANGUAGE, language_value, tr_later
from sashimono.core.io.atomic import held_for_update, write_atomic
from sashimono.core.io.serialize import ProjectFileError, style_guide_from_json
from sashimono.core.material_library import (
    DEFAULT_AI_CATEGORIES,
    LibraryFolder,
    parse_categories,
    parse_folders,
    parse_paths,
    parse_place_volumes,
)
from sashimono.core.mixing import (
    DEFAULT_DUCK_ATTACK_MS,
    DEFAULT_DUCK_DEPTH_DB,
    DEFAULT_DUCK_RELEASE_MS,
    DUCK_ATTACK_MS_RANGE,
    DUCK_DEPTH_DB_RANGE,
    DUCK_RELEASE_MS_RANGE,
    LIMITER_DEPTHS,
    MAX_LIMITER_DB,
    DuckShape,
)
from sashimono.core.model import LayerMode, StyleGuide
from sashimono.core.reframe import (
    DEFAULT_REFRAME_FACES,
    DEFAULT_REFRAME_FOLLOW,
    DEFAULT_REFRAME_SIZE,
    DEFAULT_REFRAME_SMOOTH_MS,
    REFRAME_FOLLOWS,
    REFRAME_SIZES,
    REFRAME_SMOOTH_MS_RANGE,
    ReframeStyle,
)
from sashimono.core.seams import (
    DEFAULT_SEAM_AUDIO_FADE_MS,
    DEFAULT_SEAM_CROSSFADE_MS,
    DEFAULT_SEAM_VIDEO,
    DEFAULT_SEAM_ZOOM_PERCENT,
    SEAM_AUDIO_FADE_MS_RANGE,
    SEAM_CROSSFADE_MS_RANGE,
    SEAM_VIDEOS,
    SEAM_ZOOM_PERCENT_RANGE,
    SeamStyle,
)
from sashimono.core.subtitle_timing import OFFSET_MS_RANGE, SubtitleTiming
from sashimono.effects.denoise import AUTO_REDUCTION_DB_RANGE, DEFAULT_REDUCTION_DB
from sashimono.engine.audio.voicevox import (
    AUTO_VOICE,
    DEFAULT_ENGINE_URL,
    SPEED_PERCENT_RANGE,
    VOLUME_PERCENT_RANGE,
    NarrationSettings,
    check_engine_url,
)
from sashimono.engine.auto_color import AUTO_COLOR_STRENGTH_RANGE, DEFAULT_AUTO_COLOR_STRENGTH
from sashimono.engine.cache.analyzer import DEFAULT_SCENE_THREADS
from sashimono.engine.cache.screen_analyzer import (
    DEFAULT_SAMPLES_PER_SCENE,
    SAMPLES_PER_SCENE_CHOICES,
)
from sashimono.engine.checks import LOUDNESS_TARGETS
from sashimono.engine.encode import (
    BITRATE_RANGE_MBPS,
    DEFAULT_BITRATE_MBPS,
    DEFAULT_FORMAT,
    DEFAULT_PIPELINE_DEPTH,
    FORMAT_KEYS,
    MAX_PIPELINE_DEPTH,
    BitrateChoice,
)
from sashimono.engine.encoders import ENCODER_PRIORITIES, PRIORITY_AUTO
from sashimono.engine.render import DEFAULT_DECODE_THREADS, MAX_DECODE_THREADS
from sashimono.engine.render.backdrop import FILL_BLACK, FILL_MODES, MARGIN_GRAY, MARGIN_MODES
from sashimono.engine.vision.parts import OCR_ENGINES, OCR_WINDOWS
from sashimono.external.limits import DEFAULT_WAIT_SECONDS as DEFAULT_EXTERNAL_WAIT
from sashimono.external.limits import HTTP_API_DEFAULT_PORT, HTTP_API_PORT_RANGE
from sashimono.external.limits import WAIT_CHOICES as EXTERNAL_WAIT_CHOICES
from sashimono.ui.library_thumbnails import THUMBNAIL_MODES, THUMBNAILS_FULL
from sashimono.ui.library_view import BACKDROP_CHECKER, BACKDROP_MODES, LibraryOptions
from sashimono.ui.media_match import MATCH_ASK, MATCH_MODES
from sashimono.ui.media_pool import VIEW_LIST, VIEW_MODES
from sashimono.ui.preview_handles import KEYFRAME_DRAG_AT_PLAYHEAD, KEYFRAME_DRAG_MODES
from sashimono.ui.splash import SPLASH_MOTION_DEFAULT
from sashimono.ui.theme import THEME_DARK, THEME_MODES

__all__ = [
    "AI_IMAGE_LIMITS",
    "AI_MINUTE_LIMITS",
    "AI_TOKEN_LIMITS",
    "AUTO_QUALITY_HEIGHT",
    "CHOICE_PREFERENCES",
    "DETAIL_MIN_WIDTHS",
    "DOCK_TABS_BOTTOM",
    "DOCK_TABS_TOP",
    "DOCK_TAB_POSITIONS",
    "EXPLORER_DOUBLE_CLICKS",
    "EXPLORER_ICON_SIZES",
    "EXPLORER_PREVIEW_VOLUME_RANGE",
    "EXPLORER_VIEWS",
    "LAYOUT_VERSION",
    "LIMIT_ACTIONS",
    "MAX_PREFETCH_MB",
    "MEASURED_SWITCH",
    "MEDIA_SPLIT",
    "MEDIA_SPLIT_MODES",
    "MEDIA_TOGETHER",
    "MIN_PREFETCH_MB",
    "PACKAGE_MARGINS",
    "PROXY_UNUSED_LATER",
    "PROXY_UNUSED_MODES",
    "PROXY_UNUSED_ON_USE",
    "RESPONSIVE_SWITCH_S",
    "SCENES_ALWAYS",
    "SCENES_ON_DEMAND",
    "SCENES_WITH_AI",
    "SCENE_ANALYSIS_MODES",
    "SCENE_QUALITIES",
    "SCENE_QUALITY_CHOICES",
    "SCENE_THREAD_CHOICES",
    "SCRIPTS_MOVE_ASK",
    "SCRIPTS_MOVE_AUTO",
    "SCRIPTS_MOVE_MODES",
    "SCRIPTS_MOVE_OFF",
    "SEND_ASK",
    "SEND_MODES",
    "SNAP_DISTANCES",
    "PreferenceStore",
    "Preferences",
    "ShortcutStore",
    "Workspace",
    "apply_dock_tabs",
    "apply_switch_interval",
    "config_root",
    "find_conflicts",
]

#: 画面配置の版 パネルを足したり名前を変えたりしたら上げる
#: 古い配置をそのまま当てると、新しいパネルがどこにも出てこない
LAYOUT_VERSION = 1


def config_root() -> Path:
    """本人の設定を置く場所"""
    return userdirs.config_root()


def apply_dock_tabs(window: QMainWindow, position: str) -> None:
    """重ねたパネルのタブを、どの辺に出すかを窓の全部の置き場へ当てる

    置き場（左右上下）ごとに決まるので 4 つとも当てる 1 つだけだと、パネルを
    別の辺へ動かしたときに下のタブへ戻る 画面配置の保存（``saveState``）には入らないので、
    起動のたびに当て直す
    """
    tab = (
        QTabWidget.TabPosition.South
        if position == DOCK_TABS_BOTTOM
        else QTabWidget.TabPosition.North
    )
    for area in (
        Qt.DockWidgetArea.LeftDockWidgetArea,
        Qt.DockWidgetArea.RightDockWidgetArea,
        Qt.DockWidgetArea.TopDockWidgetArea,
        Qt.DockWidgetArea.BottomDockWidgetArea,
    ):
        window.setTabPosition(area, tab)


class Workspace:
    """ウィンドウの大きさと、パネルの並び"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else config_root() / "workspace.ini"

    def save(self, window: QMainWindow) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        settings = QSettings(str(self.path), QSettings.Format.IniFormat)
        settings.setValue("geometry", window.saveGeometry())
        settings.setValue("state", window.saveState(LAYOUT_VERSION))
        settings.sync()

    def restore(self, window: QMainWindow) -> bool:
        """保存した並びに戻す 無い・版が違うときは何もせず偽を返す"""
        if not self.path.is_file():
            return False
        settings = QSettings(str(self.path), QSettings.Format.IniFormat)
        geometry = settings.value("geometry")
        state = settings.value("state")
        if isinstance(geometry, QByteArray):
            window.restoreGeometry(geometry)
        return isinstance(state, QByteArray) and window.restoreState(state, LAYOUT_VERSION)


class ShortcutStore:
    """既定から変えたショートカットだけを持つ

    全部を書き出さないのは、新しい版で既定を変えたときに、本人が触っていない
    ものまで古い既定のまま固まってしまうため 値が空文字なら「割り当てなし」
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else config_root() / "shortcuts.json"

    def load(self) -> dict[str, str]:
        """壊れていても起動は止めない 既定のまま使えれば困らない"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): value for key, value in data.items() if isinstance(value, str)}

    def save(self, overrides: dict[str, str]) -> None:
        """表を丸ごと書く ほかの窓が先に書いた表には重ねない

        設定（:meth:`PreferenceStore.save`）と違い、変えた所だけを重ねることはしない
        本人はショートカットの画面で表の全体を見て確かめている 2 つの窓の表を重ねると、
        どちらの画面にも出ていなかった組み合わせ（同じキーに 2 つの操作）ができ、
        Qt はそのキーでどちらも動かさない 最後に確かめた表がそのまま残る方が分かりやすい
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(
            self.path, json.dumps(dict(sorted(overrides.items())), ensure_ascii=False, indent=2)
        )


def find_conflicts(bindings: dict[str, str]) -> dict[str, list[str]]:
    """同じキーに 2 つ以上の操作が割り当たっているもの キー → 操作の一覧

    Qt は重なったショートカットを、どちらも実行しない（黙って何も起きない）
    押しても反応しないのは壊れたように見えるので、決める時点で止める
    """
    owners: dict[str, list[str]] = {}
    for action, key in bindings.items():
        if key:
            owners.setdefault(key, []).append(action)
    return {key: actions for key, actions in owners.items() if len(actions) > 1}


#: 重ねたパネルのタブの置き場 :attr:`Preferences.dock_tabs` の値
DOCK_TABS_TOP = "top"
DOCK_TABS_BOTTOM = "bottom"
DOCK_TAB_POSITIONS = (DOCK_TABS_TOP, DOCK_TABS_BOTTOM)

#: プレビューの 3D の品質 :attr:`Preferences.scene_quality` の値（#592）
SCENE_QUALITIES = ("standard", "high")
#: 設定画面に出す 3D の品質の並び
SCENE_QUALITY_CHOICES = (("standard", tr_later("標準")), ("high", tr_later("高")))

#: 動画の映像と音声の置き方 :attr:`Preferences.media_split` の値
MEDIA_SPLIT = "split"
MEDIA_TOGETHER = "together"
MEDIA_SPLIT_MODES = (MEDIA_SPLIT, MEDIA_TOGETHER)

#: 挿入貼り付け（Ctrl+Shift+V）で押し出すトラック :attr:`Preferences.insert_paste` の値
#: 全トラック・貼り先と一緒に動く相手のトラックだけ
INSERT_ALL_TRACKS = "all"
INSERT_TARGET_TRACKS = "target"
INSERT_PASTE_MODES = (INSERT_ALL_TRACKS, INSERT_TARGET_TRACKS)

#: exe の隣の ``scripts`` に自分で置いた物の扱い :attr:`Preferences.scripts_move` の値
#: 自動で移す・移すかを尋ねる・何もしない
SCRIPTS_MOVE_AUTO = "auto"
SCRIPTS_MOVE_ASK = "ask"
SCRIPTS_MOVE_OFF = "off"
SCRIPTS_MOVE_MODES = (SCRIPTS_MOVE_AUTO, SCRIPTS_MOVE_ASK, SCRIPTS_MOVE_OFF)

#: AI へ送る物ごとの選択（:attr:`Preferences.ai_send_frames` など #342）
#: 値は :class:`~sashimono.ai.outbound.SendChoice` と同じ文字
SEND_ASK = SendChoice.ASK.value
SEND_MODES = tuple(choice.value for choice in SendChoice)
#: AI の上限に当たったときの動き（:attr:`Preferences.ai_limit_action` #344）
LIMIT_ACTIONS = tuple(action.value for action in LimitAction)
#: 上限として受け付ける範囲 0 は上限なし 上は手で書き換えた桁違いの値を弾くための目安
#: トークンは 10 億、絵は 1 万枚、時間は 1 日（分）
AI_TOKEN_LIMITS = (0, 1_000_000_000)
AI_IMAGE_LIMITS = (0, 10_000)
AI_MINUTE_LIMITS = (0, 1440)
#: 持ち出し用パッケージの、使う範囲の前後の余裕（秒）の範囲 長すぎると範囲だけ入れる意味が無い
PACKAGE_MARGINS = (0, 60)
#: エクスプローラーの試聴の音量（%）の範囲 上げるのは割れるので 100 まで
EXPLORER_PREVIEW_VOLUME_RANGE = (0, 100)
#: エクスプローラーの表示・アイコンの幅・ダブルクリックの動きの値（:mod:`sashimono.ui.explorer`
#: の ``VIEW_MODES`` ``ICON_SIZE_RANGE`` ``DOUBLE_CLICK_ACTIONS`` とそろえる 試験が照らす）
EXPLORER_VIEWS = ("list", "icons")
EXPLORER_ICON_SIZES = (64, 256)
EXPLORER_DOUBLE_CLICKS = ("preview", "timeline")
#: 素材を読み込んだときに場面の一覧を裏で作るか（#321） :attr:`Preferences.scene_analysis` の値
#: AI アシスタントが入っているときだけ・いつも・作らない（AI が頼んだときだけ読む）
SCENES_WITH_AI = "with_ai"
SCENES_ALWAYS = "always"
SCENES_ON_DEMAND = "on_demand"
SCENE_ANALYSIS_MODES = (SCENES_WITH_AI, SCENES_ALWAYS, SCENES_ON_DEMAND)
#: 画面の中身（文字と顔の位置 #324）をいつ調べるか :attr:`Preferences.screen_analysis` の値
#: AI が頼んだときだけ・読み込んだとき（画面の解析の部品が入っていれば）
SCREEN_ON_DEMAND = "on_demand"
SCREEN_ON_IMPORT = "on_import"
SCREEN_ANALYSIS_MODES = (SCREEN_ON_DEMAND, SCREEN_ON_IMPORT)

#: タイムラインで使っていない素材の控えをどうするか :attr:`Preferences.proxy_unused` の値（#441）
#: 使っている素材の後で作る・使い始めたときに作る
PROXY_UNUSED_LATER = "later"
PROXY_UNUSED_ON_USE = "on_use"
PROXY_UNUSED_MODES = (PROXY_UNUSED_LATER, PROXY_UNUSED_ON_USE)

#: 画面の応答を優先するときの Python のスレッドの切り替えの間隔（秒）
#: :attr:`Preferences.responsive_switch` の入り
#: 切ったときは Python の既定（5ms）へ戻す
RESPONSIVE_SWITCH_S = 0.001
DEFAULT_SWITCH_S = 0.005

#: ``tools/bench_contention.py --busy-thread`` の実測（2026-11-08 1080p60 60 秒 中央値）
#: Python を回し続ける裏のスレッドがある間の、選ぶ操作 1 回（ms）と、アプリの中のスレッドで
#: 作る控えの速さ（倍速） 切り替え 5ms のとき / 1ms のとき 設定の画面がここから文言を作る
MEASURED_SWITCH = ((913.5, 0.3), (149.0, 1.4))

#: 場面の解析に使うデコードのスレッドの数として選べる物 0 はすべて（PyAV に任せる）
SCENE_THREAD_CHOICES = (1, 2, 4, 0)

#: 前の版の設定の名前（``multi_audio`` 音声が 2 本以上ある動画だけの置き方）の値と、
#: 今の値の対応 分けない（``first``）を選んでいた人は、音声が 1 本の動画も分けない側へ写す
#: 読まないと、分けないと決めていた人の置き方が黙って分ける側へ変わる
_LEGACY_MULTI_AUDIO = {"split": MEDIA_SPLIT, "first": MEDIA_TOGETHER}

#: 0.2.1 まで（#278）の再生ヘッドの吸い付き方（3 択の言葉）と、今の入切の対応（#313）
#: 「常に」は入、「吸い付かない」は切 「Shift の間だけ」は入切のどちらでもないので
#: ここに書かず、今の既定へ戻す 読まないと、切っていた人のところで黙って吸い付き始める
_LEGACY_PLAYHEAD_SNAP = {"always": True, "off": False}

#: プレビューの画質を自動で落とし始める縦の画素数
#: 1080p までは等倍で 60fps に入るので、落とす値打ちが無い
AUTO_QUALITY_HEIGHT = 1081

#: 先読みに使えるメモリの下限（MB） 1080p の 1 枚が 8MB なので、
#: これより小さいと数えるほどしか置けない
MIN_PREFETCH_MB = 128

#: 上限（MB） 家庭用の GPU の載っているメモリを超えない所で止める
MAX_PREFETCH_MB = 8192


@dataclass(frozen=True, slots=True)
class Preferences:
    """本人の好みで変わる設定

    プロジェクトではなく本人に付く 同じプロジェクトを別の機械で開いたときに、
    その機械の速さに合った設定で開きたい（速い機械では等倍で見たい）

    既定は「自動」 4K を置いた人が、なぜ重いのか分からないまま使うのを避ける
    自動で画質が変わるのを嫌う人は、設定で止められる
    """

    #: プレビューで控え（プロキシ）を使う
    use_proxy: bool = True
    #: 控えの縦の画素数
    proxy_height: int = 540
    #: キーフレームの間隔が長い素材（録画ソフトの既定で撮った物など）は、1080p 以下でも控えを作る
    #: 既定は入 飛ぶたびに待たされる理由は、知らない人には分からない 控えを作る間は
    #: CPU か GPU を使うので、それを嫌う人は切れる 線と実測は
    #: :data:`sashimono.engine.cache.proxy.KEYFRAME_GAP_LIMIT` の所の表
    proxy_long_gop: bool = True
    #: 控えを別のプロセスで作る（#440） 切るとアプリの中のスレッドで作る
    #: 既定は入 同じプロセスのスレッドで作ると、画面や先読みと GIL を取り合って単体の
    #: 8 分の 1 ほどの速さになり、作っている間は画面の操作も重くなる（実測は
    #: :mod:`sashimono.engine.cache.proxy` の表） 子を起こせない機械では自分でスレッドへ戻る
    #: 切れるようにするのは、子のプロセスが見張りのソフトに止められるなど、手元の事情で
    #: 起こしたくない人のため
    proxy_process: bool = True
    #: 素材の解析（波形・サムネイル・場面）を別のプロセスで行う（#453） 切るとアプリの中のスレッド
    #: 既定は入 解析は 1 コマごとに Python を動かすので、同じプロセスだと先読みや画面と GIL を
    #: 取り合って遅くなり、操作も重くなる（実測は
    #: :data:`sashimono.engine.cache.analyzer.MEASURED_ANALYSIS`） 子を起こせない機械では
    #: 自分でスレッドへ戻る 切れるようにするのは :attr:`proxy_process` と同じ理由
    analysis_process: bool = True
    #: 書き出しを別のプロセスで行う（#453） 子の中で GL を作れない機械では自分でスレッドへ戻る
    #: 既定は入 同じプロセスで書くと、書いている間に先読みや再生と取り合う（実測は
    #: :data:`sashimono.engine.encode.export_job.MEASURED_EXPORT_SPEED`） 切れるようにするのは、
    #: 子の GL がドライバとの相性で絵を乱したときに逃げられるようにするため
    export_process: bool = True
    #: タイムラインで使っていない素材の控えをどうするか（#441）
    #: 既定は後回しで作る（``later``） 使っている素材を先に作り、それが済んでから残りを作る
    #: 作らずにおくと、後から使い始めた所で控えが無く、飛ぶたびに待たされる（知らない人ほど
    #: 理由が分からない） 素材を大量に読み込んで一部しか使わない人は、使い始めたときに作る
    #: （``on_use``）にすれば CPU と GPU と置き場を使わずに済む
    proxy_unused: str = PROXY_UNUSED_LATER
    #: 高さが :data:`AUTO_QUALITY_HEIGHT` 以上の素材を読み込んだら、プレビューの画質を自動で落とす
    #: 画面の大きさは見ない（設定画面の文言は ``preferences_dialog.AUTO_QUALITY_TEXT``）
    auto_quality: bool = True
    #: 自動で落とすときの分母
    auto_quality_divisor: int = 2
    #: 手が止まっている間に、再生ヘッドの先を描いて取っておく
    #: 既定は入 効果を積んだ所で再生が飛ぶのは、なぜ飛ぶのか分からない側の人ほど
    #: 困る 貯めるのが重すぎる所は画面の側（ui/preview.py）で自分から止める
    prefetch: bool = True
    #: 先読みに使うメモリ（メガバイト）
    #: 上限を置くのは、デコードと効果の側が使う GPU のメモリを残すため
    #: 使い切ると、先読みではなくプレビューそのものが描けなくなる
    prefetch_budget_mb: int = 1024
    #: 先読みを別のスレッドで描く 切ると画面のスレッドで 1 コマずつ描く
    #: 既定は入 画面のスレッドで描くと、1 コマ描く間は操作を受け付けない
    #: （4K を 3 枚重ねて効果を積むと 1 コマ 60ms） 共有した GL コンテキストを
    #: 作れない機械では、入れたままでも画面のスレッドへ自分で戻る 切れるように
    #: するのは、ドライバとの相性で絵が乱れたときに逃げられるようにするため
    #: 実測は :data:`sashimono.engine.render.background.MEASURED_PREFETCH_STALL_MS`
    prefetch_thread: bool = True
    #: タイムラインやプレビューを操作している間は先読みを止め、手が止まってから貯める（#442 C）
    #: 既定は入 先読みの走り係は別のスレッドでも Python を動かすので、操作の最中に貯めると
    #: クリック 1 回の応答が遅れることがある 止めている間は貯まらないので、操作のすぐ後に
    #: 再生すると先読みの効きが少し遅れる 操作中も貯め続けたい人は切れる
    prefetch_yield: bool = True
    #: プレビューでは雨を軽く描く（#595 PR #652） 既定は入 拡散の大きい長い雨は、指定の角のまま
    #: 描くと 1 枚に数秒かかり、プレビューが固まる 入なら描く回数に上限を置き、越える分は拡散を
    #: 狭める 書き出しはいつも指定の拡散のまま描くので、プレビューと見た目が違いうる
    light_rain_preview: bool = True
    #: Python のスレッドの切り替えを細かくして、画面の応答を優先する（#442 C の 3 #440）
    #: 既定は入 裏のスレッドが Python を動かしている間、画面のスレッドは切り替えのたびに最大で
    #: 切り替えの間隔（Python の既定 5ms）待たされ、1 回の操作が数百 ms 止まることがある
    #: 細かくすると、裏のスレッドの処理は切り替えの分だけ遅くなる（実測は
    #: :data:`MEASURED_SWITCH`） 裏の処理を少しでも速く終えたい人は切れる
    responsive_switch: bool = True
    #: ごみ集めの全体回（世代 2）を自動で走らせず、手が止まったときに回す（#455 #442 B の後半）
    #: 既定は切 大きなプロジェクトでは全体回が 1 回 36ms ほどあり、選ぶ・動かす最中に当たると
    #: 1〜2 コマ止まる 手で回すと止まりは手が止まった後へ寄るが、操作し続ける間は集めるのが
    #: 遅れ（上限 :data:`sashimono.gc_policy.MAX_DEFER_S`）、メモリが少し増えたまま残る
    #: 実機の止まりの記録で全体回が多いと分かった人が入れられるようにする
    gc_manual: bool = False
    #: 書き出しで、GPU の合成を書き込み（色変換・エンコード・mux）の何枚ぶん先へ進めるか
    #: 0 で直列（1 枚ずつ、スレッドを使わない）
    #: 既定は 2 1 枚ぶんは画面 1 枚の RGBA（1080p で 8MB、4K で 33MB）なので、
    #: メモリの少ない機械では減らせるようにする 実測は
    #: :data:`sashimono.engine.encode.MEASURED_EXPORT_MS`
    export_pipeline_depth: int = DEFAULT_PIPELINE_DEPTH
    #: 書き出しの色変換（RGB から動画用の BT.709 の YUV へ）を GPU で行う（#372）
    #: 既定は入 1080p で 1 コマ 17ms が 13ms ほどに縮み、色の差は 8bit の丸めの 1 まで
    #: 書き出す前に、縞と乱数の試験の絵（書き出しと同じ大きさ）で CPU の変換と比べ、
    #: 食い違えば自分で CPU へ戻る 合成した最初のコマで比べないのは、暗転や単色で始まる
    #: 書き出しでは食い違いが差に出ないため 切れるように
    #: するのは、手元で確かめていない GPU の駆動で絵が乱れたときに逃げられるようにするため
    #: 実測は :data:`sashimono.engine.encode.MEASURED_GPU_COLOR_MS`
    export_gpu_color: bool = True
    #: 書き出す動画に、名前の付いた目印（マーカー）をチャプターとして埋めるか（#330）
    #: 2026-10-17 に利用者が決めた 既定は入 埋めても再生には響かず、プレーヤーで章送りが
    #: できる 要らない人だけ切ればよい 書き出しの窓で替えた値もここへ覚える
    export_chapters: bool = True
    #: 書き出しのビットレートの既定を、置いた素材に合わせるか（#414） 合わせるときも
    #: :attr:`export_bitrate_mbps` を上限にする 通しの確かめで、12 Mbps 決め打ちの既定は
    #: 1〜2 Mbps の素材を 7 倍の大きさにした 既定は入り 知らない人ほど、見た目の変わらない
    #: 大きなファイルに困る
    #: 素材より高い画質で書き出したい人（色を大きく変える・細かい図形を重ねる）は切る
    #: 書き出しの窓の欄の初めの値と、AI の書き出しの既定がこれに従う
    export_bitrate_auto: bool = True
    #: 書き出しのビットレート（Mbps） 素材に合わせるときは上限、合わせないときはそのままの値
    export_bitrate_mbps: int = DEFAULT_BITRATE_MBPS
    #: 書き出しと控えの作成で、どの作り手のエンコーダを先に試すか（#365）
    #: 既定は自動（NVIDIA → AMD → Intel → CPU の順で、この機械で書ける物） 知らない人は
    #: 速くて CPU の空く GPU を使うのが困らない側 同じビットレートなら CPU（libx264）の方が
    #: きれいなことが多いので画質を取る人は CPU を、GPU を 2 枚挿した人は使う側を選べるようにする
    #: 書き出しの窓でコーデックを名指しすれば、そちらが勝つ
    encoder_priority: str = PRIORITY_AUTO
    #: 重ねたレイヤーの映像デコードを、同時にいくつまで走らせるか 1 で並べない
    #: PyAV のデコードは GIL を解放するので、別の素材どうしなら本当に重なる
    #: 既定は 4 デコード中の絵を素材の数だけ抱えるので（4K で 1 枚 33MB）、
    #: メモリの少ない機械では減らせるようにする 実測は
    #: :data:`sashimono.engine.encode.MEASURED_DECODE_MS`
    decode_threads: int = DEFAULT_DECODE_THREADS
    #: リバーブ・ディレイ・音程の調整のキーフレームを、0.34 秒の区切りの中でもつなぐ
    #: 切ると区切りの頭の値で掛け、動きが最大 0.34 秒遅れて段になる（音程を動かすと階段に
    #: 聞こえる） 既定は入 つないでも 1 塊の手間は予算（21ms）の中に収まり、知らない人ほど
    #: 段を「壊れた音」と受け取る つなぐと値の動く区切りだけ 2 度掛けるので、遅い機械で
    #: 再生が途切れる人は切れるようにする 再生と書き出しの両方に効く（同じ音にするため）
    smooth_audio_motion: bool = True
    #: AviUtl2 のスクリプトモジュール（``.mod2`` の中身が DLL の物）を読む
    #: 既定は入 テレビ字幕のように、DLL が無いと絵が出ない配布スクリプトがある
    #: 読んだ DLL は Sashimono と同じ権限で動く（Lua の閉じ込めの外） 読むのは
    #: 本人がスクリプトフォルダへ置いた物だけだが、気になる人は切れるようにする
    native_modules: bool = True
    #: 控えと解析の進み具合を、素材一覧の行にも添える（ステータスバーには必ず出す）
    #: 既定は入 読み込んだ直後にプレビューが重い理由が、どの素材の控えを
    #: 作っている最中だからなのかを、知らない人ほど見て分かる必要がある
    #: 行の文字が 250ms ごとに変わるのが目障りな人は切れるようにする
    pool_progress: bool = True
    #: HDR（PQ・HLG）や広色域（BT.2020）の素材を読み込んだときに、SDR として扱うので
    #: 白っぽく出ると知らせる窓を出す（素材一覧の行の印はこの設定に関係なく出す）
    #: 既定は入 HDR を知らない人ほど、褪せた絵をソフトの不具合だと受け取る
    #: 知っていて HDR の素材を何度も読み込む人は、窓が邪魔なので切れるようにする
    hdr_notice: bool = True
    #: 画面の止まり（30ms を超えて操作を受け付けなかった所）を、その瞬間の処理の並びと一緒に
    #: 記録する（#442 の 0 番 不具合の報告用） 既定は切 見張りのスレッドが 1 秒に何十回も
    #: 起きて少しだけ重くなり、記録も溜まる カクつきを報告するときだけ入れてもらう
    #: 環境変数 ``SASHIMONO_STALL_WATCH`` でも入る（:mod:`sashimono.stall_watch`）
    stall_watch: bool = False
    #: 診断情報（ヘルプの〔診断情報を作る…〕 #516）を保存するときに初めに開くフォルダ
    #: 空は「ドキュメント」
    #: 保存した所を覚えて次の初めの場所にする 報告に添える物を毎回同じ所へまとめたい人がいるので
    #: 設定画面でも選べるようにする 送る物ではないので、どこを選んでも外へは出ない
    report_folder: str = ""
    #: AviUtl2 の汎用プラグイン（``.aux2``）を全部読んで、スクリプトが引くモジュールを探す
    #: 既定は切 切っている間は、名前を出すと確かめたプラグイン（合成フォントの
    #: ``comfont.aux2``）だけを読む 全部を読むと、関係の無いプラグインが初期化で
    #: Python を起動したりウィンドウを作ったり、本人の AviUtl2 の置き場へ書いたりする
    #: （Issue #135） 表に無いプラグインのモジュールを使いたい人だけが入れる
    all_aviutl_plugins: bool = False
    #: AviUtl2 本体のフォルダ（``aviutl2.exe`` と ``script.scn2`` のある所 #593）
    #: 既定は空 空なら環境変数 ``AVIUTL2_EXE`` と .aup2 の関連付けから探す 関連付けの無い
    #: 機械（Linux と macOS・入れずに置いただけの AviUtl2）は、ここで選ばないと本体の
    #: シーンチェンジの台本を読めない 台本は本人の手元から読むだけで、配る物には入れない
    aviutl2_folder: str = ""
    #: AviUtl2 本体のシーンチェンジ（``script.scn2``）を読んで、.aup2 の場面切り替えを
    #: 本体と同じ見た目で走らせる（#593） 既定は入 切ると今まで通り真ん中で入れ替える
    #: 本体の台本は Lua で、配布スクリプトと同じ閉じ込めの中で走る 気になる人は切れる
    aviutl2_builtin_scripts: bool = True
    #: 利用者が置いた台本の ``obj.pixelshader`` を GPU で走らせる（#593） 既定は切
    #: GPU に描かせた処理は終わるまで描画が待ち、重いシェーダを止める手立てが無い
    #: 中身を知っている本体の台本だけを走らせ、置いた台本を信じる人が入れる
    aviutl_user_pixelshader: bool = False
    #: 素材一覧の表示 一覧（``list``）かアイコン（``icons``）か
    #: 既定は一覧 名前と長さと大きさが 1 行で読めて、素材が何本あっても見渡せる
    #: 絵で選びたい人は一覧の上のボタンで切り替え、次に開いたときもそのままにする
    media_view: str = VIEW_LIST
    #: アシスタントが使うモデル 空は Claude Code の既定に任せる
    #: 既定を空にするのは、選べるようになる前と同じ動きにするため（アカウントに
    #: よって使えるモデルが違い、決め打ちすると使えない人が出る）
    ai_model: str = DEFAULT_AI_MODEL
    #: アシスタントの考える深さ 空は Claude Code の既定
    ai_effort: str = DEFAULT_AI_EFFORT
    #: アシスタントの入力欄で Enter だけで送る 切ると Ctrl+Enter で送り、Enter は改行
    #: 既定は入 チャットの多くが Enter で送る形で、知らない人はまずそう押す
    #: 長い指示を何行も書く人が、うっかり途中で送らないように切れるようにする
    chat_enter_sends: bool = True
    #: アシスタントの実行中、状態の行に回る印を添える（#250）
    #: 既定は入 文字だけだと、応答を待つ数十秒の間に固まったのかと迷う 動く物が
    #: 気になる人（OS の「視覚効果を減らす」を入れている人など）は切れる 切っても文字の状態は残る
    ai_busy_animation: bool = True
    #: アシスタントが指示をすべて終えたとき、別の窓を触っていたらタスクバーで知らせる
    #: 既定は切 頼んでいないのにタスクバーが光ると驚く 待つ間に別の作業をする人だけが入れる
    ai_done_alert: bool = False
    #: アシスタントが途中で止まったら、何をやって・どこで止まったかの要約（引き継ぎ #346）を
    #: AI の欄に出す 既定は入 止まったことに気付かないまま、半端な編集の上に次の指示を重ねると、
    #: どこまで済んだか分からなくなる 毎回出るのが煩わしい人は切れる 切っても要約は作り、
    #: AI は get_handoff で読める
    ai_handoff: bool = True
    #: AI の部品（claude-agent-sdk と同梱の Claude Code）を自動で新しくする（配布版だけ）
    #: 既定は入 新しいモデルは新しい Claude Code でないと断られ、知らない人はエラーの
    #: 意味が分からず困る 1 日に 1 回まで PyPI を確かめ、試した範囲の中の版だけを裏で入れる
    #: 通信を増やしたくない人は切れる 切っても導入の欄の〔更新を確かめる〕〔環境を更新〕は使える
    ai_auto_update: bool = True
    #: 空のプロジェクトへ最初の動画を置いたとき、プロジェクトの解像度とフレームレートを
    #: 動画に合わせるか 尋ねる（``ask``）・常に合わせる（``always``）・合わせない（``never``）
    #: 既定は尋ねる 黙って合わせると決まった形で作る人が困り、黙って合わせないと
    #: 60fps の動画が 30fps で書き出されたことに、書き出すまで気付けない
    match_video: str = MATCH_ASK
    #: 重ねたパネル（オブジェクト設定と AI アシスタント、メディアと字幕など）の
    #: タブを上（``top``）に出すか下（``bottom``）に出すか
    #: 既定は上 Qt の既定の下だと、パネルの名前を探して窓の一番下まで目を動かすことになり、
    #: タブがあること自体に気付かない人がいた（Issue #27） 下の方が見慣れた人は戻せる
    dock_tabs: str = DOCK_TABS_TOP
    #: 選んだクリップの外枠をプレビューに出し、掴んで位置・拡大率・回転を変える
    #: 既定は入 数を打つより早く、枠が無いと絵がどこまであるのか分からない 枠が絵の
    #: 確認の邪魔になる人は切れるようにする
    preview_handles: bool = True
    #: 選んだカメラ制御を、プレビューの上のドラッグで目標の周りへ回す・寄せる（#592）
    #: 既定は切 入れている間は、カメラ制御を選ぶとプレビューを押しても別のクリップを
    #: 選べなくなるので、知らない人が戸惑わない側にする
    camera_handles: bool = False
    #: プレビューの 3D の品質（カメラ制御の影の細かさと深度ぼけの滑らかさ #592）
    #: 既定は標準 高は影の縁と深度ぼけが書き出しと同じになるが重い 書き出しはいつも高
    scene_quality: str = "standard"
    #: プレビューで、画面の中の何も描いていない所に敷く地（#456） 既定は黒（書き出しと同じ）
    #: 黒い映像と見分けたい人は市松・暗い地・明るい地にする 書き出しとスナップショットは
    #: どれを選んでも黒 既定を変えると今までの見え方と書き出しの見え方が食い違うので、黒のまま
    preview_fill: str = FILL_BLACK
    #: プレビューで、画面（作品の枠）の外の余白の塗り方（#456） 既定は暗い灰色
    #: 黒だと黒い映像の端がどこか分からない 余白は書き出しに入らないので、変えても出力は同じ
    preview_margin: str = MARGIN_GRAY
    #: キーフレームのある値をプレビューで動かしたとき 再生ヘッドの所へ点を打つ（既定
    #: 利用者の決定 その時刻の絵だけが変わる）か、全部の点を同じだけずらすか
    keyframe_drag: str = KEYFRAME_DRAG_AT_PLAYHEAD
    #: タイムラインのクリップの上に、不透明度（絵）と音量（音）の線を出して直接動かせるようにする
    #: 既定は出す 設定パネルを開かずにフェードや音量を決められることを、知らない人ほど線を
    #: 見て気付く サムネイルや波形に線が重なるのが目障りな人、クリップの真ん中を掴んで動かす
    #: つもりで線を掴んでしまう人は切れるようにする
    value_lines: bool = True
    #: 目盛りの上にメモ（#690）の帯を出す 既定は出す 帯が見えていないと、動画に出ない覚え書きを
    #: 置けることに気付けない 使わない人は切れば、その高さだけトラックが広く見える
    note_strip: bool = True
    #: タイムラインで、これより細いクリップは名前・サムネイル・波形を描かず細い帯にする（画素）
    #: 細い帯には絵の平均の色と音の大きさだけを描く 既定は 24（名前の頭の 1 字が入る幅
    #: 今までの値） 細かく見たい人は 8 まで下げ、短いクリップが数千本あって描くのが重い
    #: 機械では上げる 狭くすると読めない切れ端が並び、広くすると拡大しても中身が出ない
    detail_min_width: int = 24
    #: ズームの途中で、初めて見る倍率の波形を作らず、近い倍率で作った波形を伸ばして仮に描く
    #: ズームが止まってから作り直す 既定は切（今の見た目） 伸ばした波形は列の束ね方が違うので
    #: 細かい山が少しずれて見える 境を越えた先の初めての倍率の 1 段で、波形を作る分（短い
    #: クリップ 2000 本の手元の計測で 3〜6ms 遅い機械ではその数倍）を省ける ズームの
    #: 引っかかりが気になる遅い機械の人は入れる
    stretch_waves: bool = False
    #: 設定パネルで、行の名前（数はスライダーも）のダブルクリックで値を初期値へ戻す
    #: 既定は入（利用者の要望） 初期値を覚えていなくても戻せ、戻しても取り消せる
    #: 行の名前を続けて押しがちで、うっかり戻るのが嫌な人は切れるようにする
    double_click_reset: bool = True
    #: 設定パネルの〔プリセット…〕で当てるとき、文字そのもの（タイマーの書式なども）も
    #: 当てる 既定は切（利用者の決定） 見た目だけを当て、打った文字は残す（テンプレートの
    #: 棚の着せ替えと同じ） 決まった文言の見出しを丸ごと当てたい人は入れる
    preset_with_text: bool = False
    #: 同じく、画面の中の位置（X と Y）とグループ制御の対象レイヤー数も当てる 既定は切
    #: どちらも置いた場所の事情で、
    #: 字幕の見た目を当てたら全部が保存した所へ寄ってしまう 決まった所に出す物を作る人は入れる
    preset_with_position: bool = False
    #: 同じく、当てる先に足してあるエフェクトを残してプリセットの物を足す 既定は切（入れ替える）
    #: 入れ替えると保存したクリップと同じ見た目になり、試しに当て比べても前のエフェクトが
    #: 重ならない グローと影のように別々に作ったプリセットを重ねて使う人は入れる
    preset_keep_effects: bool = False
    #: プリセットとエイリアスの一覧（管理の窓 #276 #277）の見本の絵の描き方
    #: 既定はエフェクトも描く（GPU 別のスレッドで描くので一覧を開く速さには響かない）
    #: GPU を使わせたくない人・古い機械の人は文字と図形だけ（軽い）か、出さない（名前だけ）
    library_thumbnails: str = THUMBNAILS_FULL
    #: 見本の絵の地 既定は市松模様 白い文字も黒い文字も見え、透けている所も分かる
    #: 実際に重ねる映像に近い地で見たい人は暗い地か明るい地にする
    library_backdrop: str = BACKDROP_CHECKER
    #: 一覧から消すときに確かめる 既定は入 消した物はごみ箱から戻せるが、戻せることを
    #: 知らない人には黙って消えたように見える 何件も続けて整理する人は切れる
    library_confirm_delete: bool = True
    #: テンプレートの棚の一覧にも見本の絵を出す 既定は入（利用者の決定） 描き方は上の
    #: 「プリセットの見本」と同じ 棚は数が多く、GPU や置き場を使わせたくない人は切れる
    #: 切っても選んだ 1 本の大きな下絵は出る
    shelf_thumbnails: bool = True
    #: プリセットやエイリアスを保存するとき、同じ名前なら確認せず上書きする 既定は切
    #: （保存の窓の「同じ名前があれば上書きする」の印は外れていて、入れるまで保存できない）
    #: 同じ物を何度も作り直す人は入れる 入れても前の内容はごみ箱へ移る
    save_overwrite_without_asking: bool = False
    #: 設定パネルで、焦点の無い欄（クリックしていない選択の欄・数値の欄・スライダー）でも
    #: ホイールで値を変える 既定は切 切っていると、焦点の無い欄の上のホイールはパネルを送る
    #: 入れていると、パネルを送る途中で通った欄の値が変わり、気付かずに取り消しの段が積まれる
    #: 欄にカーソルを載せて回すだけで値を変えたい人は入れられるようにする
    wheel_unfocused: bool = False
    #: タイムラインの磁石 クリップを動かす・端を伸び縮みさせる・置くときに、ほかのクリップの
    #: 端・再生位置・キーフレーム・書き出し範囲の端へ吸い付く 既定は入（利用者の決定）
    #: 1 コマずつ自由に置きたい人は、タイムラインの上の〔磁石〕で切れる（Shift で一時的にも）
    timeline_snap: bool = True
    #: 吸い付く距離（画面の画素） 画面の倍率で変わらない指の感覚で決める
    snap_distance: int = 8
    #: プレビューの磁石 位置を動かすときに画面の中央・端やほかの物の端と中央へ吸い付く
    #: タイムラインの磁石とは別に切れる（利用者の要望） 既定は入 知らない人ほど中央へ
    #: 揃えにくい 1 画素ずつ自由に置きたい人は切る（Shift で一時的にも）
    preview_snap: bool = True
    #: 目盛りで再生ヘッドを動かすときに、近くの先へ吸い付くか（#278 #313） 距離は上の
    #: ``snap_distance`` タイムラインの上の〔磁石〕の隣のボタンと同じ物で、〔磁石〕とは別に切れる
    #: 既定は入（利用者の決定 「磁石のように」） 前は Shift を押している間だけ吸い付く既定に
    #: していたが、Shift を押してから目盛りを押すと書き出し範囲のドラッグになるので、知らない
    #: 人には吸い付かせ方が分からなかった 入でも掴んだ後に Shift を押している間は外れ、
    #: 吸い付く距離（8 画素）の外では自由に動く 1 コマずつ合わせたい人はボタンで切る
    playhead_snap: bool = True
    #: 再生ヘッドが吸い付く先 クリップの頭と終わり・キーフレームのコマ・書き出し範囲の端・
    #: 目印（マーカー） 既定はクリップの磁石と同じ先で、目印は切 0.2.2 までは目印を描かず、
    #: 見えない所で引っ掛かったように見えたため 目盛りに旗を描くようになっても（#330）既定は
    #: 変えない 変えると、使い慣れた人の再生ヘッドが今まで止まらなかった所で止まる
    playhead_snap_clips: bool = True
    playhead_snap_keyframes: bool = True
    playhead_snap_work_area: bool = True
    playhead_snap_markers: bool = False
    #: 挿入貼り付け（Ctrl+Shift+V）で、再生ヘッドから後ろを押し出すトラック 全トラック
    #: （``all``）か、貼り先と、そこで押すクリップのリンクの相手・グループの仲間・焼き込んだ
    #: 字幕のトラックだけ（``target``）か 既定は全トラック（Premiere Pro の既定 全トラックの
    #: 同期ロックが入っている） 知らない人ほど、別のトラックに置いた字幕や BGM が貼った
    #: 長さぶんずれたことに後で気付く ほかのトラックを動かしたくない人は切り替えられる
    insert_paste: str = INSERT_ALL_TRACKS
    #: 新しく作るプロジェクトのトラックの方式（:class:`~sashimono.core.model.LayerMode`）
    #: 新規作成の窓の初期値と、起動した直後の空のプロジェクトに使う
    #: 既定は混合（YMM4・AviUtl と同じ 1 本のレイヤーに何でも置く 利用者の決定）
    #: 映像と音声を別のトラックに分けて並べる方が慣れている人は切り替えられる
    #: モデルの既定（分ける）とは別に持つ 古いファイルと試験の動きを変えないため
    new_project_layers: str = LayerMode.MIXED
    #: 新しく作る作品の編集の方針（#343） 新規作成の窓の初期値と、起動した直後の空の作品に使う
    #: 動画の作り手は作品をまたいで同じ書体と色を使うことが多く、作るたびに書き直させない
    #: 既定は空（決めていない） 開いた作品の方針は変えない（方針は作品に付く）
    new_project_style_guide: StyleGuide = field(default_factory=StyleGuide)
    #: 動画の映像と音声の置き方 映像と音声を別のトラックへ分けて置く（``split``）か、
    #: 1 本のクリップにまとめる（``together``）か 分けると、混合の方式では置いたレイヤーに
    #: 映像、その次のレイヤーから音声を 1 本ずつ並べ、どれも一緒に動く（リンク）
    #: まとめると、音声が 2 本以上ある動画（ゲームの録画のマイクの声など）は 1 本目だけを置く
    #: 既定は分ける（利用者の要望 音声が 1 本でも映像と音声を別のレイヤーに置き、
    #: 音声が複数あればレイヤー 1 に映像、レイヤー 2 以降に音 Issue #27）
    #: 1 本にまとめると 2 本目以降の音がタイムラインのどこにも無く、鳴らす手段に気付けない
    #: レイヤーが増えるのを嫌う人・YMM4 のように 1 本で持ちたい人は切り替えられる
    media_split: str = MEDIA_SPLIT
    #: 画面の色 暗い（``dark``）・明るい（``light``）・Windows の設定に合わせる（``system``）
    #: 既定は暗い 明るいテーマを足す前からの見た目で、映像の色を見る作業では周りが暗い方が
    #: 目が明るさに慣れない 明るい部屋で使う人・暗い画面の文字が読みにくい人は切り替えられる
    #: 「合わせる」を既定にしないのは、Windows を明るくしている人の画面が、版を上げた
    #: だけで黙って明るくなるため
    theme: str = THEME_DARK
    #: 画面の言語（#570 #577） 既定は日本語 本体に入れた表か、置いた言語パックの言語を選ぶ
    #: 変えたら再起動で効く（開いている窓を訳し直す作りは重く、漏れやすい） OS の言語に黙って
    #: 合わせないのは、版を上げただけで今の利用者の画面が変わるため 代わりに初めて起動したとき、
    #: OS の言語が日本語でなければ切り替えを 1 度だけ勧める（``language_offered``）
    language: str = SOURCE_LANGUAGE
    #: 切り替えを勧めたか 勧めるのは 1 度だけ 断った人に起動のたびに尋ねない
    #: 既定の偽は設定のファイルがまだ無い人（初めての起動）だけに効く 前の版の設定のファイルに
    #: この欄が無ければ、勧めたものとして読む（``PreferenceStore._parse``）
    language_offered: bool = False
    #: 起動画面の進み具合の文字を段ごとに切り替える（#526） 既定は入 起動している途中だと
    #: 知らない人ほど、文字が変わるのを見て固まっていないと分かる 動く物を嫌う人と、遅い機械で
    #: 描き直す分も惜しい人は切る 切っても起動画面そのものは出る（出さないと起動しているかが
    #: 分からなくなる） 起動画面は設定を読む前に出るので、ここと同じ既定を起動画面の側が持つ
    splash_motion: bool = SPLASH_MOTION_DEFAULT
    #: 起動したときに新しい版を確かめる（数時間に 1 回まで） 見つけたら裏で落として確かめておく
    #: 既定は入 古い版のまま直った不具合に困り続ける人を作らない 締め切り前など、編集環境を
    #: 変えたくない人は切る（切っている間は今の版に留まる ヘルプの〔更新を確かめる…〕で
    #: 手で確かめられる）
    update_check: bool = True
    #: 正式版より先に出すベータ版も受け取る 既定は切 作りが大きく変わることがあり、
    #: 知らない人がいきなり受け取ると困る
    update_beta: bool = False
    #: 落として確かめた新しい版を入れる前に尋ねる 既定は入（入れるには再起動が要り、
    #: 編集の途中で勝手に再起動しないため） 切ると、尋ねずに次の起動の頭で入れる
    update_confirm: bool = True
    #: 配布版の exe の隣の ``scripts`` に自分で置いた物を、起動のときに ``%APPDATA%`` の側へ
    #: 移すか 自動で移す（``auto``）・移すかを尋ねる（``ask`` 同じ物については 1 度だけ）・
    #: 何もしない（``off``） 既定は自動で移す（利用者の決定） zip を手で展開し直すと消える所に
    #: 置いたままだと、知らない人ほど失くす 読む順は変わらない（exe の隣より ``%APPDATA%`` が
    #: 後に読まれて勝つので、移しても同じ名前の勝ち負けは同じ） exe の隣にまとめておきたい
    #: 人は尋ねる・何もしないへ切り替える（〔互換〕→〔exe の隣のスクリプトを移す…〕からは
    #: いつでも移せる）
    scripts_move: str = SCRIPTS_MOVE_AUTO
    #: 新しく作る字幕（焼き込み）のテキストを、画面の幅に合わせて自動で折り返す（#249）
    #: 既定は入 知らない人ほど、長い字幕が画面からはみ出して切れるのに困る 改行を手で
    #: 決めたい人・字幕の整形の文字数だけで分けたい人は切れる 既にあるテキストには触らない
    subtitle_wrap: bool = True
    #: 折り返す幅（画面の幅の何 %） 既定 90 は左右に 5% ずつの余白で、縁取りと影が画面の
    #: 端に掛からない 端まで使いたい人は 100、狭くまとめたい人は下げる
    subtitle_wrap_percent: int = 90
    #: 字幕を置く窓（焼き込み・選んだ行を置く #308）で、最後に使った見た目を次も選んでおく
    #: 既定は切（今まで通り、タイムラインで選んでいるテキストがあればそれ、無ければ既定の見た目）
    #: 選ぶテキストを毎回替えて写す人が多く、覚えると前のプリセットが選ばれていて気付かない
    #: いつも同じエイリアスで字幕を置く人は入れる
    subtitle_look_remember: bool = False
    #: 覚えた見た目の鍵（``compat.subtitle_looks.LookChoice.key``） 設定画面には出さない
    #: 覚える設定が入っているときだけ、置くたびに書く
    subtitle_look_last: str = ""
    #: 字幕を起こし終えたら、続けて話者を分けて字幕に付ける（#323） 既定は切
    #: 2026-10-20 本人の決定 部品（話者の分離）を入れていない人と、1 人で話す動画しか作らない
    #: 人を、起こしのたびに待たせない 対談や実況を毎回分ける人は入れる
    speakers_after_transcribe: bool = False
    #: 保存していない変更を一定の間隔で退避し、落ちた後の起動で復元を勧める（#271）
    #: 既定は入（前からの動き） 切ると、落ちたときに最後に保存した所までしか戻らない
    #: 書き込みを減らしたい人・自分でこまめに保存する人は切れる
    autosave: bool = True
    #: 退避の間隔（秒） 既定 30 は前からの値 落ちたときに失うのは最大でこの長さの作業
    #: 短くするほど書き込みが増える（1 回は数百 KB の JSON）
    autosave_seconds: int = 30
    #: 上書き保存の前に、前の中身をバックアップとして残す（#271）
    #: 既定は入（前からの動き） 切ると「さっきの保存で壊した」を戻せない
    backup: bool = True
    #: 1 つのプロジェクトについて残すバックアップの数 既定 20 は前からの値
    #: 減らしたとき（置き場を変えた・入れ直したときも）超えた分は、設定画面で消える物を
    #: 見せて確かめ、OK でその場で消す 上書き保存のときは 1 本作って 1 本消すだけ
    backup_generations: int = 20
    #: 退避とバックアップの置き場 空は既定（``%LOCALAPPDATA%\Sashimono``）
    #: 既定を空で持つのは、ユーザー名やドライブが変わった機械でも既定の置き場を指し続けるため
    #: 書けない所を選んでいたら、その起動は既定の置き場へ戻して知らせる（黙って退避を止めない）
    state_folder: str = ""
    #: 復元を勧めたのに残っている落ちた作業の退避を、何日たったら片付けるか 0 は片付けない
    #: 既定は 0（前からの動き） 片付けるのは起動して復元を尋ねた後だけで、まだ一度も
    #: 勧めていない退避は古くても消さない
    recovery_keep_days: int = 0
    #: 退避とバックアップの置き場の容量の上限（MB） 0 は上限なし（既定 前からの動き）
    #: 超えたら古い物から片付ける 世代数の上限とは別に効き、先に当たった方で消える
    #: 開いている作業の今の退避・まだ勧めていない落ちた作業・各プロジェクトのいちばん
    #: 新しいバックアップは、上限を超えていても消さない
    state_limit_mb: int = 0
    #: テンプレートの棚の〔選択中のクリップに適用〕で、今のテキストの折り返しの幅を残す（#283）
    #: 既定は切（テンプレートと同じ見た目になる側） AviUtl と YMM4 のテンプレートの多くは
    #: 折り返しの幅を持たないので、残すと棚の見本と違う行の分かれ方になり、知らない人ほど
    #: 着せ替えが効いていないと受け取る 字幕の枠の幅を先に決めてから着せ替える人は入れる
    #: 入れると、幅を使っているテキストは組み方も残す（AviUtl2 の組み方は折り返さないので、
    #: テンプレートの組み方を取ると幅を残しても 1 行のままになる）
    restyle_keep_wrap: bool = False
    #: 指示があいまいなときは、AI アシスタントが作業の前に質問する（#296）
    #: 既定は入 知らない人ほど、短い指示で意図と違うクリップや範囲を変えられて困る
    #: 聞かれるのが手間な人・指示を細かく書く人は切れる 切ると質問の道具を渡さず、
    #: 指示の文からも聞き返す基準を外す
    ai_ask_questions: bool = True
    #: 手順が 3 つ以上かかる頼みは、AI アシスタントが始める前に計画（目標と手順）を示し、
    #: 進み具合を AI のパネルに出す（#340） 既定は入 知らない人ほど、長い作業の途中で何を
    #: しているのか・どこまで済んだのかが分からず、止めてよいかも決められない 計画を書く分だけ
    #: 道具の呼び出しが増える（手順 1 つに 2 回ほど）ので、速さと使う量を取る人は切れる
    #: 切ると計画の道具を渡さず、指示の文からも計画の決まりを外す
    ai_plan_first: bool = True
    #: AI アシスタントがグループを解く（``ungroup_clips``）前に、解いてよいかを尋ねる（#428）
    #: 「変更を自動で承認」でも尋ねる 既定は入 知らない人ほど、カットを頼んだだけで束ねた
    #: クリップが黙ってばらばらになり、後で仲間を動かしたときにずれて困る 任せきりで
    #: 止まってほしくない人は切れる 切ると、ほかの編集と同じ許可の窓だけになる
    ai_ask_before_ungroup: bool = True
    #: AI の道具が作品の欄の Lua（``lua_script``）の本文を置く・書き換えるのを許すか（#594）
    #: 欄の Lua は合成した画面の画素を読めるコードで、描くたびに走る 既定は切 映像を AI へ
    #: 送るのを許していない人の所でも、別の素材の画素を使う処理を AI が作品に入れられてしまう
    #: AI に Lua を書かせたい人は入れられる 入れても、置いた本文は記録に残す
    #: （:mod:`sashimono.ai.field_lua`） 外の AI（MCP・HTTP）もこの設定に従う
    ai_field_lua: bool = False
    #: AI のパネルの〔変更を自動で承認〕を、入れた状態で開くか（#414） 既定は切 通しの確かめで
    #: 1 本の編集に 41〜75 回の確かめが出たが、取り消せる編集でも黙って進むと困る人がいる
    #: いつも任せる人は入れておけば、起動のたびに入れ直さずに済む 取り消せない操作（保存・書き出し）
    #: と外へ送る物の確かめは、入れていても出る
    ai_auto_approve: bool = False
    #: 外の AI（Claude Code・Codex が ``Sashimono.exe --mcp`` を子として起こす）から、
    #: 起動中のアプリの作品を読めるようにする（#559） 既定は切 入れると今のユーザーだけが開ける
    #: 名前付きパイプを開き、保存していない編集まで外の AI に読まれる 知らない人の作品を、
    #: 頼んでいないプログラムに読ませない 切のときはパイプを開かない 取り消せる編集（#560）は
    #: 許可の窓で本人が許したときだけ行う
    ai_external_access: bool = False
    #: 外の AI からの取り消せる編集を、許可の窓を出さずに通す（#560） 既定は切
    #: アプリの中の AI の「変更を自動で承認」とは別にする 知らない間に外から作品が変わらないように
    #: 外の AI に任せて席を外す人は入れる 送ってよいかの確かめは、入れていても出る
    ai_external_auto_approve: bool = False
    #: 外の AI からの頼み 1 回で、許可・送ってよいか・アプリの中の AI の作業の終わりを待つ長さ（秒）
    #: 既定は Codex の既定の待ち（約 60 秒）に収まる 45 秒 長くすると窓に答える時間は増えるが、
    #: 外の AI の待ちより長いと答えた結果が届かない（外の AI の側の待ちも伸ばす）
    ai_external_wait_seconds: int = DEFAULT_EXTERNAL_WAIT
    #: 外の AI の接続を「次からも」と許した名乗りと、初めて繋いだ時刻（ISO の形）の組（#561）
    #: 並びは許した順 同じ名乗りの接続は尋ねずに通す 設定画面の一覧から取り消せる
    #: 名乗りは外の AI が自分で書く物で確かな見分けにはならない（窓と手順書に書いた） 既定は空
    #: （初めての接続は必ず尋ねる） 許すかは窓で本人が答えたときだけ足す
    ai_external_clients: tuple[tuple[str, str], ...] = ()
    #: 同じ PC の中のプログラムから HTTP の API で作品を読み、取り消せる編集を
    #: 行えるようにする（#507）
    #: 既定は切 入れると 127.0.0.1 のポートを開き、合言葉を知るプログラムが保存していない編集まで
    #: 読める 知らない人の PC で、頼んでいないプログラムに読ませない 切のときはポートを開かない
    #: 編集の許可の窓と待つ長さは外の AI と同じ 窓を省く設定だけは HTTP の物
    #: （:attr:`http_api_auto_approve`）に従う
    http_api_enabled: bool = False
    #: HTTP の API のポート 既定はよく使われる開発用のポートを避けた番号 ほかのプログラムと
    #: ぶつかったときに変えられるようにする
    http_api_port: int = HTTP_API_DEFAULT_PORT
    #: HTTP の API の合言葉 設定画面が初めて開いたときに作る（空のままでは受け口を開かない）
    #: 漏れたと思ったら設定画面で作り直す 作り直すと古い合言葉の受け口は閉じる
    http_api_token: str = ""
    #: HTTP の API からの取り消せる編集を、許可の窓を出さずに通す（#507） 既定は切
    #: 外の AI の「自動で承認する」とは別にする 外の AI に任せた人が HTTP を入れただけで、
    #: 合言葉を持つどのプログラムも窓無しで作品を変えられるようにならないように
    http_api_auto_approve: bool = False
    #: 削除して詰めたあと（Shift+Delete と右クリックの「削除して詰める」）、再生ヘッドを
    #: 消した所の頭（つなぎ目）へ動かす（Issue #299） 既定は入 詰めると後ろが前へ寄り、
    #: 元の位置はつなぎ目と関係の無い所を指す つなぎ目を確かめたい人が多い
    #: 再生中に消したときは、止めずに頭から続ける（末尾に着いたら続きが無いので止める）
    #: 動いてほしくない人は切れば今までどおり
    ripple_playhead: bool = True
    #: 削除して詰めるとき、別のトラックの字幕・重ねの層も同じだけ詰めるか（#413） 切ると前の動き
    #: （消したクリップのトラックだけが詰まる）に戻る 既定は入り 切れたままだと字幕がずれる
    ripple_layers: bool = True
    #: AI アシスタントの完成物の検査（#337）が比べる音量の基準（LUFS） 選べるのは
    #: :data:`~sashimono.engine.checks.LOUDNESS_TARGETS` 配信か放送かで答えが 9 LU も違う
    #: 既定は配信の -14 個人の作品はほとんどが配信へ出す 放送へ出す人は -23 / -24 を選ぶ
    check_loudness_target: int = -14
    #: AI アシスタントが音量を基準へそろえる（``normalize_loudness``）とき、音の山が天井に当たって
    #: 届かなければ、リミッターで山を抑えて基準まで上げるか（#414） 既定は入り 通しの確かめで、
    #: 一瞬の山のせいで基準に 3.8〜6 LU 届かなかった 抑えるのは山だけで、話し声の大きさは変わらない
    #: 山の音の立ち上がりをそのまま残したい人（音楽・効果音の作品）は切る 切ると前の動き
    #: （山の手前で止めて、届かないことを伝える）
    loudness_limiter: bool = True
    #: そのとき抑えてよい山の量（dB #494 :data:`~sashimono.core.mixing.LIMITER_DEPTHS`）
    #: 既定は 12 話し声の配信は 8〜10 dB 抑えないと -14 LUFS に届かない 抑えるのは届くのに
    #: 要る量だけ 立ち上がりを残したい人（音楽・効果音の作品）は浅くする
    loudness_depth: int = int(MAX_LIMITER_DB)
    #: AI アシスタントが字幕を起こすとき、モデルを指示されなければ使うモデル（#469） 選べるのは
    #: 起こしの窓と同じ :data:`~sashimono.asr.backend.MODELS` 既定は一番正確な large-v3
    #: 速さと精度の釣り合いは機械と素材で答えが違う GPU の無い PC で下書きだけ欲しい人は
    #: large-v3-turbo などへ下げる 窓から人が起こすときは窓の選択に従い、これは使わない
    #: 決めないままだと AI が速さを気にして small を選び、同じ素材でも字幕の質が呼ぶたびに変わった
    ai_transcribe_model: str = DEFAULT_ASR_MODEL
    #: 字幕起こしで語の時刻も取るか（#420） 取ると AI が語の境目で切れ、字幕の下に残った語も
    #: 読める 実物の素材で起こす時間は素材によって 0.8〜2 倍（large-v3 と GPU）・1.1〜1.2 倍
    #: （small と CPU）だった 既定は入り 切ると起こしは速いことがあるが、切り抜きが言葉の途中で
    #: 切れやすくなる 起こしの窓のチェックの初めの値もこれ
    word_timestamps: bool = True
    #: 起こした字幕の行の頭と終わりを、近くの声の出だしと終わりへ寄せる（#426） 既定は入り
    #: 寄せないと、合成の声の 3 組で頭が 0.2〜0.3 秒早く出て、終わりが早くも遅くもずれた
    #: （利用者の「字幕が声より早く出て遅く消える」） 寄せると頭のずれは 9 割が 0.09 秒以内
    #: 音楽や雑音の上で話す素材で寄せ方が合わない人は切れる 起こしの窓の初めの値もこれ
    subtitle_fit_voice: bool = True
    #: 起こした字幕の頭をずらす（ミリ秒 負は早く出す #426） 既定 0 は声の出だしに合わせる
    #: 少し前から出ている方が読み始めやすい人は負にする
    subtitle_start_offset_ms: int = 0
    #: 起こした字幕の終わりをずらす（ミリ秒 正は遅く消す #426） 既定 0 は声の終わりに合わせる
    #: 声が終わってすぐ消えると読み切れない人は正にする 次の行の頭は越えない
    subtitle_end_offset_ms: int = 0
    #: AI アシスタントが検査（#337）で見つけた問題を直して調べ直す回数の上限（#339）
    #: どこまで任せるかは人で違う 0 は調べるだけで直さない 既定の 3 は、音量をそろえた後に
    #: 音割れや字幕を直すような 2〜3 段の直しで足り、止まらない繰り返しは早めに人へ返す側
    ai_fix_rounds: int = 3
    #: AI アシスタントが BGM を話している間だけ下げる（ダッキング #329）ときの既定の下げ幅（dB）
    #: 声を聞かせたい量は作品と BGM で違う AI に値を言わなければこれを使う 既定は放送や
    #: 配信の手引きでよく使う 10〜15 dB の真ん中の 12（:mod:`sashimono.core.mixing`）
    duck_depth_db: int = DEFAULT_DUCK_DEPTH_DB
    #: ダッキングで下げ始めてから下がり切るまでの長さ（ミリ秒） 既定は 300 短いほど BGM が
    #: ぶつりと切れたように聞こえ、長いほど声の頭に BGM が残る
    duck_attack_ms: int = DEFAULT_DUCK_ATTACK_MS
    #: ダッキングで話し終えてから元の音量へ戻るまでの長さ（ミリ秒） 既定は 800 短いと文の間で
    #: BGM が出入りして落ち着かない（ポンピング）
    duck_release_ms: int = DEFAULT_DUCK_RELEASE_MS
    #: AI アシスタントが付ける強調の動き（#331）の既定 どれだけ寄るか・揺らすか・どれだけ速く
    #: 動くかは人と作品で違う AI に値を言わなければこれを使う 既定は寄ったと分かり、画面の端が
    #: 大きく欠けず、字幕が読めなくならない側（:mod:`sashimono.core.emphasis`）
    #: ズームの拡大率（今の大きさからの %）
    emphasis_zoom_percent: int = DEFAULT_EMPHASIS_ZOOM_PERCENT
    #: ポップ（一瞬ふくらんで戻る）の拡大率（%）
    emphasis_pop_percent: int = DEFAULT_EMPHASIS_POP_PERCENT
    #: 揺れの幅（画素 上下左右それぞれ）
    emphasis_shake_px: int = DEFAULT_EMPHASIS_SHAKE_PX
    #: パンで向きだけを言われたときにずらす長さ（画素）
    emphasis_pan_px: int = DEFAULT_EMPHASIS_PAN_PX
    #: 動き始めてから動き切るまで（と戻るまで）の長さ（ミリ秒）
    emphasis_ramp_ms: int = DEFAULT_EMPHASIS_RAMP_MS
    #: 動き方（:data:`~sashimono.core.emphasis.EMPHASIS_EASINGS`） 既定はなめらかに動き出して止まる
    emphasis_easing: str = DEFAULT_EMPHASIS_EASING
    #: AI アシスタントが演出を付ける（#470 #478）ときのジャンルと強さ どれだけ付けるかは
    #: 人と作品で違う 頼みの文で言わなければこれを使う 既定は実況・控えめ（付けすぎた演出は
    #: 1 つずつ外す手間が要るが、足りない分は頼み直せば足せる 2026-11-16 に本人が決めた）
    #: ジャンル（:data:`~sashimono.core.direction_recipes.GENRES`）
    direction_genre: str = DEFAULT_GENRE
    #: 強さ（:data:`~sashimono.core.direction_recipes.STRENGTHS`）
    direction_strength: str = DEFAULT_STRENGTH
    #: エクスプローラー（#520 #521）に登録したフォルダと分類 既定は空（素材は同梱せず、
    #: ネットからも取らない 2026-11-24 本人の決定） 分類はフォルダごとに 1 つ
    #: エクスプローラーと `表示 → 設定…` の両方から変えられる
    explorer_folders: tuple[LibraryFolder, ...] = ()
    #: AI アシスタントが自動で使ってよい分類（#522） 既定は効果音と BGM だけ 動画と画像は
    #: 作品の絵そのものを変えるので、使わせたい人だけが選ぶ（同じく本人の決定）
    explorer_ai_categories: tuple[str, ...] = DEFAULT_AI_CATEGORIES
    #: AI が頼まれなくても BGM を付けてよいか 既定は頼まれたときだけ（勝手に曲が鳴ると、
    #: 曲の要らない作品で 1 本ずつ外す手間が要る 足りなければ頼めば付く）
    explorer_ai_bgm: bool = False
    #: エクスプローラーで試聴する音量（%） 100 は作品の再生と同じ大きさ（素材をそのまま鳴らす）
    #: 大きな効果音を続けて聞くと耳が疲れるので、下げたい人が下げられるようにする
    explorer_preview_volume: int = 100
    #: 登録したフォルダの素材を置くときの音量（#555 分類, %） 100（素材のまま）の分類は書かない
    #: BGM を何十曲も入れる人は、1 曲ずつ〔既定にする〕を選ばずに分類ごとの大きさで置きたい
    #: 既定は空（どの分類も 100% 知らない人の置き方を変えない） 読み込むときに素材の既定
    #: （#524）として付けるので、その素材だけの既定を覚えてあればそちらが勝つ
    explorer_place_volumes: tuple[tuple[str, int], ...] = ()
    #: エクスプローラーの表示 一覧（列のある表 既定）かアイコン（見本の絵） 一覧の方が名前と
    #: 長さを並べて比べられ、見本の絵を作る裏の仕事も起きない パネルのボタンで選んだ物を覚える
    explorer_view: str = EXPLORER_VIEWS[0]
    #: アイコン表示の絵の幅（画素） パネルの大きさのスライダーで選んだ物を覚える
    explorer_icon_size: int = 128
    #: 中身の行をダブルクリックしたとき 下見で再生する（既定 メディアブラウザーと同じ）か、
    #: タイムラインへ置くか 置く方に慣れた人は変えられる
    #: 置くのはドラッグと〔タイムラインへ〕でもできる
    explorer_double_click: str = EXPLORER_DOUBLE_CLICKS[0]
    #: エクスプローラーのお気に入り（ファイルとフォルダの場所 入れた順） すぐ呼び出したい素材を
    #: 木の一番上にまとめる（2026-11-24 本人の要望） 作品ではなく本人に付ける（どの作品を開いても
    #: 同じ） 消えた・移った物も外さずに残す 欄の名前を ``_paths`` で終えるのは、AI へ送る設定の
    #: 写しで名前と場所として値ごと伏せるため（:mod:`sashimono.ai.outbound`）
    explorer_favorite_paths: tuple[str, ...] = ()
    #: 最後に開いていたフォルダと選んでいたファイル 次の起動ではそこから開く 好みではなく
    #: 覚えている物なので、書き出しのフォルダと同じく設定画面には出さない
    explorer_last_folder: str = ""
    explorer_last_file: str = ""
    #: AI アシスタントがジャンプカットのつなぎ目を目立たなくする（#332）ときの既定
    #: 溶かすか寄るか・どれだけの長さかは人と作品で違う AI に値を言わなければこれを使う
    #: 既定は短いクロスフェードと 20 ms の音のフェード（絵の中身が欠けない側
    #: :mod:`sashimono.core.seams`）
    #: 映像の処理（:data:`~sashimono.core.seams.SEAM_VIDEOS`）
    seam_video: str = DEFAULT_SEAM_VIDEO
    #: クロスフェードの長さ（ミリ秒）
    seam_crossfade_ms: int = DEFAULT_SEAM_CROSSFADE_MS
    #: 1 本おきに寄るときの拡大率（%）
    seam_zoom_percent: int = DEFAULT_SEAM_ZOOM_PERCENT
    #: 音の継ぎ目のフェード（ミリ秒） 0 で音は触らない
    seam_audio_fade_ms: int = DEFAULT_SEAM_AUDIO_FADE_MS
    #: AI アシスタントがナレーションの声を作る（#335）ときの既定 どのエンジンをどこで動かすか・
    #: どの声が好きかは人と機械で違う（2026-10-20 利用者の決定 エンジンの場所と既定の声は
    #: 設定画面に出す） 既定は VOICEVOX を入れて起動しただけでつながる場所と、エンジンの
    #: 一覧の最初の声（声の ID はエンジンごとに違うので、決め打ちにすると片方で断られる）
    #: エンジンの場所 自分の機械の中だけ
    #: （:func:`~sashimono.engine.audio.voicevox.check_engine_url`）
    narration_engine_url: str = DEFAULT_ENGINE_URL
    #: 既定の声の ID ``AUTO_VOICE``（-1）はエンジンの一覧の最初の声
    narration_voice: int = AUTO_VOICE
    #: 既定の声の名前 エンジンが動いていないときにも、設定の窓で何を選んだかを見せる
    narration_voice_name: str = ""
    #: 話す速さと声の大きさ（%）
    narration_speed_percent: int = 100
    narration_volume_percent: int = 100
    #: AI が既定と違う声を選んでよいか 既定は選んでよい 声は毎回の確かめの窓に出るので、
    #: 知らない声で作られることは無い 切ると、いつも同じ声で読ませたい人が AI に選び直されない
    narration_ai_picks_voice: bool = True
    #: 作った声に台本から字幕を付けるか（文ごとに区切り、声の長さに合わせる） 既定は付ける
    #: （2026-10-20 利用者の決定） 字幕を別に起こす人・字幕の要らない人は切れる AI も従う
    narration_subtitles: bool = True
    #: AI アシスタントがクリップの色を自動で整える（#336）ときの強さ（%） 測ったとおりに直す
    #: 量にこれを掛ける 既定は控えめ（:mod:`sashimono.engine.auto_color`） 夕焼けの赤みや
    #: 夜の暗さのように、わざとそう撮った絵まで真っ平らにしないため
    auto_color_strength: int = DEFAULT_AUTO_COLOR_STRENGTH
    #: AI アシスタントが音のノイズを自動で減らす（#336）ときに下げる量（dB）
    #: 大きいほど雑音は消えるが、声の小さい所まで削れて水の中で話すような音になる
    #: 既定は 12 dB（雑音がおよそ 4 分の 1 :mod:`sashimono.effects.denoise`）
    denoise_reduction_db: int = int(DEFAULT_REDUCTION_DB)
    #: AI アシスタントが横の作品を縦の作品に作り替える（#334）ときの既定
    #: どの縦の大きさで出すか・枠を止めるか追うかは人と作品で違う AI に値を言わなければこれを使う
    #: （:mod:`sashimono.core.reframe`）
    #: 作る大きさ（:data:`~sashimono.core.reframe.REFRAME_SIZES`） 既定はショート動画の 1080x1920
    reframe_size: str = DEFAULT_REFRAME_SIZE
    #: 枠の動かし方（:data:`~sashimono.core.reframe.REFRAME_FOLLOWS`） 既定は収まる場面は止め、
    #: 外れる場面だけ追う（動き続ける枠は、知らない人が見ると酔いやすい）
    reframe_follow: str = DEFAULT_REFRAME_FOLLOW
    #: 追うときにならす長さ（ミリ秒） 長いほどゆっくり動く
    reframe_smooth_ms: int = DEFAULT_REFRAME_SMOOTH_MS
    #: 被写体の見積もりに顔の位置（#324 #407）も使うか 画面の解析の部品が入っているときだけ
    #: 効く 既定は使う（入れた人は人の映る素材で使うことが多い） 顔を調べる間を待ちたく
    #: ない人と、顔でない物（手元・品物）を映したい人が切る
    reframe_faces: bool = DEFAULT_REFRAME_FACES
    #: 素材を読み込んだとき（とプロジェクトを開いたとき）に、場面の切り替わりを裏で調べて
    #: 覚えるか（#321） AI アシスタントの道具（detect_scenes）が使う 既定は AI アシスタントが
    #: 入っているときだけ 場面の解析は素材を全フレーム読むので、AI を使わない人の機械で
    #: 毎回 CPU を使わせない（4K 154 秒を 2 本のスレッドで 38 秒） AI を使う人は入れて
    #: おけば、頼んだときに待たずに返る いつも作る・作らない（AI が頼んだときだけ読む）も選べる
    scene_analysis: str = SCENES_WITH_AI
    #: 場面の解析に使うデコードのスレッドの数 0 はすべて 既定は 2（裏で読む間も編集と再生に
    #: CPU を残す） 速い機械で早く終えたい人は増やし、遅い機械では 1 にする
    #: 縮める大きさや間引きでは速さが変わらなかった
    #: （:data:`sashimono.engine.scenes.MEASURED_SCENE_SECONDS`）ので、
    #: 速さと重さの釣り合いはこれ 1 つで取る
    scene_threads: int = DEFAULT_SCENE_THREADS
    #: 画面の中身（文字と顔の位置 #324）をいつ調べるか 既定は AI が頼んだときだけ
    #: 調べるのは場面ごとに数枚でも、4K の素材では 1 枚 0.4 秒ほどかかる
    #: （:data:`sashimono.engine.vision.sampling.MEASURED_SCREEN_SAMPLE`）
    #: 部品を入れただけの人の機械で、読み込むたびに裏で CPU を使わせない 頼んだときに
    #: 待ちたくない人は、読み込んだとき（部品が入っていれば）に切り替える
    screen_analysis: str = SCREEN_ON_DEMAND
    #: 画面の中身を調べるとき、場面ごとに調べる枚数 多いほど場面の中の動き（歩く人・
    #: 流れるテロップ）を拾うが、その分だけ待つ
    screen_samples: int = DEFAULT_SAMPLES_PER_SCENE
    #: 画面の中の文字を読む方式（2026-10-21 本人の決定） 既定は Windows の OCR（速い 720p で
    #: 1 枚 0.1 秒ほど） 飾った文字も読みたい人は RapidOCR（1 枚 1 秒ほど 別の部品）を選ぶ
    #: 実素材の飾った題字で、読めた字は 5% と 56% だった
    ocr_engine: str = OCR_WINDOWS
    #: 書き出しの窓で前に書き出したフォルダ 空はまだ書き出していない
    #: 好みではなく覚えている物なので、設定画面には出さない 次に開いた書き出しの窓の
    #: 初めの場所になり、AI アシスタントが書ける場所にも入る（作品のフォルダと、人が
    #: 窓で選んで書き出した所だけ 2026-10-14 利用者の決定 #350）
    export_folder: str = ""
    #: 書き出しの窓で前に選んだ形式（#527 ``mp4`` ``webm`` ``mp3`` など
    #: :data:`~sashimono.engine.encode.FORMAT_KEYS`） 書き出し先のフォルダと同じく
    #: 好みではなく覚えている物なので、設定画面には出さない BGM だけを何本も書き出す人が
    #: 窓を開くたびに選び直さずに済む 既定は MP4（今までと同じ）
    export_format: str = DEFAULT_FORMAT
    #: 持ち出し用パッケージ（#423）を開くときに展開するフォルダ 空は既定
    #: （``%LOCALAPPDATA%\Sashimono\packages``） 素材ごと取り出すので数十 GB になりうる
    #: 空きのある別のドライブへ移したい人がいるので、設定画面で選べるようにする
    package_folder: str = ""
    #: 作品を開くとき、素材を作品のフォルダから見た相対の場所で先に探す（#447）
    #: 偽（既定）は前と同じく保存したときの場所を先に見て、無ければ相対の場所を見る
    #: 作品のフォルダを写して別の作品にした人は、写した先の素材を指してほしいことがあり、
    #: 元の素材を指してほしい人もいる 既定は前の版と同じ物を開く側
    media_relative_first: bool = False
    #: 素材の既定（#524）をほかの作品でも使う 真（既定）なら、覚えた既定を本人の置き場にも
    #: 書き、読み込んだ素材へ写す 本人が〔既定にする〕を選んだのだから、別の作品で同じ素材を
    #: 置いたときにも効くと思うのが自然 作品ごとに置き方を変えたい人は切る
    media_defaults_global: bool = True
    #: 〔静止画をタイムラインへ置く〕（#525）で置く長さ（秒） 止め絵に使う人とサムネイルに使う人で
    #: 欲しい長さが違う 既定は素材の静止画を置くときと同じ 5 秒
    still_seconds: int = 5
    #: 持ち出し用に書き出す窓で前に選んだ物 好みではなく覚えている物なので設定画面には出さない
    #: 窓の既定は知らない人が困らない側（使う範囲だけ・前後 1 秒・付け足しの情報を取り除く）
    #: 素材をまるごと入れる
    package_whole: bool = False
    #: 使う範囲の前後に足す余裕（秒）
    package_margin_seconds: int = 1
    #: 撮った場所などの付け足しの情報を残す
    package_keep_metadata: bool = False
    #: AI アシスタントが外（Anthropic）へ送る物ごとに、送る前に尋ねる（``ask``）・尋ねずに
    #: 送る（``allow``）・送らない（``deny``）（#342 :mod:`sashimono.ai.outbound`）
    #: 既定は尋ねる 何が外へ出るかを知らないまま、映像の絵や字幕の文が送られるのは困る
    #: 尋ねる窓で「送る」と答えると ``allow`` を覚える 設定で ``ask`` へ戻すとまた尋ねる
    #: 映像の絵（プレビューを描いた画像）
    ai_send_frames: str = SEND_ASK
    #: 字幕と文字（字幕起こしの結果・テキストのクリップの文）
    ai_send_text: str = SEND_ASK
    #: 素材の名前と場所 送らないと決めたら、伏せ字にして送る
    ai_send_files: str = SEND_ASK
    #: 送る前の確かめを、道具の呼び出しごとに出すか（#425） 既定は種類ごとにアプリを閉じるまで
    #: 1 回 呼び出しごとにすると細かく確かめられるが、絵を何枚も見る作業で何十回も尋ねられる
    #: 確かめたい細かさは人で違うので選べるようにする
    ai_send_ask_each_call: bool = False
    #: AI へ送った物の記録（日時・道具・種類・件数 #425 :mod:`sashimono.ai.send_log`）を残すか
    #: 中身は残さない 既定は残す 尋ねない設定にした後も、何がどれだけ出たかを見直せるように
    #: 使った履歴をこの機械に残したくない人は切れる
    ai_send_log: bool = True
    #: AI アシスタントが使う量の上限（#344 :mod:`sashimono.ai.budget`） 0 は上限なし
    #: どこまで使ってよいかは契約と懐で人ごとに違う 既定は、ふつうの指示では当たらず、同じ道具を
    #: 繰り返して止まらなくなった指示は止まる量 当たっても、既定では続けるかを尋ねるだけ
    #: 1 回の指示のトークン（入力 + キャッシュの書き込み + 出力）
    ai_limit_turn_tokens: int = DEFAULT_TURN_TOKENS
    #: 1 回の指示で送る絵の枚数
    ai_limit_turn_images: int = DEFAULT_TURN_IMAGES
    #: 1 回の指示の時間（分）
    ai_limit_turn_minutes: int = DEFAULT_TURN_MINUTES
    #: 1 日のトークン
    ai_limit_day_tokens: int = DEFAULT_DAY_TOKENS
    #: 1 日に送る絵の枚数
    ai_limit_day_images: int = DEFAULT_DAY_IMAGES
    #: 上限に当たったとき 止めて続けるかを尋ねる（``ask``）・尋ねずに止めて知らせる（``stop``）
    #: 既定は尋ねる 知らない人が黙って止められると、AI が途中で投げ出したように見える
    #: 席を外して任せる人は、尋ねる箱で待たされないよう「尋ねずに止める」を選べる
    ai_limit_action: str = LimitAction.ASK.value
    #: AI に見せる絵 1 枚の長い辺の上限（画素 :data:`~sashimono.ai.budget.IMAGE_EDGES`）
    #: 既定は #361 で決めた 1568（モデルが縮めずに読める大きさ） 費用を抑えたい人は小さくする
    ai_image_edge: int = DEFAULT_IMAGE_EDGE

    def budget_limits(self) -> Limits:
        """AI の上限 ブリッジの数え（:class:`~sashimono.ai.budget.UsageMeter`）へ渡す"""
        return Limits(
            turn_tokens=self.ai_limit_turn_tokens,
            turn_images=self.ai_limit_turn_images,
            turn_seconds=self.ai_limit_turn_minutes * 60,
            day_tokens=self.ai_limit_day_tokens,
            day_images=self.ai_limit_day_images,
            action=LimitAction(self.ai_limit_action),
            image_edge=self.ai_image_edge,
        )

    def send_choices(self) -> dict[Outbound, SendChoice]:
        """AI へ送る物ごとの選択 ブリッジ（:class:`~sashimono.ai.bridge.EditorBridge`）へ渡す"""
        return {
            Outbound.FRAMES: SendChoice(self.ai_send_frames),
            Outbound.TEXT: SendChoice(self.ai_send_text),
            Outbound.FILES: SendChoice(self.ai_send_files),
        }

    def with_send_choice(self, kind: Outbound, choice: SendChoice) -> Preferences:
        """1 つだけ変えた設定 確かめの窓で「送る」と答えた物を覚えるのに使う"""
        if kind is Outbound.FRAMES:
            return replace(self, ai_send_frames=choice.value)
        if kind is Outbound.TEXT:
            return replace(self, ai_send_text=choice.value)
        if kind is Outbound.FILES:
            return replace(self, ai_send_files=choice.value)
        # 同意の要らない物（指示・編集の構成）は、いつも送るので覚える所が無い
        raise ValueError(f"{kind} は送る前に尋ねる物ではありません")

    @property
    def subtitle_wrap_share(self) -> int:
        """字幕の折り返しの幅（画面の幅の %） 切ってあれば 0（折り返さない）"""
        return self.subtitle_wrap_percent if self.subtitle_wrap else 0

    @property
    def subtitle_timing(self) -> SubtitleTiming:
        """起こした字幕の時刻の合わせ方（#426）"""
        return SubtitleTiming(
            fit_to_voice=self.subtitle_fit_voice,
            start_offset_ms=self.subtitle_start_offset_ms,
            end_offset_ms=self.subtitle_end_offset_ms,
        )

    @property
    def export_bitrate(self) -> BitrateChoice:
        """書き出しのビットレートの既定の決め方（#414）

        書き出しの窓と AI の書き出しが同じ物を使う
        """
        return BitrateChoice(auto=self.export_bitrate_auto, mbps=self.export_bitrate_mbps)

    @property
    def duck_shape(self) -> DuckShape:
        """AI アシスタントのダッキング（#329）の既定の形 AI が値を言わなければこれを使う"""
        return DuckShape(
            depth_db=float(self.duck_depth_db),
            attack_ms=self.duck_attack_ms,
            release_ms=self.duck_release_ms,
        )

    @property
    def emphasis_style(self) -> EmphasisStyle:
        """AI アシスタントの強調の動き（#331）の既定 AI が値を言わなければこれを使う"""
        return EmphasisStyle(
            zoom_percent=self.emphasis_zoom_percent,
            pop_percent=self.emphasis_pop_percent,
            shake_px=self.emphasis_shake_px,
            pan_px=self.emphasis_pan_px,
            ramp_ms=self.emphasis_ramp_ms,
            easing=self.emphasis_easing,
        )

    @property
    def direction_taste(self) -> DirectionTaste:
        """AI アシスタントが演出を付ける（#478）ときのジャンルと強さ"""
        return DirectionTaste(genre=self.direction_genre, strength=self.direction_strength)

    @property
    def seam_style(self) -> SeamStyle:
        """AI アシスタントのジャンプカットのつなぎ目の処理（#332）の既定"""
        return SeamStyle(
            video=self.seam_video,
            crossfade_ms=self.seam_crossfade_ms,
            zoom_percent=self.seam_zoom_percent,
            audio_fade_ms=self.seam_audio_fade_ms,
        )

    @property
    def narration_settings(self) -> NarrationSettings:
        """AI アシスタントのナレーションの生成（#335）の既定"""
        return NarrationSettings(
            url=self.narration_engine_url,
            voice=self.narration_voice,
            voice_name=self.narration_voice_name,
            speed_percent=self.narration_speed_percent,
            volume_percent=self.narration_volume_percent,
            ai_picks_voice=self.narration_ai_picks_voice,
            subtitles=self.narration_subtitles,
        )

    @property
    def reframe_style(self) -> ReframeStyle:
        """AI アシスタントの縦動画への作り替え（#334）の既定"""
        return ReframeStyle(
            size=self.reframe_size,
            follow=self.reframe_follow,
            smooth_ms=self.reframe_smooth_ms,
            faces=self.reframe_faces,
        )

    @property
    def inserts_on_all_tracks(self) -> bool:
        """挿入貼り付け（:func:`~sashimono.core.clipboard.insert_paste_commands`）へ渡す値"""
        return self.insert_paste == INSERT_ALL_TRACKS

    @property
    def splits_media(self) -> bool:
        """素材を置く所（:func:`~sashimono.core.commands.insert_media`）へ渡す値"""
        return self.media_split == MEDIA_SPLIT

    @property
    def look_rules(self) -> LookRules:
        """字幕に見た目を着せる決まり（#308） 設定パネルや棚から着せ替えるときと同じにする"""
        return LookRules(preset_options=self.preset_options, keep_wrap=self.restyle_keep_wrap)

    @property
    def preset_options(self) -> PresetOptions:
        """プリセットの当て方 設定パネル（:meth:`InspectorPanel.set_preset_options`）へ渡す"""
        return PresetOptions(
            with_text=self.preset_with_text,
            with_position=self.preset_with_position,
            keep_effects=self.preset_keep_effects,
        )

    @property
    def library_options(self) -> LibraryOptions:
        """プリセットとエイリアスの一覧の見せ方 一覧の窓（``ui/library_dialog.py``）へ渡す"""
        return LibraryOptions(
            thumbnails=self.library_thumbnails,
            backdrop=self.library_backdrop,
            confirm_delete=self.library_confirm_delete,
            shelf=self.shelf_thumbnails,
            overwrite_without_asking=self.save_overwrite_without_asking,
            light_rain=self.light_rain_preview,
        )

    def prefetch_bytes(self) -> int:
        """先読みに使えるバイト数 切ってあれば 0

        0 を渡された側は「1 枚も置けない」と読んで、先読みそのものをやめる
        入り切りの旗を下まで配らずに済む
        """
        if not self.prefetch:
            return 0
        return self.prefetch_budget_mb * 1024 * 1024

    def quality_for(self, height: int) -> int:
        """その高さの素材に対して、プレビューに使う分母

        4K を 1 枚置いただけなら元の素材でも入るが、重ねた時点で外れる
        効果を積むと余裕が減り、ぼかしと発光まで積むとどの組でも入らない
        測った値は :mod:`sashimono.engine.cache.proxy` の表を見る
        （同じ数を何か所にも書くと、測り直したときに片方だけ古くなる）
        """
        if not self.auto_quality or height < AUTO_QUALITY_HEIGHT:
            return 1
        return self.auto_quality_divisor


def apply_switch_interval(preferences: Preferences) -> None:
    """Python のスレッドの切り替えの間隔を設定に合わせる（:data:`RESPONSIVE_SWITCH_S`）

    プロセス全体に効く 控えの作成は別のプロセスなので影響を受けない 影響を受けるのは
    アプリの中に残る裏のスレッド（先読み・解析）で、切り替えの分だけ遅くなる
    """
    sys.setswitchinterval(
        RESPONSIVE_SWITCH_S if preferences.responsive_switch else DEFAULT_SWITCH_S
    )


def _limiter_depth(value: object, fallback: int) -> int:
    """抑えてよい山の量 選びに無い値は既定へ戻す（手で書いた 100 で音を潰し切らない）"""
    for depth, _name in LIMITER_DEPTHS:
        if type(value) is int and value == depth:
            return depth
    return fallback


#: 文字の設定のうち、アプリが決めた選択肢の名前だけを持つ欄（:class:`PreferenceStore` が
#: ``_choice`` で読む欄） 診断情報（#516）はこの欄の値だけを写し、ほかの文字の欄（置き場・
#: 字幕の見た目の鍵・声の名前・URL）は「設定あり」にする 本人が名付けた物は形では見分けられない
#: （PR #550 の指摘） ``_choice`` で読む欄を足したらここにも足す
#: （``tests/test_diagnostic_report.py`` が ``_parse`` の中と照らす）
CHOICE_PREFERENCES = frozenset(
    {
        "ai_effort",
        "ai_limit_action",
        "ai_model",
        "ai_send_files",
        "ai_send_frames",
        "ai_send_text",
        "ai_transcribe_model",
        "direction_genre",
        "direction_strength",
        "dock_tabs",
        "emphasis_easing",
        "encoder_priority",
        "explorer_double_click",
        "explorer_view",
        "export_format",
        "insert_paste",
        "keyframe_drag",
        "library_backdrop",
        "library_thumbnails",
        "match_video",
        "media_split",
        "media_view",
        "new_project_layers",
        "ocr_engine",
        "preview_fill",
        "preview_margin",
        "proxy_unused",
        "reframe_follow",
        "reframe_size",
        "scene_analysis",
        "scene_quality",
        "screen_analysis",
        "scripts_move",
        "seam_video",
        "theme",
    }
)


class PreferenceStore:
    """:class:`Preferences` の読み書き

    壊れていても起動は止めない 既定のまま使えれば困らない
    （ショートカットの保存と同じ考え方）
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else config_root() / "preferences.json"

    def load(self) -> Preferences:
        preferences = self._parse(self._read())
        _PREFERENCES_SEEN[_path_key(self.path)] = preferences
        return preferences

    def stored(self) -> Preferences:
        """書いてある設定を読むだけ :meth:`load` と違い、保存で変えた所を見分ける元を変えない

        保存（:meth:`save`）は前に読んだ設定と比べて、変えた所だけを重ねる 中身を見るためだけに
        :meth:`load` で読み直すと元が今の中身に替わり、画面の中で変えて書けていない所を
        「変えていない」と見て書かなくなる（PR #550 の指摘） 試験や確かめで書いてある中身を
        見るときはこちらを使う
        """
        return self._parse(self._read())

    def _read(self) -> dict[str, Any] | None:
        """書いてある中身 無い・壊れているなら ``None``"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _parse(data: dict[str, Any] | None) -> Preferences:
        """保存した設定を読む 欄ごとに形を確かめ、外れた値は既定に戻す

        手で書き換えたファイルや前の版のファイルで、起動できなくなるのを防ぐ
        """
        if data is None:
            return Preferences()
        plain = Preferences()
        return Preferences(
            use_proxy=_flag(data.get("use_proxy"), plain.use_proxy),
            proxy_height=_size(data.get("proxy_height"), plain.proxy_height),
            proxy_long_gop=_flag(data.get("proxy_long_gop"), plain.proxy_long_gop),
            proxy_process=_flag(data.get("proxy_process"), plain.proxy_process),
            analysis_process=_flag(data.get("analysis_process"), plain.analysis_process),
            export_process=_flag(data.get("export_process"), plain.export_process),
            proxy_unused=_choice(data.get("proxy_unused"), PROXY_UNUSED_MODES, plain.proxy_unused),
            auto_quality=_flag(data.get("auto_quality"), plain.auto_quality),
            auto_quality_divisor=_divisor(
                data.get("auto_quality_divisor"), plain.auto_quality_divisor
            ),
            prefetch=_flag(data.get("prefetch"), plain.prefetch),
            prefetch_budget_mb=_budget(data.get("prefetch_budget_mb"), plain.prefetch_budget_mb),
            prefetch_thread=_flag(data.get("prefetch_thread"), plain.prefetch_thread),
            prefetch_yield=_flag(data.get("prefetch_yield"), plain.prefetch_yield),
            light_rain_preview=_flag(data.get("light_rain_preview"), plain.light_rain_preview),
            responsive_switch=_flag(data.get("responsive_switch"), plain.responsive_switch),
            gc_manual=_flag(data.get("gc_manual"), plain.gc_manual),
            export_pipeline_depth=_depth(
                data.get("export_pipeline_depth"), plain.export_pipeline_depth
            ),
            export_gpu_color=_flag(data.get("export_gpu_color"), plain.export_gpu_color),
            export_chapters=_flag(data.get("export_chapters"), plain.export_chapters),
            export_bitrate_auto=_flag(data.get("export_bitrate_auto"), plain.export_bitrate_auto),
            export_bitrate_mbps=_within(
                data.get("export_bitrate_mbps"), BITRATE_RANGE_MBPS, plain.export_bitrate_mbps
            ),
            encoder_priority=_choice(
                data.get("encoder_priority"), ENCODER_PRIORITIES, plain.encoder_priority
            ),
            decode_threads=_threads(data.get("decode_threads"), plain.decode_threads),
            native_modules=_flag(data.get("native_modules"), plain.native_modules),
            pool_progress=_flag(data.get("pool_progress"), plain.pool_progress),
            hdr_notice=_flag(data.get("hdr_notice"), plain.hdr_notice),
            stall_watch=_flag(data.get("stall_watch"), plain.stall_watch),
            report_folder=_folder(data.get("report_folder"), plain.report_folder),
            all_aviutl_plugins=_flag(data.get("all_aviutl_plugins"), plain.all_aviutl_plugins),
            aviutl2_folder=_folder(data.get("aviutl2_folder"), plain.aviutl2_folder),
            aviutl2_builtin_scripts=_flag(
                data.get("aviutl2_builtin_scripts"), plain.aviutl2_builtin_scripts
            ),
            aviutl_user_pixelshader=_flag(
                data.get("aviutl_user_pixelshader"), plain.aviutl_user_pixelshader
            ),
            media_view=_choice(data.get("media_view"), VIEW_MODES, plain.media_view),
            ai_model=_choice(data.get("ai_model"), tuple(m.id for m in AI_MODELS), plain.ai_model),
            ai_effort=_choice(
                data.get("ai_effort"), tuple(e.value for e in AI_EFFORTS), plain.ai_effort
            ),
            chat_enter_sends=_flag(data.get("chat_enter_sends"), plain.chat_enter_sends),
            ai_busy_animation=_flag(data.get("ai_busy_animation"), plain.ai_busy_animation),
            ai_done_alert=_flag(data.get("ai_done_alert"), plain.ai_done_alert),
            ai_handoff=_flag(data.get("ai_handoff"), plain.ai_handoff),
            ai_auto_update=_flag(data.get("ai_auto_update"), plain.ai_auto_update),
            match_video=_choice(data.get("match_video"), MATCH_MODES, plain.match_video),
            dock_tabs=_choice(data.get("dock_tabs"), DOCK_TAB_POSITIONS, plain.dock_tabs),
            preview_handles=_flag(data.get("preview_handles"), plain.preview_handles),
            camera_handles=_flag(data.get("camera_handles"), plain.camera_handles),
            scene_quality=_choice(data.get("scene_quality"), SCENE_QUALITIES, plain.scene_quality),
            preview_fill=_choice(data.get("preview_fill"), FILL_MODES, plain.preview_fill),
            preview_margin=_choice(data.get("preview_margin"), MARGIN_MODES, plain.preview_margin),
            keyframe_drag=_choice(
                data.get("keyframe_drag"), KEYFRAME_DRAG_MODES, plain.keyframe_drag
            ),
            value_lines=_flag(data.get("value_lines"), plain.value_lines),
            note_strip=_flag(data.get("note_strip"), plain.note_strip),
            detail_min_width=_detail_min_width(
                data.get("detail_min_width"), plain.detail_min_width
            ),
            stretch_waves=_flag(data.get("stretch_waves"), plain.stretch_waves),
            smooth_audio_motion=_flag(data.get("smooth_audio_motion"), plain.smooth_audio_motion),
            double_click_reset=_flag(data.get("double_click_reset"), plain.double_click_reset),
            preset_with_text=_flag(data.get("preset_with_text"), plain.preset_with_text),
            preset_with_position=_flag(
                data.get("preset_with_position"), plain.preset_with_position
            ),
            preset_keep_effects=_flag(data.get("preset_keep_effects"), plain.preset_keep_effects),
            library_thumbnails=_choice(
                data.get("library_thumbnails"), THUMBNAIL_MODES, plain.library_thumbnails
            ),
            library_backdrop=_choice(
                data.get("library_backdrop"), BACKDROP_MODES, plain.library_backdrop
            ),
            library_confirm_delete=_flag(
                data.get("library_confirm_delete"), plain.library_confirm_delete
            ),
            shelf_thumbnails=_flag(data.get("shelf_thumbnails"), plain.shelf_thumbnails),
            save_overwrite_without_asking=_flag(
                data.get("save_overwrite_without_asking"), plain.save_overwrite_without_asking
            ),
            wheel_unfocused=_flag(data.get("wheel_unfocused"), plain.wheel_unfocused),
            timeline_snap=_flag(data.get("timeline_snap"), plain.timeline_snap),
            snap_distance=_snap_distance(data.get("snap_distance"), plain.snap_distance),
            preview_snap=_flag(data.get("preview_snap"), plain.preview_snap),
            playhead_snap=_playhead_snap(data.get("playhead_snap"), plain.playhead_snap),
            playhead_snap_clips=_flag(data.get("playhead_snap_clips"), plain.playhead_snap_clips),
            playhead_snap_keyframes=_flag(
                data.get("playhead_snap_keyframes"), plain.playhead_snap_keyframes
            ),
            playhead_snap_work_area=_flag(
                data.get("playhead_snap_work_area"), plain.playhead_snap_work_area
            ),
            playhead_snap_markers=_flag(
                data.get("playhead_snap_markers"), plain.playhead_snap_markers
            ),
            insert_paste=_choice(data.get("insert_paste"), INSERT_PASTE_MODES, plain.insert_paste),
            new_project_layers=_choice(
                data.get("new_project_layers"), LayerMode.ALL, plain.new_project_layers
            ),
            new_project_style_guide=_style_guide(
                data.get("new_project_style_guide"), plain.new_project_style_guide
            ),
            media_split=_choice(
                data.get("media_split"),
                MEDIA_SPLIT_MODES,
                _LEGACY_MULTI_AUDIO.get(str(data.get("multi_audio")), plain.media_split),
            ),
            theme=_choice(data.get("theme"), THEME_MODES, plain.theme),
            language=language_value(data.get("language"), plain.language),
            # 欄の無い設定ファイルは、この欄を足す前の版から使っている人の物 勧めるのは
            # 初めての起動だけにして、版を上げただけの人には尋ねない（日本語で使えている人に
            # 窓を割り込ませない 変えたい人は設定の「表示の言語」で変えられる）
            language_offered=_flag(data.get("language_offered"), True),
            splash_motion=_flag(data.get("splash_motion"), plain.splash_motion),
            update_check=_flag(data.get("update_check"), plain.update_check),
            update_beta=_flag(data.get("update_beta"), plain.update_beta),
            update_confirm=_flag(data.get("update_confirm"), plain.update_confirm),
            scripts_move=_choice(data.get("scripts_move"), SCRIPTS_MOVE_MODES, plain.scripts_move),
            subtitle_wrap=_flag(data.get("subtitle_wrap"), plain.subtitle_wrap),
            subtitle_wrap_percent=_wrap_percent(
                data.get("subtitle_wrap_percent"), plain.subtitle_wrap_percent
            ),
            subtitle_look_remember=_flag(
                data.get("subtitle_look_remember"), plain.subtitle_look_remember
            ),
            subtitle_look_last=_text(data.get("subtitle_look_last"), plain.subtitle_look_last),
            speakers_after_transcribe=_flag(
                data.get("speakers_after_transcribe"), plain.speakers_after_transcribe
            ),
            autosave=_flag(data.get("autosave"), plain.autosave),
            autosave_seconds=_within(
                data.get("autosave_seconds"), AUTOSAVE_SECONDS_RANGE, plain.autosave_seconds
            ),
            backup=_flag(data.get("backup"), plain.backup),
            backup_generations=_within(
                data.get("backup_generations"), BACKUP_GENERATIONS_RANGE, plain.backup_generations
            ),
            state_folder=_folder(data.get("state_folder"), plain.state_folder),
            recovery_keep_days=_within(
                data.get("recovery_keep_days"), RECOVERY_KEEP_DAYS_RANGE, plain.recovery_keep_days
            ),
            state_limit_mb=_within(
                data.get("state_limit_mb"), STATE_LIMIT_MB_RANGE, plain.state_limit_mb
            ),
            restyle_keep_wrap=_flag(data.get("restyle_keep_wrap"), plain.restyle_keep_wrap),
            ai_ask_questions=_flag(data.get("ai_ask_questions"), plain.ai_ask_questions),
            ai_plan_first=_flag(data.get("ai_plan_first"), plain.ai_plan_first),
            ai_ask_before_ungroup=_flag(
                data.get("ai_ask_before_ungroup"), plain.ai_ask_before_ungroup
            ),
            ai_field_lua=_flag(data.get("ai_field_lua"), plain.ai_field_lua),
            ai_auto_approve=_flag(data.get("ai_auto_approve"), plain.ai_auto_approve),
            ai_external_access=_flag(data.get("ai_external_access"), plain.ai_external_access),
            ai_external_auto_approve=_flag(
                data.get("ai_external_auto_approve"), plain.ai_external_auto_approve
            ),
            ai_external_clients=_external_clients(data.get("ai_external_clients")),
            ai_external_wait_seconds=_member(
                data.get("ai_external_wait_seconds"),
                EXTERNAL_WAIT_CHOICES,
                plain.ai_external_wait_seconds,
            ),
            http_api_enabled=_flag(data.get("http_api_enabled"), plain.http_api_enabled),
            http_api_port=_within(
                data.get("http_api_port"), HTTP_API_PORT_RANGE, plain.http_api_port
            ),
            http_api_token=_text(data.get("http_api_token"), plain.http_api_token),
            http_api_auto_approve=_flag(
                data.get("http_api_auto_approve"), plain.http_api_auto_approve
            ),
            ripple_playhead=_flag(data.get("ripple_playhead"), plain.ripple_playhead),
            ripple_layers=_flag(data.get("ripple_layers"), plain.ripple_layers),
            check_loudness_target=_loudness_target(
                data.get("check_loudness_target"), plain.check_loudness_target
            ),
            loudness_limiter=_flag(data.get("loudness_limiter"), plain.loudness_limiter),
            loudness_depth=_limiter_depth(data.get("loudness_depth"), plain.loudness_depth),
            ai_transcribe_model=_choice(
                data.get("ai_transcribe_model"),
                tuple(info.name for info in ASR_MODELS),
                plain.ai_transcribe_model,
            ),
            word_timestamps=_flag(data.get("word_timestamps"), plain.word_timestamps),
            subtitle_fit_voice=_flag(data.get("subtitle_fit_voice"), plain.subtitle_fit_voice),
            subtitle_start_offset_ms=_within(
                data.get("subtitle_start_offset_ms"),
                OFFSET_MS_RANGE,
                plain.subtitle_start_offset_ms,
            ),
            subtitle_end_offset_ms=_within(
                data.get("subtitle_end_offset_ms"), OFFSET_MS_RANGE, plain.subtitle_end_offset_ms
            ),
            ai_fix_rounds=_within(data.get("ai_fix_rounds"), FIX_ROUNDS_RANGE, plain.ai_fix_rounds),
            duck_depth_db=_within(
                data.get("duck_depth_db"), DUCK_DEPTH_DB_RANGE, plain.duck_depth_db
            ),
            duck_attack_ms=_within(
                data.get("duck_attack_ms"), DUCK_ATTACK_MS_RANGE, plain.duck_attack_ms
            ),
            duck_release_ms=_within(
                data.get("duck_release_ms"), DUCK_RELEASE_MS_RANGE, plain.duck_release_ms
            ),
            emphasis_zoom_percent=_within(
                data.get("emphasis_zoom_percent"),
                EMPHASIS_ZOOM_PERCENT_RANGE,
                plain.emphasis_zoom_percent,
            ),
            emphasis_pop_percent=_within(
                data.get("emphasis_pop_percent"),
                EMPHASIS_POP_PERCENT_RANGE,
                plain.emphasis_pop_percent,
            ),
            emphasis_shake_px=_within(
                data.get("emphasis_shake_px"), EMPHASIS_SHAKE_PX_RANGE, plain.emphasis_shake_px
            ),
            emphasis_pan_px=_within(
                data.get("emphasis_pan_px"), EMPHASIS_PAN_PX_RANGE, plain.emphasis_pan_px
            ),
            emphasis_ramp_ms=_within(
                data.get("emphasis_ramp_ms"), EMPHASIS_RAMP_MS_RANGE, plain.emphasis_ramp_ms
            ),
            emphasis_easing=_choice(
                data.get("emphasis_easing"), EMPHASIS_EASINGS, plain.emphasis_easing
            ),
            direction_genre=_choice(
                data.get("direction_genre"), tuple(GENRES), plain.direction_genre
            ),
            direction_strength=_choice(
                data.get("direction_strength"), tuple(STRENGTHS), plain.direction_strength
            ),
            explorer_folders=parse_folders(data.get("explorer_folders")),
            explorer_ai_categories=parse_categories(
                data.get("explorer_ai_categories"), plain.explorer_ai_categories
            ),
            explorer_ai_bgm=_flag(data.get("explorer_ai_bgm"), plain.explorer_ai_bgm),
            explorer_preview_volume=_within(
                data.get("explorer_preview_volume"),
                EXPLORER_PREVIEW_VOLUME_RANGE,
                plain.explorer_preview_volume,
            ),
            explorer_place_volumes=parse_place_volumes(data.get("explorer_place_volumes")),
            explorer_view=_choice(data.get("explorer_view"), EXPLORER_VIEWS, plain.explorer_view),
            explorer_icon_size=_within(
                data.get("explorer_icon_size"), EXPLORER_ICON_SIZES, plain.explorer_icon_size
            ),
            explorer_double_click=_choice(
                data.get("explorer_double_click"),
                EXPLORER_DOUBLE_CLICKS,
                plain.explorer_double_click,
            ),
            explorer_favorite_paths=parse_paths(data.get("explorer_favorite_paths")),
            explorer_last_folder=_text(data.get("explorer_last_folder"), ""),
            explorer_last_file=_text(data.get("explorer_last_file"), ""),
            seam_video=_choice(data.get("seam_video"), SEAM_VIDEOS, plain.seam_video),
            seam_crossfade_ms=_within(
                data.get("seam_crossfade_ms"), SEAM_CROSSFADE_MS_RANGE, plain.seam_crossfade_ms
            ),
            seam_zoom_percent=_within(
                data.get("seam_zoom_percent"), SEAM_ZOOM_PERCENT_RANGE, plain.seam_zoom_percent
            ),
            seam_audio_fade_ms=_within(
                data.get("seam_audio_fade_ms"), SEAM_AUDIO_FADE_MS_RANGE, plain.seam_audio_fade_ms
            ),
            narration_engine_url=_engine_url(
                data.get("narration_engine_url"), plain.narration_engine_url
            ),
            narration_voice=_voice_id(data.get("narration_voice"), plain.narration_voice),
            narration_voice_name=_text(
                data.get("narration_voice_name"), plain.narration_voice_name
            ),
            narration_speed_percent=_within(
                data.get("narration_speed_percent"),
                SPEED_PERCENT_RANGE,
                plain.narration_speed_percent,
            ),
            narration_volume_percent=_within(
                data.get("narration_volume_percent"),
                VOLUME_PERCENT_RANGE,
                plain.narration_volume_percent,
            ),
            narration_ai_picks_voice=_flag(
                data.get("narration_ai_picks_voice"), plain.narration_ai_picks_voice
            ),
            narration_subtitles=_flag(data.get("narration_subtitles"), plain.narration_subtitles),
            auto_color_strength=_within(
                data.get("auto_color_strength"),
                AUTO_COLOR_STRENGTH_RANGE,
                plain.auto_color_strength,
            ),
            denoise_reduction_db=_within(
                data.get("denoise_reduction_db"),
                AUTO_REDUCTION_DB_RANGE,
                plain.denoise_reduction_db,
            ),
            reframe_size=_choice(data.get("reframe_size"), REFRAME_SIZES, plain.reframe_size),
            reframe_follow=_choice(
                data.get("reframe_follow"), REFRAME_FOLLOWS, plain.reframe_follow
            ),
            reframe_smooth_ms=_within(
                data.get("reframe_smooth_ms"), REFRAME_SMOOTH_MS_RANGE, plain.reframe_smooth_ms
            ),
            reframe_faces=_flag(data.get("reframe_faces"), plain.reframe_faces),
            scene_analysis=_choice(
                data.get("scene_analysis"), SCENE_ANALYSIS_MODES, plain.scene_analysis
            ),
            scene_threads=_member(
                data.get("scene_threads"), SCENE_THREAD_CHOICES, plain.scene_threads
            ),
            screen_analysis=_choice(
                data.get("screen_analysis"), SCREEN_ANALYSIS_MODES, plain.screen_analysis
            ),
            screen_samples=_member(
                data.get("screen_samples"), SAMPLES_PER_SCENE_CHOICES, plain.screen_samples
            ),
            ocr_engine=_choice(data.get("ocr_engine"), OCR_ENGINES, plain.ocr_engine),
            export_folder=_folder(data.get("export_folder"), plain.export_folder),
            export_format=_choice(data.get("export_format"), FORMAT_KEYS, plain.export_format),
            package_folder=_folder(data.get("package_folder"), plain.package_folder),
            media_relative_first=_flag(
                data.get("media_relative_first"), plain.media_relative_first
            ),
            media_defaults_global=_flag(
                data.get("media_defaults_global"), plain.media_defaults_global
            ),
            still_seconds=_within(
                data.get("still_seconds"), STILL_SECONDS_RANGE, plain.still_seconds
            ),
            package_whole=_flag(data.get("package_whole"), plain.package_whole),
            package_margin_seconds=_within(
                data.get("package_margin_seconds"), PACKAGE_MARGINS, plain.package_margin_seconds
            ),
            package_keep_metadata=_flag(
                data.get("package_keep_metadata"), plain.package_keep_metadata
            ),
            ai_send_frames=_choice(data.get("ai_send_frames"), SEND_MODES, plain.ai_send_frames),
            ai_send_text=_choice(data.get("ai_send_text"), SEND_MODES, plain.ai_send_text),
            ai_send_files=_choice(data.get("ai_send_files"), SEND_MODES, plain.ai_send_files),
            ai_send_ask_each_call=_flag(
                data.get("ai_send_ask_each_call"), plain.ai_send_ask_each_call
            ),
            ai_send_log=_flag(data.get("ai_send_log"), plain.ai_send_log),
            ai_limit_turn_tokens=_within(
                data.get("ai_limit_turn_tokens"), AI_TOKEN_LIMITS, plain.ai_limit_turn_tokens
            ),
            ai_limit_turn_images=_within(
                data.get("ai_limit_turn_images"), AI_IMAGE_LIMITS, plain.ai_limit_turn_images
            ),
            ai_limit_turn_minutes=_within(
                data.get("ai_limit_turn_minutes"), AI_MINUTE_LIMITS, plain.ai_limit_turn_minutes
            ),
            ai_limit_day_tokens=_within(
                data.get("ai_limit_day_tokens"), AI_TOKEN_LIMITS, plain.ai_limit_day_tokens
            ),
            ai_limit_day_images=_within(
                data.get("ai_limit_day_images"), AI_IMAGE_LIMITS, plain.ai_limit_day_images
            ),
            ai_limit_action=_choice(
                data.get("ai_limit_action"), LIMIT_ACTIONS, plain.ai_limit_action
            ),
            ai_image_edge=_member(data.get("ai_image_edge"), IMAGE_EDGES, plain.ai_image_edge),
        )

    def save(self, preferences: Preferences, *, always: Collection[str] = ()) -> None:
        """この窓で変えた項目だけを、書いてある中身へ重ねて書く

        ``always`` の項目は、前に読んだ値と同じでも必ず書く 書いた後のファイルの値を、この窓の
        値に必ずそろえたい所で使う（診断情報の保存の置き場 #516） 前に読んだ値と同じだと
        「変えていない」と見て書かず、ほかの窓がその後に書いた別の値が残る（PR #550 の指摘）

        窓はそれぞれ起動したときに読んだ設定を持っている 丸ごと書き戻すと、ほかの窓が
        その後に変えた項目（テーマなど）を、この窓が別の項目（磁石など）を変えただけで
        黙って元へ戻す 変えたかどうかは、この窓が最後に読んだか書いた値（``_PREFERENCES_SEEN``）
        と比べて決める 同じ項目を両方の窓で変えたら、後から書いた方が残る

        読んでから書き戻すまでを錠で守る 守らないと、2 つの窓が同時に書いたときに、
        先に書いた方の変更を後の方が読まずに消す 書いてある中身が無いか壊れているなら、
        この窓の値を丸ごと書く（重ねる先が無い） 知らない項目（新しい版が足した物）は残す
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = _path_key(self.path)
        ours = asdict(preferences)
        seen = _PREFERENCES_SEEN.get(key)
        before = asdict(seen) if seen is not None else {}
        with held_for_update(self.path.with_name(self.path.name + ".lock")):
            data = self._read()
            if data is None:
                data = ours
            else:
                data.update(
                    {
                        name: value
                        for name, value in ours.items()
                        if name in always or name not in before or before[name] != value
                    }
                )
            write_atomic(self.path, json.dumps(data, ensure_ascii=False, indent=2))
        _PREFERENCES_SEEN[key] = preferences


#: この窓（プロセス）が最後に読んだか書いた設定 置き場ごと :meth:`PreferenceStore.save` が
#: 「この窓で変えた項目」を見分けるのに使う 窓は 1 つのプロセスに 1 つなので、プロセスに 1 つ持つ
_PREFERENCES_SEEN: dict[str, Preferences] = {}


def _path_key(path: Path) -> str:
    """置き場の比べ方 大文字小文字や ``..`` の違いで別の置き場と見なさない"""
    return os.path.normcase(str(Path(path).resolve()))


#: 吸い付く距離として受け付ける範囲（画面の画素）
SNAP_DISTANCES = (2, 40)


def _snap_distance(value: object, default: int) -> int:
    """吸い付く距離 範囲の外や壊れた値は既定へ戻す（0 では吸い付かず、大きすぎると動かせない）"""
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if SNAP_DISTANCES[0] <= value <= SNAP_DISTANCES[1] else default


#: 字幕の折り返しの幅として受け付ける範囲（画面の幅の %）
SUBTITLE_WRAP_PERCENTS = (20, 100)


def _wrap_percent(value: object, default: int) -> int:
    """字幕の折り返しの幅（%） 範囲の外は既定へ戻す

    狭すぎると 1 行に数文字しか入らず字幕が縦に積み上がり、100 を超えると画面からはみ出す
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    low, high = SUBTITLE_WRAP_PERCENTS
    return value if low <= value <= high else default


#: 細い帯にする幅として受け付ける範囲（画素） タイムラインもこの範囲へ丸める
#: 下は線 1 本ぶんの枠と名前の頭の 1 字が入る幅 それより細くすると、名前も絵も切れ端
#: だけが縞のように並んで読めない 上は 1 本ずつ描く本数を減らして軽くしたい人のため
#: 広すぎると拡大しても中身が出ない
DETAIL_MIN_WIDTHS = (8, 96)


def _detail_min_width(value: object, default: int) -> int:
    """細い帯にする幅 範囲の外や壊れた値は既定へ戻す

    0 を通すと、1 画素のクリップまで 1 本ずつ名前と絵を描いて重い
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if DETAIL_MIN_WIDTHS[0] <= value <= DETAIL_MIN_WIDTHS[1] else default


def _flag(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _style_guide(value: object, default: StyleGuide) -> StyleGuide:
    """新しい作品の編集の方針 形が違えば既定へ戻し、持てない所（手で書き換えた色・上限を越えた分）
    だけを落とす

    持てない所を残すと、新しい作品を作るたびに方針の窓で断られて OK を押せない 丸ごと既定へ
    戻すと、足しすぎた 1 つのために書いた方針が全部消える
    """
    if value is None:
        return default
    try:
        return style_guide_from_json(value).fitted()
    except ProjectFileError:
        return default


def _playhead_snap(value: object, default: bool) -> bool:
    """再生ヘッドの吸い付きの入切 前の版の 3 択の言葉も読む（:data:`_LEGACY_PLAYHEAD_SNAP`）"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _LEGACY_PLAYHEAD_SNAP.get(value, default)
    return default


def _choice(value: object, choices: tuple[str, ...], default: str) -> str:
    """決まった言葉のどれか 知らない言葉は既定へ戻す

    新しい版で足した表示を古い版で開いたときに、分からない値のまま当てると
    何も選ばれていない画面になる
    """
    return value if isinstance(value, str) and value in choices else default


def _loudness_target(value: object, default: int) -> int:
    """音量の基準 選択肢に無い値（手で書き換えた値・壊れた値）は既定へ戻す

    選択肢の外の値を通すと、設定画面のどれも選ばれていない形で開き、OK で黙って
    先頭の基準に書き換わる
    """
    choices = {target for target, _name in LOUDNESS_TARGETS}
    if isinstance(value, int) and not isinstance(value, bool) and value in choices:
        return value
    return default


def _size(value: object, default: int) -> int:
    """控えの高さ 極端な値は既定へ戻す

    0 や負だと控えが作れず、大きすぎると元の素材より重くなる
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if 120 <= value <= 2160 else default


def _budget(value: object, default: int) -> int:
    """先読みに使うメモリ（MB） 極端な値は既定へ戻す

    小さすぎると 1 枚も置けず、設定を入れたのに何も起きない
    大きすぎると GPU のメモリを使い切り、デコードや効果の側が確保に失敗する
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if MIN_PREFETCH_MB <= value <= MAX_PREFETCH_MB else default


def _depth(value: object, default: int) -> int:
    """書き出しのパイプラインの深さ 範囲の外は既定へ戻す

    負だと ``queue`` の作り方が変わって意味が通らず、大きすぎると合成済みの絵を
    溜め込むだけでメモリを食う（4K なら 1 枚 33MB） 0 は「直列」なので許す
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if 0 <= value <= MAX_PIPELINE_DEPTH else default


#: 覚える外の AI の名乗りの数の上限 壊れた設定や、名乗りを替えて繋ぎ続けるプログラムで
#: 一覧が際限なく伸びないように
EXTERNAL_CLIENTS_LIMIT = 64


def _external_clients(value: object) -> tuple[tuple[str, str], ...]:
    """「次からも」と許した外の AI（名乗りと時刻の組の並び）

    壊れた組は落とし、同じ名乗りは先の方を残す
    """
    if not isinstance(value, list):
        return ()
    found: dict[str, str] = {}
    for entry in value:
        if not isinstance(entry, list) or len(entry) != 2:
            continue
        name, stamp = entry
        if isinstance(name, str) and isinstance(stamp, str) and name not in found:
            found[name] = stamp
    return tuple(found.items())[:EXTERNAL_CLIENTS_LIMIT]


def _member(value: object, choices: tuple[int, ...], default: int) -> int:
    """決まった数のどれか 知らない数（手で書いた 3 など）と数でない物は既定へ戻す"""
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if value in choices else default


def _threads(value: object, default: int) -> int:
    """デコードの並列数 範囲の外は既定へ戻す

    0 や負だと走り係がスレッドを 1 本も作れず、先読みを頼んだ所で返らなくなる
    大きすぎてもデコーダの本数（:data:`MAX_DECODE_THREADS`）より相手がいない
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if 1 <= value <= MAX_DECODE_THREADS else default


def _divisor(value: object, default: int) -> int:
    """画面の分母 1・2・4 だけ 半端な値は合成の大きさが端数になる

    型も見る JSON は ``2.0`` と書けてしまい、``2.0 in (1, 2, 4)`` は真になる
    小数のまま通すと、描画先の大きさが小数になって型の食い違いで落ちる
    """
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if value in (1, 2, 4) else default


#: 退避の間隔として受け付ける範囲（秒） 10 秒より短いと、編集の手を止めるたびに書き込みが走る
#: 10 分を超えると、落ちたときに失う作業が退避の無いのとほとんど変わらない
AUTOSAVE_SECONDS_RANGE = (10, 600)

#: バックアップの世代数として受け付ける範囲 0 は「作らない」と同じなので入り切りの側で持つ
#: 200 を超えると 1 本数百 KB でもプロジェクトごとに数十 MB になり、置き場を食う
BACKUP_GENERATIONS_RANGE = (1, 200)

#: 残った退避を片付けるまでの日数として受け付ける範囲 0 は片付けない
RECOVERY_KEEP_DAYS_RANGE = (0, 365)
#: 〔静止画をタイムラインへ置く〕の長さ（秒 #525） 0 は置いても見えない 10 分を超える止め絵は無い
STILL_SECONDS_RANGE = (1, 600)

#: 置き場の容量の上限として受け付ける範囲（MB） 0 は上限なし 上は 1TB
#: 小さくしても大事な物（今の退避と各プロジェクトのいちばん新しい控え）は消さないので、
#: 下は 1MB まで許す
STATE_LIMIT_MB_RANGE = (0, 1_000_000)


def _within(value: object, bounds: tuple[int, int], default: int) -> int:
    """範囲の中の整数 範囲の外や壊れた値は既定へ戻す（bool も整数として通さない）"""
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if bounds[0] <= value <= bounds[1] else default


def _engine_url(value: object, default: str) -> str:
    """ナレーションのエンジンの場所（#335） 自分の機械の中の http だけ通す

    手で書き換えた外の場所を通すと、台本の文が機械の外へ出る 壊れた値は既定へ戻す
    """
    try:
        return check_engine_url(value)
    except ValueError:
        return default


def _voice_id(value: object, default: int) -> int:
    """声の ID 0 以上か、決めていない印（``AUTO_VOICE``）だけ通す"""
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return value if value >= 0 or value == AUTO_VOICE else default


def _text(value: object, default: str) -> str:
    """文字の値 文字でなければ既定へ戻す（壊れた値で起動を止めない）"""
    return value if isinstance(value, str) else default


def _folder(value: object, default: str) -> str:
    """置き場のフォルダ 絶対の場所だけ通す

    相対の場所は起動したときの作業フォルダで行き先が変わり、退避が毎回違う所へ散る
    """
    if not isinstance(value, str):
        return default
    if value == "":
        return value
    return value if Path(value).is_absolute() else default
