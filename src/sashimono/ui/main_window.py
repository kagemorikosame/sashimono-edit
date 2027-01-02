"""メインウィンドウ 各パネルを組み立て、コマンドの実行を一手に引き受ける

UI のどこから来た操作も、必ず :meth:`MainWindow.execute` を通って
:class:`~sashimono.core.commands.Document` に入る AI エージェントも同じ入口を
使う予定なので、ここが増えないようにしておく
"""

from __future__ import annotations

import contextlib
import functools
import gc
import logging
import math
import os
import platform
import re
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from PySide6.QtCore import (
    QBuffer,
    QEvent,
    QIODevice,
    QObject,
    QPoint,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
    qVersion,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QDesktopServices,
    QImage,
    QImageWriter,
    QKeySequence,
    QMouseEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from sashimono import __version__
from sashimono.ai.auto_fix import (
    can_auto_color,
    clips_overlap,
    has_limiter,
    left_limiters,
    limited_peak,
    limiter_commands,
    limiters_match,
    measures_apart,
    plan_color_fix,
    plan_noise_fix,
    raise_cap,
    redoable_limiters,
)
from sashimono.ai.field_lua import REFUSED_BY_PREFERENCE
from sashimono.ai.host import (
    UNSAVED_REFUSAL,
    CompatReport,
    ExportRequest,
    PackageRequest,
    ToolError,
    ViewState,
    reason_of,
)
from sashimono.ai.loudness_plan import LoudnessPlan, PlanJob, plan_loudness
from sashimono.ai.operations import (
    NarrationJob,
    narration_consent,
    narration_plan,
    remember_voice_catalog,
    still_consent,
    still_plan,
    write_and_import_still,
    write_and_place_narration,
)
from sashimono.ai.outbound import Outbound, SendChoice
from sashimono.ai.safety import Consent, check_writable, pinned
from sashimono.ai.sheet import SheetLayout
from sashimono.ai.sound_graph import SoundGraph
from sashimono.compat.aviutl import native, plugin
from sashimono.compat.aviutl.catalog import (
    ScriptEntry,
    builtin_script_setting,
    field_lua_allowed,
    set_builtin_script_setting,
    set_field_lua_allowed,
    set_user_shader_setting,
    user_shader_setting,
)
from sashimono.compat.aviutl.report import ReportRecords
from sashimono.compat.subtitle_looks import LookRules, SavedLooks, saved_looks
from sashimono.core import userdirs
from sashimono.core.clipboard import ClipboardContent
from sashimono.core.commands import (
    STILLS_FOLDER,
    AddClip,
    AddMedia,
    AddScene,
    Author,
    Command,
    Document,
    FreezeFrame,
    InScene,
    ParamPath,
    RemoveMedia,
    RemoveScene,
    RenameScene,
    SetBlending,
    SetMediaDefaults,
    SetResolution,
    SetStyleGuide,
    convert_layers,
    defaults_from_clip,
    find_note,
    insert_filter,
    insert_generated,
    insert_media,
    insert_scene,
    new_scene,
    place_media,
    switch_layer_mode,
    volume_defaults,
)
from sashimono.core.commands.fit import placed_small, small_note
from sashimono.core.commands.insert import media_alone, with_known_video_end
from sashimono.core.commands.project_format import retime_frame
from sashimono.core.commands.speed import ChangeSpeed, can_change_speed
from sashimono.core.direction_recipes import DirectionTaste
from sashimono.core.emphasis import (
    PAN_DIRECTIONS,
    EmphasisError,
    EmphasisStyle,
    can_emphasize,
)
from sashimono.core.i18n import fill_later, tr, tr_error, tr_filled, tr_later
from sashimono.core.io import (
    LEGACY_SUFFIXES,
    SUFFIX,
    HeldLock,
    ProjectFileError,
    RecoveryEntry,
    RecoverySession,
    UnavailableRecovery,
    default_state_root,
    discard,
    discard_items,
    find_orphans_in,
    forget_empty_roots,
    hold_new,
    latest_backup_folder,
    load_project,
    mark_offered,
    others_holding,
    project_presence_dir,
    remember_root,
    save_project,
    save_subtitles,
    tidy_orphans,
    trim_state,
)
from sashimono.core.io.atomic import (
    CopiedOut,
    Expected,
    TargetChangedError,
    copy_out_of_folder,
    expect_now,
    find_aside,
    write_atomic_bytes,
)
from sashimono.core.io.folder_pin import folder_of, in_shelter, place_text, verify_pinned
from sashimono.core.io.library import Library
from sashimono.core.io.media_memory import MediaMemory, fingerprint, with_remembered
from sashimono.core.io.pre_upgrade import (
    PlacedCopy,
    keep_pre_upgrade_of_approved,
    snapshot_of,
    withdraw_copies,
)
from sashimono.core.io.recovery import (
    MadeBackup,
    Take,
    TrimItem,
    backup_with_shelf,
    restore_unplaced,
    trim_backups,
)
from sashimono.core.io.serialize import (
    PRE_UPGRADE_SUFFIX,
    PROJECT_SIZE_LIMIT,
    project_version,
)
from sashimono.core.material_library import (
    LibraryFolder,
    MaterialLibrary,
    MeasureBook,
    place_volume_of,
)
from sashimono.core.mixing import (
    DuckShape,
    gain_commands,
    measure_project,
    plan_ducking,
    sounds_now,
)
from sashimono.core.model import (
    Clip,
    ClipId,
    EffectId,
    GeneratedSource,
    LayerMode,
    MediaDefaults,
    MediaId,
    MediaItem,
    NoteId,
    Project,
    ProjectSettings,
    SceneId,
    Track,
    TrackId,
    heard_stream,
)
from sashimono.core.model_scope import ModelScope, set_scope_source
from sashimono.core.reframe import CENTER, ReframeError, ReframeStyle
from sashimono.core.relink import RelinkMedia, missing_media, moved_media
from sashimono.core.seams import (
    SEAM_NONE,
    SeamStyle,
    plan_smoothing,
    seams_touching,
    touching_scope,
)
from sashimono.core.search import SceneNote, hit_places
from sashimono.core.subtitle_timing import SubtitleTiming
from sashimono.core.timebase import FrameRate, Rounding, format_timecode, seconds_to_frame
from sashimono.effects import registry as effect_registry
from sashimono.effects.emphasis import EmphasisRequest, emphasis_commands, emphasis_label
from sashimono.effects.seams import seam_transition
from sashimono.effects.sources import SHAPE, TEXT, TRANSITION
from sashimono.engine.audio.library_sound import measure_library_file
from sashimono.engine.audio.mixer import history_seconds
from sashimono.engine.audio.speech import (
    SpeechError,
    WaveformPendingError,
    speaks,
    voice_speech,
)
from sashimono.engine.audio.voicevox import NARRATION_FOLDER, NarrationSettings
from sashimono.engine.audio.waveform import Waveform
from sashimono.engine.cache import (
    MediaAnalyzer,
    SceneState,
    ScreenAnalyzer,
    ScreenState,
    scenes_from,
)
from sashimono.engine.cache.proxy import ProxyBuilder, ProxyStore, proxy_order, used_media
from sashimono.engine.cache.scene_notes import SceneNoteStore
from sashimono.engine.cache.thumbnails import Filmstrip
from sashimono.engine.checks import CheckJob, CheckLimits, CheckRequest, CheckState
from sashimono.engine.checks.report import CheckReport
from sashimono.engine.checks.scan import LOUDNESS
from sashimono.engine.decode import ProbeError, forget_probe, probe_media
from sashimono.engine.decode.batch import ProbeBatch
from sashimono.engine.encode import BitrateChoice, build_settings, chosen_range, export_target
from sashimono.engine.encode.export_job import ScopeGuard
from sashimono.engine.gl_format import REQUIRED_GL_NAME
from sashimono.engine.gpu import opengl_usable
from sashimono.engine.package.archive import (
    PACKAGE_SUFFIX,
    OpenedPackage,
    PackOptions,
    PackResult,
    write_package,
)
from sashimono.engine.package.archive import open_package as unpack_package
from sashimono.engine.package.plan import editing_media
from sashimono.engine.reframe import (
    FACES_CENTER,
    FACES_OFF,
    GatheredFaces,
    ReframeRequest,
    face_summary,
    gather_faces,
    gather_signals,
    plan_reframe,
    tracked_media,
)
from sashimono.engine.relink_check import plan_relink
from sashimono.engine.render import FrameRenderer, RenderQuality
from sashimono.engine.render.backdrop import fill_backdrop
from sashimono.engine.render.field_lua_probe import field_lua_records as probe_field_lua_records
from sashimono.engine.vision import OCR_RAPID, RAPIDOCR_PACK, VISION_PACK, ScreenKind
from sashimono.engine.worker import stop_all as stop_workers
from sashimono.links import MANUAL_URL, REPORT_URL
from sashimono.stall_watch import DEFAULT_THRESHOLD_MS as DEFAULT_STALL_THRESHOLD_MS
from sashimono.stall_watch import threshold_from_env
from sashimono.ui import hdr_notice, media_match
from sashimono.ui.ai_export import AssistantExport
from sashimono.ui.ai_sheet import AiSheet
from sashimono.ui.ai_sound_graph import draw_sound_graph
from sashimono.ui.auto_fix_dialogs import ask_color, ask_noise
from sashimono.ui.backup_settings import (
    STATE_SUBFOLDER,
    describe_trim,
    recovery_roots,
    state_root_for,
    state_roots,
)
from sashimono.ui.chat import ChatPanel
from sashimono.ui.emphasis_dialog import ask_emphasis
from sashimono.ui.explorer import ExplorerPanel
from sashimono.ui.export_dialog import ExportDialog, credit_text
from sashimono.ui.graph_editor import GraphEditor
from sashimono.ui.idle_collect import IdleCollect
from sashimono.ui.inspector import InspectorPanel
from sashimono.ui.library_save import UndoNotice, undo_offers
from sashimono.ui.library_view import set_library_options
from sashimono.ui.media_pool import MediaPoolWidget
from sashimono.ui.media_search import MediaSearchDialog
from sashimono.ui.missing_media import MissingMediaDialog
from sashimono.ui.mix_dialogs import ask_duck, ask_loudness
from sashimono.ui.narration_dialog import ask_narration
from sashimono.ui.note_dialogs import NoteListDialog
from sashimono.ui.package_dialog import (
    PackageExportDialog,
    opened_summary,
    package_root,
    packed_summary,
)
from sashimono.ui.package_job import PackageJob
from sashimono.ui.playback import PlaybackController
from sashimono.ui.preview import PreviewWidget
from sashimono.ui.progress_display import (
    ProgressIndicator,
    describe_background,
    describe_import,
    finished_message,
    overall_fraction,
    row_notes,
)
from sashimono.ui.reframe_dialog import ask_reframe
from sashimono.ui.scene_bar import SceneBar
from sashimono.ui.seam_dialogs import ask_seams, ask_speed
from sashimono.ui.stall_monitor import StallMonitor
from sashimono.ui.subtitle import SubtitlePanel
from sashimono.ui.system_clipboard import copy_text as copy_text_to_clipboard
from sashimono.ui.text_keys import install_text_field_keys
from sashimono.ui.theme import Colors, apply_theme, themed_style
from sashimono.ui.timeline import TimelineArea, TimelineView
from sashimono.ui.timeline.drop import DropSpot
from sashimono.ui.timeline.notes import STRIP_HEIGHT
from sashimono.ui.timeline.snap import PlayheadSnap
from sashimono.ui.timeline.view import HEIGHT_STEP
from sashimono.ui.transport import TransportBar
from sashimono.ui.updates import UpdateController
from sashimono.ui.workspace import (
    EXTERNAL_CLIENTS_LIMIT,
    LAYOUT_VERSION,
    PROXY_UNUSED_ON_USE,
    SCENES_ALWAYS,
    SCENES_WITH_AI,
    SCREEN_ON_IMPORT,
    Preferences,
    PreferenceStore,
    ShortcutStore,
    Workspace,
    apply_dock_tabs,
    apply_switch_interval,
)

if TYPE_CHECKING:
    from sashimono.compat.catalog import TemplateEntry
    from sashimono.compat.mapped import MappedObject

__all__ = ["MainWindow", "about_text", "initial_size"]

#: 解析の完了を画面へ反映する間隔（ミリ秒）
#: 解析はワーカースレッドで終わるので、その通知を待って毎回描き直すのではなく、
#: まとめて一定間隔で描き直す 素材を 100 本入れたときに描画で埋もれないように
ANALYSIS_REFRESH_MS = 250

#: 読み込みで素材を調べている間、進み具合を見に行く間隔（ミリ秒）
#: 解析の間隔（250ms）に合わせると、1 本だけ読み込んだときに置かれるまで
#: 最大 250ms 待たされる 前は 55ms ほどで置かれていたので、遅く感じる
#: 走っている間しか回さないので、短くしても手の空いた時の重さは変わらない
IMPORT_POLL_MS = 30

#: 控えを作る順（#441）を求め直す最短の間隔（秒） 再生位置が動くたびに求めると、
#: クリップの多いプロジェクトでは数 ms ずつ画面のスレッドを使う 順が少し古くても、
#: 次の 1 本を選ぶまでには直っていればよい
PROXY_ORDER_INTERVAL_S = 1.0

_PORTABLE = QKeySequence.SequenceFormat.PortableText

#: メニューに持たせる、訳す前の名前の印（:meth:`MainWindow._menu`）
_MENU_SOURCE = "sashimonoSourceTitle"

#: 素材一覧のサムネイルに使う時刻（秒） 頭の 1 コマではなく少し先を使う
#: 頭は黒からのフェードや、カメラを向ける前の揺れで、中身の分からない絵が多い
#: 短い素材では最後の 1 枚に止まる（:meth:`Filmstrip.at`）
POOL_THUMBNAIL_SECONDS = Fraction(1)

#: エクスプローラーの素材を測った長さと大きさの控え（#522 キャッシュの置き場の中）
EXPLORER_MEASURES = "explorer_measures.json"
#: エクスプローラーの見本の絵と波形の控え（キャッシュの置き場の中） 開くたびに作り直さない
EXPLORER_THUMBS = "explorer_thumbs"

#: AviUtl のオブジェクトファイル
#: AviUtl2 のプロジェクト（.aup2 #460）も同じ入口から読む 別の窓にすると、AviUtl の物を
#: 持ってくる人が 2 つの項目のどちらを選ぶか迷う
EXO_FILTER = tr_later(
    "AviUtl のオブジェクトとプロジェクト (*.exo *.exa *.exo2 *.exa2 *.object *.aup2)"
    ";;AviUtl2 プロジェクト (*.aup2);;すべてのファイル (*)"
)

_log = logging.getLogger(__name__)

#: 初めて開いたときの窓の大きさ 画面がこれより狭ければ画面に合わせる（:func:`initial_size`）
DEFAULT_SIZE = QSize(1440, 900)

#: 窓の枠と題名の分（画素） 窓の大きさは中身の大きさで頼むので、画面の広さから引いておく
#: 引かないと、1366x768 の画面で題名の帯や下の縁が画面の外へ出る
WINDOW_FRAME = QSize(16, 40)

#: 初めて開いたときの左（素材・字幕）と右（設定・AI）の列の幅 プレビューに残りを回す
#: 中身がこれより広ければ中身に合わせて広がる（Qt が最小の幅で止める）
DOCK_WIDTHS = (260, 360)


def initial_size(available: QSize) -> QSize:
    """画面の使える広さ（タスクバーを除く）に収まる、初めて開いたときの窓の大きさ

    決め打ちの 1440x900 のままだと、1366x768 や 1280x720 のノート PC で窓の右と下が
    画面の外に出て、設定パネルと状態の表示が見えなかった
    """
    return DEFAULT_SIZE.boundedTo(available - WINDOW_FRAME)


def about_text(state_folder: str = "") -> str:
    """バージョン情報の文面 不具合の報告の「版」と「環境」の欄にそのまま写せる形

    置き場は環境変数の形ではなく実際の場所で出す 開発版と配った zip、Windows と
    それ以外で場所が違い、``%APPDATA%`` と書くだけでは本人の機械でどこなのかが
    分からない

    退避・バックアップは設定で選んだ置き場（``state_folder`` 空なら既定）を出す 既定の
    置き場を出すと、置き場を変えた人の報告に写したときに違う場所を案内する 選んだ置き場が
    既定と違えば、書けないときに使う既定の置き場も添える（控えが既定の側にもありうる）
    """
    default = userdirs.state_root()
    # 選んだフォルダの下の Sashimono 専用のフォルダ（:func:`state_root_for` と同じ決まり）
    chosen = Path(state_folder) / STATE_SUBFOLDER if state_folder else default
    state_line = tr("退避・バックアップ: {place}", place=chosen)
    if chosen != default:
        state_line += tr("（書けないときは {place}）", place=default)
    return "\n".join(
        (
            f"Sashimono Edit {__version__}",
            f"Python {platform.python_version()} / Qt {qVersion()} / {platform.platform()}",
            "",
            tr("設定・スクリプト・テンプレート: {place}", place=userdirs.config_root()),
            state_line,
            tr("キャッシュ: {place}", place=userdirs.cache_root()),
            "",
            tr("使い方: {url}", url=MANUAL_URL),
            tr("不具合・要望: {url}", url=REPORT_URL),
        )
    )


def _probe_or_none(path: Path) -> MediaItem | None:
    """テンプレートの素材を開く 開けなければ ``None``

    開けない素材が 1 つあるだけで配置全体を止めない 見つからない素材と同じく
    数えて知らせ、ほかのアイテムは置く
    """
    # 読み込む操作なので覚えた結果を使わない 同じ場所へ差し替えた素材を前の中身で置かないため
    forget_probe(path)
    try:
        return probe_media(path)
    except ProbeError:
        return None


def _removal_note(
    head: str, done: list[TrimItem], failed: list[TrimItem], left: list[Path] | None = None
) -> str:
    """片付けの知らせ 消せた物と、消せなかった物の数 どちらも無ければ空

    消せなかった物があっても、消せた物を必ず書く 消せた物を書かずに失敗だけを伝えると、
    本人は何も消えていないと思う 照らした後に替わって元の名前へ戻せずに仮のフォルダへ残した
    物（``left``）は場所まで書く 書かないと、元の名前から消えた物を本人が探せない
    （#667 の CodeRabbit の指摘）
    """
    parts = []
    if done:
        parts.append(f"{head}: " + describe_trim(done).replace("\n", " "))
    if failed:
        parts.append(tr("{count} 件は消せなかったので残した", count=len(failed)))
    if left:
        parts.append(
            tr(
                "照らした後に替わって元の名前へ戻せなかった物を {places} に残した",
                places="、".join(place_text(path) for path in left),
            )
        )
    return tr(" ／ ").join(parts)


@dataclass(frozen=True, slots=True)
class _DropTarget:
    """タイムラインへ落とされた読み込みの置き先 位置と、落としたときに開いていたシーン

    シーンも覚えるのは、調べ終えるまでの間にシーンを切り替えられることがあるため
    その時点で開いているシーンへ置くと、落としていないシーンに素材が入る
    """

    spot: DropSpot
    #: ``None`` ならメインのタイムライン
    scene: SceneId | None
    #: 落としたときのフレームレート ``spot`` のフレームはこれで数えてある 調べ終えるまでに
    #: 最初の動画へ合わせてレートが変わると（:meth:`MainWindow._match_project_to`）、
    #: 数のまま使うと落とした時刻からずれる（30fps の 1 秒が 60fps の 0.5 秒になる）
    rate: FrameRate


class _InputHold(QObject):
    """タイムラインとプレビューへの操作を見て、先読みを止めさせる（#442 C）

    アプリ全体ではなく、この 2 つの部品にだけ付ける アプリ全体に付けると、すべての部品の
    すべての出来事が Python を通り、それ自体が画面のスレッドの重さになる
    """

    #: 操作として数える出来事 ただ指を動かしただけ（押していない移動）は数えない
    #: 数えると、タイムラインの上に指を置いているだけで先読みが貯まらない
    KINDS = frozenset(
        {
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.Wheel,
            QEvent.Type.KeyPress,
            # 素材一覧からの引き込みも操作のうち 落とす所を探している間に先読みが
            # 走ると、置き場の印の描き直しが遅れる
            QEvent.Type.DragEnter,
            QEvent.Type.DragMove,
            QEvent.Type.Drop,
        }
    )

    def __init__(self, hold: Callable[[], None], parent: QObject) -> None:
        super().__init__(parent)
        self._hold = hold

    def eventFilter(self, _watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt の命名規約
        kind = event.type()
        if kind in self.KINDS or (
            kind == QEvent.Type.MouseMove
            and isinstance(event, QMouseEvent)
            and event.buttons() != Qt.MouseButton.NoButton
        ):
            self._hold()
        return False


def _add_to_message(exc: OSError, note: str) -> None:
    """誤りの型を保ったまま、知らせる文に ``note`` を足す"""
    if exc.strerror is not None:
        exc.strerror = f"{exc.strerror}{note}"
    elif exc.args:
        exc.args = (f"{exc.args[0]}{note}", *exc.args[1:])
    else:
        exc.args = (note,)


def _exists_in(path: Path) -> bool:
    """``path`` が今あるか 書く先のフォルダの手から見る"""
    try:
        with folder_of(path.parent) as folder:
            folder.stat(path.name)
    except OSError:
        return False
    return True


def _unsynced_note(error: OSError) -> str:
    """置けたが、名前をフォルダごと書き切れたかを確かめられなかった時に添える文"""
    return tr(
        "（保存したが、名前をディスクへ書き切れたかを確かめられなかった 古い控えは片付けずに"
        "残した 電源が切れる前にもう 1 度保存してください: {error}）",
        error=error,
    )


def _copy_note(path: Path, copy: Path | None) -> str:
    """AI の保存の後、前の版で開ける写しを ``.bak`` 以外の名前に置いたときに知らせる言葉

    知らせるのは、保存の後に実際に残っている写しだけ 写しは世代の片付けにかけない名前
    （``.pre-upgrade-``）に置くが、人やほかのアプリが消すことはある 無い物の名前を知らせると、
    人は無い写しを探す（PR #638 の CodeRabbit の指摘）
    """
    bak = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    if copy is None or copy == bak or not _exists_in(copy):
        return ""
    return tr(
        "（前の版で開ける写しは {name} に置いた {bak} は前の写しのまま）",
        name=copy.name,
        bak=bak.name,
    )


def _scope_of(path: Path | None, preferences: Preferences) -> ModelScope:
    """作品の場所と設定から、外の AI に使わせてよい場所を作る"""
    return ModelScope.of(
        path,
        ((folder.path, folder.category) for folder in preferences.explorer_folders),
        preferences.explorer_ai_categories,
    )


class MainWindow(QMainWindow):
    """編集画面"""

    project_changed = Signal(object)
    #: 抑えた後の音量を見積もり終えた（#497） 裏のスレッドから送り、画面のスレッドで受ける
    _loudness_planned = Signal(object)

    def __init__(
        self,
        project: Project | None = None,
        *,
        path: Path | None = None,
        confirm_unsaved: bool = True,
    ) -> None:
        """``confirm_unsaved`` を偽にすると、閉じるときに保存を尋ねない テスト用"""
        super().__init__()
        # 入力欄に打っている間の Ctrl+Shift+V は欄の書式なしの貼り付け 入れないと、
        # 窓の挿入貼り付けが動いてタイムラインへクリップが貼られる
        application = QApplication.instance()
        self._text_keys = (
            install_text_field_keys(application) if isinstance(application, QApplication) else None
        )
        self.setWindowTitle("Sashimono Edit")
        screen = QApplication.primaryScreen()
        self.resize(
            initial_size(screen.availableGeometry().size()) if screen is not None else DEFAULT_SIZE
        )

        #: 本人の好みの設定 プロジェクトではなく本人に付く
        #: 最初の空のプロジェクトを作る前に読む 起動した直後のプロジェクトも、新規作成と
        #: 同じくレイヤーの方式の好み（:attr:`Preferences.new_project_layers`）に従わせるため
        self._preferences = PreferenceStore().load()
        self._document = Document(
            project if project is not None else self._blank_project(), sound_history=history_seconds
        )
        #: 前に画面へ映した作品 素材の場所が変わった（付け替え・その取り消しとやり直し #447）かを
        #: 見比べる 画面・AI・取り消しのどの道で変わっても、映す所の 1 か所で頼み直すため
        self._shown_root = self._document.project
        #: 画面が文書に追い付く頼みを積んだか（:meth:`_on_document_moved`）
        self._catch_up_queued = False
        #: 段の中で作品を差し替える前の作品と場所と保存の印（:meth:`_keep_before_replace`）
        #: （段の番号, 段の始めの作品, 場所, 保存した作品） 退避の印は覚えない（戻した後に書き直す
        #: :meth:`_restore_before_replace`）
        self._before_replace: tuple[int, Project | None, Path | None, Project | None] | None = None
        #: 再生ヘッドのフレームを数えているレート 変わったら数え直す（:meth:`_retime_playhead`）
        self._playhead_rate = self._document.project.rate
        #: 前に自動で決めた再生品質の分母 決め直した値が同じなら当てない（#487）
        #: 覚えないと、編集や取り消しのたびに本人が手で選んだ画質を上書きして戻す
        self._auto_divisor: int | None = None
        self._path: Path | None = path
        #: 最後に保存した（または開いた）時点のプロジェクト 同じオブジェクトなら
        #: 変更なし モデルは frozen なので、取り消して保存した状態へ戻れば
        #: 「変更なし」に戻る 数を数える方式だとここがずれる
        self._saved: Project | None = self._document.project
        self._autosaved: Project | None = self._document.project
        self._confirm_unsaved = confirm_unsaved
        #: 退避を書いている置き場 設定の置き場へ書けないときは既定の置き場（:meth:`_open_recovery`）
        self._recovery_root = default_state_root()
        #: 選んだ置き場へ書けずに戻したことの知らせ 起動の途中で出すと、窓を組み立てる
        #: 間の知らせ（「素材を読み込んでください」）に上書きされるので、組み立て終えてから出し直す
        self._state_fallback_message = ""
        #: この起動で初めて復元を勧めた落ちた作業（中身の場所） 容量の片付けから外す
        #: 〔あとで決める〕を選んだ直後に消すと、「次の起動でまた出る」が守られない
        self._first_offered: set[Path] = set()
        #: 覚えようとして覚えられなかった置き場（一覧の錠を取れなかった など） 次の退避のときに
        #: もう 1 度覚える 黙って諦めると、この置き場で落ちた作業が次の起動の復元に出ない
        self._unremembered: set[Path] = set()
        self._recovery = self._open_recovery(state_root_for(self._preferences))
        #: 開いているプロジェクトの錠 同じファイルを別の窓で開いたことに気付くため
        self._project_lock: HeldLock | None = None
        #: 前に開いていた作品の場所 :meth:`remembered_names` が AI へ送る結果の伏せ字に渡す
        self._left_paths: set[str] = set()
        #: AI が書いた場所と、置き換える前のファイルを残した場所（#327） 作品を開き直した後も
        #: 書き出しの様子や保存の知らせに残るので、:meth:`remembered_names` から返して伏せる
        self._ai_written: set[str] = set()
        # 知らせに出した、照らして消す途中で残した場所（:meth:`_noted`） 知らせは AI への結果にも
        # 入る 覚えずに渡すと、伏せる所が空白の入ったユーザー名の途中で止まり、残りが漏れる
        self._noted_places: set[str] = set()
        if path is not None and not self._claim(path):
            # 別の窓で開いていて、開くのをやめると選ばれた 中身だけ見せて保存先を
            # 持たないと、錠を持たないまま同じファイルへ保存できてしまう 空で始める
            self._path = None
            self._document.reset(self._blank_project())
            self._saved = self._autosaved = self._document.project
        #: 操作の名前 → （QAction、既定のキー） ショートカットの設定が使う
        self._actions: dict[str, tuple[QAction, str]] = {}
        self._analyzer = MediaAnalyzer(
            sample_rate=self._document.project.settings.sample_rate,
            channels=self._document.project.settings.channels,
            scene_threads=self._preferences.scene_threads,
            separate_process=self._preferences.analysis_process,
        )
        #: AI が絵を見て作った場面の説明（#326） 素材の解析と同じ置き場（engine/cache）に覚える
        self._scene_notes = SceneNoteStore()
        #: 素材を探す窓（#326） 1 つを使い回す 開くたびに作ると編集画面の子として残り続ける
        self._media_search: MediaSearchDialog | None = None
        #: 画面の中身（文字と顔の位置 #324）を調べる係 場面の一覧は上の係に頼んで待つ
        self._screen = ScreenAnalyzer(
            scenes=scenes_from(self._analyzer, self._on_analysis_ready),
            per_scene=self._preferences.screen_samples,
            ocr=self._preferences.ocr_engine,
        )
        # 描画と書き出しの両方が見るので、窓を組み立てる前に決めておく
        native.set_enabled(self._preferences.native_modules)
        plugin.set_scan_all(self._preferences.all_aviutl_plugins)
        # スクリプトの一覧は初めて引いたときに作る その前に本体の台本の置き場を決めておく（#593）
        set_builtin_script_setting(
            self._preferences.aviutl2_folder, enabled=self._preferences.aviutl2_builtin_scripts
        )
        set_user_shader_setting(self._preferences.aviutl_user_pixelshader)
        set_field_lua_allowed(self._preferences.ai_field_lua)
        # 外の AI が置いたモデルの MTL と絵を描く時に読んでよい場所は、外の AI の見張りと同じ範囲
        # （作品のフォルダと、素材ライブラリの AI に使わせる分類）で決める 描く側は作品の場所も
        # 登録も知らないので、今の値を返す物を渡す 窓を掴み続けないよう弱い参照で持つ
        window = weakref.ref(self)

        def model_scope() -> ModelScope:
            alive = window()
            return alive.model_scope() if alive is not None else ModelScope()

        set_scope_source(model_scope)
        #: プレビュー用の控えを作る係 **書き出しには渡さない**
        #: 渡すと、画面では気付かないまま低解像度の絵が最終出力に入る
        self._proxies = ProxyBuilder(
            ProxyStore(
                height=self._preferences.proxy_height,
                long_gop=self._preferences.proxy_long_gop,
            ),
            encoder_priority=self._preferences.encoder_priority,
            separate_process=self._preferences.proxy_process,
        )
        #: 控えを作る順を最後に渡したときの（作品, 開いていたタイムライン, 開いていたシーン,
        #: 再生位置, 時刻） 変わったときだけ求め直す タイムラインも見るのは、再生位置が
        #: 同じままシーンを開き替えたときも、新しく開いた方の素材を先にするため
        self._proxy_order_seen: tuple[Project | None, object, SceneId | None, int, float] = (
            None,
            None,
            None,
            -1,
            0.0,
        )
        #: タイムラインで使っている素材（:func:`used_media`）を求めたときの作品と答え
        #: 素材を頼む道は素材の数だけ回るので、作品が同じ間は使い回す
        self._used_cache: tuple[Project | None, set[MediaId]] = (None, set())
        #: 使っている素材の控えを全部頼み終えた作品（置いたときに作る設定 #441）
        #: 上の使い回しとは分けて持つ 素材を 1 本だけ頼む道（テンプレートを置く等）も
        #: 上を求め直すので、同じ印にすると、その作品で使い始めたほかの素材を頼み損ねる
        self._used_requested: Project | None = None
        #: 置いたときに作る設定で、もう頼んだ素材 作れずに失敗した素材を、関わりの無い
        #: 編集のたびに頼み直して失敗の知らせを出し続けないため 係を作り直したとき・
        #: 設定を替えたとき・作品を開いたときに空にする 素材を戻す道は
        #: :meth:`_request_proxy` から直に頼むので、ここに載っていても頼み直せる
        self._proxy_asked: set[MediaId] = set()
        #: 画面の止まりの見張り（#442 の 0 番） 設定か環境変数で入れたときだけ動く
        self._stall_monitor = StallMonitor(self)
        self._apply_stall_watch(self._preferences)
        #: ごみ集めの全体回を手が止まってから回す（#455） 設定で入れたときだけ動く
        #: 再生の係はこの後で作るので、再生中かは呼ばれたときに引く
        self._idle_collect = IdleCollect(lambda: self._playback.is_playing, self)
        self._idle_collect.set_manual(self._preferences.gc_manual)
        apply_switch_interval(self._preferences)
        self._analysis_dirty = False
        #: 解析ができた素材 次の間隔でタイムラインの細い帯の目安を求め直させる
        #: ワーカースレッドが足し、画面のスレッドが取り出すので錠で守る（``_proxied`` と同じ）
        self._analyzed: set[MediaId] = set()
        self._analyzed_lock = threading.Lock()
        #: 素材一覧から外して解析と控えを捨てた素材 取り消しで戻ったら頼み直す
        #: （:meth:`_reanalyze_returned`）
        self._forgotten: set[MediaId] = set()
        #: 控えができた素材 次の間隔でこのぶんだけ開き直す
        #: ワーカースレッドが足し、画面のスレッドが取り出すので錠で守る
        #: 守らないと、取り出した直後に足されたぶんが次の回にも残らず、
        #: その素材だけ元のファイルを読み続ける
        self._proxied: set[MediaId] = set()
        self._proxied_lock = threading.Lock()
        #: 使えない控えを捨てて作り直しを頼んだ控えの鍵 2 度目は頼まない
        #: 素材ではなく**鍵**で覚える 鍵には控えの大きさと素材の更新時刻が
        #: 入っているので、設定を変えたり素材を差し替えたりすれば作り直せる
        self._rebuilt: set[str] = set()
        #: AI が結果を確認するための描画係 初めて求められたときに作る
        self._ai_renderer: FrameRenderer | None = None
        #: AI の描画係に最後に当てた縮める度合い（:meth:`_render_for_ai`）
        self._ai_divisor = 1
        #: 編集しているシーン ``None`` ならメイン モデルではなく画面の状態なので
        #: 窓が持つ（保存しない 開き直したらメインから始まる）
        self._active_scene: SceneId | None = None
        #: プレビューへ最後に渡した作品が欄の Lua を止めていたか（:meth:`_on_project_changed`）
        self._shown_held = False
        self._document.subscribe(self._on_document_moved)
        #: 裏で調べている読み込み 1 度に 1 回分だけ走らせ、後から頼まれた分は順に待たせる
        #: 並べて走らせると、後から頼んだ方が先に置かれることがあり、置く順が
        #: 頼んだ順と食い違う
        self._import: ProbeBatch | None = None
        #: 作品をまたいで覚える素材の置き方の既定（#524）
        self._media_memory = MediaMemory()
        #: 待っている読み込み パスと、タイムラインへ落とされた位置（落とされていなければ ``None``）
        self._import_queue: list[tuple[list[Path], _DropTarget | None, bool]] = []
        #: 素材一覧へだけ入れる読み込み（エクスプローラーの〔素材一覧へ読み込む〕 #521）
        self._pool_only: weakref.WeakSet[ProbeBatch] = weakref.WeakSet()
        #: タイムラインへ落とされた読み込みの、置く位置 走っている分の結果と一緒に引く
        #: 読み込みに引っ掛けて持つのは、取り消しやプロジェクトの切り替えで読み込みを
        #: 捨てたときに、位置だけが残って次の読み込みに当たらないようにするため
        self._import_spots: weakref.WeakKeyDictionary[ProbeBatch, _DropTarget] = (
            weakref.WeakKeyDictionary()
        )
        #: 控えと解析の進み具合を出していたか 終わったことを 1 度だけ知らせるため
        self._background_shown = False
        #: HDR の素材だと知らせたファイル 同じ素材を読み込み直すたびに窓を出さないため
        #: 窓を閉じるまで覚える（次に起動したときに読み込めば、また 1 度だけ知らせる）
        self._hdr_noticed: set[Path] = set()

        # タブの向きはパネルを重ねる前に決める Qt は重ねたときに使わないタブの並びを
        # 1 つ作って残し、それは作った時の向きのまま変わらない（ほかの部品の下に隠れて
        # 見えはしない） 先に決めておけば、残った物まで同じ向きでそろう
        apply_dock_tabs(self, self._preferences.dock_tabs)
        self._build_widgets()
        self._build_menus()
        self._connect()
        self._connect_drops()
        self._connect_preview_menu()
        self._input_hold = _InputHold(self._on_input, self)
        # 設定パネルには見張りを付けていない（先読みは止めなくてよい）が、値を続けて動かして
        # いる間は手が止まっていない 送られてくる命令を操作として数え、全体回を待たせる
        for request in (
            self._inspector.commands_requested,
            self._inspector.commands_continued,
            self._inspector.preview_requested,
        ):
            request.connect(lambda *_: self._idle_collect.poke())
        # スクロールバーはタイムラインの外に並ぶ別の部品で、ビューに付けた見張りには
        # 届かない 付けないと、つまみの端を引いて拡大している間も先読みが走り続ける
        for watched in (
            self._timeline,
            self._timeline.horizontal_scroll_bar,
            self._timeline.vertical_scroll_bar,
            self._preview,
        ):
            watched.installEventFilter(self._input_hold)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(ANALYSIS_REFRESH_MS)
        self._refresh_timer.timeout.connect(self._flush_analysis)
        self._refresh_timer.start()

        # 読み込みの間だけ回す（_start_import） 画面のスレッドから読みに行く形にするのは、
        # 裏のスレッドから部品に触ると Qt が落ちるため（解析の知らせと同じ作り）
        self._import_timer = QTimer(self)
        self._import_timer.setInterval(IMPORT_POLL_MS)
        self._import_timer.timeout.connect(self._poll_import)

        self._autosave_timer = QTimer(self)
        self._autosave_timer.timeout.connect(self.autosave)
        self._apply_autosave_timer(self._preferences)

        # 既定の並びを覚えてから、前回の並びを当てる 逆にすると「初期に戻す」が
        # 前回の並びに戻るだけになる
        self._default_layout = self.saveState(LAYOUT_VERSION)
        self._workspace = Workspace()
        self._workspace.restore(self)
        self._apply_shortcuts(ShortcutStore().load())

        # 渡されたプロジェクトの素材にも効かせる コマンドラインや関連付けから
        # 開く道はここを通るだけで、_on_project_changed を通らない
        # 抜けると、4K のプロジェクトを開いても最初の 1 回だけ等倍のまま重い
        self._request_all_proxies()
        self._apply_auto_quality()
        # 起動で読み込んだ物（部品・モジュール・開いたプロジェクト）を、自動のごみ集めから外す
        # 窓を出し終えてからにする 組み立ての途中の一時的な物まで外さないため
        QTimer.singleShot(0, self, self._freeze_long_lived)

        self._update_title()
        if self._state_fallback_message:
            self.statusBar().showMessage(self._state_fallback_message, 15000)

    # --- 組み立て ---

    def _build_widgets(self) -> None:
        project = self._document.project

        #: メモの一覧の窓（#690） 初めて開いたときに作り、閉じても並びを持ったまま隠す
        self._note_list: NoteListDialog | None = None
        self._preview = PreviewWidget(
            project,
            self,
            proxies=self._proxies.store if self._preferences.use_proxy else None,
            prefetch_bytes=self._preferences.prefetch_bytes(),
            decode_threads=self._preferences.decode_threads,
            prefetch_thread=self._preferences.prefetch_thread,
        )
        self._preview.set_prefetch_yield(self._preferences.prefetch_yield)
        self._preview.set_light_rain(self._preferences.light_rain_preview)
        self._preview.set_handles_enabled(self._preferences.preview_handles)
        self._preview.set_camera_handles(self._preferences.camera_handles)
        self._preview.set_scene_quality(self._preferences.scene_quality)
        self._preview.set_backdrop(
            fill_backdrop(self._preferences.preview_fill), self._preferences.preview_margin
        )
        self._preview.set_keyframe_drag(self._preferences.keyframe_drag)
        self._preview.set_snap(self._preferences.preview_snap, self._preferences.snap_distance)
        self._transport = TransportBar(project.rate, self)
        self._timeline = TimelineView(project, self._analyzer, self)
        self._timeline.set_value_lines(self._preferences.value_lines)
        self._timeline.set_detail_min_width(self._preferences.detail_min_width)
        self._timeline.set_stretch_waves(self._preferences.stretch_waves)
        self._timeline.set_split_audio(self._preferences.splits_media)
        self._timeline.set_insert_all_tracks(self._preferences.inserts_on_all_tracks)
        self._timeline.set_ripple_playhead(self._preferences.ripple_playhead)
        self._timeline.set_ripple_layers(self._preferences.ripple_layers)
        self._timeline.set_snap(self._preferences.timeline_snap, self._preferences.snap_distance)
        self._timeline.set_playhead_snap(PlayheadSnap.from_preferences(self._preferences))
        self._media_pool = MediaPoolWidget(project, self)
        # 登録したフォルダの素材（#520 #521） 測った長さと大きさの控えは AI の道具（#522）と
        # 一覧の行で同じ物を使う 測り直すと数百の効果音で数十秒待たせる
        self._explorer_measures = MeasureBook(userdirs.cache_root() / EXPLORER_MEASURES)
        self._explorer = ExplorerPanel(
            self._preferences.explorer_folders,
            self,
            book=self._explorer_measures,
            before_play=self._stop_for_explorer,
            thumbs=userdirs.cache_root() / EXPLORER_THUMBS,
            # 初めて見せるまで中身を読まない 開かずに編集を始めただけで、裏で数百の素材を測らない
            active=False,
        )
        self._apply_explorer_preferences(self._preferences)
        # 前回の場所から開く（#521） 消えていれば先頭から 選び直しのたびに設定を書かないよう、
        # 動いた場所は覚えておき、窓を閉じるときに書く
        self._explorer_location = (
            self._preferences.explorer_last_folder,
            self._preferences.explorer_last_file,
        )
        self._explorer.restore_location(*self._explorer_location)
        self._inspector = InspectorPanel(self)
        # 設定パネルは選んだクリップを引くためにプロジェクトを持つ 起動直後にも渡す
        # （渡さないと、最初の編集まで何本も選んだときのまとめ当てが効かない）
        self._inspector.set_project(self.view_project)
        self._inspector.set_double_click_reset(self._preferences.double_click_reset)
        self._inspector.set_preset_options(self._preferences.preset_options)
        # 一覧の窓（プリセットとエイリアス）の見せ方 窓は開くたびに作るので、ここで渡しておく
        set_library_options(self._preferences.library_options)
        #: 出している言語を勧める窓 答えるか閉じるまで持つ（2 枚出さない）
        self._language_offer: QWidget | None = None
        # プリセットやエイリアスを上書きして保存した直後に、ステータスバーへ〔元に戻す〕を出す
        self._undo_notice = UndoNotice(self)
        self.statusBar().addPermanentWidget(self._undo_notice)
        self._undo_notice.finished.connect(lambda text: self.statusBar().showMessage(text, 8000))
        undo_offers().offered.connect(self._undo_notice.offer)
        self._inspector.set_wheel_unfocused(self._preferences.wheel_unfocused)
        self._graph = GraphEditor(self)
        # グラフエディタも起動直後にプロジェクトを持たせる 持たせないと、開いた作品で最初の
        # 編集をするまで、キーフレームのあるクリップを選んでも曲線を引けない
        self._graph.set_project(self.view_project)
        self._subtitles = SubtitlePanel(project, self._analyzer, self)
        # 焼き込みのひな形は、タイムラインで選んでいるテキストのクリップ
        self._subtitles.template_provider = self._selected_text_clip
        # 見た目の一覧（#308）はタイムラインの〔追加〕と同じ置き場を並べる
        self._subtitles.library_provider = self.look_library
        self._subtitles.shelf_provider = lambda: self._timeline.add_sources.templates()
        self._apply_subtitle_preferences(self._preferences)
        self._chat = ChatPanel(self, self)
        self._playback = PlaybackController(
            project, self, smooth_history=self._preferences.smooth_audio_motion
        )
        #: 最後に当てた編集の直前に再生していたか（:meth:`execute_all` が覚える）
        self._playing_before_edit = False

        viewer = QWidget(self)
        viewer_layout = QVBoxLayout(viewer)
        viewer_layout.setContentsMargins(0, 0, 0, 0)
        viewer_layout.setSpacing(0)
        if opengl_usable():
            viewer_layout.addWidget(self._preview, 1)
        else:
            # GL を使えない機械では、プレビューを窓に入れない 入れると窓ごと GL で
            # 描くようになり、閉じた後の片付け（ごみ集めか Python の終わり）でプロセス
            # ごと落ちる（#149） 片付けの順を変えても直らなかった 隠すだけでは足りない
            # Qt は GL の部品が子にいるだけで、隠れていても窓を GL で描く 部品そのものは
            # 窓の外に作っておく 窓のほかの所がプレビューへ話しかけるのを、全部で分けずに済む
            self._preview.setParent(None)
            self._preview.hide()
            notice = QLabel(
                tr(
                    "OpenGL {version} を使えないため、プレビューを出せません\n"
                    "GPU のドライバを確かめてください 編集と保存はできます",
                    version=REQUIRED_GL_NAME,
                ),
                viewer,
            )
            notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
            notice.setWordWrap(True)
            themed_style(notice, lambda: f"color: {Colors.TEXT_MUTED.name()};")
            viewer_layout.addWidget(notice, 1)
        viewer_layout.addWidget(self._transport)
        themed_style(viewer, lambda: f"background-color: {Colors.VIEWER_BACKGROUND.name()};")
        self.setCentralWidget(viewer)

        pool_dock = self._dock(tr("メディア"), "media")
        pool_dock.setWidget(self._media_pool)
        pool_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, pool_dock)
        self._pool_dock = pool_dock

        inspector_dock = self._dock(tr("オブジェクト設定"), "inspector")
        inspector_dock.setWidget(self._inspector)
        inspector_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, inspector_dock)
        self.resizeDocks([pool_dock, inspector_dock], list(DOCK_WIDTHS), Qt.Orientation.Horizontal)

        graph_dock = self._dock(tr("グラフエディタ"), "graph")
        graph_dock.setWidget(self._graph)
        graph_dock.setAllowedAreas(
            Qt.DockWidgetArea.RightDockWidgetArea | Qt.DockWidgetArea.BottomDockWidgetArea
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, graph_dock)
        # 既定では畳んでおく 曲線を触るのは慣れてからで、最初から出ていると
        # 画面が狭くなるだけになる
        graph_dock.hide()
        self._graph_dock = graph_dock

        subtitle_dock = self._dock(tr("字幕"), "subtitles")
        subtitle_dock.setWidget(self._subtitles)
        subtitle_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, subtitle_dock)
        # メディアプールと同じ場所にタブで重ねる どちらも「素材を選ぶ」ための
        # パネルで、同時に見る場面が少ない
        self.tabifyDockWidget(pool_dock, subtitle_dock)
        pool_dock.raise_()
        # タブが裏にある間は字幕の一覧を作り直さない（選ぶたびに見えない表を組んでいた #455）
        subtitle_dock.visibilityChanged.connect(self._subtitles.set_shown)
        self._subtitle_dock = subtitle_dock

        # エクスプローラー（#521）も素材を選ぶパネルなので、素材一覧と同じ所にタブで重ねる
        explorer_dock = self._dock(tr("エクスプローラー"), "explorer")
        explorer_dock.setWidget(self._explorer)
        explorer_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, explorer_dock)
        self.tabifyDockWidget(pool_dock, explorer_dock)
        pool_dock.raise_()
        self._explorer_dock = explorer_dock
        # 隠したら下見を止める（閉じたパネルの下見が鳴り続け、止めるのにまた開くことになる）
        # 初めて見せたときに中身を読み始める（:meth:`ExplorerPanel.set_active`）
        explorer_dock.visibilityChanged.connect(self._on_explorer_visible)

        chat_dock = self._dock(tr("AI アシスタント"), "chat")
        chat_dock.setWidget(self._chat)
        chat_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, chat_dock)
        self.tabifyDockWidget(inspector_dock, chat_dock)
        inspector_dock.raise_()
        self._chat_dock = chat_dock

        timeline_dock = self._dock(tr("タイムライン"), "timeline")
        self._scene_bar = SceneBar()
        self._scene_bar.set_snap(self._preferences.timeline_snap)
        self._scene_bar.snap_toggled.connect(self._set_snap)
        self._scene_bar.set_playhead_snap(self._preferences.playhead_snap)
        self._scene_bar.playhead_snap_toggled.connect(self._set_playhead_snap)
        timeline_panel = QWidget()
        timeline_layout = QVBoxLayout(timeline_panel)
        timeline_layout.setContentsMargins(0, 0, 0, 0)
        timeline_layout.setSpacing(0)
        timeline_layout.addWidget(self._scene_bar)
        self._timeline_area = TimelineArea(self._timeline)
        self._timeline_area.set_note_strip(self._preferences.note_strip)
        timeline_layout.addWidget(self._timeline_area, 1)
        timeline_dock.setWidget(timeline_panel)
        timeline_dock.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, timeline_dock)
        self._timeline_dock = timeline_dock
        # メモの帯を出すぶんだけ高くする 同じ高さのままだと、見えるトラックが帯の分だけ減る
        height = 320 + (STRIP_HEIGHT if self._preferences.note_strip else 0)
        self.resizeDocks([timeline_dock], [height], Qt.Orientation.Vertical)

        self.statusBar().showMessage(tr("素材を読み込んでください"))
        # 進み具合は右端に常駐させる 左の一時的な文言に出すと、ほかの操作の
        # 知らせに上書きされて消える
        self._background_indicator = ProgressIndicator(self)
        #: 最後に出した、小さく入った動画の知らせ（#494） 出ている間は終わりの知らせで上書きしない
        self._small_told: str | None = None
        #: その知らせに解析の失敗を添えて、いま出している文
        self._small_shown: str | None = None
        self._import_indicator = ProgressIndicator(self, cancel_text=tr("取り消す"))
        cancel = self._import_indicator.cancel_button
        if cancel is not None:
            cancel.clicked.connect(self.cancel_import)
        self.statusBar().addPermanentWidget(self._background_indicator)
        self.statusBar().addPermanentWidget(self._import_indicator)
        # AI が始めた書き出し（#327）も同じ右端に出し、人がいつでも止められるようにする
        # 書き出しの窓を使わないので、ここに出さないと走っていることも止め方も見えない
        self._assistant_export = AssistantExport(self)
        #: 人の窓（〔ナレーションを作る…〕 #335）で裏で作っている声と、窓の OK で採った確かめの中身
        self._narration_job: tuple[NarrationJob, Consent] | None = None
        self._narration_timer = QTimer(self)
        self._narration_timer.setInterval(100)
        self._narration_timer.timeout.connect(self._check_narration)
        #: 人が開いている書き出しの窓 開いている間だけ持つ AI が人の書き出しの進み具合を
        #: 読むため（#352） 窓は閉じたら捨てるので、閉じた後まで持つと消えた窓を読む
        self._person_export: ExportDialog | None = None
        self._assistant_export_indicator = ProgressIndicator(self, cancel_text=tr("中止"))
        stop = self._assistant_export_indicator.cancel_button
        if stop is not None:
            stop.clicked.connect(self._assistant_export.cancel)
        self._assistant_export.changed.connect(self._show_assistant_export)
        self.statusBar().addPermanentWidget(self._assistant_export_indicator)
        # 持ち出し用パッケージ（#423）の書き出しと展開 数十 GB になりうるので裏で回し、右端に
        # 進み具合と〔止める〕を出す 人の窓と AI の道具が同じ 1 本を使う
        self._package = PackageJob(self)
        #: 見つからない素材の窓（#447） 待たずに出すので、閉じても次に開くまで持っておく
        self._missing_dialog: MissingMediaDialog | None = None
        #: 展開を始めたときの作品の世代（:attr:`Document.generation`）
        self._package_from = 0
        self._package_indicator = ProgressIndicator(self, cancel_text=tr("止める"))
        stop = self._package_indicator.cancel_button
        if stop is not None:
            stop.clicked.connect(self._package.cancel)
        self._package.changed.connect(self._show_package)
        self._package.ended.connect(self._package_ended)
        self.statusBar().addPermanentWidget(self._package_indicator)
        # AI の完成物の検査（#337）は長い作品で数分かかる 裏で走っていると分かるように出し、
        # 人がその場で止められるようにする
        self._checks = CheckJob(self)
        self._check_indicator = ProgressIndicator(self, cancel_text=tr("止める"))
        stop = self._check_indicator.cancel_button
        if stop is not None:
            stop.clicked.connect(self._checks.stop)
        self._checks.changed.connect(self._show_check_progress)
        # 右クリックの〔音量を基準にそろえる…〕（#329）が測り終えるのを待つ頼み
        self._pending_loudness: _PendingLoudness | None = None
        self._checks.changed.connect(self._finish_loudness)
        # 測り終えた後の見積もり（#497） 長い作品で数秒かかるので裏で回し、終わりを知らせで受ける
        self._planning: _PlanningLoudness | None = None
        # 送るのは裏のスレッド 受けるのはこの窓のスレッドに積み直す（窓と編集を触るため）
        # PySide は窓の物へつなぐと自分で積み直すが、頼りにせず書いておく
        self._loudness_planned.connect(
            self._on_loudness_planned, Qt.ConnectionType.QueuedConnection
        )
        self.statusBar().addPermanentWidget(self._check_indicator)
        # 新しい版を入れる準備ができたときだけ出るボタンも右端に置く ダイアログで割り込むと、
        # 編集の手を止めさせる（起動時の確認は裏で黙って行う）
        self._updates = UpdateController(
            self,
            preferences=lambda: self._preferences,
            blockers=self.update_blockers,
            arguments=self._reopen_arguments,
            confirm_close=self._confirm_discard,
            close_window=self._close_for_update,
            rescan_scripts=self.rescan_scripts,
            waits=self.update_waits,
        )
        self._chat.parts_settled.connect(self._updates.resume_waiting)
        self.statusBar().addPermanentWidget(self._updates.button)

    def _dock(self, title: str, name: str) -> QDockWidget:
        """パネルを 1 つ作る

        ``objectName`` が無いと、Qt は画面配置を保存も復元もしない（黙って飛ばす）
        表示名は訳や言い回しで変わりうるので、名前は別に固定の英字で付ける
        """
        dock = QDockWidget(title, self)
        dock.setObjectName(name)
        return dock

    def _build_menus(self) -> None:
        file_menu = self._menu(tr_later("ファイル"))
        self._add(file_menu, tr_later("新規"), QKeySequence.StandardKey.New, self.new_project)
        self._add(file_menu, tr_later("開く…"), QKeySequence.StandardKey.Open, self.open_project)
        self._add(
            file_menu, tr_later("持ち出し用パッケージを開く…"), QKeySequence(), self.open_package
        )
        self._add(
            file_menu,
            tr_later("見つからない素材を探し直す…"),
            QKeySequence(),
            self.show_missing_media,
        )
        self._add(file_menu, tr_later("保存"), QKeySequence.StandardKey.Save, self.save_project)
        self._add(
            file_menu, tr_later("名前を付けて保存…"), QKeySequence("Ctrl+Shift+S"), self.save_as
        )
        self._add(
            file_menu,
            tr_later("バックアップのフォルダを開く"),
            QKeySequence(),
            self.open_backup_folder,
        )
        file_menu.addSeparator()
        self._add(
            file_menu,
            tr_later("プロジェクト設定…"),
            QKeySequence("Ctrl+Shift+P"),
            self.edit_settings,
        )
        self._add(
            file_menu, tr_later("置き方の方式を切り替える…"), QKeySequence(), self.switch_layer_mode
        )
        self._add(
            file_menu, tr_later("縦の作品に作り替える…"), QKeySequence(), self.reframe_project
        )
        file_menu.addSeparator()
        self._add(
            file_menu, tr_later("素材を読み込む…"), QKeySequence("Ctrl+I"), self._import_dialog
        )
        self._add(file_menu, tr_later("書き出し…"), QKeySequence("Ctrl+E"), self.export)
        self._add(file_menu, tr_later("持ち出し用に書き出す…"), QKeySequence(), self.export_package)
        self._snapshot_save_action = self._add(
            # triggered の checked（偽）が保存先として渡らないよう、引数なしで呼ぶ
            file_menu,
            tr_later("静止画を保存…"),
            QKeySequence("Ctrl+Alt+S"),
            lambda: self.save_snapshot(),
        )
        file_menu.addSeparator()
        self._add(file_menu, tr_later("終了"), QKeySequence.StandardKey.Quit, self.close)

        edit_menu = self._menu(tr_later("編集"))
        self._undo_action = self._add(
            edit_menu, tr_later("元に戻す"), QKeySequence.StandardKey.Undo, self.undo
        )
        self._redo_action = self._add(
            edit_menu, tr_later("やり直す"), QKeySequence.StandardKey.Redo, self.redo
        )
        edit_menu.addSeparator()
        self._add(
            edit_menu,
            tr_later("再生ヘッドで分割"),
            QKeySequence("S"),
            self._timeline.split_at_playhead,
        )
        self._add(
            edit_menu,
            tr_later("削除"),
            QKeySequence("Del"),
            lambda: self._timeline.delete_selected(),
        )
        self._add(
            edit_menu,
            tr_later("削除して詰める"),
            QKeySequence("Shift+Del"),
            lambda: self._timeline.delete_selected(ripple=True),
        )
        edit_menu.addSeparator()
        # 字幕パネルの表の中で文字を編集しているあいだは、Qt が入力欄のほうへ
        # Ctrl+C を渡す（入力欄が標準のキーを先に取る） 文字のコピーと取り合わない
        self._add(
            edit_menu,
            tr_later("コピー"),
            QKeySequence.StandardKey.Copy,
            self._timeline.copy_selected,
        )
        self._add(
            edit_menu,
            tr_later("切り取り"),
            QKeySequence.StandardKey.Cut,
            self._timeline.cut_selected,
        )
        self._add(
            edit_menu,
            tr_later("貼り付け（再生ヘッドの位置）"),
            QKeySequence.StandardKey.Paste,
            self._timeline.paste_at_playhead,
        )
        # Premiere Pro と同じ割り当て 再生ヘッドから後ろを押し出して間に入れる
        insert_paste = self._add(
            edit_menu,
            tr_later("貼り付け（挿入）"),
            QKeySequence("Ctrl+Shift+V"),
            self._timeline.insert_paste_at_playhead,
        )
        # ショートカットの設定で変えた先のキーも、入力欄に打っている間は欄に渡す 渡さないと、
        # 変えた人だけ欄の中で押したときにクリップが貼られる 割り当ての変わり方（設定の窓・
        # 起動時の読み込み）を問わず追うため、項目の変化の知らせにつなぐ
        insert_paste.changed.connect(lambda: self._hold_insert_keys(insert_paste))
        self._hold_insert_keys(insert_paste)
        self._add(
            edit_menu,
            tr_later("すべて選択"),
            QKeySequence.StandardKey.SelectAll,
            self._timeline.select_all,
        )
        # Ctrl+C はクリップのコピーが使っている 絵のコピーは Alt を足して分ける
        self._snapshot_copy_action = self._add(
            edit_menu, tr_later("静止画をコピー"), QKeySequence("Ctrl+Alt+C"), self.copy_snapshot
        )
        # 書き出さずに編集の中で使う静止画（#525） 書く先は作品のフォルダの stills
        self._still_media_action = self._add(
            edit_menu, tr_later("静止画を素材にする"), QKeySequence(), lambda: self.still_to_media()
        )
        self._still_place_action = self._add(
            edit_menu,
            tr_later("静止画をタイムラインへ置く"),
            QKeySequence(),
            lambda: self.still_to_media(place=True),
        )
        # 範囲を決めるのは目盛りの Shift+ドラッグ 解除は右クリックのほかにここにも置く
        # 範囲が横へスクロールして見えていなくても、書き出す前に消せるようにするため
        self._add(
            edit_menu,
            tr_later("書き出し範囲を解除"),
            QKeySequence(),
            self._timeline.clear_work_area,
        )
        # 再生しながら気付いた所に、止めてすぐ書けるようにする 目盛りの右クリックだけだと、
        # 再生ヘッドの真上を狙って押すことになる
        self._add(edit_menu, tr_later("再生ヘッドにメモを置く…"), QKeySequence(), self.place_note)
        edit_menu.addSeparator()
        # Ctrl+G はグラフエディタが先に使っている 今ある割り当ては変えない
        self._add(
            edit_menu,
            tr_later("グループ化"),
            QKeySequence("Ctrl+Alt+G"),
            self._timeline.group_selected,
        )
        self._add(
            edit_menu,
            tr_later("グループ解除"),
            QKeySequence("Ctrl+Alt+Shift+G"),
            self._timeline.ungroup_selected,
        )
        edit_menu.addSeparator()
        # ヘッダのボタンと同じ切り替えをメニューにも置く キーボードだけで操作する人の
        # 入口で、ショートカットの設定にも載る
        for text, key, attribute in (
            (tr_later("トラックをミュート"), "Shift+M", "muted"),
            (tr_later("トラックをソロ"), "Shift+S", "solo"),
            (tr_later("トラックをロック"), "Shift+L", "locked"),
        ):
            self._add(
                edit_menu,
                text,
                QKeySequence(key),
                functools.partial(self._toggle_track, attribute),
            )

        object_menu = self._menu(tr_later("オブジェクト"))
        self._add(object_menu, tr_later("テキストを追加"), QKeySequence("Ctrl+T"), self.add_text)
        self._add(object_menu, tr_later("図形を追加"), QKeySequence("Ctrl+Shift+T"), self.add_shape)
        self._add(object_menu, tr_later("場面切り替えを追加"), QKeySequence(), self.add_transition)
        self._add(object_menu, tr_later("フィルタを追加"), QKeySequence(), self.add_filter)
        object_menu.addSeparator()
        # クリップを選んでいなくても整理できる入口 設定パネルの〔プリセット…〕はクリップを
        # 選ばないと出ず、〔追加〕→〔エイリアス〕は空いた所の右クリックにしか無い
        self._add(
            object_menu, tr_later("プリセットとエイリアス…"), QKeySequence(), self.show_library
        )

        scene_menu = self._menu(tr_later("シーン"))
        self._add(
            scene_menu, tr_later("新しいシーン…"), QKeySequence("Ctrl+Alt+N"), self._ask_new_scene
        )
        self._add(
            scene_menu, tr_later("シーンを置く…"), QKeySequence("Ctrl+Alt+P"), self._ask_place_scene
        )
        scene_menu.addSeparator()
        self._add(
            scene_menu, tr_later("シーンの名前を変更…"), QKeySequence(), self._ask_rename_scene
        )
        self._add(scene_menu, tr_later("シーンを削除"), QKeySequence(), self.remove_active_scene)
        scene_menu.addSeparator()
        self._add(
            scene_menu,
            tr_later("メインに戻る"),
            QKeySequence("Ctrl+Alt+M"),
            lambda: self.open_scene(None),
        )

        subtitle_menu = self._menu(tr_later("字幕"))
        self._add(
            subtitle_menu, tr_later("字幕パネル"), QKeySequence("Ctrl+Shift+U"), self.show_subtitles
        )
        subtitle_menu.addSeparator()
        self._add(subtitle_menu, tr_later("起こす…"), QKeySequence("Ctrl+U"), self.transcribe)
        self._add(
            subtitle_menu, tr_later("整形…"), QKeySequence("Ctrl+Shift+F"), self._subtitles.clean
        )
        self._add(
            subtitle_menu,
            tr_later("無音カット…"),
            QKeySequence("Ctrl+Shift+J"),
            self._subtitles.jet_cut,
        )
        # ナレーション（#335） 台本から声と字幕を作って置く 2026-10-20 利用者の決定で人の入口を
        # 足した AI の generate_narration と同じ処理を通す
        self._add(
            subtitle_menu, tr_later("ナレーションを作る…"), QKeySequence(), self.create_narration
        )
        subtitle_menu.addSeparator()
        self._add(subtitle_menu, tr_later("焼き込み"), QKeySequence(), self._subtitles.burn)
        self._add(subtitle_menu, tr_later("書き出し…"), QKeySequence(), self._subtitles.export_file)

        compat_menu = self._menu(tr_later("互換"))
        self._add(
            compat_menu,
            tr_later("オブジェクトを読み込む…"),
            QKeySequence("Ctrl+Shift+O"),
            self.import_exo,
        )
        self._add(
            compat_menu,
            tr_later("テンプレート…"),
            QKeySequence("Ctrl+Shift+D"),
            self.show_templates,
        )
        compat_menu.addSeparator()
        self._add(
            compat_menu, tr_later("スクリプトを読み直す"), QKeySequence(), self.rescan_scripts
        )
        self._add(
            compat_menu,
            tr_later("スクリプトフォルダを開く"),
            QKeySequence(),
            self.open_script_folder,
        )
        self._add(
            compat_menu,
            tr_later("exe の隣のスクリプトを移す…"),
            QKeySequence(),
            lambda: self._updates.offer_script_move(manual=True),
        )
        self._add(compat_menu, tr_later("互換性レポート…"), QKeySequence(), self.show_compatibility)

        ai_menu = self._menu("AI")
        self._add(ai_menu, tr_later("アシスタント"), QKeySequence("Ctrl+Shift+A"), self.show_chat)

        view_menu = self._menu(tr_later("表示"))
        self._add(
            view_menu,
            tr_later("拡大"),
            QKeySequence.StandardKey.ZoomIn,
            lambda: self._timeline.zoom(1.25),
        )
        self._add(
            view_menu,
            tr_later("縮小"),
            QKeySequence.StandardKey.ZoomOut,
            lambda: self._timeline.zoom(0.8),
        )
        self._add(
            view_menu, tr_later("全体を表示"), QKeySequence("Shift+Z"), self._timeline.zoom_to_fit
        )
        self._add(
            view_menu,
            tr_later("グラフエディタ"),
            QKeySequence("Ctrl+G"),
            lambda: self._graph_dock.setVisible(not self._graph_dock.isVisible()),
        )
        self._add(view_menu, tr_later("エクスプローラー"), QKeySequence(), self.show_explorer)
        self._note_strip_action = self._add(
            view_menu,
            tr_later("メモの帯"),
            QKeySequence(),
            lambda: self._set_note_strip(not self._preferences.note_strip),
        )
        self._note_strip_action.setCheckable(True)
        self._note_strip_action.setChecked(self._preferences.note_strip)
        self._add(view_menu, tr_later("メモの一覧…"), QKeySequence(), self.show_notes)
        view_menu.addSeparator()
        self._add(
            view_menu,
            tr_later("トラックを高く"),
            QKeySequence("Ctrl+Shift+Up"),
            lambda: self._timeline.adjust_track_heights(HEIGHT_STEP),
        )
        self._add(
            view_menu,
            tr_later("トラックを低く"),
            QKeySequence("Ctrl+Shift+Down"),
            lambda: self._timeline.adjust_track_heights(-HEIGHT_STEP),
        )
        self._add(
            view_menu,
            tr_later("トラックの高さを戻す"),
            QKeySequence(),
            self._timeline.reset_track_heights,
        )
        view_menu.addSeparator()
        self._add(view_menu, tr_later("画面配置を初期に戻す"), QKeySequence(), self.reset_layout)
        self._add(
            view_menu, tr_later("ショートカットの設定…"), QKeySequence(), self.customize_shortcuts
        )
        self._add(view_menu, tr_later("設定…"), QKeySequence(), self.edit_preferences)

        playback_menu = self._menu(tr_later("再生"))
        self._add(
            playback_menu, tr_later("再生 / 停止"), QKeySequence("Space"), self._playback.toggle
        )

        # ソフトの中から受け口へ辿れるようにする 辿れないと、困った人は検索で
        # 別の場所（古い配布先や無関係の掲示板）に書き、こちらには届かない
        help_menu = self._menu(tr_later("ヘルプ"))
        self._add(help_menu, tr_later("使い方"), QKeySequence("F1"), self.open_manual)
        self._add(help_menu, tr_later("不具合・要望を送る"), QKeySequence(), self.open_report_page)
        self._add(help_menu, tr_later("診断情報を作る…"), QKeySequence(), self.create_diagnostics)
        help_menu.addSeparator()
        self._add(help_menu, tr_later("更新を確かめる…"), QKeySequence(), self._updates.check_now)
        self._add(help_menu, tr_later("前の版に戻す…"), QKeySequence(), self._updates.roll_back)
        help_menu.addSeparator()
        self._add(help_menu, tr_later("バージョン情報…"), QKeySequence(), self.show_about)

        self._update_history_actions()

    def _add(
        self,
        menu: QMenu,
        text: str,
        shortcut: QKeySequence | QKeySequence.StandardKey,
        slot: Callable[[], object],
    ) -> QAction:
        """``text`` は日本語の元の文 表示だけを今の言語にする"""
        action = QAction(tr(text), self)
        action.setShortcut(shortcut)
        action.triggered.connect(slot)
        menu.addAction(action)
        # 名前は作った時点の表示で決める 「元に戻す: 分割」のように表示が
        # あとから変わる項目があり、そちらで引くと保存した割り当てが外れる
        # 名前は訳す前の日本語で持つ 表示の言語で名前が変わると、言語を切り替えただけで保存した
        # 割り当てが外れ、操作の台帳（ai/ledger.py）とも照らせなくなる
        title = str(menu.property(_MENU_SOURCE) or menu.title())
        self._actions[f"{title}/{text}"] = (action, action.shortcut().toString(_PORTABLE))
        return action

    def _hold_insert_keys(self, action: QAction) -> None:
        """挿入貼り付けの今のキーを入力欄の見張りへ渡す"""
        if self._text_keys is not None:
            self._text_keys.hold(self, action.shortcuts())

    def _apply_shortcuts(self, bindings: dict[str, str]) -> None:
        """割り当てを当てる 知らない名前は飛ばす（版が変わって消えた項目など）"""
        for name, key in bindings.items():
            entry = self._actions.get(name)
            if entry is not None:
                entry[0].setShortcut(QKeySequence(key, _PORTABLE))

    def customize_shortcuts(self) -> None:
        from sashimono.ui.shortcut_dialog import ShortcutDialog, ShortcutRow

        rows = [
            ShortcutRow(name, action.shortcut().toString(_PORTABLE), default)
            for name, (action, default) in self._actions.items()
        ]
        dialog = ShortcutDialog(rows, self)
        answer = dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()
        if answer != QDialog.DialogCode.Accepted:
            return
        bindings = dialog.bindings()
        self._apply_shortcuts(bindings)
        overrides = {name: key for name, key in bindings.items() if key != self._actions[name][1]}
        try:
            ShortcutStore().save(overrides)
        except OSError as exc:
            self.statusBar().showMessage(
                tr("ショートカットを保存できなかった: {error}", error=exc), 5000
            )

    def edit_preferences(self) -> None:
        """本人の好みの設定を変える"""
        from sashimono.ui.preferences_dialog import PreferencesDialog

        dialog = PreferencesDialog(self._preferences, self, send_log=self._chat.send_log)
        answer = dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()
        if answer != QDialog.DialogCode.Accepted:
            return
        chosen = dialog.preferences()
        # 窓を開いている間に「次からも」と許した名乗りを、先に設定へ入れる（PR #568 の指摘）
        self._chat.flush_external_clients()
        # 「許した外の AI」は窓で取り消した名乗りだけを外す 窓を開いている間に接続の窓で
        # 「次からも許す」と答えた名乗りは、窓の一覧に無くても残す（PR #568 の指摘）
        chosen = replace(
            chosen,
            ai_external_clients=dialog.kept_external_clients(self._preferences.ai_external_clients),
        )
        language_before = self._preferences.language
        self._apply_preferences(chosen, dialog.approved_trim)
        if chosen.language != language_before:
            # 開いている窓をすべて訳し直す作りは重く漏れやすいので、言語は再起動で効かせる（#570）
            from sashimono.ui.language_offer import tell_restart

            tell_restart(self)

    def offer_language(self, *, system: str | None = None) -> QWidget | None:
        """初めての起動で OS の言語が日本語でなければ、表示の言語の切り替えを 1 度だけ勧める

        勧める窓は編集画面を塞がない（:func:`~sashimono.ui.language_offer.show_offer`） 出ている
        間も閉じる知らせで終われる 復元の窓などの塞ぐ窓が出ている間は、閉じてから勧める
        重なると、どちらに答えればよいか分からない 出した窓を返す（勧めなければ ``None``）
        """
        from sashimono.ui.language_offer import show_offer

        if self._language_offer is not None:
            return None
        if QApplication.activeModalWidget() is not None:
            QTimer.singleShot(500, lambda: self.offer_language(system=system))
            return None

        def chosen(language: str | None) -> None:
            # 答えた時点の設定へ入れる 断ったときに言語まで入れると、窓が出ている間に設定画面で
            # 変えた言語を、出した時点の古い値へ戻してしまう
            self._language_offer = None
            self._apply_preferences(
                replace(
                    self._preferences,
                    language_offered=True,
                    language=self._preferences.language if language is None else language,
                )
            )

        box = show_offer(self, self._preferences, chosen, system=system)
        if box is not None:
            box.destroyed.connect(lambda: setattr(self, "_language_offer", None))
        self._language_offer = box
        return box

    def _apply_preferences(
        self, preferences: Preferences, approved_trim: Sequence[TrimItem] = ()
    ) -> None:
        """設定を今の画面へ反映して保存する

        控えの大きさを変えたら別の鍵になるので、作り直しを頼む
        古い控えは残るが、掴むことはない（鍵に大きさを混ぜてある）

        ``approved_trim`` は設定画面で消してよいと確かめた物（容量の上限） この中だけを消す
        """
        # 作り直すのは大きさが変わったときと、控えを切ったとき
        # 大きさは置き場の鍵が変わるため 切ったときは**走っている変換を止める**ため
        # （切ったのに裏で変換が続くなら、切った意味が無い）
        # 何が変わっても作り直すと、画質の設定を触っただけで進行中の変換が止まる
        # エンコーダの優先（#365）を替えたときも作り直す 係が優先を持っているので、
        # 作り直さないと次に起動し直すまで控えの作成に効かない
        resized = preferences.proxy_height != self._preferences.proxy_height
        stopped = self._preferences.use_proxy and not preferences.use_proxy
        reencoded = preferences.encoder_priority != self._preferences.encoder_priority
        # 別のプロセスで作るかを替えたときも作り直す 係が作り方を持っているので、作り直さないと
        # 次に起動し直すまで効かない 走っている変換は止まって、新しい係で最初から作る
        reprocessed = preferences.proxy_process != self._preferences.proxy_process
        previous = self._preferences
        scenes_before = self._scenes_on_import()
        screen_before = self._screen_on_import()
        self._preferences = preferences
        self._apply_explorer_preferences(preferences)
        self._apply_scene_preferences(scenes_before)
        self._apply_screen_preferences(screen_before)
        store = PreferenceStore()
        try:
            store.save(preferences)
        except OSError as exc:
            self.statusBar().showMessage(tr("設定を保存できなかった: {error}", error=exc), 5000)
            if (
                previous.http_api_token
                and preferences.http_api_token != previous.http_api_token
                # 書き終えた後の錠の片付けでも OSError は来る そのときは新しい合言葉が
                # もう書いてあるので、前へ戻すと保存した物と動いている物が食い違う
                # 書いてある中身で決める（読めなければ書けていないとみなして前へ戻す）
                and store.stored().http_api_token != preferences.http_api_token
            ):
                # 作り直した合言葉を保存できないまま受け口へ渡すと、今は新しい合言葉で呼べるのに
                # 再起動で保存してある古い合言葉へ黙って戻る 漏れたから作り直した合言葉が、
                # 次の起動で生き返る 保存できた物と動いている物をそろえ、作り直せなかったと見せる
                preferences = replace(preferences, http_api_token=previous.http_api_token)
                self._preferences = preferences
                QMessageBox.warning(
                    self,
                    tr("HTTP の API の合言葉"),
                    tr(
                        "設定を保存できなかったので、合言葉は前のままです\n{error}\n\n"
                        "保存できるようにしてから、もう一度作り直してください 前の合言葉が漏れた"
                        "おそれがあるなら、それまで「HTTP の API を受け付ける」を切ってください",
                        error=exc,
                    ),
                )
        # 更新の 3 つの設定のどれを、どちらの向きに切り替えても、待っている版と次の起動の
        # 予約を今の好みにそろえる 決まりは起動の頭と同じ（update.flow.reconcile）
        self._updates.apply_preferences(preferences)

        if resized or stopped or reencoded or reprocessed:
            self._proxies.close()
            self._proxies = ProxyBuilder(
                ProxyStore(height=preferences.proxy_height, long_gop=preferences.proxy_long_gop),
                encoder_priority=preferences.encoder_priority,
                separate_process=preferences.proxy_process,
            )
            self._proxy_order_seen = (None, None, None, -1, 0.0)
            # 新しい係はまだ何も頼まれていない
            self._used_requested = None
            self._proxy_asked.clear()
            # 止めた変換は終わっていない 「終わった」と知らせない
            self._background_shown = False
        if preferences.proxy_unused != previous.proxy_unused:
            self._used_requested = None
            self._proxy_asked.clear()
            if preferences.proxy_unused == PROXY_UNUSED_ON_USE:
                # 待っている使っていない素材の控えを取り消す 残すと、置いたときに作ると
                # 選んだ後も読み込んだだけの素材を作り続け、CPU と GPU と置き場を使う
                # 後で置けば :meth:`_request_newly_used` がまた頼む
                used = self._used_media()
                for media in self.view_project.media:
                    if media.id not in used:
                        self._proxies.forget(media.id)
        # 間隔の長い素材への控え（#430）は係を作り直さずに切り替える 作り直すと走っている
        # 4K の変換まで止まる 係は置き場を替え、切ったときは小さい素材の変換だけを止める
        # 入れたときは下で全部の素材を頼み直すので、間隔を調べ直して作る
        self._proxies.set_long_gop(preferences.proxy_long_gop)
        if not preferences.pool_progress:
            # 次の間隔を待たずに外す 切ったのに行の後ろに古い割合が残って見える
            self._media_pool.set_progress({})
        self._media_pool.set_view_mode(preferences.media_view)
        self._chat.apply_preferences(preferences)
        self._timeline.set_value_lines(preferences.value_lines)
        self._show_note_strip(preferences.note_strip)
        self._apply_subtitle_preferences(preferences)
        self._timeline.set_detail_min_width(preferences.detail_min_width)
        self._timeline.set_stretch_waves(preferences.stretch_waves)
        self._playback.set_smooth_history(preferences.smooth_audio_motion)
        self._timeline.set_split_audio(preferences.splits_media)
        self._timeline.set_insert_all_tracks(preferences.inserts_on_all_tracks)
        self._timeline.set_ripple_playhead(preferences.ripple_playhead)
        self._timeline.set_ripple_layers(preferences.ripple_layers)
        self._timeline.set_snap(preferences.timeline_snap, preferences.snap_distance)
        self._timeline.set_playhead_snap(PlayheadSnap.from_preferences(preferences))
        self._scene_bar.set_snap(preferences.timeline_snap)
        self._scene_bar.set_playhead_snap(preferences.playhead_snap)
        self._inspector.set_double_click_reset(preferences.double_click_reset)
        self._inspector.set_preset_options(preferences.preset_options)
        set_library_options(preferences.library_options)
        self._inspector.set_wheel_unfocused(preferences.wheel_unfocused)
        apply_dock_tabs(self, preferences.dock_tabs)
        application = QApplication.instance()
        if isinstance(application, QApplication) and preferences.theme != previous.theme:
            # 変えたときだけ当てる 当てるとアプリ全体のスタイルシートを作り直して全部の
            # 部品を描き直すので、ほかの設定を触っただけで画面がちらつく
            apply_theme(application, preferences.theme)
        self._preview.set_proxies(self._proxies.store if preferences.use_proxy else None)
        self._preview.set_prefetch_bytes(preferences.prefetch_bytes())
        self._preview.set_prefetch_thread(preferences.prefetch_thread)
        self._preview.set_prefetch_yield(preferences.prefetch_yield)
        self._preview.set_light_rain(preferences.light_rain_preview)
        self._apply_stall_watch(preferences)
        self._idle_collect.set_manual(preferences.gc_manual)
        apply_switch_interval(preferences)
        self._preview.set_decode_threads(preferences.decode_threads)
        self._preview.set_handles_enabled(preferences.preview_handles)
        self._preview.set_camera_handles(preferences.camera_handles)
        self._preview.set_scene_quality(preferences.scene_quality)
        self._preview.set_backdrop(
            fill_backdrop(preferences.preview_fill), preferences.preview_margin
        )
        self._preview.set_keyframe_drag(preferences.keyframe_drag)
        self._preview.set_snap(preferences.preview_snap, preferences.snap_distance)
        if native.enabled() != preferences.native_modules:
            native.set_enabled(preferences.native_modules)
            # 汎用プラグインも同じ設定で入り切りする 切ったときに覚えている
            # モジュールを捨てないと、切ったあとも同じ表が返り続ける
            plugin.forget()
            # 読む・読まないで絵が変わる 先読みした絵は全部使えない
            self._preview.refresh_all()
        if plugin.scan_all() != preferences.all_aviutl_plugins:
            # 探す範囲が変わると、見つかるモジュールが変わって絵が変わる
            plugin.set_scan_all(preferences.all_aviutl_plugins)
            self._preview.refresh_all()
        builtin = (preferences.aviutl2_folder, preferences.aviutl2_builtin_scripts)
        if builtin_script_setting() != builtin:
            set_builtin_script_setting(builtin[0], enabled=builtin[1])
            self._rescan_builtin_scripts()
            # 本体のシーンチェンジを走らせるか真ん中で入れ替えるかで絵が変わる
            self._preview.refresh_all()
        if user_shader_setting() != preferences.aviutl_user_pixelshader:
            set_user_shader_setting(preferences.aviutl_user_pixelshader)
            # シェーダを走らせるか飛ばすかで絵が変わる
            self._preview.refresh_all()
        if field_lua_allowed() != preferences.ai_field_lua:
            set_field_lua_allowed(preferences.ai_field_lua)
            # 許す設定は作品の止める値より上で効く AI が開いた作品の欄の Lua を走らせるか
            # 止めるかが替わり、絵が変わる
            self._preview.refresh_all()
        if _scope_of(self._path, previous) != _scope_of(self._path, preferences):
            # 外の AI が置いたモデルの MTL と絵を読む範囲が変わった 描いてある絵は前の範囲の物
            # なので描き直す（#654 の CodeRabbit）
            self._preview.refresh_all()
        self._request_all_proxies()
        self._apply_auto_quality()
        self._apply_autosave_timer(preferences)
        if state_root_for(preferences) != state_root_for(previous):
            self._move_recovery(state_root_for(preferences))
        if approved_trim:
            # 世代数で詰める控えと容量の上限で片付ける物 消すのは設定画面の OK で見せて
            # 確かめた物そのもの 当てる時に計画を立て直すと、確かめた後に退避を移したなどで
            # 中身が変わり、見せていない物まで消える 見せた数と消える数をそろえる
            # 上限に収まりきらない分は、次の上書き保存のときの片付け（消した物を知らせる）に任せる
            failed: list[TrimItem] = []
            left: list[Path] = []
            done = discard_items(approved_trim, failed=failed, left=left)
            self._noted(left)
            note = _removal_note(tr("確かめた物を片付けた"), done, failed, left)
            if note:
                self.statusBar().showMessage(note, 15000)

    def _apply_scene_preferences(self, before: bool) -> None:
        """場面の解析の設定を当てる（#321） スレッドの数は次に調べる素材から効く

        切ったら走っている解析を止める 切っても裏で全フレーム読み続けるなら、切った意味が無い
        （AI が頼んで走っている物も止まる AI の道具は読んだ所までを返し、次に呼ばれたら
        頼み直す） 入れたら今の素材も調べる 読み込み直すまで効かないと、入れたのに
        AI が頼んだときに待たされる
        """
        self._analyzer.set_scene_threads(self._preferences.scene_threads)
        self._analyzer.set_separate_process(self._preferences.analysis_process)
        after = self._scenes_on_import()
        if before and not after:
            self._analyzer.cancel_scenes()
        elif after and not before:
            for media in self._document.project.media:
                self._analyzer.request_scenes(media, on_ready=self._on_analysis_ready)

    def _apply_screen_preferences(self, before: bool) -> None:
        """画面の中身（#324）の設定を当てる 枚数は次に調べる素材から効く

        読み込んだときに調べるのを切ったら、走っている物を止める（場面の解析と同じ 切っても
        裏で調べ続けるなら、切った意味が無い） 入れたら今の素材も調べる
        """
        self._screen.set_per_scene(self._preferences.screen_samples)
        self._screen.set_ocr(self._preferences.ocr_engine)
        after = self._screen_on_import()
        if before and not after:
            self._screen.cancel()
        elif after and not before:
            for media in self._document.project.media:
                self._request_screen_all(media)

    def _apply_autosave_timer(self, preferences: Preferences) -> None:
        """退避の間隔と入り切りをタイマーへ当てる 再起動を待たずに効かせる

        切ったらタイマーを止める 止めずに書き込みだけ飛ばすと、切ったのに 30 秒ごとに
        起き続ける 間隔を変えたら数え直す（``setInterval`` は動いているタイマーも数え直す）
        """
        self._autosave_timer.setInterval(preferences.autosave_seconds * 1000)
        if preferences.autosave:
            if not self._autosave_timer.isActive():
                self._autosave_timer.start()
        else:
            self._autosave_timer.stop()

    def _open_recovery(self, root: Path) -> RecoverySession:
        """この起動の退避を ``root`` に用意する 書けなければ既定の置き場へ戻して知らせる

        既定の置き場にも書けないときは、止めずに退避の無いまま続け、知らせる
        （:class:`~sashimono.core.io.recovery.UnavailableRecovery`） 止めると、既定の置き場の
        権限やドライブの具合だけで起動も設定の反映もできなくなる 退避のたびにも書けないと知らせる
        """
        default = default_state_root()
        if root != default:
            try:
                session = RecoverySession(root)
            except (OSError, RuntimeError) as exc:
                self._tell_state_fallback(root, default, exc)
            else:
                self._recovery_root = root
                # 書く置き場を覚える 設定を後で別の置き場へ変えても、次の起動はここも探す
                self._remember_root(root)
                return session
        self._recovery_root = default
        try:
            return RecoverySession(default)
        except (OSError, RuntimeError) as exc:
            self._state_fallback_message = tr(
                "退避の置き場 {place} にも書けないので、この起動では退避できません（{error}）"
                " こまめに保存してください",
                place=default,
                error=exc,
            )
            self.statusBar().showMessage(self._state_fallback_message, 30000)
            return UnavailableRecovery(str(exc))

    def _remember_root(self, root: Path) -> None:
        """退避を書く置き場を覚える 覚えられなければ、次の退避のときにもう 1 度覚える

        覚えられなくても退避は書ける 覚えるのは、置き場を変えた後に落ちた作業を
        次の起動で探すため
        """
        try:
            remember_root(root)
        except OSError:
            self._unremembered.add(root)
        else:
            self._unremembered.discard(root)

    def _tell_state_fallback(self, root: Path, used: Path, exc: BaseException) -> None:
        """選んだ置き場に書けず、``used``（多くは既定の置き場）へ戻したことを知らせる

        ステータスバーに長めに出す 窓で止めないのは、起動の途中や編集の途中に、本人が
        何もしていないのに窓が割り込むと何の話か分からないため 置き場の設定はそのまま残し、
        次の起動でまた選んだ置き場を試す（ドライブを挿し直せば戻る）
        """
        self._state_fallback_message = tr(
            "退避とバックアップの置き場 {place} に書けないので、{used} を使います（{error}）",
            place=root,
            used=used,
            error=exc,
        )
        self.statusBar().showMessage(self._state_fallback_message, 15000)

    def _move_recovery(self, root: Path) -> None:
        """この起動の退避を新しい置き場へ移る 前の置き場にあったこの起動の退避は、
        新しい方へ書けてから消す 前の置き場に前からある退避と控えには触らない

        先に消すと、新しい置き場へ書く前に落ちたときに何も残らない
        """
        previous, previous_root = self._recovery, self._recovery_root
        self._recovery = self._open_recovery(root)
        if self.is_modified:
            try:
                self._recovery.save(self._document.project, self._path)
            except OSError as exc:
                # 新しい方へ書けなければ、前の置き場の退避のまま続ける
                # 既定の置き場へ移す案もあるが採らない 前の置き場にはもう今の作業の退避があり、
                # 移すと退避が 3 つ目の場所に散る 前の置き場は退避を書いたときに覚えてあり
                # （:func:`remember_root`）、設定が新しい置き場のままでも次の起動の復元はここを
                # 探すので、この後に落ちても見失わない
                # 先に前のセッションへ戻してから閉じる 閉じるのが失敗して例外が上がると、
                # 閉じたセッションを指したまま残り、次の退避が書けない
                failed = self._recovery
                self._recovery, self._recovery_root = previous, previous_root
                with contextlib.suppress(OSError):
                    failed.close()
                self._tell_state_fallback(root, previous_root, exc)
                return
        try:
            previous.close()
        except OSError as exc:
            # 前の置き場（回線の切れたネットワークなど）の退避を消せなかった 錠は手放して
            # あるので、残った退避は次の起動で復元を勧められる 例外を上げると設定の反映が
            # 途中で止まり、後の片付けと知らせが走らない 黙らずに知らせる
            self.statusBar().showMessage(
                tr(
                    "前の置き場 {place} の退避を消せなかった（次の起動で復元を勧めます）: {error}",
                    place=previous_root,
                    error=exc,
                ),
                15000,
            )

    def _apply_auto_quality(self) -> None:
        """置いてある素材の大きさに合わせて、プレビューの画質を決める

        1 枚だけなら元の素材でも入る それでも大きさで決めるのは、重ねた時点で
        入らなくなるため 測った値は :mod:`sashimono.engine.cache.proxy` の表を見る

        当てるのは自動の値が前と変わったときだけ（#487） 編集・取り消し・関係の無い設定の
        保存でも呼ばれるので、毎回当てると本人が手で選んだ画質が戻る 4K を置いた・設定の
        分母を変えたときは値が変わるので、今までどおりその場で軽くなる
        """
        tallest = max(
            (
                stream.display_size[1]
                for media in self.view_project.media
                for stream in media.video_streams
            ),
            default=0,
        )
        divisor = self._preferences.quality_for(tallest)
        if divisor == self._auto_divisor:
            return
        self._auto_divisor = divisor
        self._transport.set_quality(divisor)

    def reset_layout(self) -> None:
        self.restoreState(self._default_layout, LAYOUT_VERSION)

    def _menu(self, title: str) -> QMenu:
        """メニューを 1 つ作る ``addMenu`` は None を返しうるので、ここで確定させる"""
        menu = self.menuBar().addMenu(tr(title))
        if menu is None:  # pragma: no cover - Qt が None を返すのは異常系のみ
            raise RuntimeError(f"メニューを作れない: {title}")
        # 訳す前の名前を持たせる ショートカットの名前は日本語の元の文で引く（:meth:`_add`）
        menu.setProperty(_MENU_SOURCE, title)
        return menu

    def _connect(self) -> None:
        self._timeline.commands_requested.connect(self.execute_all)
        self._timeline.commands_continued.connect(
            lambda commands, label: self.execute_all(commands, label, merge=True)
        )
        self._timeline.playhead_moved.connect(self._on_playhead_moved)
        self._timeline.ripple_landed.connect(self._on_ripple_landed)
        self._timeline.template_requested.connect(self.place_template_entry)
        self._timeline.preview_requested.connect(self._preview_command)
        self._timeline.note_list_requested.connect(self.show_notes)

        self._media_pool.import_requested.connect(self.import_media)
        self._media_pool.insert_requested.connect(self._insert_media_by_id)
        self._media_pool.transcribe_requested.connect(self._transcribe_media)
        self._media_pool.remove_requested.connect(self._remove_media)
        self._media_pool.defaults_clear_requested.connect(
            lambda media_id: self.clear_media_defaults(MediaId(media_id))
        )
        self._timeline.media_defaults_requested.connect(
            lambda clip_id: self.remember_media_defaults(ClipId(clip_id))
        )
        self._timeline.freeze_requested.connect(
            lambda clip_id: self.freeze_at_playhead(ClipId(clip_id))
        )
        self._media_pool.search_requested.connect(self.show_media_search)
        self._explorer.folders_changed.connect(self._on_explorer_folders)
        self._explorer.place_requested.connect(self._place_explorer_files)
        self._explorer.message.connect(lambda text: self.statusBar().showMessage(text, 5000))
        self._explorer.import_requested.connect(
            lambda paths: self.import_media(list(paths), pool_only=True)
        )
        self._explorer.favorites_changed.connect(
            lambda favorites: self._remember_preferences(
                replace(self._preferences, explorer_favorite_paths=tuple(favorites))
            )
        )
        self._explorer.location_changed.connect(self._on_explorer_location)
        self._explorer.view_mode_changed.connect(
            lambda mode: self._remember_preferences(replace(self._preferences, explorer_view=mode))
        )
        self._explorer.icon_size_changed.connect(
            lambda size: self._remember_preferences(
                replace(self._preferences, explorer_icon_size=size)
            )
        )
        self._timeline.status_message.connect(
            lambda message: self.statusBar().showMessage(message, 4000)
        )

        self._timeline.selection_changed.connect(self._on_selection_changed)
        self._timeline.duck_requested.connect(
            lambda clip_ids: self.duck_clips([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.loudness_requested.connect(
            lambda clip_ids: self.normalize_clips([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.emphasis_requested.connect(
            lambda clip_ids: self.emphasize_clips([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.speed_requested.connect(
            lambda clip_ids: self.change_speed([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.seams_requested.connect(
            lambda clip_ids: self.smooth_seams([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.color_requested.connect(
            lambda clip_ids: self.auto_color_clips([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.noise_requested.connect(
            lambda clip_ids: self.reduce_noise_clips([ClipId(str(c)) for c in clip_ids])
        )
        self._timeline.scene_open_requested.connect(
            lambda scene_id: self.open_scene(SceneId(scene_id))
        )
        self._scene_bar.scene_selected.connect(
            lambda scene_id: self.open_scene(SceneId(scene_id) if scene_id else None)
        )
        self._scene_bar.add_requested.connect(self._ask_new_scene)
        self._scene_bar.rename_requested.connect(self._ask_rename_scene)
        self._scene_bar.remove_requested.connect(self.remove_active_scene)
        self._scene_bar.place_requested.connect(self._ask_place_scene)
        self._inspector.commands_requested.connect(self.execute_all)
        # 文字の欄で続けて打った分は、直前の段へまとめる（1 文字ごとに段を積まない）
        self._inspector.commands_continued.connect(
            lambda commands, label: self.execute_all(commands, label, merge=True)
        )
        self._inspector.preview_requested.connect(self._preview_command)
        self._inspector.curve_selected.connect(self._show_curve)
        # ◆ や ◀ ▶ を押した値を、グラフエディタにも出す（開いていなければ開かない）
        self._inspector.param_focused.connect(self._graph.set_path)
        self._inspector.seek_requested.connect(self._seek)
        self._inspector.align_requested.connect(self._align_selected)
        # 設定パネルの素材の既定の入口（#556） 右クリックと同じ口を通す（取り消し 1 回で戻り、
        # ほかの作品にも効くかは設定に従う）
        self._inspector.media_defaults_requested.connect(
            lambda clip_id: self.remember_media_defaults(ClipId(clip_id))
        )
        self._inspector.media_defaults_cleared.connect(
            lambda media_id: self.clear_media_defaults(MediaId(media_id))
        )
        # 触ったのが部分フィルタなら、プレビューにその範囲の枠を出す
        self._inspector.effect_focused.connect(
            lambda effect_id: self._preview.set_region_effect(EffectId(effect_id))
        )
        self._graph.commands_requested.connect(self.execute_all)
        self._graph.seek_requested.connect(self._seek)

        self._subtitles.commands_requested.connect(self.execute_all)
        self._subtitles.seek_requested.connect(self._seek)
        self._subtitles.status_message.connect(
            lambda message: self.statusBar().showMessage(message, 5000)
        )
        self._subtitles.look_used.connect(self._remember_subtitle_look)

        self._chat.status_message.connect(
            lambda message: self.statusBar().showMessage(message, 5000)
        )
        self._chat.apply_preferences(self._preferences)
        self._chat.choices_changed.connect(
            lambda model, effort: self._remember_preferences(
                replace(self._preferences, ai_model=model, ai_effort=effort)
            )
        )
        self._chat.send_allowed.connect(self._remember_send_allowed)
        self._chat.external_client_remembered.connect(self._remember_external_client)
        # 外の AI と繋がっている間だけ出る（#561） パネルを畳んでいても見えるよう状態の表示に置く
        self.statusBar().addPermanentWidget(self._chat.external_indicator)
        # HTTP の API（#507）を受け付けている間の表示 外の AI の接続中の隣に置く
        self.statusBar().addPermanentWidget(self._chat.http_indicator)

        self._transport.play_toggled.connect(self._playback.toggle)
        self._transport.step_requested.connect(
            lambda delta: self._seek(self._timeline.playhead + delta)
        )
        self._transport.jump_requested.connect(self._seek)
        self._transport.quality_changed.connect(self._preview.set_quality)

        self._playback.frame_changed.connect(self._on_playback_frame)
        self._playback.state_changed.connect(self._transport.set_playing)
        # 作品を鳴らし始めたらエクスプローラーの下見を止める ボタンもショートカットも
        # ここを通る 止めないと下見と作品の 2 つの音が重なる
        self._playback.state_changed.connect(
            lambda playing: self._explorer.preview.stop() if playing else None
        )
        # 再生中は先読みを止める 同じ GPU を奪い合うと、いま出すべきコマが遅れる
        self._playback.state_changed.connect(self._preview.set_playing)
        # 先読みを止めたら伝える 黙って効かない状態にしない
        self._preview.prefetch_stopped.connect(
            lambda message: self.statusBar().showMessage(message, 5000)
        )
        self._playback.failed.connect(lambda message: self.statusBar().showMessage(message, 5000))
        # プレビューで直接動かす 選択はタイムラインと 1 つにそろえる
        self._preview.clip_picked.connect(lambda clip_id: self._timeline.select(ClipId(clip_id)))
        self._preview.commands_requested.connect(self.execute_all)
        self._preview.preview_requested.connect(self._preview_commands)

    # --- コマンドの実行 ---

    def execute(self, command: Command) -> bool:
        """コマンドを 1 つ実行して、画面を更新する

        失敗しても落とさず、状況をステータスバーへ出す 編集操作は思いどおりに
        いかないことが普通にあり、そのたびにダイアログが出ると邪魔になる

        断られたときは偽を返す :meth:`execute_all` と同じで、成功した前提で
        続きを進めると、入っていない素材を参照したり「置いた」と出したりする
        """
        try:
            self._document.execute(self._in_active_scene(command), by=Author.PERSON)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
            return False
        self._on_project_changed()
        return True

    def execute_all(self, commands: list[Command], label: str, *, merge: bool = False) -> bool:
        """複数のコマンドを 1 回の Undo で戻せるようにまとめて実行する

        ``merge`` が真なら、直前の同じ操作の段へまとめる（:meth:`Document.checkpoint`）
        断られてまとめて戻したときは偽を返す 呼び出し側が成功した前提で続きを
        進めると、戻した素材の解析を頼んだり、置けていないのに「置いた」と出したりする
        """
        if not commands:
            return True
        # 編集を当てると再生は止まる（:meth:`PlaybackController.set_project`）
        # 削除して詰めた頭から鳴らし直すか（:meth:`_on_ripple_landed`）を決めるため、
        # 止まる前に覚える
        self._playing_before_edit = self._playback.is_playing
        try:
            with self._document.checkpoint(label, merge=merge, by=Author.PERSON):
                for command in commands:
                    self._document.execute(self._in_active_scene(command))
        except (ValueError, KeyError) as exc:
            # 断りの文は core が日本語で持つ 訳す印の付いた物だけ今の言語になり、残りは日本語で出る
            self.statusBar().showMessage(tr_error(exc), 4000)
            self._on_project_changed()
            return False
        self._on_project_changed()
        return True

    def _in_active_scene(self, command: Command) -> Command:
        """開いているシーンの中で実行するよう包む メインなら包まない

        画面のパネルも AI も、見ているタイムライン（:attr:`view_project`）を相手に
        コマンドを作る 包み忘れると、シーンを開いて足したクリップがメインに入る
        """
        if self._active_scene is None or isinstance(command, InScene):
            return command
        return InScene(self._active_scene, command)

    @property
    def view_project(self) -> Project:
        """いま編集しているタイムラインを ``timeline`` に差し込んだプロジェクト

        タイムライン・プレビュー・設定パネルはこれを見る 保存と書き出しは
        いつもメイン（:attr:`document` のプロジェクト）
        """
        project = self._document.project
        if self._active_scene is None:
            return project
        scene = project.find_scene(self._active_scene)
        return project if scene is None else replace(project, timeline=scene.timeline)

    @property
    def active_scene(self) -> SceneId | None:
        return self._active_scene

    def open_scene(self, scene_id: SceneId | None) -> None:
        """編集するシーンを切り替える ``None`` ならメイン"""
        if scene_id is not None and self._document.project.find_scene(scene_id) is None:
            self.statusBar().showMessage(tr("そのシーンは見つかりません"), 4000)
            return
        if scene_id == self._active_scene:
            return
        self._playback.stop()
        self._active_scene = scene_id
        # 選んでいたクリップは別のタイムラインのもの 残すと、開いた先で
        # 「見つからない」になる
        self._timeline.select(None)
        self._on_project_changed()
        self._seek(0)

    def create_scene(self, name: str) -> SceneId | None:
        """空のシーンを作って開く"""
        name = name.strip()
        if not name:
            return None
        scene = new_scene(self._document.project, name)
        try:
            self._document.execute(AddScene(scene), by=Author.PERSON)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
            return None
        self._on_project_changed()
        self.open_scene(scene.id)
        return scene.id

    def rename_active_scene(self, name: str) -> None:
        if self._active_scene is not None:
            self.execute(RenameScene(self._active_scene, name))

    def remove_active_scene(self) -> None:
        """開いているシーンを消してメインへ戻る どこかに置かれていれば断られる"""
        target = self._active_scene
        if target is None:
            self.statusBar().showMessage(tr("メインは消せません"), 4000)
            return
        try:
            self._document.execute(RemoveScene(target), by=Author.PERSON)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 5000)
            return
        self._active_scene = None
        self._on_project_changed()

    def place_scene(self, scene_id: SceneId) -> None:
        """シーンを、いま編集しているタイムラインの再生ヘッドの位置へ置く"""
        try:
            commands = insert_scene(self.view_project, scene_id, at_frame=self._timeline.playhead)
        except KeyError as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
            return
        scene = self._document.project.require_scene(scene_id)
        self.execute_all(commands, fill_later("シーンを置く: {name}", name=scene.name))

    def _ask_new_scene(self) -> None:
        count = len(self._document.project.scenes) + 1
        name, accepted = QInputDialog.getText(
            self, tr("新しいシーン"), tr("シーンの名前"), text=tr("シーン {count}", count=count)
        )
        if accepted:
            self.create_scene(name)

    def _ask_rename_scene(self) -> None:
        if self._active_scene is None:
            self.statusBar().showMessage(tr("メインの名前は変えられません"), 4000)
            return
        scene = self._document.project.require_scene(self._active_scene)
        name, accepted = QInputDialog.getText(
            self, tr("シーンの名前"), tr("新しい名前"), text=scene.name
        )
        if accepted:
            self.rename_active_scene(name)

    def _ask_place_scene(self) -> None:
        # 開いているシーン自身は置けない（入れ子が自分へ戻る） 選択肢から外す
        choices = [s for s in self._document.project.scenes if s.id != self._active_scene]
        if not choices:
            self.statusBar().showMessage(
                tr("置けるシーンがありません（先にシーンを作ってください）"), 5000
            )
            return
        # 同じ名前のシーンがあると、名前から引き直したときに先頭のものを選んでしまう
        # 番号を付けて、選んだ行の位置でシーンを決める
        names = [f"{index}. {scene.name}" for index, scene in enumerate(choices, start=1)]
        name, accepted = QInputDialog.getItem(
            self, tr("シーンを置く"), tr("置くシーン"), names, 0, False
        )
        if accepted and name in names:
            self.place_scene(choices[names.index(name)].id)

    def undo(self) -> None:
        """〔元に戻す〕 AI の undo も同じここを通る（#333） 画面を合わせる所を 1 か所にする"""
        self._document.undo()
        self._on_project_changed()

    def redo(self) -> None:
        """〔やり直す〕 AI の redo も同じここを通る（#333）"""
        self._document.redo()
        self._on_project_changed()

    def _on_document_moved(self, project: Project) -> None:
        """文書の作品が替わった 画面を通らない道で替わったら、次の出来事の回で画面を追い付かせる

        段を断ると :meth:`Document.checkpoint` が始めの作品へ戻すが、戻すのは文書だけで画面は
        知らない 画面の口で当てた編集を段ごと戻すと、プレビュー・タイムライン・欄の Lua を
        止める値（:attr:`Project.field_lua_held`）が戻す前のまま残る（PR #649 の 41 回目の
        レビュー） 画面の道は当てた後に自分で :meth:`_on_project_changed` を呼ぶので、その場では
        呼ばずに後へ回し、追い付いていない時だけ呼ぶ その場で呼ぶと、命令を 1 つ当てる度に
        画面を作り直す
        """
        del project
        if self._catch_up_queued:
            return
        self._catch_up_queued = True
        QTimer.singleShot(0, self, self._catch_up_with_document)

    def _catch_up_with_document(self) -> None:
        self._catch_up_queued = False
        if self._document.project is not self._shown_root:
            self._on_project_changed()

    def _keep_before_replace(self) -> None:
        """段の中で作品を差し替える前に、段の始めの作品と場所と保存の印を覚える

        段を断ると :meth:`Document.checkpoint` は作品だけを段の始めへ戻す 場所を覚えないと、
        戻した作品に差し替えた作品の場所が残り、上書き保存が差し替えた作品のファイルへ前の
        作品を書く 同じ段で 2 度差し替えても、戻るのは段の始めなので初めの 1 回だけ覚える
        """
        document = self._document
        if not document.in_checkpoint:
            return
        kept = self._before_replace
        if kept is not None and kept[0] == document.checkpoint_serial:
            return
        self._before_replace = (
            document.checkpoint_serial,
            document.checkpoint_before,
            self._path,
            self._saved,
        )

    def _restore_before_replace(self, root: Project) -> None:
        """段を断って差し替える前の作品へ戻ったら、場所と保存の印と錠も戻す"""
        kept = self._before_replace
        if kept is None:
            return
        _, start, path, saved = kept
        if root is not start:
            if not self._document.in_checkpoint:
                # 段を閉じた（差し替えたまま終えた） もう戻らない
                self._before_replace = None
            return
        self._before_replace = None
        self._path = path
        self._saved = saved
        # 退避の印は戻さない 段の間に差し替え先の下書きを退避していると、印を戻すと次のタイマーが
        # 「変わっていない」として書かず、取り消した下書きが落ちた後の復元に残る 外せば次の
        # タイマーが戻した作品で書き直す（変更が無ければ退避を消す PR #649 の 44 回目のレビュー）
        self._autosaved = None
        if path is None:
            self._release_lock()
        elif not self._claim(path, ask=False):
            # 尋ねない 戻すのは前に自分が開いていた作品で、窓を出すと戻す途中で止まる
            # 戻す間に別の窓が開いた 場所だけ戻すと、錠は差し替えた作品の物のまま、上書き保存は
            # 別の窓が開いている作品のファイルへ書く 錠を放して名前の無い作品にし、保存先は
            # 人に選ばせる（PR #649 の 42 回目のレビュー）
            self._release_lock()
            self._path = None
            self._saved = None
            # 退避した印も外す 残すと、戻した作品は編集するまで自動の退避に書かれない
            # （PR #649 の 43 回目のレビュー）
            self._autosaved = None
            self.statusBar().showMessage(
                tr(
                    "{name} は別の Sashimono の窓で開いているので、戻した作品の保存先を外しました"
                    " 保存するときは〔名前を付けて保存…〕で場所を選んでください",
                    name=path.name,
                ),
                8000,
            )

    def _on_project_changed(self) -> None:
        root = self._document.project
        self._restore_before_replace(root)
        if self._active_scene is not None and root.find_scene(self._active_scene) is None:
            # 取り消しでシーンが消えたら、メインへ戻る
            self._active_scene = None
        project = self.view_project
        self._scene_bar.set_project(root, self._active_scene)
        self._timeline.set_open_scene(self._active_scene)
        self._timeline.set_project(project)
        if self._note_list is not None:
            self._note_list.set_project(project)
        self._media_pool.set_project(root)
        self._inspector.set_project(project)
        self._graph.set_project(project)
        self._subtitles.set_project(project)
        self._preview.set_project(project)
        if root.field_lua_held != self._shown_held:
            # 止める値はクリップの差分に出ないので、同じ中身の作品へ替えると控えのコマが
            # 前の値で描いたまま残る（人が開き直した・AI が開き直した・取り消しで戻した）
            self._shown_held = root.field_lua_held
            self._preview.refresh_all()
        self._playback.set_project(project)
        self._transport.set_rate(project.rate)
        self._transport.set_duration(project.duration)
        self._retime_playhead(project.rate)
        # 素材が増えたら画質を見直す 4K を 1 本置いた時点で重くなるので、
        # 置いたあとに自分で下げてもらうのでは遅い
        self._apply_auto_quality()
        self._reanalyze_returned(root)
        self._reload_moved_media(root)
        self._update_history_actions()
        self._update_title()
        self.project_changed.emit(project)

    def _reanalyze_returned(self, root: Project) -> None:
        """素材一覧から外して解析を捨てた素材が、取り消し・やり直しで戻ってきたら頼み直す

        外したときに波形・サムネイル・控えを捨てる（:meth:`_remove_media`） 取り消して素材が
        戻っても誰も頼み直さないと、クリップの名前は出るのにサムネイルと波形がいつまでも
        出なかった 頼むのは捨てた素材だけにする 全部の素材を毎回頼むと、開けずに失敗した
        素材の解析を、編集するたびに走らせ直すことになる
        """
        if not self._forgotten:
            return
        for media in root.media:
            if media.id in self._forgotten:
                self._forgotten.discard(media.id)
                self._request_analysis(media)
                self._request_proxy(media)

    def _retime_playhead(self, rate: FrameRate) -> None:
        """フレームレートが変わったら、再生ヘッドを同じ時刻（秒）のまま数え直す

        最初の動画に合わせたとき（とその取り消し）に起きる 数のまま残すと、30fps の
        1 秒（フレーム 30）にあった再生ヘッドが 60fps では 0.5 秒を指し、表示の時刻も
        再生を始める位置も変わる 長さで丸めない（:meth:`_seek` と違う） 合わせるのは
        空のプロジェクトなので、丸めると置く前に先頭へ飛ぶ
        """
        before, self._playhead_rate = self._playhead_rate, rate
        if before == rate:
            return
        frame = retime_frame(self._timeline.playhead, before, rate)
        self._timeline.set_playhead(frame)
        self._show_frame(frame)
        self._playback.set_frame(frame)

    def _update_history_actions(self) -> None:
        self._undo_action.setEnabled(self._document.can_undo)
        self._redo_action.setEnabled(self._document.can_redo)
        # 段の名前は日本語のまま持つ（AI へ送る履歴と同じ値） 出す所でだけ今の言語にする
        undo_label = self._document.undo_label
        self._undo_action.setText(
            tr("元に戻す: {label}", label=tr_filled(undo_label)) if undo_label else tr("元に戻す")
        )
        redo_label = self._document.redo_label
        self._redo_action.setText(
            tr("やり直す: {label}", label=tr_filled(redo_label)) if redo_label else tr("やり直す")
        )

    @property
    def is_modified(self) -> bool:
        """同一性で比べる 中身の等しさで比べると、履歴 1 段ごとにツリー全体を
        比較することになり、大きなプロジェクトでタイトルの更新が重くなる
        """
        return self._document.project is not self._saved

    def _toggle_track(self, attribute: str) -> None:
        if not self._timeline.toggle_selected_track(attribute):
            self.statusBar().showMessage(
                tr("先にクリップを選んでください（そのトラックが対象）"), 4000
            )

    def _update_title(self) -> None:
        name = self._path.name if self._path is not None else self._document.project.name
        mark = " *" if self.is_modified else ""
        self.setWindowTitle(f"{name}{mark} — Sashimono Edit")

    # --- 素材 ---

    def _import_dialog(self) -> None:
        from sashimono.ui.media_pool import MEDIA_FILTER

        names, _ = QFileDialog.getOpenFileNames(self, tr("素材を読み込む"), "", tr(MEDIA_FILTER))
        if names:
            self.import_media([Path(name) for name in names])

    def import_media(
        self, paths: list[Path], *, at: DropSpot | None = None, pool_only: bool = False
    ) -> None:
        """素材を読み込んでタイムラインへ置く 調べるのは裏のスレッドで、待たずに返る

        複数選ばれた場合もまとめて 1 回の Undo で戻せるようにする
        10 本読み込んで 10 回取り消す、という操作は誰も望まない
        置くのは全部を調べ終えてから 1 回の操作で行う（:meth:`_apply_import`）
        読み込みの最中にもう一度頼まれたら、前の分が終わってから順に調べる
        ダイアログ・一覧のボタン・一覧やタイムラインへの落とし込みは、どれもここへ来る
        ``at`` はタイムラインへ落とされた位置 無ければ末尾へ並べる 落とされた位置は、
        そのとき開いているシーンの位置として覚える（:meth:`_apply_import`）
        ``pool_only`` は素材一覧へ入れるだけで置かない（エクスプローラーの〔素材一覧へ読み込む〕）
        """
        if not paths:
            return
        target = (
            _DropTarget(at, self._active_scene, self._document.project.rate)
            if at is not None
            else None
        )
        if self._import is not None:
            self._import_queue.append((list(paths), target, pool_only))
            self._show_import_progress()
            return
        self._start_import(list(paths), target, pool_only)

    @property
    def importing(self) -> bool:
        """素材を調べている最中か、調べるのを待っている読み込みがある"""
        return self._import is not None or bool(self._import_queue)

    def cancel_import(self) -> None:
        """読み込みを取り消す 待っている分も捨て、何も置かない

        調べ終えた分だけ置く形にしないのは、取り消したのに一部が入ると、
        どこまで入ったのかを一覧で確かめ直すことになるため
        """
        if self._drop_imports():
            self.statusBar().showMessage(tr("素材の読み込みを取り消した"), 4000)

    def _drop_imports(self) -> bool:
        """走っている読み込みと待っている読み込みを捨てる 捨てた物があれば真

        調べている最中の 1 本は止まらないが、ここで外すので終わっても置きに来ない
        （置くのは :meth:`_poll_import` が ``self._import`` を見たときだけ）
        """
        batch = self._import
        if batch is None and not self._import_queue:
            return False
        self._import = None
        self._import_queue.clear()
        if batch is not None:
            batch.cancel()
        self._import_timer.stop()
        self._import_indicator.hide()
        return True

    def _leave_project(self, previous: Project) -> None:
        """プロジェクトを差し替えた（新規・開く・復元）ときに、前のプロジェクトの裏の仕事を片付ける

        読み込みは始めたときのプロジェクトへ置く約束 捨てずに置くと、調べ終わった
        素材が差し替えた先のプロジェクトに入り、その取り消しの履歴にまで載る
        控えと解析も、前のプロジェクトにしか無い素材の分は外す 残すと、新しい
        プロジェクトのステータスバーに、前の素材の本数と失敗が出続ける
        """
        if self._path is not None:
            # 前の作品の場所を覚える（:meth:`remembered_names`） 開き直すと作品の場所は変わるが、
            # AI との会話や記録には前の場所が残る
            self._left_paths.add(str(self._path))
        if self._drop_imports():
            self.statusBar().showMessage(
                tr("プロジェクトを切り替えたので、素材の読み込みを取り消した"), 5000
            )
        if self._media_search is not None:
            # 探す窓は閉じても使い回す 前の作品の答えを捨てないと、新しい作品の画面に前の
            # 作品の行が残って選べる 捨てるのは差し替えのときだけで、編集のたびの
            # _on_project_changed では捨てない（字幕を直すたびに一覧が消えると探し直しになる
            # 行き先は選んだときの作品で決めるので、編集の後に選んでも外れない）
            self._media_search.forget()
        kept = {media.id for media in self._document.project.media}
        for media in previous.media:
            if media.id not in kept:
                self._analyzer.forget(media.id)
                self._screen.forget(media.id)
                self._proxies.forget(media.id)
        # 前のプロジェクトで外した素材の覚えは捨てる 差し替えると取り消しの履歴も消え、
        # 戻ってくることは無い 新しいプロジェクトの素材は、開く所で全部頼んでいる
        self._forgotten.clear()
        # タイムラインがクリップごとに貯めた描き方は前のプロジェクトのクリップを強く持つ
        # 捨てないと、新しいクリップで上限まで埋まるまで前のプロジェクトが解放されない
        self._timeline.forget_drawing()
        # 前のプロジェクトで出していた進み具合の続きとして「終わった」と出さない
        self._background_shown = False
        self._background_indicator.hide()

    def wait_for_imports(self, timeout: float = 30.0) -> bool:
        """読み込みが置き終わるまで待つ 間に合えば真

        写真を撮る道具と試験のためのもの 画面の操作からは呼ばない（呼ぶと、
        裏へ移した意味が無くなり、また調べ終わるまで画面が固まる）
        """
        deadline = time.monotonic() + timeout
        while self.importing:
            if time.monotonic() > deadline:
                return False
            QApplication.processEvents()
            # タイマーを待たずに見に行く 試験の中ではタイマーが回るとは限らない
            self._poll_import()
            time.sleep(0.005)
        return True

    def _start_import(
        self, paths: list[Path], at: _DropTarget | None = None, pool_only: bool = False
    ) -> None:
        # probe_media はこのモジュールの名前から引く 試験がここを差し替えて、
        # 開けない素材や断られる読み込みを作る
        # 読み込み直しでは必ず開き直す 覚えた結果は再生中のデコーダの作り直しのための物
        for path in paths:
            forget_probe(path)
        self._import = ProbeBatch(paths, self._import_probe())
        if at is not None:
            self._import_spots[self._import] = at
        if pool_only:
            self._pool_only.add(self._import)
        self._show_import_progress()
        self._import_timer.start()

    def _import_probe(self) -> Callable[[Path], MediaItem]:
        """読み込みで素材を調べる関数 本人の置き場に覚えた既定（#524）と分類の音量（#555）も写す

        設定はここ（画面のスレッド）で読む 調べる関数は裏のスレッドで動くので、そこで
        設定を読むと、読み込みの途中で設定を変えたときに素材ごとに扱いが割れる
        """
        memory = self._media_memory if self._preferences.media_defaults_global else None
        folders = self._preferences.explorer_folders
        volumes = self._preferences.explorer_place_volumes

        def probe(path: Path) -> MediaItem:
            # probe_media はこのモジュールの名前から呼ぶたびに引く 試験が差し替えるため
            item = probe_media(path)
            if memory is not None:
                item = with_remembered(item, memory)
            if item.defaults is not None or not volumes:
                # その素材だけに覚えた既定（#524）が勝つ 分類の音量は「まだ決めていない物」の
                # 初めの値で、本人が 1 本ずつ決めた音量を分類でまとめて上書きしない
                return item
            # 登録したフォルダの分類の置くときの音量（#555） 場所だけで決める（中身は読まない）
            placed = volume_defaults(item, place_volume_of(folders, volumes, item.path))
            return item if placed is None else replace(item, defaults=placed)

        return probe

    def remember_media_defaults(self, clip_id: ClipId) -> None:
        """クリップの置き方を素材の既定にする（#524 右クリックの〔この設定を素材の既定にする〕）

        作品の素材に覚え（取り消せる）、設定が入っていれば本人の置き場にも覚える
        本人の置き場は取り消しで戻らない 作品の外の物で、取り消しの段に載らないため
        消すのは素材一覧の〔素材の既定を消す〕 設定パネルの入口（#556）もここを通る
        """
        try:
            media_id, defaults = defaults_from_clip(self.view_project, clip_id)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
            return
        if not self.execute(SetMediaDefaults(media_id, defaults)):
            return
        media = self._document.project.require_media(media_id)
        note = self._remember_outside(media, defaults)
        self.statusBar().showMessage(
            tr("{name} の置き方を素材の既定にした{note}", name=media.name, note=note), 6000
        )

    def clear_media_defaults(self, media_id: MediaId) -> None:
        """素材の既定を消す（#524 素材一覧の右クリック） 設定が入っていれば本人の置き場からも"""
        media = self._document.project.find_media(media_id)
        if media is None:
            return
        if media.defaults is not None and not self.execute(SetMediaDefaults(media_id, None)):
            return
        note = self._remember_outside(media, None)
        self.statusBar().showMessage(
            tr("{name} の既定を消した{note}", name=media.name, note=note), 6000
        )

    def _remember_outside(self, media: MediaItem, defaults: MediaDefaults | None) -> str:
        """本人の置き場（作品の外）に既定を覚えるか忘れる ステータスバーに添える文を返す

        書けなくても作品の中の既定は覚えたまま 止めずに、ほかの作品では効かないことを知らせる
        """
        if not self._preferences.media_defaults_global:
            return ""
        key = fingerprint(media.path)
        if key is None:
            return tr("（素材のファイルを読めないので、ほかの作品には覚えていない）")
        try:
            self._media_memory.remember(key, media.name, defaults)
        except OSError as exc:
            return tr("（ほかの作品の分は覚えられなかった: {error}）", error=exc)
        return (
            tr("（ほかの作品でも使う）")
            if defaults is not None
            else tr("（ほかの作品の分も消した）")
        )

    def _show_import_progress(self) -> None:
        batch = self._import
        if batch is None:
            self._import_indicator.hide()
            return
        done = batch.progress()
        self._import_indicator.show_progress(
            describe_import(done, batch.total, len(self._import_queue)),
            done / batch.total if batch.total else 1.0,
            tooltip="\n".join(str(path) for path in batch.paths),
        )

    def _poll_import(self) -> None:
        batch = self._import
        if batch is None:
            self._import_timer.stop()
            self._import_indicator.hide()
            return
        if not batch.finished:
            self._show_import_progress()
            return
        # 置く前に外す 置く途中で例外が出ても、同じ読み込みを 30ms ごとに
        # 置き直そうとし続けない
        self._import = None
        try:
            self._apply_import(batch)
        finally:
            if self._import_queue:
                self._start_import(*self._import_queue.pop(0))
            else:
                self._import_timer.stop()
                self._import_indicator.hide()

    def _apply_import(self, batch: ProbeBatch) -> None:
        """調べ終えた素材を 1 回の操作で置く

        置く位置は調べ終えた時点のタイムラインから決める 調べている間に
        編集していても、その後ろへ並ぶ タイムラインへ落とされた読み込みは、
        落とされた位置から順に並べる（:meth:`_place_dropped`）
        落とされた読み込みは、落としたときに開いていたシーンへ置く 調べている間に
        別のシーンへ切り替えても、切り替えた先へは入れない そのシーンが消えていたら
        素材を一覧へ入れるだけにする
        """
        commands: list[Command] = []
        failures: list[str] = []
        loaded: list[MediaItem] = []
        target = self._import_spots.pop(batch, None)
        spot = target.spot if target is not None else None
        scene = target.scene if target is not None else self._active_scene
        outcomes = batch.results()
        # 素材一覧へ入れるだけなら作品の大きさとレートを合わせない 合わせるのは別の取り消しの
        # 段なので、読み込みを取り消しても作品の設定だけが変わったまま残る
        if self._scene_project(scene) is not None and batch not in self._pool_only:
            self._match_project_to([item for item in outcomes if isinstance(item, MediaItem)])
        if spot is not None and target is not None:
            now = self._document.project.rate
            spot = replace(spot, frame=retime_frame(spot.frame, target.rate, now))
        found = self._scene_project(scene)
        lost = found is None
        pool_only = batch in self._pool_only
        if found is None or pool_only:
            # 素材一覧はメインの物 シーンを開いていても、入れるだけならメインへ入れる
            project, spot, scene = self._document.project, None, None
        else:
            project = found

        for outcome in outcomes:
            if isinstance(outcome, ProbeError):
                failures.append(str(outcome))
                continue
            placed = (
                [AddMedia(outcome)]
                if lost or pool_only
                else self._place_dropped(project, outcome, spot)
            )
            if spot is not None:
                spot = spot.after(placed)
            for command in placed:
                project = command.apply(project)
            commands.extend(placed)
            loaded.append(outcome)

        if commands and not self._execute_in_scene(
            commands, fill_later("素材を読み込み: {total} 件", total=batch.total), scene
        ):
            # 断られるとまとめて戻る 一覧に無い素材の解析と控えを頼まないために、
            # 頼むのは通ってからにする 理由は execute_all が出しているので上書きしない
            return
        # 解析と控えは、取り消しても止められない裏の処理 入ったことを確かめてから頼む
        for media in loaded:
            self._request_analysis(media)
            self._request_proxy(media)
        small = None if lost or pool_only else self._small_hint(commands)
        if small is not None:
            # 1 つの知らせにまとめる 続けて出すと、件数か失敗の訳が合わせ方を上書きする
            # 失敗の訳は後ろへ置く パスと理由が長く、前に置くと合わせ方が画面の外へ押し出される
            self._show_small(
                f"{small} {failures[0]}"
                if failures
                else tr("{count} 件を読み込んだ {note}", count=batch.total, note=small)
            )
        elif failures:
            self.statusBar().showMessage(failures[0], 5000)
        elif pool_only and commands:
            self.statusBar().showMessage(
                tr("{count} 件を素材一覧へ読み込んだ", count=batch.total), 3000
            )
        elif lost and commands:
            self.statusBar().showMessage(
                tr("落とした先のシーンが無くなったので、素材を一覧へ入れるだけにした"), 5000
            )
        elif commands:
            self.statusBar().showMessage(tr("{count} 件を読み込んだ", count=batch.total), 3000)
        self._notice_hdr(loaded)

    def _notice_hdr(self, loaded: list[MediaItem]) -> None:
        """HDR や広い色域の素材を読み込んだら、SDR として扱うことを 1 度だけ知らせる

        まとめて読み込んだ分は 1 つの窓にまとめる 1 本ずつ出すと、10 本読み込んだときに
        10 回閉じることになる 知らせた素材は窓を閉じるまで覚え、読み込み直しでは出さない
        設定で切ってあれば窓は出さない（素材一覧の行の印は出る）
        """
        found = [
            item for item in hdr_notice.outside_sdr(loaded) if item.path not in self._hdr_noticed
        ]
        # 切ってある間は覚えない 覚えると、同じ窓のまま設定を入れ直して読み込み直しても、
        # 1 度も知らせていない素材なのに知らせが出ない
        if not found or not self._preferences.hdr_notice:
            return
        self._hdr_noticed.update(item.path for item in found)
        if not hdr_notice.ask_hdr_notice(self, found):
            self._remember_preferences(replace(self._preferences, hdr_notice=False))

    def add_text(self) -> None:
        """再生ヘッドの位置にテキストを置く"""
        self._insert_generated(TEXT.create(), tr_later("テキストを追加"))

    def add_shape(self) -> None:
        self._insert_generated(SHAPE.create(), tr_later("図形を追加"))

    def add_transition(self) -> None:
        """再生ヘッドの位置に場面切り替えを置く 下のトラックの切れ目に重ねて使う"""
        self._insert_generated(TRANSITION.create(), tr_later("場面切り替えを追加"))

    def add_filter(self) -> None:
        """再生ヘッドの位置に、下のトラックの絵全体へ掛かるフィルタを置く

        エフェクトは積まずに置く 何を掛けたいかは人によるので、選んだ後に設定パネルで足す
        """
        self._place_generated(
            insert_filter(self.view_project, at_frame=self._timeline.playhead),
            tr_later("フィルタを追加"),
        )

    def _insert_generated(self, source: GeneratedSource, label: str) -> None:
        self._place_generated(
            insert_generated(self.view_project, source, at_frame=self._timeline.playhead), label
        )

    def _place_generated(self, commands: list[Command], label: str) -> None:
        if not self.execute_all(commands, label):
            # 断られたら選ばない 選ぶと再生ヘッドの位置に元からあったクリップが
            # 選ばれ、設定パネルが開いて、追加できたように見える
            return
        # 置いたものをすぐ選ぶ 設定パネルが開いていないと、
        # 追加したのに何も起きていないように見える
        placed = self._last_added_clip(commands)
        if placed is not None:
            self._timeline.select(placed)

    def _last_added_clip(self, commands: list[Command]) -> ClipId | None:
        """置いた生成オブジェクトのクリップ

        置いた命令から取る 再生ヘッドの所を映像トラックから探すと、レイヤー（混合）に
        置いた物が見つからず、追加したのに設定パネルが開かない
        """
        timeline = self.view_project.timeline
        for command in reversed(commands):
            if isinstance(command, AddClip) and timeline.locate_clip(command.clip.id) is not None:
                return command.clip.id
        return None

    def show_subtitles(self) -> None:
        """字幕パネルを前へ出す"""
        self._subtitle_dock.show()
        self._subtitle_dock.raise_()

    def transcribe(self) -> None:
        """選択中の素材を起こす パネルを出してから始める

        起こしの実行環境は既定では入っていない 未導入なら、そのダイアログが
        導入のボタンを出す（:mod:`sashimono.asr.environment` を参照）
        """
        self.show_subtitles()
        # タイムラインで選んだクリップの素材を先に見る 字幕パネルは選んだクリップに付いて
        # いくので、選んでいればもう出ている メディア欄で選んだ素材は、クリップを選んで
        # いないときだけ使う（前はこちらを先に見て、別の素材を起こしていた）
        sound = self._selected_sound()
        if sound is not None:
            # 選びが変わらないまま、メディア欄の右クリックで別の素材を起こしていると、字幕
            # パネルはその素材のまま 選んだクリップへ合わせ直す（PR #231 の指摘）
            self._subtitles.follow_clip(*sound)
        else:
            selected = self._media_pool.selected_media_id()
            if selected is not None:
                self._subtitles.select_media(selected)
        self._subtitles.transcribe()

    def _selected_text_clip(self) -> Clip | None:
        """タイムラインで選んでいるテキストのクリップ 字幕の焼き込みの見た目のひな形にする"""
        primary = self._timeline.selected_clip
        located = self.view_project.timeline.locate_clip(primary) if primary else None
        if located is None:
            return None
        clip = located[1]
        return clip if clip.source is not None and clip.source.kind == "text" else None

    def _selected_sound(self) -> tuple[MediaId, int | None] | None:
        """タイムラインで選んだクリップの、音のある素材と鳴らす音声ストリーム"""
        primary = self._timeline.selected_clip
        project = self.view_project
        located = project.timeline.locate_clip(primary) if primary is not None else None
        if located is None or located[1].media_id is None:
            return None
        track, clip = located
        media = project.find_media(located[1].media_id)
        if media is None or not media.has_audio:
            return None
        # 映像のクリップ（音を鳴らさない）は、素材の 1 本目の音を初めに選んでおく
        stream = heard_stream(track, clip) if project.plays_sound(track, clip) else None
        return media.id, stream

    def _transcribe_media(self, media_id: str) -> None:
        """メディアプールの右クリックから起こす その素材を字幕パネルで選んでから始める"""
        self.show_subtitles()
        self._subtitles.select_media(MediaId(media_id))
        self._subtitles.transcribe()

    def _remove_media(self, media_id: str) -> None:
        """プールから外す タイムラインで使っていれば、理由がステータスバーに出て止まる

        外せたときだけ解析の結果（波形・サムネイル・走っている解析）も捨てる 残すと、
        もう使わない素材の波形をメモリに抱え続ける 外せなかったときは使い続けるので残す
        """
        target = MediaId(media_id)
        self.execute(RemoveMedia(target))
        if self._document.project.find_media(target) is None:
            self._forget_media((target,))

    def _forget_media(self, gone: Iterable[MediaId]) -> None:
        """素材一覧から外した素材の解析（波形・サムネイル・控え）を捨てる

        人の〔プールから外す〕と AI の remove_media（#349）が通る所 AI の側で捨て忘れると、
        もう使わない素材の波形をメモリに抱え続ける
        """
        for target in gone:
            self._analyzer.forget(target)
            self._screen.forget(target)
            self._proxies.forget(target)
            # 頼んだ印も消す 残すと、使い始めたときに作る設定で、作っている途中に外して
            # 取り消しで戻した素材の控えを、使い始めても二度と頼まない
            self._proxy_asked.discard(target)
            # 取り消しで戻ったときに頼み直す（:meth:`_reanalyze_returned`）
            self._forgotten.add(target)

    # --- タイムラインへの落とし込みと、素材一覧の表示 ---

    def _connect_drops(self) -> None:
        self._timeline.files_dropped.connect(self._on_files_dropped)
        self._timeline.media_dropped.connect(self._on_media_dropped)
        self._media_pool.set_thumbnail_source(self._pool_thumbnail)
        self._media_pool.set_view_mode(self._preferences.media_view)
        self._media_pool.view_mode_changed.connect(self._on_pool_view_changed)

    def _on_files_dropped(self, paths: list[Path], frame: int, track_id: str) -> None:
        """エクスプローラーからタイムラインへ落とされた 一覧への落とし込みと同じく裏で調べる

        プロジェクトを新しく作らなくても落とせる 起動した時点で空のプロジェクトが
        開いていて（:class:`Project` の既定）、トラックが無ければ置くときに作る
        """
        spot = DropSpot(frame, TrackId(track_id) if track_id else None)
        self.import_media(list(paths), at=spot)

    def _on_media_dropped(self, media_ids: list[str], frame: int, track_id: str) -> None:
        """素材一覧からタイムラインへ落とされた 落とした所へ置き、1 回の取り消しで戻す"""
        project = self.view_project
        media = [
            item for key in media_ids if (item := project.find_media(MediaId(key))) is not None
        ]
        if not media:
            return
        # 落とした位置は合わせる前のレートで数えてある 同じ時刻へ置くよう数え直す
        before = project.rate
        self._match_project_to(media)
        project = self.view_project
        commands = place_media(
            project,
            # 一覧の「配置」と同じく、古い作品の素材は映像の終わりを開き直して添える（#402）
            with_known_video_end(media, _probe_or_none),
            at_frame=retime_frame(frame, before, project.rate),
            track_id=TrackId(track_id) if track_id else None,
            split_audio=self._preferences.splits_media,
        )
        label = (
            fill_later("配置: {name}", name=media[0].name)
            if len(media) == 1
            else fill_later("配置: {count} 件", count=len(media))
        )
        if self.execute_all(commands, label):
            self._tell_small(commands)

    def _scene_project(self, scene: SceneId | None) -> Project | None:
        """そのシーン（``None`` ならメイン）のタイムラインを差し込んだプロジェクト

        :attr:`view_project` と違い、いま開いているシーンではなく指定のシーンを見る
        シーンが消えていれば ``None``
        """
        root = self._document.project
        if scene is None:
            return root
        found = root.find_scene(scene)
        return None if found is None else replace(root, timeline=found.timeline)

    def _execute_in_scene(self, commands: list[Command], label: str, scene: SceneId | None) -> bool:
        """:meth:`execute_all` と同じだが、開いているシーンではなく ``scene`` の中で実行する

        裏で調べ終えてから置く読み込みのためのもの 調べている間にシーンを切り替えられると、
        開いているシーンで包む :meth:`execute_all` では切り替えた先へ入ってしまう

        包めるときは :meth:`execute_all` を通す 入口を 1 つに保つため（シーンで包んだ
        コマンドは :meth:`_in_active_scene` が包み直さない） 自前で実行するのは、
        シーンを開いている間にメインへ置くときだけ（メインへ出る包みが無い）
        """
        if scene == self._active_scene:
            return self.execute_all(commands, label)
        if scene is not None:
            return self.execute_all(
                [c if isinstance(c, InScene) else InScene(scene, c) for c in commands], label
            )
        if not commands:
            return True
        try:
            with self._document.checkpoint(label, by=Author.PERSON):
                for command in commands:
                    self._document.execute(command)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
            self._on_project_changed()
            return False
        self._on_project_changed()
        return True

    def _place_dropped(
        self, project: Project, media: MediaItem, spot: DropSpot | None
    ) -> list[Command]:
        """読み込んだ素材 1 本を置くコマンド 落とされた位置が無ければ末尾へ並べる"""
        split = self._preferences.splits_media
        if spot is None:
            return insert_media(project, media, at_frame=None, split_audio=split)
        return place_media(
            project, [media], at_frame=spot.frame, track_id=spot.track_id, split_audio=split
        )

    def _pool_thumbnail(self, media: MediaItem) -> np.ndarray | None:
        """素材一覧の行の頭に出す 1 コマ タイムラインの絵の並びから借りる

        素材一覧のために別に素材を開かない 絵の並びは読み込んだときに裏で作っていて、
        同じ素材をもう一度デコードすると、読み込み直後の裏の仕事が倍になる
        """
        strip = self._analyzer.filmstrip(media)
        return strip.at(POOL_THUMBNAIL_SECONDS) if strip is not None else None

    def _on_explorer_folders(self, folders: tuple[LibraryFolder, ...]) -> None:
        """エクスプローラーで登録を変えた 設定に覚え、次に開いたときも同じ登録にする"""
        before = self.model_scope()
        self._remember_preferences(replace(self._preferences, explorer_folders=tuple(folders)))
        if self.model_scope() != before:
            # 外の AI が置いたモデルの MTL と絵を読む範囲が変わった 前の範囲で描いた絵を捨てる
            self._preview.refresh_all()

    def _place_explorer_files(self, paths: list[Path]) -> None:
        """エクスプローラーの〔タイムラインへ〕 読み込んで再生位置へ置く

        OS のエクスプローラーから落としたときと同じ読み込みを通す 置いた物は取り消し 1 回で戻る
        空の作品で最初の動画に作品の形を合わせたときは、合わせたのは別の段（:meth:`_match_project_to`
        の決まり 置き方だけを戻したいことが多いため）
        """
        self.import_media(list(paths), at=DropSpot(self._timeline.playhead, None))

    def _on_explorer_location(self, folder: str, file: str) -> None:
        self._explorer_location = (folder, file)

    def _remember_explorer_location(self) -> None:
        """エクスプローラーの最後の場所を覚える 変わっていなければ書かない"""
        folder, file = self._explorer_location
        preferences = self._preferences
        if (folder, file) != (preferences.explorer_last_folder, preferences.explorer_last_file):
            self._remember_preferences(
                replace(preferences, explorer_last_folder=folder, explorer_last_file=file)
            )

    def _stop_for_explorer(self) -> None:
        """エクスプローラーの下見を鳴らす前 作品を再生していれば止める（2 つの音が重なると
        聞き分けられない） 下見の音は作品の時計を動かさない
        """
        if self._playback.is_playing:
            self._playback.toggle()

    def _apply_explorer_preferences(self, preferences: Preferences) -> None:
        explorer = self._explorer
        explorer.set_folders(preferences.explorer_folders)
        explorer.set_favorites(preferences.explorer_favorite_paths)
        explorer.set_preview_volume(preferences.explorer_preview_volume)
        explorer.set_view_mode(preferences.explorer_view)
        explorer.set_icon_size(preferences.explorer_icon_size)
        explorer.set_double_click(preferences.explorer_double_click)

    def _on_explorer_visible(self, visible: bool) -> None:
        if visible:
            self._explorer.set_active(True)
        else:
            self._explorer.preview.stop()

    def show_explorer(self) -> None:
        """エクスプローラーのパネルを前へ出す"""
        self._explorer_dock.show()
        self._explorer_dock.raise_()

    def _on_pool_view_changed(self, mode: str) -> None:
        """一覧の上のボタンで表示を切り替えた 好みの設定に書いて、次に開いたときも同じにする"""
        self._remember_preferences(replace(self._preferences, media_view=mode))

    def _set_snap(self, enabled: bool) -> None:
        """タイムラインの上の〔磁石〕 次に開いたときも同じにする"""
        self._timeline.set_snap(enabled, self._preferences.snap_distance)
        self._remember_preferences(replace(self._preferences, timeline_snap=enabled))

    def _set_playhead_snap(self, enabled: bool) -> None:
        """〔磁石〕の隣の再生ヘッドの吸い付き 次に開いたときも同じにする

        吸い付く先は設定画面の値のまま使う 入切だけを変える
        """
        preferences = replace(self._preferences, playhead_snap=enabled)
        self._timeline.set_playhead_snap(PlayheadSnap.from_preferences(preferences))
        self._remember_preferences(preferences)

    def _set_note_strip(self, shown: bool) -> None:
        """表示メニューの〔メモの帯〕 設定画面の同じ項目とそろえ、次に開いたときも同じにする"""
        self._show_note_strip(shown)
        self._remember_preferences(replace(self._preferences, note_strip=shown))

    def _show_note_strip(self, shown: bool) -> None:
        self._note_strip_action.setChecked(shown)
        if not self._timeline_area.set_note_strip(shown):
            return
        # 帯の分だけパネルの高さも変える 変えないと、出すたびに見えるトラックが減る
        height = self._timeline_dock.height() + (STRIP_HEIGHT if shown else -STRIP_HEIGHT)
        self.resizeDocks([self._timeline_dock], [height], Qt.Orientation.Vertical)

    def place_note(self) -> None:
        """再生ヘッドの位置にメモを置く（編集メニューと一覧のボタン） 書く間は再生を止める"""
        self._playback.stop()
        self._timeline.notes.place(self._timeline.playhead)

    def show_notes(self) -> None:
        """メモの一覧を出す 開いたまま編集できる窓で、もう 1 度頼むと前へ出す"""
        if self._note_list is None:
            listed = NoteListDialog(self)
            notes = self._timeline.notes
            listed.jump_requested.connect(self._jump_to_note)
            listed.place_requested.connect(self.place_note)
            listed.edit_requested.connect(lambda note_id: notes.edit(NoteId(note_id)))
            listed.delete_requested.connect(notes.delete)
            self._note_list = listed
        self._note_list.set_project(self.view_project)
        self._note_list.show()
        self._note_list.raise_()
        self._note_list.activateWindow()

    def _jump_to_note(self, frame: int) -> None:
        # 作品の終わりより先のメモでは再生ヘッドは終わりで止まるので、表示だけはメモまで送る
        self._seek(frame)
        self._timeline.reveal(frame)

    def _apply_subtitle_preferences(self, preferences: Preferences) -> None:
        """字幕を置く窓へ本人の設定を渡す 着せ替えの決まりは設定パネルや棚と同じにする"""
        panel = self._subtitles
        panel.wrap_share = preferences.subtitle_wrap_share
        panel.seam_style = preferences.seam_style
        panel.look_rules = preferences.look_rules
        panel.remember_look = preferences.subtitle_look_remember
        panel.last_look = preferences.subtitle_look_last
        panel.speakers_after_transcribe = preferences.speakers_after_transcribe
        panel.word_timestamps = preferences.word_timestamps
        panel.timing = preferences.subtitle_timing

    def _remember_subtitle_look(self, key: str) -> None:
        """字幕を置いた見た目を覚える 覚える設定のときだけ書く（切っていれば設定を書き換えない）"""
        if (
            not self._preferences.subtitle_look_remember
            or key == self._preferences.subtitle_look_last
        ):
            return
        self._remember_preferences(replace(self._preferences, subtitle_look_last=key))
        self._subtitles.last_look = key

    def look_library(self) -> Library:
        """プリセットとエイリアスの置き場 タイムラインの〔追加〕と同じ物（AI の道具も使う）"""
        sources = self._timeline.add_sources
        return Library(presets=sources.presets, aliases=sources.aliases)

    def _remember_preferences(self, preferences: Preferences) -> None:
        """設定画面の外で選んだ好みを覚える 次に開いたときも同じにする"""
        self._preferences = preferences
        try:
            PreferenceStore().save(self._preferences)
        except OSError as exc:
            self.statusBar().showMessage(tr("設定を保存できなかった: {error}", error=exc), 5000)

    def _remember_external_client(self, name: str, stamp: str) -> None:
        """外の AI の接続の窓で「次からも許す」と答えた 設定の「許した外の AI」に覚える（#561）

        覚えるのは人が窓で答えたときだけ 同じ名乗りがあれば先の時刻を残す
        """
        known = self._preferences.ai_external_clients
        if any(entry[0] == name for entry in known):
            return
        if len(known) >= EXTERNAL_CLIENTS_LIMIT:
            # 帳面も上限で止めるので通常は来ない 越えて書くと、次の起動で読み込みが先頭の分だけを
            # 残し、許したはずの名乗りを黙って忘れる（PR #568 の指摘）
            self.statusBar().showMessage(
                tr(
                    "許した外の AI が上限の {limit} に達したので、{name} は覚えません",
                    limit=EXTERNAL_CLIENTS_LIMIT,
                    name=name,
                ),
                8000,
            )
            return
        self._remember_preferences(
            replace(self._preferences, ai_external_clients=(*known, (name, stamp)))
        )

    def _remember_send_allowed(self, kind: str) -> None:
        """AI へ送る物の窓で「送る（次からは尋ねない）」と答えた 設定の「AI へ送る物」に覚える

        覚えるのは人が窓で答えたときだけ AI の道具からは設定を変えられない（#350）
        """
        self._remember_preferences(
            self._preferences.with_send_choice(Outbound(kind), SendChoice.ALLOW)
        )

    def _insert_media_by_id(self, media_id: str) -> None:
        project = self.view_project
        media = project.find_media(MediaId(media_id))
        if media is None:
            return
        self._match_project_to([media])
        # 古い作品の素材は映像の終わりを持たない 置く前に開き直して添えないと、音の方が
        # 長い素材の絵を止めず、書き出した動画の終わりが黒くなる（#402）
        (placed,) = with_known_video_end([media], _probe_or_none)
        commands = insert_media(
            self.view_project, placed, split_audio=self._preferences.splits_media
        )
        if self.execute_all(commands, fill_later("配置: {name}", name=media.name)):
            self._tell_small(commands)

    def _tell_small(self, commands: Sequence[Command]) -> None:
        """置いた動画が小さく入ったら知らせる（#494） 窓は出さない 小さく置く人の手を止めない"""
        hint = self._small_hint(commands)
        if hint is not None:
            self._show_small(hint)

    def _show_small(self, message: str) -> None:
        self._small_told = self._small_shown = message
        self.statusBar().showMessage(message, 10000)

    def _small_hint(self, commands: Sequence[Command]) -> str | None:
        """置いた動画のどれかが小さく入っていれば、その知らせの文"""
        for command in commands:
            if not isinstance(command, AddClip):
                continue
            share = placed_small(self.view_project, command.clip)
            if share is not None:
                return tr(
                    "{note} 画面いっぱいにするには、クリップを選んで設定パネルの〔画面に合わせる〕",
                    note=small_note(share),
                )
        return None

    def _match_project_to(self, media: list[MediaItem]) -> None:
        """空のプロジェクトへ最初の動画を置く前に、プロジェクトを動画の形へ合わせる

        合わせるかは設定（:attr:`Preferences.match_video`）で決まる（:mod:`sashimono.ui.media_match`）
        置くのとは別の取り消しの段にする 置いた後に戻したくなるのは、たいてい置き方の方で、
        合わせた形まで一緒に戻ると、次に置いたときにまた尋ねられる

        開いているシーンで包まずにプロジェクト全体へ当てる フレームレートはメインと
        全部のシーンで同じでなければならず、シーンの中だけを変えることはできない
        置く位置のフレームは、合わせた後のプロジェクトで数え直す（呼び出し側）
        """
        commands = media_match.commands_to_match(
            self, self._preferences.match_video, self._document.project, media
        )
        if not commands:
            return
        try:
            with self._document.checkpoint(
                tr_later("プロジェクトを動画に合わせる"), by=Author.PERSON
            ):
                for command in commands:
                    self._document.execute(command)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
        self._on_project_changed()

    def _on_analysis_ready(self, media_id: MediaId) -> None:
        # ワーカースレッドから呼ばれる ここでウィジェットに触ると Qt が落ちるので、
        # 印だけ付けてメインスレッドのタイマーに描き直させる
        # どの素材かも覚える タイムラインの細い帯の目安を、その素材のぶんだけ求め直させる
        with self._analyzed_lock:
            self._analyzed.add(media_id)
        self._analysis_dirty = True

    def _request_analysis(self, media: MediaItem) -> None:
        """波形とサムネイルを頼む 設定で選んでいれば場面の一覧も（#321）

        素材を読み込む道は何本もある（:meth:`_request_proxy` と同じ） 道ごとに設定を
        見ると、どれか 1 本だけ場面を調べない（か切っても調べる）道が残る
        """
        self._analyzer.request(
            media, on_ready=self._on_analysis_ready, scenes=self._scenes_on_import()
        )
        if self._screen_on_import():
            self._request_screen_all(media)

    def _request_screen_all(self, media: MediaItem) -> None:
        """読み込んだ素材の文字と顔を頼む 選んだ OCR の部品が無ければ文字は頼まない

        RapidOCR を選んでいて入れていない人の所で頼むと、素材ごとに「部品が無い」失敗を積む
        （AI が頼んだときは断りの理由と入れ方を返す）
        """
        for kind in ScreenKind:
            if (
                kind is ScreenKind.TEXT
                and self._preferences.ocr_engine == OCR_RAPID
                and not RAPIDOCR_PACK.status().ready
            ):
                continue
            self._screen.request(media, kind)

    def _screen_on_import(self) -> bool:
        """読み込んだ素材の画面の中身を、頼まれる前に調べるか（``Preferences.screen_analysis``）

        部品が入っていなければ調べない 入っていない機械で頼むと、素材ごとに「部品が無い」
        失敗を積むだけになる 読み込みのたびに見るので、後から入れた人にも次の読み込みから効く
        """
        if self._preferences.screen_analysis != SCREEN_ON_IMPORT:
            return False
        return VISION_PACK.status().ready

    def _scenes_on_import(self) -> bool:
        """読み込んだ素材の場面の一覧を、頼まれる前に作るか（``Preferences.scene_analysis``）"""
        mode = self._preferences.scene_analysis
        if mode == SCENES_ALWAYS:
            return True
        return mode == SCENES_WITH_AI and self._assistant_installed()

    def _assistant_installed(self) -> bool:
        """AI アシスタントの部品が入っているか 入っていない人の機械で場面を調べないため

        読み込みのたびに見る 起動した後で導入の欄から入れた人にも、次の読み込みから効かせる
        """
        from sashimono.ai.environment import runtime_status

        return runtime_status().installed

    def _request_all_proxies(self) -> None:
        """今の作品の素材をすべて、作る順（:func:`proxy_order`）に頼む

        先に順を渡し、頼むのもその順にする 1 本目は係が空いていればすぐ走るので、
        素材一覧の並びで頼むと、先頭にある使っていない長い動画から作り始め、
        プレビューで見ている素材の控えがその後になる
        """
        ranked = self._order_proxies(force=True)
        order = {media_id: index for index, media_id in enumerate(ranked)}
        last = len(order)
        for media in sorted(self.view_project.media, key=lambda item: order.get(item.id, last)):
            self._request_proxy(media)

    def _request_proxy(self, media: MediaItem) -> None:
        """控えを作るよう頼む 設定で切っていれば何もしない

        素材を読み込む道は何本もある（普通に開く・復元する・AviUtl から
        取り込む・AI から） ここを 1 つにまとめておかないと、道ごとに
        書き分けることになる
        """
        if not self._preferences.use_proxy:
            return
        if (
            self._preferences.proxy_unused == PROXY_UNUSED_ON_USE
            and media.id not in self._used_media()
        ):
            # 使い始めたときに作る（#441） 置いたときは :meth:`_request_newly_used` が頼む
            return
        self._proxy_asked.add(media.id)
        self._proxies.request(media, on_ready=self._on_proxy_ready)

    def _used_media(self) -> set[MediaId]:
        """どこかのタイムラインで使っている素材 作品が同じ間は前の答えを使い回す"""
        root = self._document.project
        seen, used = self._used_cache
        if seen is not root:
            used = used_media(root)
            self._used_cache = (root, used)
        return used

    def _request_newly_used(self) -> None:
        """使い始めた素材の控えを頼む（使い始めたときに作る設定のときだけ #441）

        頼む道（置く・貼る・AI・取り消し）は何本もあるので、編集のたびに使っている素材を
        見直して、まだ頼んでいない物を頼む すでにある・作っている素材は係が何もしない
        """
        if not self._preferences.use_proxy or self._preferences.proxy_unused != (
            PROXY_UNUSED_ON_USE
        ):
            return
        root = self._document.project
        if self._used_requested is root:
            return
        used = self._used_media()
        fresh = [
            media for media in root.media if media.id in used and media.id not in self._proxy_asked
        ]
        if len(fresh) > 1:
            # 作る順に頼む 1 本目は係が空いていればすぐ走るので、素材一覧の並びで頼むと、
            # 一覧の先頭にある長い動画から作り始め、再生位置で見ている素材が待たされる
            rank = {
                media_id: index
                for index, media_id in enumerate(
                    proxy_order(root, self._timeline.playhead, self.view_project.timeline)
                )
            }
            fresh.sort(key=lambda media: rank.get(media.id, len(rank)))
        for media in fresh:
            self._proxy_asked.add(media.id)
            self._proxies.request(media, on_ready=self._on_proxy_ready)
        self._used_requested = root

    def _order_proxies(self, *, force: bool = False) -> list[MediaId]:
        """控えを作る順を係へ渡す（#441） 待っている物が 2 本以上あるときだけ求める

        使っている素材を再生位置に近い順に、その後に使っていない素材 作品か再生位置が
        変わったときだけ、:data:`PROXY_ORDER_INTERVAL_S` に 1 回まで求め直す
        求めた順を返す 求めなかったときは空（頼む道が同じ順を 2 度求めないため）
        """
        if not force and self._proxies.waiting() < 2:
            return []
        root = self._document.project
        active = self.view_project.timeline
        playhead = self._timeline.playhead
        seen, opened, scene, frame, at = self._proxy_order_seen
        now = time.monotonic()
        # シーンを開き替えたときは間隔を待たない 待つと、その間に今の変換が終わり、前に
        # 開いていた所の順で次の素材を作り始める 開き替えは打つほど続かないので重くならない
        if (
            not force
            and scene == self._active_scene
            and (
                (seen is root and opened is active and frame == playhead)
                or now - at < PROXY_ORDER_INTERVAL_S
            )
        ):
            return []
        self._proxy_order_seen = (root, active, self._active_scene, playhead, now)
        order = proxy_order(root, playhead, active)
        self._proxies.set_order(order)
        return order

    def _freeze_long_lived(self) -> None:
        """今あるオブジェクトを、自動のごみ集めの対象から外す（#442 B）

        開いたプロジェクトと画面の部品は長く生きるのに、自動の全体回のたびに全部を辿られる
        読み込んだ実プロジェクトで全体回は 1 回 36ms ほどで、選ぶ・動かすの最中に当たると
        1〜2 コマ止まる 外す前に前のプロジェクトの分を戻して集める 戻さないと、閉じた
        プロジェクトの循環した物がずっと残る 開く操作はもともと待つ所なので、ここで払う
        """
        gc.unfreeze()
        gc.collect()
        gc.freeze()

    def _on_input(self) -> None:
        """タイムラインかプレビューに操作が来た 先読みを止め、手が止まるのを待ち直す"""
        self._preview.hold_prefetch()
        self._idle_collect.poke()

    def _apply_stall_watch(self, preferences: Preferences) -> None:
        """画面の止まりの見張りを、設定と環境変数に合わせて入り切りする"""
        threshold = threshold_from_env()
        if threshold is None and preferences.stall_watch:
            threshold = DEFAULT_STALL_THRESHOLD_MS
        self._stall_monitor.set_threshold(threshold)

    def _on_proxy_ready(self, media_id: MediaId) -> None:
        """控えができた ワーカースレッドから呼ばれる

        ウィジェットには触らず、どの素材かだけを覚える 次の間隔で、
        その素材のデコーダを開き直させる（開いたままだと元のファイルを
        掴み続けるので、描き直すだけでは控えに変わらない）
        """
        with self._proxied_lock:
            self._proxied.add(media_id)

    def _flush_analysis(self) -> None:
        # AI から始めた起こしの様子も、ついでにここで拾う 専用のタイマーを
        # もう 1 本増やすほどの頻度ではない
        self._subtitles.poll_transcription()
        self._show_background_progress()
        # 控えができた 開きっぱなしのデコーダは元のファイルを掴んだままなので、
        # 開き直させる（描き直すだけでは切り替わらない）
        # できた素材のぶんだけにする 全部開き直すと、別の素材の控えが
        # できるたびに再生中のクリップまでシークし直すことになる
        with self._proxied_lock:
            ready, self._proxied = self._proxied, set()
        if ready:
            self._preview.reload_sources(ready)
        # 使えない控えを捨てた素材は、作り直しを頼む 頼まないと、その回だけでなく
        # そのあとずっと元の素材を読み続ける（置き場には何も無いままなので、
        # 次に開いたときも作られない）
        for media_id in self._preview.take_discarded():
            media = self.view_project.find_media(media_id)
            if media is None:
                continue
            key = self._proxies.store.key_for(media)
            if key in self._rebuilt:
                # 作り直した控えがまた使えなかった 頼み続けると、250ms ごとに
                # 変換が走り続けて編集そのものが重くなる あきらめて元の素材で映す
                continue
            self._rebuilt.add(key)
            self._request_proxy(media)
        if not self._analysis_dirty:
            return
        self._analysis_dirty = False
        with self._analyzed_lock:
            analyzed, self._analyzed = self._analyzed, set()
        self._timeline.forget_glances(analyzed)
        self._media_pool.refresh_thumbnails()
        self._timeline.update()

    def _show_background_progress(self) -> None:
        """控えと解析の進み具合を、ステータスバーと素材一覧の行へ出す

        ひと続きの数を 0 へ戻すのもここ 控えと解析の**両方**が止まってから戻す
        片方ずつ戻すと、解析が走っている間に控えの失敗の数が消え、全体の割合も巻き戻る
        """
        self._request_newly_used()
        self._order_proxies()
        proxy = self._proxies.poll()
        analysis = self._analyzer.poll()
        self._media_pool.set_progress(
            row_notes(proxy, analysis) if self._preferences.pool_progress else {}
        )
        if proxy.busy or analysis.busy:
            self._background_indicator.show_progress(
                describe_background(proxy, analysis),
                overall_fraction(proxy, analysis),
                tooltip="\n".join([*proxy.failures.values(), *analysis.failures.values()]),
            )
            self._background_shown = True
            return
        self._background_indicator.hide()
        # 終わったことを知らせるのは、進み具合を出していたときと失敗したときだけ
        # キャッシュから一瞬で済んだ分まで知らせると、開くたびに文言が出る
        failed = proxy.failed or analysis.failed
        # 小さく入った知らせが出ている間は消さない 新しい素材の解析は数秒で終わるので、
        # 上書きすると合わせ方を読む前に消える（#494） 失敗だけは後ろに添えて知らせる
        shown = self._small_shown
        telling = shown is not None and self.statusBar().currentMessage() == shown
        if failed or (self._background_shown and not telling):
            text = finished_message(proxy, analysis)
            if telling:
                # 添えた文も守る 覚えないと、次に終わった処理の知らせが合わせ方ごと消す
                text = self._small_shown = f"{self._small_told} {text}"
            self.statusBar().showMessage(text, 8000 if failed else 4000)
        self._background_shown = False
        # 知らせた分を数え直す 戻さないと、次のひと続きが前の本数と失敗を抱えたまま始まる
        self._proxies.settle(proxy)
        self._analyzer.settle(analysis)

    # --- 再生とシーク ---

    def _seek(self, frame: int) -> None:
        frame = max(0, min(frame, self.view_project.duration))
        self._timeline.set_playhead(frame)
        self._show_frame(frame)
        self._playback.set_frame(frame)

    def _show_frame(self, frame: int) -> None:
        self._preview.set_frame(frame)
        self._transport.set_frame(frame)
        self._inspector.set_frame(frame)
        self._graph.set_frame(frame)
        self._subtitles.set_frame(frame)

    def _on_selection_changed(self, clip_id: str) -> None:
        selected = ClipId(clip_id) if clip_id else None
        # 何本も選んでいれば、設定パネルは主の 1 本を出しつつ、触った設定を全部へ当てる
        # グループの仲間として引き込まれただけの物には当てない（AviUtl のグループ化と同じ
        # 1 本の拡大率を変えただけで束ねた全部の拡大率が変わっていた）
        chosen = self._timeline.edit_targets
        ordered = (selected, *(c for c in chosen if c != selected)) if selected else ()
        self._inspector.set_selection(tuple(c for c in ordered if c is not None))
        self._preview.set_selection(selected)
        # グラフエディタも選んだクリップに付いていく 付いていかないと、キーフレームを入れた
        # クリップを選んでもグラフエディタが何も出さず、◆ の右クリックの奥からしか開けない
        self._graph.set_clip(selected)
        # 字幕パネルも選んだクリップの素材に付いていく（起こすときに別の素材を開かない）
        sound = self._selected_sound()
        if sound is not None:
            self._subtitles.follow_clip(*sound)

    def _align_selected(self, anchor: str) -> None:
        """設定パネルの配置のテンプレート 選んだクリップを画面のその所へ寄せる

        大きさは描く側の枠から取るので、今のコマに映っていない物は寄せられない
        黙って何もしないと、押しても効かない理由が分からない
        """
        if not self._preview.align_selected(anchor):
            self.statusBar().showMessage(
                tr("再生位置にこのクリップが映っていないので揃えられません"), 4000
            )

    def _show_curve(self, path: ParamPath) -> None:
        self._graph.set_path(path)
        self._graph_dock.show()
        self._graph_dock.raise_()

    def _preview_command(self, command: Command) -> None:
        """履歴に残さず、プレビューだけ更新する

        スライダーのドラッグ中に呼ばれる 1 回のドラッグで数十の取り消し段を
        作らないための逃げ道で、指を離した時点で本来のコマンドが飛んでくる
        """
        self._preview_commands([command])

    def _preview_commands(self, commands: list[Command]) -> None:
        """いくつかの命令を順に当てた絵を、履歴に残さずプレビューへ出す 空なら元へ戻す

        プレビューで掴んでいる途中に呼ばれる 配置を持たない古いクリップでは、配置を
        足す命令と値を入れる命令が組で届く
        """
        preview = self.view_project
        try:
            for command in commands:
                preview = command.apply(preview)
        except (ValueError, KeyError):
            return
        self._preview.set_project(preview)
        self._preview.update()

    def _on_playhead_moved(self, frame: int) -> None:
        self._show_frame(frame)
        self._playback.set_frame(frame)

    def _on_ripple_landed(self, frame: int) -> None:
        """削除して詰めたあと、再生ヘッドがつなぎ目へ来た（Issue #299）

        再生中に消したなら、止めずに頭から続ける つなぎ目の前後をそのまま見られる
        編集を当てたところで再生は 1 度止まっているので、ここで鳴らし直す
        """
        resume = self._playing_before_edit
        self._on_playhead_moved(frame)
        # 末尾に着いたときは鳴らし直さず、末尾で止めておく 続きが無い所で鳴らすと、
        # :meth:`PlaybackController.play` が作品の頭へ巻き戻して頭から鳴り出す
        if resume and frame < self.view_project.duration:
            self._playback.play()

    def _on_playback_frame(self, frame: int) -> None:
        self._timeline.set_playhead(frame)
        self._show_frame(frame)

    # --- ファイル ---

    def new_project(self) -> None:
        """解像度とフレームレートを尋ねてから作る フレームレートはあとで変えられない"""
        from sashimono.ui.project_settings_dialog import ProjectSettingsDialog

        if not self._confirm_discard():
            return
        dialog = ProjectSettingsDialog(
            self._new_settings(),
            self,
            new=True,
            guide=self._preferences.new_project_style_guide,
        )
        answer = dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()
        if answer != QDialog.DialogCode.Accepted:
            return
        created = replace(Project.create(dialog.settings()), style_guide=dialog.style_guide())
        self._adopt_new(created)

    def _adopt_new(self, created: Project) -> None:
        """新しい作品へ差し替える 画面の〔新規〕と AI の new_project（#349）が通る所

        AI の指示の段を開いていれば開いたまま差し替える（:meth:`Document.reset`） 段を
        閉じてから差し替えると、AI のパネルが後で閉じる段と数が食い違う
        """
        self._playback.stop()
        previous = self._document.project
        self._keep_before_replace()
        self._document.reset(created, within_checkpoint=self._document.in_checkpoint)
        self._leave_project(previous)
        self._path = None
        self._release_lock()
        self._mark_saved()
        self._on_project_changed()
        self._seek(0)

    def _new_settings(self) -> ProjectSettings:
        """新しく作るプロジェクトの初めの設定 方式は本人の好み

        モデルの既定（分ける）は変えない 古いファイルを開いたときと、既定の設定で
        組み立てる試験の動きを保つため 画面から新しく作るときだけ好みを当てる
        """
        return ProjectSettings(layer_mode=self._preferences.new_project_layers)

    def _blank_project(self) -> Project:
        """起動した直後や、開くのをやめたときの空のプロジェクト

        方針は本人の「新しい作品の編集の方針」 起動した直後の空の作品へ置いて保存する人が
        多い 新規作成の窓を通らないこの道で入れないと、方針の無い作品ができる
        """
        return replace(
            Project.create(self._new_settings()),
            style_guide=self._preferences.new_project_style_guide,
        )

    def _mark_saved(self) -> None:
        """いまの状態を「保存済み」とする 守るものが無くなるので退避も消す"""
        self._saved = self._document.project
        self._autosaved = self._saved
        # 置き場が書けなくなっていても、保存できたことは変わらない 消し損ねた退避は
        # 閉じるときにもう 1 度消しに行き、残っても次の起動で勧められるだけ
        with contextlib.suppress(OSError):
            self._recovery.clear()

    def _confirm_discard(self) -> bool:
        """変更を捨ててよいか 保存を選べば保存してから真を返す"""
        if not self._confirm_unsaved or not self.is_modified:
            return True
        answer = QMessageBox.question(
            self,
            tr("保存していない変更"),
            tr("変更を保存しますか"),
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if answer == QMessageBox.StandardButton.Save:
            return self.save_project()
        return answer == QMessageBox.StandardButton.Discard

    def open_project(self) -> None:
        if not self._confirm_discard():
            return
        # 改名前の版で保存したもの（旧い拡張子）も開けるようにしておく
        patterns = " ".join(f"*{s}" for s in (SUFFIX, *LEGACY_SUFFIXES))
        name, _ = QFileDialog.getOpenFileName(
            self,
            tr("プロジェクトを開く"),
            "",
            tr("Sashimono Edit プロジェクト ({patterns})", patterns=patterns),
        )
        if not name:
            return
        # 保存の途中で止まって元の名前が空なら、退けた名前から戻してから開く（PR #565）
        # 戻さないと「開けない」と出て、作品が消えたように見える
        try:
            restore_unplaced(Path(name))
        except OSError as exc:
            QMessageBox.warning(self, tr("開けない"), str(exc))
            return
        try:
            project = load_project(
                Path(name), relative_first=self._preferences.media_relative_first
            )
        except ProjectFileError as exc:
            QMessageBox.warning(self, tr("開けない"), str(exc))
            return
        if not self._claim(Path(name)):
            return
        self._adopt_opened(project, Path(name))

    def _adopt_opened(
        self, project: Project, path: Path, *, notice: bool = True, by_assistant: bool = False
    ) -> None:
        """開いた作品へ差し替える 画面の〔開く…〕と AI の open_project（#349）が通る所

        AI の指示の段を開いていれば開いたまま差し替える（:meth:`_adopt_new` と同じ訳）
        ``notice`` が真なら、見つからない素材があれば窓で知らせる（#447） AI が開いたときは
        道具の結果で知らせ、持ち出し用パッケージは使っていない素材をわざと入れないので出さない

        ``by_assistant`` は AI が選んで開いたか AI の欄の Lua を許していなければ、開いた作品の
        欄の Lua を止めておく（:attr:`Project.field_lua_held` PR #649 の 40・41 回目のレビュー）
        人が確かめたのは開く場所だけで、中の欄の Lua を走らせる事ではない 人が開いた作品は
        人の物として走らせる 作品に持たせるので、差し替えて最初に描く 1 枚から効き、取り消しの
        戻しで前の作品へ戻すと前の作品の値へ戻る
        """
        self._playback.stop()
        previous = self._document.project
        project = replace(
            project, field_lua_held=by_assistant and not self._preferences.ai_field_lua
        )
        self._keep_before_replace()
        self._document.reset(project, within_checkpoint=self._document.in_checkpoint)
        self._leave_project(previous)
        self._path = path
        self._mark_saved()
        self._on_project_changed()
        self._seek(0)
        self._proxy_asked.clear()
        for media in project.media:
            self._request_analysis(media)
        self._request_all_proxies()
        self._freeze_long_lived()
        if notice:
            self.show_missing_media(only_if_missing=True)

    def show_missing_media(self, *, only_if_missing: bool = False) -> None:
        """〔見つからない素材を探し直す…〕 見つからない素材の窓を出す（待たずに出す #447）

        ``only_if_missing`` なら、見つからない素材が無いときは何も出さない（開いたときの知らせ）
        メニューから出したときは、持ち出し用パッケージの範囲だけが入った素材も並べる（#445
        範囲の外を使うには元の素材へ付け替えるしかなく、ファイルはあるので見つからない素材に入らない）
        """
        project = self._document.project
        lost = missing_media(project)
        packed = [item for item in project.media if item.packed]
        if not lost and (only_if_missing or not packed):
            if self._missing_dialog is not None:
                # 前の作品の一覧を残さない 残ると、選んでも今の作品に無い素材で何も起きない
                self._missing_dialog.refresh()
                self._missing_dialog.hide()
            if not only_if_missing:
                QMessageBox.information(
                    self, tr("見つからない素材"), tr("素材のファイルはどれも見つかっています")
                )
            return
        if self._missing_dialog is None:
            self._missing_dialog = MissingMediaDialog(
                lambda: self._document.project, self._relink_from_dialog, self
            )
        self._missing_dialog.refresh()
        self._missing_dialog.show()
        self._missing_dialog.raise_()

    def _relink_from_dialog(self, media_id: MediaId, chosen: Path) -> str:
        """窓で選んだファイルへ付け替える 同じフォルダの残りもまとめて 知らせの文を返す"""
        plan = plan_relink(self._document.project, media_id, chosen)
        if not plan.readable:
            # 読めないファイルは尋ねずに断る 付け替えても絵も音も出ない
            return tr("付け替えませんでした {reason}", reason=plan.concern)
        if plan.concern is not None:
            answer = QMessageBox.question(
                self._missing_dialog or self,
                tr("見つからない素材"),
                tr(
                    "選んだファイルは作品の覚えている素材と違うようです\n{reason}\n\n"
                    "それでも付け替えますか（クリップの時刻が別の絵を指すことがあります）",
                    reason=plan.concern,
                ),
            )
            if answer != QMessageBox.StandardButton.Yes:
                return tr("付け替えませんでした")
        if not self.execute(RelinkMedia(plan.changes)):
            return tr("付け替えられませんでした")
        text = tr("{count} 本を付け替えました", count=len(plan.changes))
        if plan.skipped:
            text += tr(
                "\n同じ名前でも違う素材に見えたので付け替えなかった物: {names}",
                names=tr("、").join(
                    tr("{name}（{reason}）", name=name, reason=reason)
                    for name, reason in plan.skipped
                ),
            )
        return text

    def _reload_moved_media(self, root: Project) -> None:
        """場所が変わった素材の波形・縮小画像・控えを捨てて頼み直す（付け替え #447）

        係は素材の ID で結果を持ち、同じ ID の結果があれば頼まれても何もしない 捨てずに頼むと
        前のファイルの波形と縮小画像が残る 作りかけの控えも捨てないと、前のファイルの変換が
        終わるまで新しい物を受け付けない 取り消しとやり直しでも場所は変わるので、ここで見る
        """
        moved = moved_media(self._shown_root, root)
        self._shown_root = root
        for media in root.media:
            if media.id in moved:
                self._analyzer.forget(media.id)
                self._screen.forget(media.id)
                self._proxies.forget(media.id)
                self._proxy_asked.discard(media.id)
                self._request_analysis(media)
                self._request_proxy(media)

    def save_project(self) -> bool:
        """保存する 保存できたら真 名前がまだ無ければ尋ねる"""
        if self._path is None:
            return self.save_as()
        try:
            note = self._write_project_file(self._path)
        except OSError as exc:
            QMessageBox.warning(self, tr("保存できない"), f"{self._path}\n{exc}")
            return False
        self.statusBar().showMessage(
            tr("保存した: {path}{note}", path=self._path, note=note), 5000 if note else 3000
        )
        return True

    def _write_project_file(self, path: Path, *, expect: Expected | None = None) -> str:
        """作品を ``path`` へ書き、保存した印を付ける 知らせに添える言葉を返す

        画面の〔保存〕と AI の保存（#327）が通る所 控えの取り方・書き方を 1 か所にする
        書けなければ ``OSError``（窓は出さない 出すかは呼ぶ側が決める）

        ``expect``（AI の保存 人が許したときの身元）があれば、控えは許した物と同じと確かめた
        中身から取る 名前から取ると、照らす前に外のアプリが書き換えた中身で前の写し（.bak）と
        古い世代を潰し、保存が断られても控えだけ失う（#327） 前の版で開ける写し（.bak）は、
        新しい形式の本体を置く前に取る 置いてから取ると、その間に止まったとき、前の版へ戻しても
        開ける物が残らない（PR #638 の CodeRabbit の指摘） 取れなければ保存しない 写しは置き換え
        ずに新しい名前で置き、前の写しには触らない（:mod:`sashimono.core.io.pre_upgrade`）
        世代の控えは置き換えた後に、退けて残した前のファイルから取る（置けなかった保存で古い
        世代を消さない）
        """
        kept: Path | None = None
        if expect is None:
            note = self._save_by_hand(path)
        else:
            approved = replace(expect, keep=self._preferences.backup_generations)
            # この保存で新しく作った写し 本体の確かめで断ったら取り消す（CLI と同じ）
            made: list[PlacedCopy] = []
            copy = keep_pre_upgrade_of_approved(
                path, approved, writing=project_version(self._document.project), made=made
            )
            try:
                # 親フォルダは作らない 確かめて押さえた既存のフォルダにだけ書く
                save_project(self._document.project, path, expect=approved, make_parents=False)
            except OSError as exc:
                left: list[Path] = []
                leftovers: list[Path] = []
                # 取り消した写しの名前と、照らすと写しと違う物があった名前は、そこに今ある物を
                # 写しとして案内しない（#667 の 3 回目の講評）
                occupied: list[Path] = []
                gone: list[Path] = []
                failures: list[tuple[Path, str]] = []
                if isinstance(exc, TargetChangedError):
                    # 許した後に書く先やフォルダが替わって断った 新しく作った写しを残すと、
                    # 替わった後の書く先の隣に前の版の中身が残る（#652 の CodeRabbit の講評）
                    # 前に落ちて残った物は今回の写しと分けて受け取る 混ぜると、今回の写しを
                    # 消せずに元の名前へ残した時も写しの案内が消える（2 回目の講評）
                    gone = withdraw_copies(made, left, leftovers, occupied, failures)
                # 保存は断られても、前の版で開ける写しは置いた 黙ると、人は写しがどこにあるかを
                # 知らない（PR #638 の CodeRabbit の指摘） 知らせるのは今ある物だけ 写しが
                # 無くなっていれば、残した前の作品（同じ中身）の場所を知らせる
                # 取り消す間に名前が替わって戻せなかった物は、残した場所を知らせ、元の名前の物を
                # 写しとして案内しない（#667 の CodeRabbit の指摘）
                if left:
                    _add_to_message(
                        exc,
                        tr(
                            "（前の版で開ける写しを取り消す間に名前が別の物へ替わり、"
                            "元の名前へ戻せなかった物を {place} に残した）",
                            place=self._noted(left),
                        ),
                    )
                elif copy is not None and copy in occupied:
                    _add_to_message(
                        exc,
                        tr(
                            "（前の版で開ける写しの名前 {name} には取り消す間に別の物が"
                            "置かれたので、写しではない）",
                            name=copy.name,
                        ),
                    )
                elif copy is not None and copy not in gone and _exists_in(copy):
                    _add_to_message(
                        exc, tr("（前の版で開ける写しは {name} にある）", name=copy.name)
                    )
                elif approved.kept and _exists_in(approved.kept[-1]):
                    _add_to_message(
                        exc,
                        tr(
                            "（置き換える前の作品は {name} として残した）",
                            name=approved.kept[-1].name,
                        ),
                    )
                for path, why in failures:
                    # 取り消せなかった訳を添える 何を直せば取り消せるのかが分かる（4 回目の講評）
                    _add_to_message(
                        exc,
                        tr("（写し {name} を取り消せなかった: {why}）", name=path.name, why=why),
                    )
                if leftovers:
                    _add_to_message(
                        exc,
                        tr(
                            "（前に取り消す途中で残った物が {place} にある）",
                            place=self._noted(leftovers),
                        ),
                    )
                raise
            note = _copy_note(path, copy)
            if approved.kept:
                kept = approved.kept[-1]
                note += tr(
                    "（置き換える前の作品は {name} として残した）", name=approved.kept[-1].name
                )
            # 片付けられずに溜まっている（または確かめられなかった） 黙ると、AI が保存するたびに
            # 作品の大きさのファイルが増える 開いている人を確かめずに消すと相手の更新を失うので、
            # 人に見て消してもらう
            if approved.unlisted:
                note += tr(
                    "（前の作品を片付けるためにフォルダを並べられなかった 要らない物が溜まって"
                    "いないか見てください）"
                )
            elif approved.waiting:
                note += tr(
                    "（前の作品が世代の数を {count} 本超えて残っている 要らなければ消してください:"
                    " {oldest}）",
                    count=len(approved.waiting),
                    oldest=approved.waiting[0],
                )
            # 残した物をアプリの物として覚えられなかった（覚えの置き場が読めない・書けない）
            # 覚えの無い物は片付けで消さないので、黙ると溜まり続ける 保存は済んでいるので止めない
            if approved.unremembered:
                note += tr(
                    "（前の作品 {name} を、このアプリが残した物として覚えられなかったので片付け"
                    "ません 要らなければ消してください）",
                    name=approved.unremembered[0].name,
                )
        # AI の保存は書く先のフォルダを押さえている 保存済みの印を付けて退避を消す前に、
        # 差し替えられていないかを照らす Linux と macOS では差し替えを止められず、書いたのは
        # 移されたフォルダの中になる 照らす前に印を付けると、断った保存が保存済みに見える
        # 違えば FolderSwappedError（OSError）で、呼ぶ側が書けなかった時と同じく戻す
        verify_pinned(path.parent)
        # 世代の控えを足して古い世代を片付けるのは、最後の照らしを通った後 先にすると、断る
        # 保存のために正しい古い世代を消す（PR #638 の CodeRabbit の指摘） この後に押さえを
        # 放すまでの間にフォルダを移される場合は守る範囲の外（docs/development.md の「守る範囲」）
        # 名前を書き切れたかを確かめられなかった保存では片付けない（画面の保存と同じ）
        if expect is not None and approved.unsynced:
            note += _unsynced_note(approved.unsynced[0])
        elif kept is not None:
            note += self._back_up_kept(path, kept)
        elif expect is not None:
            # 前のファイルが無い名前への AI の保存でも、容量の上限は整理する 退避やほかの棚で
            # 上限を超えていても、新しい名前への保存のたびに整理を飛ばすと上限が効かない
            # （#652 の CodeRabbit の講評） 画面の保存は :meth:`_save_by_hand` の中で整理する
            note += self._backups_settled([])
        self._mark_saved()
        self._update_title()
        return note

    def _back_up_kept(self, path: Path, kept: Path) -> str:
        """AI の保存で退けて残した前の作品（``kept``）から控えを取る

        控えを作る前に、押さえたフォルダが差し替えられていないかを照らす 差し替えられていれば
        保存は断られるので、控え（.bak と世代）を作らない 作ると、断った保存のせいで前の控えと
        古い世代を失う 中身は押さえた手から開いて使い捨ての所へ写し、そこから控える 名前で読むと、
        照らした後に差し替えられたとき、差し替えた先の同じ名前の物を控えにする
        （PR #638 の CodeRabbit の指摘） 違えば FolderSwappedError（OSError）
        """
        # 世代の控えを取らない設定なら写さない 写すと、要らない作品の大きさの写しを毎回
        # 使い捨ての所へ作る（PR #638 の CodeRabbit の指摘） 容量の上限の整理だけは行う
        # （控えの結果の有無に関わらず 画面の保存と同じ）
        if not self._preferences.backup:
            return self._backups_settled([])
        verify_pinned(path.parent)
        # 使い捨ての所を作る・写す・片付けるのどこで失敗しても、保存は止めずに控えの警告にする
        # （_back_up_before と同じ 控えのためにいまの作業のほうを失わない） 照らしは上で済ませて
        # あり、ここには入れない 入れると、差し替えを警告に変えて保存済みにしてしまう
        try:
            with tempfile.TemporaryDirectory(
                prefix="sashimono-kept-", ignore_cleanup_errors=True
            ) as scratch:
                snapshot = Path(scratch) / kept.name
                # 退けた物は許した後も別の書き手が伸ばせる 作品の上限で止める
                copied = copy_out_of_folder(kept, snapshot, limit=PROJECT_SIZE_LIMIT)
                # 前の版で開ける写しは置く前に取った（_keep_pre_upgrade_of_approved）
                # 控えの権限は使い捨ての写しの物ではなく、元の作品の物にする（PR #640 の
                # CodeRabbit の指摘） 写しには持ち主の読み書きを足してあり、そのまま写すと
                # 作品より広い権限の控えができる
                return self._back_up_before(path, snapshot, copied=copied)
        except OSError as exc:
            # 控えを作れなくても容量の上限は整理する（画面の保存と同じ）
            return tr("（バックアップは作れなかった: {error}）", error=exc) + self._backups_settled(
                []
            )

    def _save_by_hand(self, path: Path) -> str:
        """画面の〔保存〕で ``path`` へ書く 知らせに添える言葉を返す 書けなければ ``OSError``

        古い形式の作品を新しい形式で上書きするときは、前の版で開ける写し（.bak）を本体を置く
        前に、今の身元と照らした中身から取る（AI の保存と CLI と同じ
        :func:`keep_pre_upgrade_of_approved` 人の .bak は置き換えずに新しい名前へ置く）
        形式を確かめるために読めない・写しを置けないときは上書きしない 読めないのを古い形式で
        ないと見ると、版 11 の作品を読めないまま版 12 で置き換え、世代の控えを取らない設定では
        前の版で開ける中身が残らない 無い保存先（新しく書く・別の名前）は写しが要らないので、
        そのまま書ける 保存が断られても置いた写しは残し、断りの文に場所を添える
        本体はいつも判定した身元（``Expected``）と照らして置き換える 照らすのは置き換える物
        そのもの 前の本体を自分だけが知る名前へ退けてから身元を照らし、違えば戻して断る
        （:func:`~sashimono.core.io.atomic.write_atomic`） 名前で照らしてから置き換えると、その
        間に別の窓が保存した物を照らさずに消す（#650 の CodeRabbit の 7 回目の指摘） リンクなら
        写しが要るかを決めた時の行き先の身元も照らす（``Expected.pointed``） 退けた前の本体は
        隣に残さない（``Expected.keep_aside`` 前の作品は控えの置き場に取る）
        世代の控えは本体を置き換える前に、照らした中身から控えの置き場へ書き切る 置き換えた
        直後に止まっても直前の版が控えに残る 一番古い控えを消す入れ替えは、本体を置けた後に
        行う（置けなかった保存で過去の戻り先を失わない）
        """
        approved = replace(expect_now(path), keep_aside=False)
        if approved.identity is None and (aside := find_aside(path)) is not None:
            # 名前が無く、退けた前の作品が残っている 別の窓が保存の途中で一瞬空けた名前か、
            # 落ちて戻せなかった物 新しく作る保存として置くと、相手は置けずに退けた物が
            # 名前の無いまま残り、次の起動の戻しもそれを選ばない（#646 の CodeRabbit の講評
            # main の画面の保存と同じ）
            raise TargetChangedError(
                tr(
                    "置き換える前の作品が {name} として退けたまま残っているので保存しなかった"
                    " 別の窓が保存している途中なら、終わってからもう 1 度保存してください",
                    name=aside.name,
                )
            )
        try:
            copy = keep_pre_upgrade_of_approved(
                path, approved, writing=project_version(self._document.project)
            )
        except TargetChangedError:
            raise
        except OSError as exc:
            raise OSError(
                exc.errno,
                tr(
                    "前の版で開ける写し（{name}）を作れないので上書きしなかった"
                    " 〔名前を付けて保存〕なら別の名前で保存できる: {error}",
                    name=path.name + PRE_UPGRADE_SUFFIX,
                    error=exc,
                ),
            ) from exc
        backed: list[MadeBackup] = []
        note = ""
        if approved.identity is not None and self._preferences.backup:
            note = self._back_up_now(path, approved, backed)
        try:
            save_project(self._document.project, path, expect=approved)
        except OSError as exc:
            # 保存は断られても、前の版で開ける写しは置いた 黙ると、人は写しがどこにあるかを
            # 知らない（AI の保存と同じ） 知らせるのは今ある物だけ
            if copy is not None and _exists_in(copy):
                _add_to_message(exc, tr("（前の版で開ける写しは {name} にある）", name=copy.name))
            raise
        if approved.unsynced:
            # 置けたが名前を書き切れたかを確かめられなかった 保存できた物として扱い、知らせる
            # 古い控えは片付けない 電源断で名前ごと消えうる保存のために、戻り先を先に消さない
            # （#666 の CodeRabbit）
            note += _unsynced_note(approved.unsynced[0])
        elif backed:
            note += self._settle_backups(path, backed[0])
        else:
            # 控えを足しも使い回しもしなかった保存（前のファイルが無い名前・控えを取らない設定・
            # 控えを作れなかった）でも、容量の上限は整理する 退避やほかの棚で上限を超えていても、
            # 新しい名前への保存のたびに整理を飛ばすと上限が効かない（#652 の CodeRabbit の講評）
            note += self._backups_settled([])
        if approved.kept and approved.unsynced:
            # 名前を書き切れたかを確かめられなかったので、退けた前の本体を消さずに残した
            # （:func:`~sashimono.core.io.atomic.write_atomic` #666 の CodeRabbit の 2 回目）
            # 場所を知らせないと、電源断の後に人が直前の版を探せない
            note += tr(
                "（書き切れたかを確かめるまで、置き換える前の作品を {name} として残した"
                " 確かめられたら消してかまいません）",
                name=approved.kept[-1].name,
            )
        elif approved.kept:
            # 退けた前の本体を消せずに残した（``keep_aside`` が偽でも、消せなければ残す） 保存は
            # 済んでいるので断らない 黙ると、書きかけの片付けにもかからない物が作品の横に知らない
            # まま溜まる（#652 と同じ文言）
            note += tr(
                "（置き換える前の作品を消せなかったので {name} として残した 要らなければ"
                "消してください）",
                name=approved.kept[-1].name,
            )
        return note + _copy_note(path, copy)

    def _back_up_now(self, path: Path, approved: Expected, backed: list[MadeBackup]) -> str:
        """手動の保存で、置き換える前の作品（``approved`` と照らした中身）を控えの置き場へ書く
        一番古い控えは消さない 書いた棚を ``backed`` に入れる 知らせに添える言葉を返す

        許した身元と違えば ``TargetChangedError`` で保存を止める 写せない・書けないときは
        保存は止めずに警告にする（控えのためにいまの作業のほうを失わない）
        """
        # 許した身元の物だけを、控えの棚の中へ直に写す リンクなら行き先の中身（前の版で開ける
        # 写しと同じ物） OS の一時の所を通すと、それを作れないだけで控えが取れない（#650 の
        # 承認の講評 main のほかの控えと同じく棚へ直に書く） 写せない・書けない時は保存を止めずに
        # 控えの警告にする 許した身元との違い（TargetChangedError）だけは止める 警告にすると、
        # 差し替えた物を控えて保存済みにする
        return self._back_up_before(
            path,
            None,
            take=lambda into: snapshot_of(path, approved, None, into=into),
            most=0,
            backed=backed,
        )

    def _back_up_before(
        self,
        path: Path,
        source: Path | None,
        *,
        copied: CopiedOut | None = None,
        take: Take | None = None,
        most: int | None = 1,
        backed: list[MadeBackup] | None = None,
    ) -> str:
        """上書きする前の中身（``source`` か ``take`` が写す物）から世代の控えを取る 知らせに
        添える言葉を返す

        前の版で開ける写しは呼ぶ側が先に取る（:meth:`_save_by_hand` と AI の保存）
        ``take``・``most``・``backed`` は :meth:`_back_up` と同じ 許した身元との違い
        （``TargetChangedError``）は上げる ほかの失敗は警告にする
        """
        try:
            return self._back_up(path, source, copied=copied, take=take, most=most, backed=backed)
        except TargetChangedError:
            raise
        except OSError as exc:
            # 控えが取れなくても保存は止めない 止めると、控えのために
            # いまの作業のほうを失う 容量の上限の整理は、置けた後へ回す保存（``most=0``）なら
            # 呼ぶ側が置けた後に行う ほかはここで行う（控えの結果の有無に関わらず）
            settled = self._backups_settled([]) if most != 0 else ""
            return tr("（バックアップは作れなかった: {error}）", error=exc) + settled

    def _back_up(
        self,
        target: Path,
        source: Path | None = None,
        *,
        copied: CopiedOut | None = None,
        take: Take | None = None,
        most: int | None = 1,
        backed: list[MadeBackup] | None = None,
    ) -> str:
        """上書きする前の中身を、設定の置き場と世代数で控える 知らせる言葉を返す（無ければ空）

        ``take`` は中身を控えの棚へ直に写す関数
        （:func:`~sashimono.core.io.recovery.backup_with_shelf`）

        設定の置き場へ書けなければ既定の置き場へ控え、そのことを保存の知らせに添える
        書けないまま黙ると、本人はバックアップがあると思ったまま無い
        既定の置き場にも書けなければ ``OSError`` をそのまま上げる（呼ぶ側が知らせる）
        ``most`` は 1 回で消す古い控えの数 ``0`` なら消さず、控えを書けたか使い回したらその控え
        （:class:`MadeBackup`）を ``backed`` に入れる
        （入れ替えは :meth:`_settle_backups` が本体を置けた後に行う #650 と同じ）
        """
        preferences = self._preferences
        if not preferences.backup:
            return ""
        keep = preferences.backup_generations
        root = state_root_for(preferences)
        default = default_state_root()
        note = ""
        # 1 回の保存で消すのは入れ替えの 1 本まで 世代数を超えた分は、設定画面で見せて
        # 確かめたときにだけ詰める（置き場を変えた先や、別の窓の設定で超えていても黙って消さない）
        # 入れ替えで消せなかった古い控え 黙らない決まりで、保存の知らせに添える
        stuck: list[Path] = []
        # 入れ替えを置けた後へ回す保存（``most=0``）は、同じ中身の控えを使い回す 断られ続けると、
        # 古い戻り先を守ったまま同じ中身の控えが積もる（#652 の CodeRabbit の講評）
        # 〔バックアップのフォルダを開く〕が見る置き場をすべて渡し、ほかの棚の方が新しければ
        # 使い回さない 使い回した控えは名前の時刻が進まず、開くのが直前の保存の控えの無い棚に
        # なる（#652 の CodeRabbit の指摘）
        reuse = most == 0
        others = recovery_roots(preferences) if reuse else []
        try:
            made = backup_with_shelf(
                target,
                root,
                keep=keep,
                most=most,
                failed=stuck,
                source=source,
                copied=copied,
                reuse=reuse,
                others=others,
                take=take,
            )
        except TargetChangedError:
            # 許した身元と違う物は、既定の置き場へ控え直しても同じ物 控え直さずに止める
            raise
        except OSError as exc:
            if root == default:
                raise
            made = backup_with_shelf(
                target,
                default,
                keep=keep,
                most=most,
                failed=stuck,
                source=source,
                copied=copied,
                reuse=reuse,
                others=others,
                take=take,
            )
            note = tr(
                "（{place} に書けないので、バックアップは既定の置き場 {default} へ: {error}）",
                place=root,
                default=default,
                error=exc,
            )
        if made is not None and made.private:
            # 元の作品を読めた人がいたのに、棚の許しとの重なりで控えを保存した人だけが読める形に
            # なった 置けた事は戻せる事を意味しない 黙ると、戻す人が別の人の時に読めない控えしか
            # 無いと後で分かる
            # （#654 の CodeRabbit の講評）
            note += tr(
                "（バックアップの置き場 {place} の許しと作品の権限の重なりで、控えは自分だけが"
                "読める形になった 戻す人が別の人なら読めないので、置き場の権限を確かめてください"
                " 共有の読む許しがある古い控えは消していない）",
                place=made.shelf.path,
            )
        if most == 0:
            # 入れ替えるのは控えを書けた時だけ、書いた棚（控えの親）を 書けなかった（前の作品が
            # 無い）のに入れ替えると、新しい控えが無いまま古い控えを 1 本消す 棚を書く先から
            # 決め直すと、リンクの行き先から決めた棚と違う棚を入れ替える
            # （#652 の CodeRabbit の指摘）
            # 棚の身元も覚え、置けた後に同じ棚かを照らしてから入れ替える（:func:`trim_backups`）
            # 身元は控えを置いた手で見た物（:func:`backup_with_shelf`） 置いた後に名前で親を
            # 見ると、その間に替えられた控えの無い棚を覚える（#652 の CodeRabbit の講評）
            # 一番新しい控えを使い回した（足していない）時も覚える 世代の入れ替えはしないが、
            # 容量の上限の整理は置けた後に回す（:meth:`_settle_backups`）
            if backed is not None and made is not None:
                backed.append(made)
            return note
        return note + self._backups_settled(stuck, private=made is not None and made.private)

    def _settle_backups(self, target: Path, made: MadeBackup) -> str:
        """本体を置けた後に、控えを書いた棚の古い控えを入れ替え（1 本まで）、容量の上限を整理する

        世代の入れ替えは控えを足した時（``made.added``）だけ 一番新しい控えを使い回した時に
        入れ替えると、保存が済んだだけで世代の総数が減る（#652 の CodeRabbit の講評） 容量の
        上限の整理は使い回した時も行う ほかの棚や退避で上限を超えていても、使い回しで済む
        保存のたびに整理を飛ばすと、上限が効かない（#652 の CodeRabbit の講評）
        知らせに添える言葉を返す 消せなくても保存は済んでいるので警告にする
        """
        stuck: list[Path] = []
        if made.added:
            try:
                trim_backups(
                    target,
                    keep=self._preferences.backup_generations,
                    most=1,
                    failed=stuck,
                    shelf=made.shelf,
                    private=made.private,
                )
            except OSError as exc:
                return tr("（古いバックアップを入れ替えられなかった: {error}）", error=exc)
        return self._backups_settled(stuck, private=made.private)

    def _backups_settled(self, stuck: list[Path], *, private: bool = False) -> str:
        """控えの入れ替えの後に知らせる言葉 消せなかった控えと、上限を超えて片付けた物

        ``private`` は今回の控えを持ち主だけで置いた時 その保存では容量の上限の整理もしない
        古い順に消すと、戻す人が読める最後の世代を、知らせを見て棚を直す前に失う（#654 の
        CodeRabbit の講評） 次に読める形で置けた保存で整理する
        """
        note = ""
        if stuck:
            note += tr("（古いバックアップ {count} 本は消せなかったので残した）", count=len(stuck))
            # 照らして消す途中で残った物（仮のフォルダ）は、本数だけでは見つけられない 場所を
            # 添える 容量の上限を切っていても、この知らせは世代の入れ替えのたびに出る
            # （#667 の CodeRabbit の 2 回目の講評）
            shelters = [path for path in stuck if in_shelter(path)]
            if shelters:
                note += tr(
                    "（照らして消す途中で残った物を {places} に残した）",
                    places=self._noted(shelters),
                )
        if private:
            return note
        # 控えを足したぶん上限を超えうる 超えたら古い物から片付けて、何を消したかを添える
        trimmed = self._trim_state()
        return f"{note}（{trimmed}）" if trimmed else note

    def save_as(self) -> bool:
        suggested = self._path or Path(f"{self._document.project.name}{SUFFIX}")
        name, _ = QFileDialog.getSaveFileName(
            self,
            tr("名前を付けて保存"),
            str(suggested),
            tr("Sashimono Edit プロジェクト ({patterns})", patterns=f"*{SUFFIX}"),
        )
        if not name:
            return False
        # 保存できたときだけ新しい名前に切り替える 先に切り替えると、失敗しても
        # タイトル・次の保存先・退避のメモが、書けなかった場所を指したままになる
        previous = self._path
        if not self._claim(Path(name)):
            return False
        scope = self.model_scope()
        self._path = Path(name)
        try:
            saved = self.save_project()
            if not saved:
                # 元の名前へ戻すのは、元の錠を取り直せたときだけ 取れないまま戻すと、
                # 錠は新しい名前、保存先は元の名前、と食い違う
                if previous is None:
                    self._release_lock()
                    self._path = None
                elif self._claim(previous):
                    self._path = previous
        finally:
            self._redraw_if_scope_changed(scope)
        self._update_title()
        return saved

    def _redraw_if_scope_changed(self, before: ModelScope) -> None:
        """作品の場所が変わって外の AI に使わせてよい場所が変わったら、プレビューを描き直す

        作品のフォルダも範囲に入る 保存先を変えても描き直さないと、前の範囲で読んだ（読まな
        かった）外の AI のモデルの材質のまま描き続ける（#654 の CodeRabbit） 戻した時も最後の
        場所で比べる
        """
        if self.model_scope() != before:
            self._preview.refresh_all()

    def _claim(self, path: Path, *, ask: bool = True) -> bool:
        """このファイルを開いている窓はここ、と錠で示す 別の窓が開いていれば尋ねる

        ``ask`` が偽（AI の開く #349）なら尋ねずに偽を返す 窓を出すと、AI の確かめの欄とは
        別に人が答える窓が増え、答えるまで AI の道具が止まる

        止めはしない 読み返すだけのこともあるので、知らせたうえで本人に選ばせる
        知らせずに開けると、両方で保存したとき後から保存した方が黙って勝つ
        """
        folder = project_presence_dir(path)
        if self._project_lock is not None and self._project_lock.path.parent == folder:
            return True
        if others_holding(folder) and not ask:
            return False
        if others_holding(folder) and self._confirm_unsaved:
            answer = QMessageBox.warning(
                self,
                tr("別の窓で開いています"),
                tr(
                    "{name} は別の Sashimono の窓で開かれています\n"
                    "両方で保存すると、あとから保存した方の内容だけが残ります",
                    name=path.name,
                ),
                QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Open:
                return False
        # 「それでも開く」でも自分の錠は置く 置かないと、先の窓が閉じたあとに
        # 開いた窓からこの窓が見えない
        self._release_lock()
        self._project_lock = hold_new(folder)
        return True

    def _release_lock(self) -> None:
        if self._project_lock is not None:
            self._project_lock.release()
            self._project_lock = None

    def open_backup_folder(self) -> None:
        """控えは %LOCALAPPDATA% の奥にあり、場所を知らないと辿り着けない"""
        if self._path is None:
            self.statusBar().showMessage(
                tr("まだ保存していないので、バックアップはありません"), 5000
            )
            return
        # 設定の置き場・既定の置き場・前に使った置き場（覚えた置き場）のうち、使える控えの
        # いちばん新しい方を開く 設定の置き場へ書けなかった保存の控えは既定の側にあり、
        # 置き場を変える前の控えは前の置き場に残る（移さない決まり） 探さないと、控えが
        # あるのに「ありません」と出る フォルダがあるかで決めると、空のフォルダや古い控え
        # しか無い方を開き、正しい控えへたどり着けない
        folder = latest_backup_folder(self._path, recovery_roots(self._preferences))
        if folder is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
            return
        self.statusBar().showMessage(tr("バックアップは上書き保存したときに作られます"), 5000)

    def edit_settings(self) -> None:
        """プロジェクト設定を開く 解像度と重ね合わせの方法と編集の方針（#343）を変えられる"""
        from sashimono.ui.project_settings_dialog import ProjectSettingsDialog

        settings = self._document.project.settings
        guide = self._document.project.style_guide
        dialog = ProjectSettingsDialog(settings, self, guide=guide)
        answer = dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()
        if answer != QDialog.DialogCode.Accepted:
            return
        chosen = dialog.settings()
        commands: list[Command] = []
        if chosen.resolution != settings.resolution:
            commands.append(SetResolution(chosen.width, chosen.height))
        if chosen.blending != settings.blending:
            commands.append(SetBlending(chosen.blending))
        if dialog.style_guide() != guide:
            commands.append(SetStyleGuide(dialog.style_guide()))
        # 1 回の OK で変えたものは 1 回の取り消しで戻す 分けると、取り消しの途中で
        # 解像度だけ戻った、見たことのない組み合わせを通る
        self.execute_all(commands, tr_later("プロジェクト設定を変更"))

    def switch_layer_mode(self) -> bool:
        """置き方の方式を、今と逆の方式へ切り替える 置いてあるトラックも変換するかを毎回尋ねる

        変換はメインとすべてのシーンに掛かるので、開いているシーンの中へ包まずに実行する
        （:meth:`execute_all` は包む） 包むと、開いているシーンだけが変わり、メインは
        前の方式のまま残る 方式と変換は 1 回の取り消しで戻す

        変えたら真 やめたとき・断られたときは偽
        """
        from sashimono.ui.layer_mode_dialog import LayerModeDialog

        project = self._document.project
        target = (
            LayerMode.SEPARATED
            if project.settings.layer_mode == LayerMode.MIXED
            else LayerMode.MIXED
        )
        sound_kinds = effect_registry.sound_kinds()
        conversion = convert_layers(project, target, sound_kinds)
        dialog = LayerModeDialog(
            target, conversion.notices, self, convertible=conversion.project is not project
        )
        answer = dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()
        if answer != QDialog.DialogCode.Accepted or dialog.convert is None:
            return False
        commands = switch_layer_mode(
            project, target, convert=dialog.convert, sound_kinds=sound_kinds
        )
        label = (
            tr_later("置き方の方式を切り替えて変換")
            if dialog.convert
            else tr_later("置き方の方式を切り替え")
        )
        try:
            with self._document.checkpoint(label, by=Author.PERSON):
                for command in commands:
                    self._document.execute(command)
        except (ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 4000)
            self._on_project_changed()
            return False
        self._on_project_changed()
        return True

    def reframe_project(self) -> bool:
        """〔縦の作品に作り替える…〕 AI の道具 ``reframe`` と同じ所を通す（#334）

        命令は :func:`plan_reframe` が組む

        窓の既定は本人の設定で、窓で変えた値はその 1 回だけ 作り替えはメインとすべてのシーンに
        掛かるので、開いているシーンの中へ包まずに実行する（:meth:`switch_layer_mode` と同じ）
        人の段として取り消し 1 回で戻る

        背景の動画の場面の解析が終わっていなければ、解析を頼んで何も変えない 途中までの並びで
        作ると、読んでいない所の枠が真ん中に止まり、やり直しても直らない（AI の道具と同じ決まり）
        変えたら真 やめたとき・待つとき・断られたときは偽

        顔の位置（#407）は、窓で使うと選んでいて画面の解析の部品が入っていれば頼む 調べ終えて
        いない素材は待たずに動きと肌色だけで作り、ステータスバーでそう知らせる（AI の道具と同じ
        言葉 :func:`face_summary`）
        """
        choice = ask_reframe(self, self._preferences.reframe_style)
        if choice is None:
            return False
        project = self._document.project
        width, height = choice.resolution
        if (width, height) == project.settings.resolution:
            self.statusBar().showMessage(
                tr("作品はもう {width}x{height} です", width=width, height=height), 4000
            )
            return False
        media = [] if choice.follow == CENTER else tracked_media(project)
        for item in media:
            self._analyzer.request_scenes(item, on_ready=self._on_analysis_ready)
        wanted = choice.faces and bool(media)
        parts = wanted and VISION_PACK.status().ready
        if parts:
            for item in media:
                self._screen.request(item, ScreenKind.FACES)
        gathered = gather_signals(media, self._analyzer.scene_state)
        if gathered.waiting:
            self.statusBar().showMessage(
                tr(
                    "被写体を見積もる解析が終わっていない素材が {count} 本あります"
                    " 解析が終わってからもう一度作り替えてください"
                    "（枠の動かし方を「追わずに真ん中を切り出す」にすると待たずに作れます）",
                    count=len(gathered.waiting),
                ),
                8000,
            )
            return False
        request = ReframeRequest(
            width, height, choice.follow, choice.smooth_ms, self._preferences.subtitle_wrap_share
        )
        found: GatheredFaces | None = None
        if parts:
            found = gather_faces(media, lambda item: self._screen.state(item, ScreenKind.FACES))
        try:
            plan = plan_reframe(
                project, request, gathered.signals, None if found is None else found.reports
            )
            with self._document.checkpoint(
                fill_later("縦の作品に作り替え: {width}x{height}", width=width, height=height),
                by=Author.PERSON,
            ):
                for command in plan.commands:
                    self._document.execute(command)
        except (ReframeError, ValueError, KeyError) as exc:
            self.statusBar().showMessage(tr_error(exc), 8000)
            self._on_project_changed()
            return False
        self._on_project_changed()
        notes: list[str] = []
        faces = face_summary(
            plan,
            follow=choice.follow,
            wanted=choice.faces,
            videos=len(media),
            parts_ready=parts,
            gathered=found,
        )
        if faces.status not in (FACES_CENTER, FACES_OFF):
            # 顔を使ったか・使えなかった訳を出す 黙ると、部品を入れていない人は顔を見ていると
            # 思い込み、調べている途中の人は作り直せば良くなることに気付かず、追う動画の無い
            # 作品では被写体を追ったと思い込む 真ん中の切り出しと顔を切ったのは、いま窓で本人が
            # 選んだ事なので繰り返さない（AI の道具は選んだのが AI なので、どの訳も返事に載せる）
            notes.append(faces.note)
        if gathered.untracked:
            # 解析できなかった素材（壊れた・読めない）は真ん中を切り出して作り替える
            # 断ると、読めない
            # 素材が 1 本あるだけで作品ごと作り替えられない 黙ると人は追えていないことに気付かない
            # （AI の道具は返事の untracked_media で同じことを知らせる）
            notes.append(
                tr(
                    "場面の解析ができなかった素材 {count} 本は、被写体を追わずに"
                    "真ん中を切り出しました",
                    count=len(gathered.untracked),
                )
            )
        if plan.skipped:
            notes.append(
                tr(
                    "作り替えられなかったクリップが {count} 本あります（{reasons}）",
                    count=len(plan.skipped),
                    reasons=" / ".join(reason for _clip, reason in plan.skipped[:3]),
                )
            )
        if notes:
            self.statusBar().showMessage(" ".join(notes), 8000)
        return True

    # --- 退避と復元 ---

    def autosave(self) -> None:
        """保存していない変更を退避する タイマーから呼ばれる

        前回から変わっていなければ書かない 放置しているあいだ 30 秒ごとに
        同じ中身を書き直すのは、ディスクを傷めるだけで何も守らない
        """
        project = self._document.project
        if project is self._autosaved:
            return
        try:
            self._write_recovery(project)
        except OSError as exc:
            if not self._fall_back_recovery(exc, project):
                self.statusBar().showMessage(tr("自動退避に失敗した: {error}", error=exc), 5000)
                return
        self._autosaved = project
        # 前に覚えられなかった置き場を覚え直す 退避を書けた今なら、落ちたときに探す所に要る
        for root in list(self._unremembered):
            self._remember_root(root)

    def _write_recovery(self, project: Project, session: RecoverySession | None = None) -> None:
        target = session if session is not None else self._recovery
        if self.is_modified:
            target.save(project, self._path)
        else:
            target.clear()

    def _fall_back_recovery(self, exc: OSError, project: Project) -> bool:
        """選んだ置き場へ退避を書けなくなった（ドライブを抜いた・回線が切れた・満杯）

        この起動の残りは既定の置き場へ書く 既定の置き場へ書けたら真 書けなければ偽
        書けない所へ 30 秒ごとに書きに行き続けると、退避が黙って止まったままになる

        既定の置き場へ ``project`` を書き終えてから、前の置き場のセッションを閉じる
        閉じると前の置き場の退避（最後に書けた中身）を消すので、先に閉じて既定の側も
        書けないと、どちらにも何も残らない
        """
        default = default_state_root()
        if self._recovery_root == default:
            return False
        try:
            replacement = RecoverySession(default)
        except (OSError, RuntimeError):
            return False
        try:
            self._write_recovery(project, replacement)
        except OSError:
            # 既定の側にも書けない 前の置き場のセッション（最後に書けた退避）を残して続ける
            with contextlib.suppress(OSError):
                replacement.close()
            return False
        failed, self._recovery = self._recovery, replacement
        failed_root, self._recovery_root = self._recovery_root, default
        # 書けない置き場の錠を手放す 古い退避を消しに行って失敗しても（書けない所なので）
        # 既定の側に新しい退避があるので困らない
        with contextlib.suppress(OSError):
            failed.close()
        self._tell_state_fallback(failed_root, default, exc)
        return True

    def offer_recovery(self) -> None:
        """前回落ちた作業が残っていれば、復元するか尋ねる 起動の直後に呼ぶ

        尋ね終えてから、日数と容量の上限で片付ける 先に片付けると、本人が一度も
        見ていない落ちた作業を消しうる
        """
        # 設定の置き場と既定の置き場に加え、前に退避を書いた置き場も探す 置き場を変えた後に
        # 古い置き場へ書いた退避（新しい置き場へ書けずに戻した など）を見失わないため
        roots = recovery_roots(self._preferences)
        self._ask_recovery(roots)
        self._tidy_state(roots)
        # 退避が 1 つも残っていない古い置き場は忘れる 覚えたままだと、使わなくなった
        # 置き場（抜いたドライブなど）を起動のたびに探しに行く
        with contextlib.suppress(OSError):
            forget_empty_roots([*state_roots(self._preferences), self._recovery_root])

    def _ask_recovery(self, roots: list[Path]) -> None:
        from sashimono.ui.recovery_dialog import RecoveryDialog

        while entries := find_orphans_in(roots):
            dialog = RecoveryDialog(entries, self, field_lua_allowed=self._preferences.ai_field_lua)
            answer = dialog.exec()
            # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
            # この後で結果を読む間は残る
            dialog.deleteLater()
            # 一覧に出した物は勧めた 印を付けられなくても（置き場が書けない）片付けの側が
            # 消さないだけで困らない
            for shown in entries:
                if not shown.offered:
                    self._first_offered.add(shown.path)
                with contextlib.suppress(OSError):
                    mark_offered(shown)
            if answer != QDialog.DialogCode.Accepted or dialog.choice is None:
                return
            action, entry = dialog.choice
            if action == "discard":
                try:
                    discard(entry)
                except OSError as exc:
                    # 消せない物を残したまま窓を出し直すと、同じ 1 件を何度も尋ねる
                    self.statusBar().showMessage(
                        tr("退避を捨てられなかった: {error}", error=exc), 15000
                    )
                    return
                continue
            self.restore_recovery(entry)
            return

    def _tidy_state(self, roots: list[Path]) -> None:
        """日数を過ぎた残りの退避と、容量の上限を超えた古い物を片付けて知らせる"""
        # 1 件消せなくても続ける 消せた物と消せなかった物の両方を知らせる
        # （途中で止めると、それまでに消した物が知らされない）
        left: list[RecoveryEntry] = []
        try:
            tidied = tidy_orphans(roots, self._preferences.recovery_keep_days, failed=left)
        except OSError:
            # 退避を探す所で読めなかった 何も消していない
            tidied = []
        notes = []
        if tidied:
            notes.append(
                tr(
                    "{days} 日より前に落ちた作業の退避を {count} 件片付けた",
                    days=self._preferences.recovery_keep_days,
                    count=len(tidied),
                )
            )
        if left:
            notes.append(tr("落ちた作業の退避 {count} 件は消せなかったので残した", count=len(left)))
        trimmed = self._trim_state()
        if trimmed:
            notes.append(trimmed)
        if notes:
            self.statusBar().showMessage(tr(" ／ ").join(notes), 15000)

    def _trim_state(self) -> str:
        """容量の上限を超えていれば古い物から片付ける 知らせる言葉を返す（無ければ空）

        上限を入れた後の、上書き保存と起動のときの片付け 上限は入れるときに消える物を
        見せて確かめてあり、その後は決まりとして古い物から消し、消した物を必ず知らせる
        """
        limit_mb = self._preferences.state_limit_mb
        if limit_mb <= 0:
            return ""
        items: list[TrimItem] = []
        failed: list[TrimItem] = []
        left: list[Path] = []
        for root in state_roots(self._preferences):
            # 1 件消せなくても trim_state は続けて、消せた物を返す ここで包むのは、
            # 置き場そのものを読めない（消す前に止まり、何も消していない）ときだけ
            with contextlib.suppress(OSError):
                items.extend(
                    trim_state(
                        limit_mb * 1024 * 1024,
                        root,
                        failed=failed,
                        spare=self._first_offered,
                        left=left,
                    )
                )
        self._noted(left)
        return _removal_note(
            tr("容量の上限 {limit}MB を超えたので片付けた", limit=limit_mb), items, failed, left
        )

    def warn_on_start(self, text: str) -> None:
        """起動の引数で渡された作品を開けなかった訳を窓で出す（退けた作品の場所を含む PR #565）"""
        QMessageBox.warning(self, tr("作品を開けない"), text)

    def restore_recovery(self, entry: RecoveryEntry) -> bool:
        """退避を開く 保存はしないので、開いた直後は「変更あり」になる

        元の退避は、この起動の退避へ書き写してから捨てる 先に捨てると、
        書き写す前に落ちたときに何も残らない
        """
        try:
            project = load_project(entry.path)
        except ProjectFileError as exc:
            QMessageBox.warning(self, tr("復元できない"), str(exc))
            return False
        # load_project は「無題」をファイル名で置き換える 退避のファイル名は
        # 意味の無い英数字なので、退避したときの名前へ戻す
        project = project.renamed(entry.name)
        # 欄の Lua を止める値は本文に無いので、退避のメモから戻す（PR #649 の 42 回目の
        # レビュー） 戻さないと、AI が開いて止めた作品が、落ちた後の復元で走り出す 許す設定で
        # 書き換えない（43 回目） 許す設定は描く時に上で効くので、入なら走る 書き換えると退避し
        # 直したメモからも止める値が消え、後で許す設定を切っても止めた状態へ戻れない
        project = replace(project, field_lua_held=entry.field_lua_held)
        if entry.source is not None and not self._claim(entry.source):
            return False

        self._playback.stop()
        previous = self._document.project
        self._document.reset(project)
        self._leave_project(previous)
        self._path = entry.source
        self._saved = None
        self._on_project_changed()
        self._seek(0)
        self._proxy_asked.clear()
        for media in project.media:
            self._request_analysis(media)
        self._request_all_proxies()
        self._freeze_long_lived()

        self.autosave()
        note = ""
        if self._autosaved is project:
            try:
                discard(entry)
            except OSError:
                # 写した後の元を消せなかった 次の起動でもう 1 度勧められるだけで、作業は失わない
                note = tr("（元の退避は消せなかったので、次の起動でもう 1 度尋ねます）")
        self.statusBar().showMessage(
            tr("前回の作業を復元した まだ保存していません{note}", note=note), 6000
        )
        return True

    def export(self) -> None:
        self._playback.stop()
        dialog = ExportDialog(
            self._document.project,
            self,
            pipeline_depth=self._preferences.export_pipeline_depth,
            decode_threads=self._preferences.decode_threads,
            scene_name=self._active_scene_name(),
            smooth_history=self._preferences.smooth_audio_motion,
            gpu_color=self._preferences.export_gpu_color,
            folder=self.export_folder,
            chapters=self._preferences.export_chapters,
            encoder_priority=self._preferences.encoder_priority,
            bitrate=self._preferences.export_bitrate,
            separate_process=self._preferences.export_process,
            export_format=self._preferences.export_format,
        )
        self._person_export = dialog
        try:
            dialog.exec()
        finally:
            self._person_export = None
        if dialog.embeds_chapters != self._preferences.export_chapters:
            # 窓で替えた章の埋め方を覚える 覚えないと、要らない人は書き出すたびに切り直す
            # 書き出さずに閉じても覚える 窓で選んだ時点で、本人の好みはそちらと分かる
            self._remember_preferences(
                replace(self._preferences, export_chapters=dialog.embeds_chapters)
            )
        if dialog.chosen_format != self._preferences.export_format:
            # 窓で最後に選んだ形式を覚える（#527） 章の埋め方と同じく、書き出さずに閉じても覚える
            self._remember_preferences(
                replace(self._preferences, export_format=dialog.chosen_format)
            )
        folder = dialog.started_folder
        if (
            folder is not None
            and folder.is_absolute()
            and str(folder) != self._preferences.export_folder
        ):
            # 人が選んで書き出したフォルダを覚える 次の書き出しの窓の初めの場所になり、
            # AI アシスタントもここへは書ける（2026-10-14 利用者の決定 #350）
            self._remember_preferences(replace(self._preferences, export_folder=str(folder)))
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()

    # --- 持ち出し用パッケージ（#423）---

    def export_package(self) -> None:
        """〔持ち出し用に書き出す…〕 作品と素材を 1 つのファイルにまとめる（裏で回す）"""
        if self._package.running:
            QMessageBox.information(
                self,
                tr("持ち出し用に書き出す"),
                tr("持ち出し用パッケージの書き出しか展開がもう走っています"),
            )
            return
        self._playback.stop()
        project = self._document.project
        folder = (
            self._path.parent if self._path is not None else (self.export_folder or Path.home())
        )
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", project.name).strip(" .") or tr("作品")
        dialog = PackageExportDialog(
            self._preferences,
            folder / f"{stem}{PACKAGE_SUFFIX}",
            self,
            editing=editing_media(project),
            notes=sum(
                len(timeline.notes)
                for timeline in (project.timeline, *(scene.timeline for scene in project.scenes))
            ),
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            # 窓で選んだ物を覚える 次に開いた窓の初めの値になる
            self._remember_preferences(dialog.remembered(self._preferences))
            target, options = dialog.target(), dialog.options()
        finally:
            dialog.deleteLater()
        # 確かめたときの書き出し先を覚え、書き終えて名前を付ける所で照らす 書いている数分の間に
        # 同じ名前が現れたり置き換えを許したファイルが差し替わったりすると、許していない物を
        # 置き換える（作品の保存と同じ #449 の CodeRabbit の指摘）
        approved = expect_now(target)
        if approved.identity is not None:
            answer = QMessageBox.question(
                self,
                tr("持ち出し用に書き出す"),
                tr(
                    "{path} はもうあります 置き換えますか（書き終えるまで前のファイルは残ります）",
                    path=target,
                ),
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._start_package_export(
            project,
            target,
            options,
            expect=replace(approved, keep=self._preferences.backup_generations),
            check=None,
        )

    def open_package(self) -> None:
        """〔持ち出し用パッケージを開く…〕 作業用のフォルダへ展開して普段の作品として開く"""
        if self._package.running:
            QMessageBox.information(
                self,
                tr("持ち出し用パッケージを開く"),
                tr("持ち出し用パッケージの書き出しか展開がもう走っています"),
            )
            return
        if not self._confirm_discard():
            return
        name, _ = QFileDialog.getOpenFileName(
            self,
            tr("持ち出し用パッケージを開く"),
            "",
            tr("Sashimono Edit 持ち出し用パッケージ ({patterns})", patterns=f"*{PACKAGE_SUFFIX}"),
        )
        if name:
            self._start_package_open(Path(name), by_assistant=False)

    def _start_package_export(
        self,
        project: Project,
        target: Path,
        options: PackOptions,
        *,
        expect: Expected | None,
        check: Callable[[], Path] | None,
        by_assistant: bool = False,
    ) -> None:
        """書き出しを裏で始める ``check`` を渡すと、書き出し先のフォルダを持ったまま書く（AI）

        書き終えるまで数分かかる その間にフォルダや名前を差し替えられて、確かめていない所へ
        書かないよう、AI の書き出しはフォルダを開いたまま持ち、持った後にもう 1 度確かめる
        （:func:`~sashimono.ai.safety.pinned` AI の書き出し #327 と同じ）
        """
        scratch = userdirs.cache_root() / "package-scratch"
        # 外の AI が置いたモデルの MTL と絵は、描く側と同じ範囲で収める 書き出しの途中で設定を
        # 変えても、始めた時の範囲で最後まで決める（裏のスレッドから設定を読まない）
        scope = self.model_scope()
        # 作り始めた後に外の AI の素材の許しを取り消されたら、収めたまま置かない（書き出しと同じ
        # 見張り :class:`ScopeGuard`）
        guard = ScopeGuard()

        def work(progress: Callable[[float, str], None], cancelled: Callable[[], bool]) -> object:
            def write(path: Path) -> PackResult:
                return write_package(
                    project,
                    path,
                    options,
                    scratch=scratch,
                    progress=progress,
                    cancelled=cancelled,
                    expect=expect,
                    scope=scope,
                    guard=guard,
                )

            if check is None:
                return write(target)
            with pinned(check) as path:
                if os.path.normcase(str(path)) != os.path.normcase(str(target)):
                    raise ToolError(
                        fill_later(
                            "書き出し先が確かめた時と変わりました: {target} → {path}",
                            target=target,
                            path=path,
                        )
                    )
                return write(path)

        self._package.start("export", target, work, by_assistant=by_assistant)

    def _start_package_open(self, package: Path, *, by_assistant: bool) -> None:
        """展開を裏で始める 終わったら :meth:`_package_ended` が作品へ差し替える"""
        root = package_root(self._preferences)
        # 始めたときに開いていた作品 展開している間に別の作品を開いたら、終わっても差し替えない
        self._package_from = self._document.generation
        # 選んだときのパッケージの身元 展開では開いた物をこれと照らし、違えば開かない
        # 選んでから裏で開くまでに差し替えられると、人が選んでいない物を展開する
        chosen = expect_now(package)

        def work(progress: Callable[[float, str], None], cancelled: Callable[[], bool]) -> object:
            return unpack_package(
                package, root, progress=progress, cancelled=cancelled, expect=chosen
            )

        self._package.start("open", package, work, by_assistant=by_assistant)

    def _package_ended(self, kind: str, result: object) -> None:
        """書き出しか展開が終わった 展開なら作品へ差し替え、入れなかった物・足りない物を知らせる"""
        job = self._package
        status = job.status()
        if result is None:
            if status.get("state") == "failed" and not job.by_assistant:
                QMessageBox.warning(
                    self, tr("持ち出し用パッケージ"), str(status.get("message", ""))
                )
            return
        if kind == "export" and isinstance(result, PackResult):
            summary = packed_summary(result)
            # 知らせに並ぶスクリプトとファイルの名前は、作品の外の名前（元の PC のフォルダの
            # 名前やユーザー名を含みうる） 様子（package_status）で AI へ渡るので、名前を送らない
            # と決めた人の所では伏せ字の表に入れて伏せる（#342 #449 の CodeRabbit の指摘）
            job.remember(
                *result.scripts,
                *result.metadata_kept,
                *result.whole_instead,
                *result.missing_files,
                *result.unused_media,
                *result.withheld_model_files,
            )
            job.note(summary)
            if not job.by_assistant:
                QMessageBox.information(self, tr("持ち出し用に書き出しました"), summary)
            return
        if kind != "open" or not isinstance(result, OpenedPackage):
            return
        opened = result
        # 展開した先の場所は様子の文に載る 開いても開かなくても伏せ字の表に入れる
        job.remember(str(opened.folder), str(opened.project_path))
        if self._document.generation != self._package_from:
            # 展開している間に別の作品を開いた 黙って差し替えると、その作品から離れてしまう
            # （#449 の CodeRabbit の指摘）
            job.note(
                tr(
                    "展開しました（{folder}）が、その間に別の作品を開いたので開いていません"
                    " 開くなら〔開く…〕で展開した作品を選んでください",
                    folder=opened.folder,
                )
            )
            return
        # 展開している間に編集した物を黙って捨てない 人には尋ね、AI の展開なら開かずに知らせる
        if self.is_modified and (job.by_assistant or not self._confirm_discard()):
            job.note(
                tr(
                    "展開しました（{folder}）が、保存していない変更があるので開いていません"
                    " 開くなら〔開く…〕で展開した作品を選んでください",
                    folder=opened.folder,
                )
            )
            return
        if not self._claim(opened.project_path, ask=not job.by_assistant):
            job.note(
                tr(
                    "展開しました（{folder}）が、別の窓で開いているので開いていません",
                    folder=opened.folder,
                )
            )
            return
        self._adopt_opened(
            opened.project, opened.project_path, notice=False, by_assistant=job.by_assistant
        )
        lacking = opened_summary(opened)
        job.note(
            tr("開きました: {path}", path=opened.project_path) + (f"\n{lacking}" if lacking else "")
        )
        if lacking and not job.by_assistant:
            QMessageBox.information(self, tr("持ち出し用パッケージを開きました"), lacking)

    def _show_package(self) -> None:
        """パッケージの進み具合をステータスバーへ出す 終わったら知らせて隠す"""
        job = self._package
        indicator = self._package_indicator
        if job.running:
            text, fraction = job.progress_text()
            indicator.show_progress(
                f"{text} {round(fraction * 100)}%", fraction, tooltip=str(job.status().get("path"))
            )
            return
        if not indicator.isHidden():
            indicator.hide()
            # 状態の文は AI へも返すので日本語で持つ 人の画面に出す所でだけ訳す（#583）
            message = _shown_message(job.status().get("message", "")).split("\n", 1)[0]
            self.statusBar().showMessage(message, 8000)

    def _active_scene_name(self) -> str | None:
        """開いているシーンの名前 メインなら ``None``"""
        if self._active_scene is None:
            return None
        scene = self._document.project.find_scene(self._active_scene)
        return scene.name if scene is not None else None

    # --- AviUtl 互換 ---

    def import_exo(self) -> None:
        """``.exo`` / ``.exa`` と AviUtl2 の ``.aup2`` をタイムラインへ読み込む

        参照している素材は先に読み込んでから対応付ける 素材が見つからなくても
        止めない テキストや図形だけでも入る方が使い出がある
        """
        from sashimono.compat.aviutl.exo import ExoParseError
        from sashimono.compat.aviutl.motion import bake_budget
        from sashimono.compat.looks import aviutl_file_commands
        from sashimono.core.io.serialize import too_large_to_save

        name, _ = QFileDialog.getOpenFileName(
            self, tr("AviUtl のオブジェクトを読み込む"), "", tr(EXO_FILTER)
        )
        if not name:
            return

        source = Path(name)
        if source.suffix.lower() == ".aup2" and self._active_scene is not None:
            # .aup2 はルートをメインへ、ほかのシーンをシーンとして足す 開いているシーンで当てると
            # 全部がそのシーンの中へ包まれ、ルートの物がシーンの中へ入る（PR #590 の CodeRabbit の
            # 指摘） .exo は今までどおり開いているタイムラインへ置く
            QMessageBox.information(
                self,
                tr("読み込めない"),
                tr("AviUtl2 のプロジェクトはメインを開いてから読み込んでください"),
            )
            return
        # 素材の開き方は _probe_or_none（このモジュールの probe_media を引く 試験が差し替える）
        # 素材の登録と配置は 1 回の Undo にまとめてある（AI の道具 import_objects と同じ手順）
        # .aup2 はルートのシーンをメインへ、ほかのシーンはシーンとして足す（:func:`aup2_commands`）
        try:
            # 焼く枠を外で開いて、この読み込みで止めた数を受け取る（中の枠はこれを使う）
            with bake_budget() as tally:
                found, commands, count = aviutl_file_commands(
                    source, self.view_project, _probe_or_none
                )
        except ExoParseError as exc:
            QMessageBox.warning(self, tr("読み込めない"), str(exc))
            return
        if not commands:
            self.statusBar().showMessage(tr("読み込めるオブジェクトがありませんでした"), 5000)
            return

        if not self.execute_all(
            commands, fill_later("AviUtl から読み込み: {name}", name=source.name)
        ):
            # 断られた理由は execute_all がステータスバーに出している 上書きしない
            return
        # 解析と控えは取り消しても止まらない 入ったことを確かめてから頼む
        for media in found.items:
            self._request_analysis(media)
            self._request_proxy(media)
        note = tr("{name} から {count} 個を読み込んだ", name=source.name, count=count)
        if found.missing:
            note += tr("（素材 {count} 件が見つかりません）", count=len(found.missing))
        if tally.stopped:
            # 止めた事は互換性レポートにも残るが、開かないと気付けない 動くはずの物が止まって
            # 入ったことを、読み込みの終わりの知らせで伝える（PR #647）
            note += tr(
                "（動きの点が多すぎて {count} 項目を止めました 詳しくは互換性レポート）",
                count=tally.stopped,
            )
        too_large: bool | None = False
        if tally.grew:
            too_large = too_large_to_save(self.document.project, saved_at=self._path)
        if too_large:
            # 回る動きを焼いた点や補間移動の曲線で作品が保存の上限を越えると、読み込めたのに
            # 保存で断られる
            # 読み込みの終わりに伝えて、減らすか取り消すかを選べるようにする（PR #647）
            note += tr("（作品が保存できる大きさを越えました 減らすか取り消してください）")
        elif too_large is None:
            # 測れなくても置けてはいる 置けたことを伝えたうえで、保存できるか分からないと添える
            note += tr("（作品が保存できる大きさか測れませんでした）")
        self.statusBar().showMessage(note, 6000)

    def show_library(self) -> None:
        """プリセットと自作のエイリアスの一覧を開く 整理だけで、当てる・置く先は持たない

        置き場はタイムラインの〔追加〕と同じ物を使う（試験で差し替えた置き場も同じに見える）
        """
        from sashimono.core.io.library import PRESET
        from sashimono.ui.library_dialog import open_library

        open_library(
            self,
            self.look_library(),
            kind=PRESET,
            # 〔いまのクリップで上書き〕は設定パネルが見ているクリップ（選んでいれば）
            capture=self._inspector.capture_look,
        )

    def show_templates(self) -> None:
        """テンプレートの棚を開いて、選ばれたものを反映する

        「置く」と「着せる」で行き先が違うだけで、どちらも 1 回の Undo で戻る
        """
        from sashimono.compat.catalog import restyle
        from sashimono.compat.looks import restyle_refusal
        from sashimono.ui.template_dialog import TemplateDialog

        dialog = TemplateDialog(parent=self, rate=self.project.rate)
        answer = dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()
        if answer != QDialog.DialogCode.Accepted or dialog.choice is None:
            return

        action, objects = dialog.choice
        if dialog.entry is not None and dialog.rate != self.project.rate:
            # 棚の窓が開いている間も読み込みは進み、空の作品に最初の動画が入ると作品のレートが
            # 変わる 読み直さないと、秒で書かれたフェードが前のレートの長さで入る
            reread = self._load_template(dialog.entry)
            if reread is None:
                return
            objects = reread
        if action == "restyle":
            clip_id = self.selected_clip
            located = (
                self.view_project.timeline.locate_clip(clip_id) if clip_id is not None else None
            )
            if located is None:
                self.statusBar().showMessage(tr("先にテキストのクリップを選んでください"), 5000)
                return
            commands = restyle(objects, located[1], keep_wrap=self._preferences.restyle_keep_wrap)
            if not commands:
                # 理由は AI の道具 apply_template と同じ文 効果を読めなかった効果だけの物まで
                # 「テキストにしか」と出すと、テキストを選び直しても直らない
                self.statusBar().showMessage(restyle_refusal(objects, located[1]), 5000)
                return
            if not self.execute_all(commands, tr_later("テンプレートを適用")):
                # 断られた理由は execute_all がステータスバーに出している 上書きしない
                return
            self.statusBar().showMessage(tr("テンプレートを適用した（文字と長さはそのまま）"), 5000)
            return

        self._place_template(objects, dialog.origin, self._timeline.playhead)

    def place_template_entry(self, entry: object, frame: int, track_id: str = "") -> bool:
        """棚のテンプレートを ``frame`` へ置く タイムラインの右クリックの〔追加〕から

        ``track_id`` は右クリックしたトラック 置く物が 1 つでそこが空いていればそこへ、
        そうでなければ棚のダイアログから置くときと同じく元のレイヤーの並びで置く
        何個もの物を 1 本のトラックへ置くと、重なった所で断られる
        """
        from sashimono.compat.catalog import TemplateEntry

        if not isinstance(entry, TemplateEntry):
            return False
        # 読んでから置くまで画面へ戻らないので、間に作品のレートは変わらない
        objects = self._load_template(entry)
        if objects is None:
            return False
        return self._place_template(
            objects, entry.path.parent, frame, TrackId(track_id) if track_id else None
        )

    def _load_template(self, entry: TemplateEntry) -> list[MappedObject] | None:
        """棚の 1 本を今の作品のレートで読む 読めなければ理由をステータスバーに出して ``None``"""
        from sashimono.compat.catalog import TemplateError

        try:
            return entry.load(rate=self.project.rate)
        except (*TemplateError, OSError) as exc:
            self.statusBar().showMessage(
                tr("{name} を読み込めません: {error}", name=entry.label, error=exc), 6000
            )
            return None

    def _place_template(
        self,
        objects: list[MappedObject],
        near: Path | None,
        frame: int,
        track_id: TrackId | None = None,
    ) -> bool:
        from sashimono.compat.looks import template_placement

        # 置き方（素材の登録・右クリックしたトラックへ置けるか）は AI の道具 place_template と
        # 同じ手順を通す
        placement = template_placement(
            objects, self.view_project, frame, _probe_or_none, near=near, track_id=track_id
        )
        plan = placement.plan
        commands = list(placement.commands)
        if not commands:
            self.statusBar().showMessage(tr("置けるオブジェクトがありませんでした"), 5000)
            return False
        # 素材の登録と配置を 1 回の Undo にまとめてある 分けると、戻したときに
        # 使われていない素材だけが一覧に残る
        if not self.execute_all(commands, tr_later("テンプレートを配置")):
            return False
        # 置いた物を選ぶ 右クリックのほかの〔追加〕と同じく、設定パネルがすぐ開く
        landed = [
            c for c in placement.placed if self.view_project.timeline.locate_clip(c) is not None
        ]
        if landed:
            self._timeline.set_selection(landed)
        for media in plan.added:
            self._request_analysis(media)
            self._request_proxy(media)
        note = tr("{count} 個を置いた", count=len(placement.placed))
        if plan.missing:
            # 見つからないものと、見つかっても開けなかったものの両方を数えている
            note += tr("（素材 {count} 件が見つからないか開けません）", count=len(plan.missing))
        self.statusBar().showMessage(note, 6000)
        return True

    def rescan_scripts(self) -> None:
        """スクリプトのフォルダを読み直す"""
        count = self.reload_scripts()
        self.statusBar().showMessage(tr("スクリプトを {count} 本読み込んだ", count=count), 4000)

    def _rescan_builtin_scripts(self) -> None:
        """本体の台本の置き場を変えたので一覧を読み直す（#593）

        一覧は差し替えずに中身を読み直す 描画係は一覧そのものを握っており、差し替えると
        プレビューが古い一覧を引き続ける
        """
        from sashimono.compat.aviutl.catalog import builtin_script_folder, script_catalog

        found = script_catalog().rescan_builtin(builtin_script_folder())
        if found:
            # 本体が分からないうちに読んだ .aup2 の場面切り替えは、真ん中で入れ替える形で
            # 作品に入っている 台本を後から見つけても置き換わらないので、読み直しを促す
            self.statusBar().showMessage(
                tr(
                    "AviUtl2 本体のシーンチェンジを {count} 本読みました すでに読み込んだ"
                    " .aup2 の場面切り替えは、読み込み直すと本体の台本で描きます",
                    count=found,
                ),
                15000,
            )

    def reload_scripts(self) -> int:
        """置き場の AviUtl スクリプトを読み直し、読み込んだ本数を返す

        画面の〔スクリプトを読み直す〕と AI の reload_scripts（#349）が通る所 作品は変えない
        """
        from sashimono.compat.aviutl.catalog import script_catalog

        catalog = script_catalog()
        catalog.scan()
        return catalog.register_all()

    @property
    def custom_objects(self) -> tuple[ScriptEntry, ...]:
        """AI に見せるカスタムオブジェクト

        タイムラインの〔追加〕→〔カスタムオブジェクト〕と同じ一覧（#349）
        """
        return tuple(self._timeline.add_sources.custom_objects())

    def alignment_commands(self, clip_id: ClipId, anchor: str) -> list[Command] | None:
        """AI の配置のテンプレート（#349）も、設定パネルの ↖〜↘ と同じくプレビューの枠で計算する"""
        return self._preview.alignment_commands(clip_id, anchor)

    def open_script_folder(self) -> None:
        """スクリプトを置く場所をエクスプローラで開く

        開くのは ``%APPDATA%\\Sashimono\\scripts``（:func:`userdirs.config_root` の下） 配布版の
        ``Sashimono.exe`` の隣の ``scripts`` も読むが、新しい版の zip でフォルダごと入れ替えると
        中身が消える（Issue #138） 置き場として案内するのは、入れ替えても残る側にする
        ``%APPDATA%`` は隠しフォルダで見つけにくいが、ここから開けばその心配は無い
        """
        target = userdirs.config_root() / "scripts"
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.statusBar().showMessage(
                tr("スクリプトフォルダを作れなかった: {error}", error=exc), 5000
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def show_compatibility(self) -> None:
        """互換性レポートを出す"""
        from sashimono.ui.compat_dialog import CompatibilityDialog

        dialog = CompatibilityDialog(parent=self)
        dialog.exec()
        # 開くたびに作る窓 閉じたら捨てる 消えるのは呼んだイベントループへ戻ったときなので、
        # この後で結果を読む間は残る
        dialog.deleteLater()

    # --- ヘルプ ---

    def open_manual(self) -> None:
        """使い方をブラウザで開く"""
        self._open_link(MANUAL_URL)

    def open_report_page(self) -> None:
        """不具合・要望の受け口をブラウザで開く"""
        self._open_link(REPORT_URL)

    def diagnostic_text(self) -> str:
        """診断情報の全文（#516） 伏せた後の物 送らない 窓で本人が確かめて保存する

        伏せる表は AI へ送る物と同じ集め方（:meth:`AssistantBridge._learn_names`）で集める
        今の作品だけでなく、履歴に残った前の作品・字幕起こしの記録・前に開いた作品の場所も
        入れる エラーの文には、前に開いていた作品の素材の名前も残りうる
        """
        from sashimono.ai.outbound import file_secrets, secret_pairs, text_secrets
        from sashimono.diagnostic_report import build_report, environment, gather, mask
        from sashimono.fault_log import installed
        from sashimono.ui.workspace import CHOICE_PREFERENCES

        document = self._document
        projects = (document.project, *document.past_projects)
        names = secret_pairs(
            file_secrets(
                projects,
                project_path=self._path,
                export_folder=self.export_folder,
                media=document.seen_media,
                names=document.seen_project_names,
                remembered=self.remembered_names(),
            )
        )
        texts = [text for project in projects for text in text_secrets(project)]
        screens = [
            f"{screen.size().width()}x{screen.size().height()} "
            f"{round(screen.devicePixelRatio() * 100)}%"
            for screen in QApplication.screens()
        ]
        text = build_report(
            environment(qVersion(), screens),
            asdict(self._preferences),
            gather(installed()),
            choices=CHOICE_PREFERENCES,
        )
        return mask(text, names=names, texts=texts)

    def create_diagnostics(self) -> None:
        """ヘルプの〔診断情報を作る…〕 作って窓で見せ、本人が保存したら置き場を覚える

        作るのに失敗しても窓は出す 何も出ないと、報告できないうえに理由も分からない
        """
        from sashimono.ui.diagnostic_dialog import DiagnosticDialog

        try:
            text = self.diagnostic_text()
        except Exception as exc:  # 作れない理由は様々 どれでも作れなかったことと型を見せる
            text = tr(
                "診断情報を作れませんでした\n"
                "理由: {reason}\n"
                "この文と、作ろうとしたときに何をしていたかを報告に書いてください\n",
                reason=type(exc).__name__,
            )
        dialog = DiagnosticDialog(
            text,
            folder=self._preferences.report_folder,
            open_report=self.open_report_page,
            parent=self,
        )
        dialog.exec()
        saved = dialog.saved_path
        dialog.deleteLater()
        if saved is None:
            return
        # 保存した所を次に開く所にする 報告に添える物を同じ所へまとめられる
        # 保存の置き場は毎回必ず書く（``always`` 前に読んだ値と同じでも書く） 書けたときだけ
        # 画面の中を替える（書けなかったら次の保存でもう 1 度書く） 知らせは 1 つにまとめる
        # ファイルの中と比べて同じなら書かない作りにすると、保存が変えた所を見分ける元が古いまま
        # 残り、後で別の設定を保存したときに、ほかの窓が書いた置き場をこの窓の古い置き場で
        # 書き戻す（PR #550 の指摘が 3 回） 比べずに毎回書けば、ファイル・画面の中・見分ける元の
        # 3 つがいつも保存した所にそろう
        message = tr("診断情報を保存しました: {path}", path=saved)
        changed = replace(self._preferences, report_folder=str(saved.parent))
        try:
            PreferenceStore().save(changed, always={"report_folder"})
        except OSError as exc:
            message += tr(
                "（保存した場所は設定に書けなかったので覚えていません: {error}）", error=exc
            )
        else:
            self._preferences = changed
        self.statusBar().showMessage(message, 10000)

    def _open_link(self, url: str) -> None:
        # 既定のブラウザが決まっていない機械では開けない 黙ると押しても何も
        # 起きないように見えるので、打ち込めるように URL を出しておく
        if not QDesktopServices.openUrl(QUrl(url)):
            self.statusBar().showMessage(tr("ブラウザを開けませんでした: {url}", url=url), 10000)

    # --- 自動更新（ui/updates.py） ---

    @property
    def updates(self) -> UpdateController:
        return self._updates

    def start_updates(self) -> None:
        """前の入れ替えの結果を知らせ、exe の隣のスクリプトを移すかを尋ね、頃合いなら裏で
        新しい版を確かめる 起動の後に 1 度呼ぶ
        """
        self._updates.start()
        # 言語を勧めるのは起動の段（入れ替えの知らせ・exe の隣のスクリプトの移し替え）を
        # 始めた後 勧める窓に答えるのを待たずに段を済ませる
        self.offer_language()

    def update_blockers(self) -> list[str]:
        """更新のために再起動してはいけない作業"""
        # エクスプローラーの下見の再生と、測る・見本を作る裏の仕事は入れない どれも読むだけで、
        # 閉じるときに止めて捨て、測った分は書き残す（closeEvent） 途中で切れても次の起動で
        # 測り直すだけで、本人の作った物は失わない 入れると、下見を鳴らしているだけで断られる
        found = []
        person_export = self._person_export
        if person_export is not None and person_export.export_progress is not None:
            # 書き出しの窓は手を塞ぐので、本人が選んでここへ来ることはない ただ部品の更新を
            # 待っていた入れ替えは、窓の exec の中で終わりの知らせを受けて進みうる（#528）
            # 通すと、走っている書き出しを残したまま窓を閉じ、書き出しが途中で切れる
            found.append(tr("動画を書き出しています"))
        if self._chat.responding:
            found.append(tr("AI アシスタントが作業しています"))
        if self._chat.setting_up:
            found.append(tr("AI 連携の環境を入れています"))
        if self._subtitles.transcribing:
            found.append(tr("字幕を起こしています"))
        if self._assistant_export.running:
            found.append(tr("AI アシスタントが書き出しています"))
        if self._package.running:
            # 再起動すると書きかけ・展開しかけを捨てる（前のファイルは残るが、やり直しになる）
            found.append(tr("持ち出し用パッケージを書き出しているか展開しています"))
        if self._narration_job is not None:
            # 人の窓〔ナレーションを作る…〕で声を作っている途中（#335） 再起動すると作った声を捨てる
            found.append(tr("ナレーションの声を作っています"))
        return found

    def update_waits(self) -> list[str]:
        """更新のための再起動を、断らずに終わりを待ってから進めてよい作業（#528）

        AI の部品の自動更新は本人が頼んだ物ではなく、裏で数十秒で終わる 断ると、何も
        していないつもりの人に何を待てばよいか分からない窓を出す 終わると
        ``ChatPanel.parts_settled`` が出て、入れ替えの続きへ進む
        """
        if self._chat.updating_parts:
            return [tr("AI の部品を裏で新しくしています（数十秒で終わります）")]
        return []

    def _close_for_update(self) -> bool:
        """更新のために閉じる 保存の確認は入れ替え係を起こす前に済ませてあるので尋ねない

        もう一度尋ねると、〔保存しない〕を選んだ人にまた同じことを聞き、そこで取り消されると
        入れ替え係だけが残る
        """
        self._confirm_unsaved = False
        return self.close()

    def _reopen_arguments(self) -> list[str]:
        """更新の後に起こし直すとき、開いていたプロジェクトを開き直す"""
        return [str(self._path)] if self._path is not None else []

    def show_about(self) -> None:
        """版と置き場を出す 不具合の報告で最初に聞くことを 1 か所で見られるようにする"""
        QMessageBox.about(self, tr("バージョン情報"), about_text(self._preferences.state_folder))

    # --- AI 連携（EditorHost の実装）---
    #
    # AI からの操作も UI と同じ入口を通す ここが増えないようにしておけば、
    # 「UI ではできるが AI ではできない」も、その逆も生まれない

    @property
    def document(self) -> Document:
        return self._document

    @property
    def playhead(self) -> int:
        return self._timeline.playhead

    def seek(self, frame: int) -> None:
        self._seek(frame)

    @property
    def selected_clip(self) -> ClipId | None:
        return self._timeline.selected_clip

    def select_clip(self, clip_id: ClipId | None) -> None:
        self._timeline.select(clip_id)

    @property
    def selected_clips(self) -> tuple[ClipId, ...]:
        return self._timeline.selected_clips

    def select_clips(self, clip_ids: list[ClipId]) -> None:
        self._timeline.set_selection(clip_ids)

    @property
    def clipboard(self) -> ClipboardContent | None:
        """AI の貼り付け（#349）も、人の Ctrl+C・Ctrl+X と同じタイムラインの置き場から取る"""
        return self._timeline.clipboard

    def set_clipboard(self, content: ClipboardContent) -> None:
        self._timeline.set_clipboard(content)

    def open_project_file(self, path: Path) -> None:
        """AI の〔開く…〕（#349） 画面と同じ読み方・錠・差し替えを通す 窓は出さない

        保存していない変更があれば断る（2026-10-20 利用者の決定） 道具の確かめでも断るが、
        確かめの欄が出ている間に人が編集した物を、ここで黙って捨てないよう見直す
        """
        if self.is_modified:
            raise ToolError(UNSAVED_REFUSAL)
        # 保存の途中で止まって元の名前が空なら、退けた名前から戻してから開く（PR #565）
        # 戻さないと「開けない」と出て、作品が消えたように見える
        try:
            restore_unplaced(path)
        except OSError as exc:
            raise ToolError(fill_later("開けませんでした: {exc}", exc=exc)) from exc
        try:
            project = load_project(path, relative_first=self._preferences.media_relative_first)
        except ProjectFileError as exc:
            raise ToolError(fill_later("開けませんでした: {exc}", exc=exc)) from exc
        if not self._claim(path, ask=False):
            raise ToolError(
                tr_later(
                    "この作品は別の Sashimono の窓で開いています "
                    "両方で保存すると後の方だけが残るので、"
                    "開くなら人が〔開く…〕の窓で決めてください"
                )
            )
        self._adopt_opened(project, path, notice=False, by_assistant=True)

    def start_new_project(
        self, *, resolution: tuple[int, int] | None, frame_rate: FrameRate | None
    ) -> None:
        """AI の〔新規〕（#349） 作る作品の初めの値は、画面の新規作成の窓と同じ本人の好み

        置き方の方式と編集の方針は本人の「新しい作品」の設定 窓を通らない起動直後の空の
        作品と同じ所（:meth:`_blank_project`）から作る
        """
        if self.is_modified:
            raise ToolError(UNSAVED_REFUSAL)
        blank = self._blank_project()
        settings = blank.settings
        if resolution is not None:
            settings = replace(settings, width=resolution[0], height=resolution[1])
        if frame_rate is not None:
            settings = replace(settings, frame_rate=frame_rate)
        self._adopt_new(replace(Project.create(settings), style_guide=blank.style_guide))

    @property
    def insert_paste_all_tracks(self) -> bool:
        """AI の挿入貼り付けも、人の Ctrl+Shift+V と同じ押し出し方（本人の設定）にする"""
        return self._timeline.insert_all_tracks

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """AI からのコマンドを実行する

        UI 経由の :meth:`execute_all` と違い、失敗を握り潰さず例外にする
        AI はエラーの文面を読んで次の手を決めるので、黙って何も起きないのが
        いちばん困る
        """
        if not commands:
            return
        before = {media.id for media in self._document.project.media}
        try:
            with self._document.checkpoint(label, by=Author.AI):
                for command in commands:
                    self._document.execute(self._in_active_scene(command))
        except (ValueError, KeyError) as exc:
            raise ToolError(reason_of(exc)) from exc
        finally:
            self._on_project_changed()
        # AI が素材一覧から外した素材も、人の〔プールから外す〕と同じく解析を捨てる
        self._forget_media(before - {media.id for media in self._document.project.media})

    @property
    def project(self) -> Project:
        """AI が読むプロジェクト 画面と同じく、開いているシーンを見る"""
        return self.view_project

    @property
    def ripple_follows_layers(self) -> bool:
        return self._preferences.ripple_layers

    @property
    def allows_field_lua(self) -> bool:
        return self._preferences.ai_field_lua

    @property
    def field_lua_refusal(self) -> str:
        return REFUSED_BY_PREFERENCE

    @property
    def splits_media(self) -> bool:
        """AI が素材を置くときも、画面から置くときと同じ設定に従う"""
        return self._preferences.splits_media

    @property
    def subtitle_wrap_share(self) -> int:
        """AI が焼き込む字幕も、画面の〔焼き込み〕と同じ幅で折り返す"""
        return self._preferences.subtitle_wrap_share

    @property
    def look_rules(self) -> LookRules:
        """AI が見た目を選んで置く字幕も、画面の〔焼き込み〕と同じ決まりで着せる"""
        return self._preferences.look_rules

    @property
    def saved_looks(self) -> SavedLooks:
        """AI に見せる保存したプリセットとエイリアスの写し 置き場そのものは渡さない"""
        return saved_looks(self.look_library())

    @property
    def template_shelf(self) -> tuple[TemplateEntry, ...]:
        """AI に見せるテンプレートの棚 タイムラインの〔追加〕→〔エイリアス〕と同じ一覧（#328）"""
        return tuple(self._timeline.add_sources.templates())

    def set_active_scene(self, scene_id: SceneId | None) -> None:
        self.open_scene(scene_id)

    def stop_playback(self) -> None:
        self._playback.stop()

    def render_png(self, frame: int, *, width: int) -> bytes:
        """そのフレームを合成して PNG にする

        プレビューのウィジェットとは別のコンテキストで描く 再生用の資源を
        取り合わないようにするためで、代わりに 1 つ余分にコンテキストを持つ

        AI が編集の結果を目で確かめるためのもので、書き出しではない 開いているシーンを
        描く AI の読み取り（``list_clips`` など）もそのシーンが相手なので、メインを描くと
        AI が見ているクリップと絵が食い違う
        """
        project = self.view_project
        # 縮める度合いは切り上げる 丸めると 2.5 が 2 になり、頼んだ幅より大きく描く 頼んだ幅は
        # 絵の長い辺の上限（#344）に収めてあるので、越えると本人が選んだ費用の上限が効かない
        # （1920x1080 で上限 768 なら横 960、縦長 1080x1920 なら縦 960 で送っていた）
        divisor = max(1, math.ceil(project.settings.width / max(width, 1)))
        image = self._render_for_ai(project, frame, divisor)
        height, image_width = image.shape[0], image.shape[1]
        picture = QImage(
            image.tobytes(), image_width, height, image_width * 4, QImage.Format.Format_RGBA8888
        )
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        # QImage.save の書式引数は、この PySide6 では str しか受け取らない
        # （型情報は bytes だと言う） 食い違いを避けるため QImageWriter を使う
        if not QImageWriter(buffer, b"PNG").write(picture):
            raise ToolError(tr_later("プレビュー画像を作れませんでした"))
        return bytes(buffer.data().data())

    def start_sheet(self, layout: SheetLayout) -> AiSheet:
        """コマを並べる 1 枚を用意する（#320）

        用意した時点のプロジェクトを持っておき、どの升もそれを描く 1 コマずつ描く間に
        AI や人が編集しても、1 枚の中で前後の升が別の版の絵にならないように
        """
        project = self.view_project
        full_width = project.settings.width

        def render(frame: int, cell_width: int) -> np.ndarray:
            # 升より小さく描いて引き伸ばすと字幕の字がにじむ 切り捨てて升以上の大きさで描き、
            # 縮めて升へ入れる 4K の作品でも、描くのは升の幅の 1〜2 倍ほどで済む
            divisor = max(1, full_width // max(cell_width, 1))
            return self._render_for_ai(project, frame, divisor)

        return AiSheet(layout, render)

    def draw_sound_graph(self, graph: SoundGraph) -> bytes:
        """音量の推移のグラフを描く（#338） 作品にも画面にも触らない"""
        return draw_sound_graph(graph)

    def _render_for_ai(self, project: Project, frame: int, divisor: int) -> np.ndarray:
        """AI に見せる絵を描く preview_frame もコマを並べる 1 枚も、ここを通る

        プレビューのウィジェットとは別のコンテキストで描く 再生用の資源を取り合わない
        ように 描くたびにプロジェクトと大きさを当て直すのは、続きを描く間に別の道具
        （preview_frame）が同じ描き手を使っても、次の升が前の頼みの大きさで描かれないように
        """
        renderer = self._ai_renderer
        if renderer is None:
            renderer = FrameRenderer(project, quality=RenderQuality(divisor))
            self._ai_renderer = renderer
            self._ai_divisor = divisor
        else:
            renderer.set_project(project)
            if divisor != self._ai_divisor:
                # 大きさを当てると描き先を作り直す 同じ大きさで何十コマも描くときに
                # 毎回作り直さない
                renderer.set_quality(RenderQuality(divisor))
                self._ai_divisor = divisor
        return renderer.render(frame)

    # --- 静止画 ---

    def _connect_preview_menu(self) -> None:
        """プレビューの右クリックに静止画の保存とコピーを出す

        撮りたい絵を見ているのはプレビューなので、メニューバーまで行かずに撮れるようにする
        """
        # メニューは 1 つだけ作って使い回す 開くたびに作ると、閉じても窓の子として残り、
        # 右クリックの回数だけ部品が増えていく
        self._preview_menu = QMenu(self)
        self._preview_menu.addAction(self._snapshot_save_action)
        self._preview_menu.addAction(self._snapshot_copy_action)
        self._preview_menu.addAction(self._still_media_action)
        self._preview_menu.addAction(self._still_place_action)
        # カメラ制御を動かして見失った物を探せるよう、カメラを通さない絵へ切り替えられるようにする
        # （#592） 書き出しはいつもカメラから見た絵 選びは作品に残さない
        self._preview_menu.addSeparator()
        looks = QActionGroup(self._preview_menu)
        looks.setExclusive(True)
        for text, through_camera in (
            (tr("カメラから見た絵"), True),
            (tr("正面から見た絵（カメラ無し）"), False),
        ):
            action = QAction(text, self._preview_menu)
            action.setCheckable(True)
            action.setChecked(through_camera)
            action.triggered.connect(
                functools.partial(self._preview.set_camera_view, through_camera)
            )
            looks.addAction(action)
            self._preview_menu.addAction(action)
        self._preview.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._preview.customContextMenuRequested.connect(self._show_preview_menu)

    def _show_preview_menu(self, position: QPoint) -> None:
        self._preview_menu.popup(self._preview.mapToGlobal(position))

    def _snapshot_frame(self) -> int:
        """静止画にするフレーム 再生を止めてから再生ヘッドを 1 度だけ読む

        止めずに読むと、保存先を尋ねている間も再生ヘッドが進み、名前に入れた
        タイムコードと描いた絵のフレームが食い違う
        """
        from sashimono.ui.snapshot import snapshot_frame

        self._playback.stop()
        return snapshot_frame(self.view_project, self._timeline.playhead)

    def snapshot_image(self, frame: int | None = None) -> QImage:
        """``frame``（省けば再生ヘッドの位置）を、書き出しと同じ描き方でプロジェクトの解像度のまま描く

        プレビューと同じく開いているシーンを描く 見ている絵と撮れた絵が食い違わないように
        """
        from sashimono.ui.snapshot import render_snapshot

        if frame is None:
            frame = self._snapshot_frame()
        return render_snapshot(self.view_project, frame)

    def save_snapshot(self, path: Path | None = None) -> Path | None:
        """静止画を PNG で保存する ``path`` を省くと保存先を尋ねる 保存した場所を返す"""
        from sashimono.ui.snapshot import SNAPSHOT_FILTER, snapshot_name, write_png

        # 名前と絵の両方にこのフレームを使う 尋ねる前に決めておく
        frame = self._snapshot_frame()
        project = self.view_project
        if path is None:
            # 名前はメインのプロジェクト名で付ける シーンの中にいても、どの作品の絵かが分かる
            name = snapshot_name(replace(project, name=self._document.project.name), frame)
            folder = self._path.parent if self._path is not None else Path.home()
            chosen, _ = QFileDialog.getSaveFileName(
                self, tr("静止画を保存"), str(folder / name), SNAPSHOT_FILTER
            )
            if not chosen:
                return None
            path = Path(chosen)
            if path.suffix.lower() != ".png":
                path = path.with_name(path.name + ".png")
        if not write_png(self.snapshot_image(frame), path):
            QMessageBox.warning(self, tr("静止画を保存"), tr("保存できなかった: {path}", path=path))
            return None
        self.statusBar().showMessage(tr("静止画を保存した: {path}", path=path), 5000)
        return path

    def copy_snapshot(self) -> None:
        """静止画をクリップボードへ置く"""
        self._copy_snapshot(self._snapshot_frame())

    def _copy_snapshot(self, frame: int) -> QImage:
        """``frame`` を静止画にしてクリップボードへ置く 画面の〔静止画をコピー〕と AI の
        copy_snapshot（#349）が通る所 描き方を 1 か所にして、貼った絵が食い違わないように
        """
        from sashimono.ui.snapshot import copy_to_clipboard

        image = self.snapshot_image(frame)
        copy_to_clipboard(image)
        self.statusBar().showMessage(
            tr(
                "静止画をクリップボードへコピーした（{width}x{height}）",
                width=image.width(),
                height=image.height(),
            ),
            5000,
        )
        return image

    def copy_snapshot_image(self, frame: int) -> int:
        """AI の〔静止画をコピー〕（#349） 画面と同じく止めてから描き、描いたフレームを返す"""
        from sashimono.ui.snapshot import snapshot_frame

        self._playback.stop()
        drawn = snapshot_frame(self.view_project, frame)
        self._copy_snapshot(drawn)
        return drawn

    def copy_text(self, text: str) -> None:
        """AI の字幕の〔文字をコピー〕（#349） 字幕パネルと同じクリップボードへ文字を置く"""
        copy_text_to_clipboard(text)

    # --- 素材の意味検索（#326）---

    def start_media_sheet(self, media: MediaItem, layout: SheetLayout) -> AiSheet:
        """素材 1 本の中の絵を並べる 1 枚を用意する（場面の説明）

        タイムラインに置いていない素材も見られるよう、素材だけを頭から置いた作品を描く
        描き方は start_sheet と同じ（AI に見せる絵の描き手を使い回す）
        """
        # 場面は素材の長さ（音の方が長ければ音の終わり）まで数えるので、映像の終わりを持たない
        # 古い作品の素材をそのまま置くと、映像より後ろの場面の絵が黒くなり、AI が黒い絵に
        # 説明を付ける 素材一覧から置くときと同じく、開き直して添えてから置く（#402）
        (known,) = with_known_video_end([media], _probe_or_none)
        project = media_alone(self.view_project.settings, known)
        full_width = project.settings.width

        def render(frame: int, cell_width: int) -> np.ndarray:
            # 升より小さく描いて引き伸ばすと字がにじむ（start_sheet と同じ）
            divisor = max(1, full_width // max(cell_width, 1))
            return self._render_for_ai(project, frame, divisor)

        return AiSheet(layout, render)

    def scene_notes(self, media: MediaItem) -> tuple[SceneNote, ...]:
        return self._scene_notes.notes(media)

    def remember_scene_notes(self, media: MediaItem, notes: tuple[SceneNote, ...]) -> None:
        self._scene_notes.remember(media, notes)

    def show_media_search(self) -> MediaSearchDialog:
        """素材の字幕と場面の説明から探す窓を出す 開いていれば前へ出して欄に入る"""
        dialog = self._media_search
        if dialog is None:
            # 作品は探すたびに読む 開いたまま編集しても、前の作品の字幕で探さない
            dialog = MediaSearchDialog(
                lambda: self._document.project, self._scene_notes.notes, self
            )
            dialog.found_activated.connect(self._go_to_found)
            dialog.note_activated.connect(self._go_to_note)
            self._media_search = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.field.setFocus()
        return dialog

    def _go_to_note(self, note_id: str, scene_id: str | None) -> None:
        """探す窓で選んだメモへ行く 別のシーンのメモなら、そのシーンを開いてから動かす"""
        place = None if scene_id is None else SceneId(scene_id)
        project = self._document.project
        # 探した後にシーンごと消えていることもある
        holder = project if place is None else project.find_scene(place)
        note = find_note(holder.timeline, NoteId(note_id)) if holder is not None else None
        if note is None:
            self.statusBar().showMessage(tr("そのメモはもうありません"), 5000)
            return
        self.open_scene(place)
        self._jump_to_note(note.frame)
        self.statusBar().showMessage(
            tr("見つけた所へ移動した（{time}）", time=format_timecode(note.frame, project.rate)),
            5000,
        )

    def _go_to_found(self, media_id: str, seconds: float, stream: int | None) -> None:
        """探す窓で選んだ所へ行く 開いているタイムラインに置いていれば、そこへ再生位置を動かす

        置いていなければ素材一覧でその素材を選び、置き方を知らせる 勝手に置かない
        （置くと作品が変わる 探しただけで取り消しの段が増える）
        """
        project = self.view_project
        media = project.find_media(MediaId(media_id))
        if media is None:
            self.statusBar().showMessage(tr("その素材はもう作品にありません"), 5000)
            return
        # 字幕の当たり（stream）は、その音を鳴らすクリップを行き先にする 照らさないと、
        # 同じ素材の別の言語の音のクリップへ行き、探した言葉が聞こえない所で止まる
        places = hit_places(project, media, seconds, stream)
        if places:
            clip, frame = places[0]
            self._seek(frame)
            self._timeline.select(clip.id)
            self.statusBar().showMessage(
                tr("見つけた所へ移動した（{time}）", time=format_timecode(frame, project.rate)),
                5000,
            )
            return
        if self._media_pool.select_media(media.id):
            # 素材一覧は字幕パネルとタブで重ねてある 字幕を前に出していたり一覧を閉じて
            # いたりすると、選んだ行が見えず、案内の〔タイムラインへ〕がどの素材か分からない
            self._pool_dock.show()
            self._pool_dock.raise_()
        self.statusBar().showMessage(
            tr(
                "この所は開いているタイムラインに置いていません"
                " 素材一覧の〔タイムラインへ〕で置けます"
            ),
            8000,
        )

    def probe(self, path: Path) -> MediaItem:
        forget_probe(path)
        try:
            # 人の読み込みと同じく、本人の置き場に覚えた既定（#524）を写す 読むだけで、
            # アプリの設定は変えない
            return self._import_probe()(path)
        except ProbeError as exc:
            raise ToolError(reason_of(exc)) from exc

    def analyze(self, media: MediaItem) -> None:
        self._request_analysis(media)
        self._request_proxy(media)

    def waveform(self, media: MediaItem, stream: int | None = None) -> Waveform | None:
        return self._analyzer.waveform(media, stream)

    def filmstrip(self, media: MediaItem, stream: int | None = None) -> Filmstrip | None:
        return self._analyzer.filmstrip(media, stream)

    def request_scenes(self, media: MediaItem) -> None:
        """AI が頼んだ素材の場面を調べる 設定で取り込み時の解析を切っていても読む"""
        self._analyzer.request_scenes(media, on_ready=self._on_analysis_ready)

    def scene_state(self, media: MediaItem) -> SceneState:
        return self._analyzer.scene_state(media)

    def scene_waiter(self, media_id: MediaId) -> Callable[[float], bool]:
        # 窓を閉じた後に呼ばれても、閉じた係は待たずに返す（MediaAnalyzer.close）
        analyzer = self._analyzer
        return lambda seconds: analyzer.wait_scenes(media_id, seconds)

    def request_screen(self, media: MediaItem, kind: ScreenKind) -> None:
        """AI が頼んだ素材の画面の中身を調べる 設定で読み込みのときに調べないでいても調べる"""
        self._screen.request(media, kind)

    def screen_state(self, media: MediaItem, kind: ScreenKind) -> ScreenState:
        return self._screen.state(media, kind)

    def screen_waiter(self, media_id: MediaId, kind: ScreenKind) -> Callable[[float], bool]:
        # 窓を閉じた後に呼ばれても、閉じた係は待たずに返す（ScreenAnalyzer.close）
        screen = self._screen
        return lambda seconds: screen.wait(media_id, kind, seconds)

    def start_transcription(
        self,
        media_id: MediaId,
        model: str,
        *,
        audio_stream: int | None = None,
        words_only: bool = False,
        word_timestamps: bool,
        timing: SubtitleTiming,
    ) -> str:
        return self._subtitles.start_transcription(
            media_id,
            model,
            audio_stream=audio_stream,
            word_timestamps=word_timestamps,
            words_only=words_only,
            timing=timing,
        )

    def transcription_status(self) -> str:
        return self._subtitles.transcription_status()

    @property
    def transcribing(self) -> bool:
        return self._subtitles.transcribing

    def transcription_waiter(self) -> Callable[[float], bool]:
        return self._subtitles.transcription_waiter()

    def start_speaker_separation(
        self, media_id: MediaId, *, audio_stream: int | None = None, speakers: int | None = None
    ) -> str:
        return self._subtitles.start_speaker_separation(
            media_id, audio_stream=audio_stream, speakers=speakers
        )

    @property
    def loudness_target(self) -> float:
        return float(self._preferences.check_loudness_target)

    @property
    def ai_transcribe_model(self) -> str:
        return self._preferences.ai_transcribe_model

    @property
    def word_timestamps(self) -> bool:
        return self._preferences.word_timestamps

    @property
    def subtitle_timing(self) -> SubtitleTiming:
        return self._preferences.subtitle_timing

    @property
    def loudness_depth(self) -> float:
        return float(self._preferences.loudness_depth)

    @property
    def loudness_limiter(self) -> bool:
        return self._preferences.loudness_limiter

    @property
    def export_bitrate(self) -> BitrateChoice:
        return self._preferences.export_bitrate

    @property
    def fix_rounds(self) -> int:
        return self._preferences.ai_fix_rounds

    @property
    def duck_shape(self) -> DuckShape:
        return self._preferences.duck_shape

    @property
    def emphasis_style(self) -> EmphasisStyle:
        return self._preferences.emphasis_style

    @property
    def direction_taste(self) -> DirectionTaste:
        return self._preferences.direction_taste

    def model_scope(self) -> ModelScope:
        """外の AI に使わせてよい場所の今の値（:mod:`sashimono.core.model_scope`）"""
        return _scope_of(self._path, self._preferences)

    @property
    def material_library(self) -> MaterialLibrary:
        preferences = self._preferences
        return MaterialLibrary(
            folders=preferences.explorer_folders,
            ai_categories=preferences.explorer_ai_categories,
            auto_bgm=preferences.explorer_ai_bgm,
            book=self._explorer_measures,
            measure=measure_library_file,
            favorites=preferences.explorer_favorite_paths,
        )

    @property
    def seam_style(self) -> SeamStyle:
        return self._preferences.seam_style

    @property
    def narration_settings(self) -> NarrationSettings:
        return self._preferences.narration_settings

    @property
    def auto_color_strength(self) -> int:
        return self._preferences.auto_color_strength

    @property
    def denoise_reduction(self) -> int:
        return self._preferences.denoise_reduction_db

    @property
    def reframe_style(self) -> ReframeStyle:
        return self._preferences.reframe_style

    @property
    def vision_ready(self) -> bool:
        return VISION_PACK.status().ready

    @property
    def image_edge(self) -> int:
        return self._preferences.ai_image_edge

    def request_check(self, request: CheckRequest) -> None:
        """完成物の検査を裏で始める 書き出しと同じ数のスレッドでデコードし、同じ音の混ぜ方にする"""
        self._checks.start(
            request,
            decode_threads=self._preferences.decode_threads,
            smooth_history=self._preferences.smooth_audio_motion,
        )

    def check_state(self) -> CheckState:
        return self._checks.state()

    def check_waiter(self) -> Callable[[float], bool]:
        return self._checks.waiter()

    # --- 音量とミックス（#329 タイムラインの右クリック） ---

    def _sound_targets(self, clip_ids: list[ClipId]) -> list[tuple[Track, Clip]]:
        """音を鳴らし、ロックしていないトラックにあるクリップ 消えた ID は飛ばす"""
        project = self.view_project
        found: list[tuple[Track, Clip]] = []
        for clip_id in clip_ids:
            located = project.timeline.locate_clip(clip_id)
            if located is None:
                continue
            track, clip = located
            if not track.locked and project.plays_sound(track, clip):
                found.append((track, clip))
        return found

    def emphasis_span(self) -> tuple[int, int]:
        """〔強調の動きを付ける…〕の範囲（タイムラインのフレーム 終わりは含まない）

        書き出し範囲があればそこ、無ければ再生ヘッドから 1 秒（2026-10-18 利用者の決定）
        窓で範囲を選ばせないのは、要所の位置を目盛りで決める人の手順（書き出し範囲を引く・
        再生ヘッドを置く）をそのまま使えるようにするため
        """
        project = self.view_project
        if project.timeline.work_area is not None:
            return project.timeline.work_area
        second = seconds_to_frame(Fraction(1), project.rate, Rounding.NEAREST)
        return self.playhead, self.playhead + max(second, 2)

    def emphasize_clips(self, clip_ids: list[ClipId]) -> bool:
        """〔強調の動きを付ける…〕 動きを尋ね、範囲（:meth:`emphasis_span`）に付ける

        AI の ``emphasize`` と同じ所（:func:`emphasis_commands`）を通し、何本選んでいても
        取り消し 1 回で戻る 範囲と重ならないクリップは飛ばす 1 本でも組めなければ何も変えない
        （一部だけ動くと、どれに付いたのかを人が追えない） 付けられたら真
        """
        project = self.view_project
        targets: list[Clip] = []
        for clip_id in clip_ids:
            located = project.timeline.locate_clip(clip_id)
            if located is not None and can_emphasize(project, *located):
                targets.append(located[1])
        if not targets:
            self.statusBar().showMessage(
                tr("絵を描くクリップを選んでください（ロックは外す）"), 5000
            )
            return False
        start, end = self.emphasis_span()
        rate = project.rate
        note = (
            tr("書き出し範囲")
            if project.timeline.work_area is not None
            else tr("再生ヘッドから 1 秒")
        )
        span = tr(
            "{where}（{start}〜{end}）",
            where=note,
            start=format_timecode(start, rate),
            end=format_timecode(end, rate),
        )
        choice = ask_emphasis(self, self._preferences.emphasis_style, span)
        if choice is None:
            return False
        offset = PAN_DIRECTIONS.get(choice.direction, (0.0, 1.0))
        commands: list[Command] = []
        for clip in targets:
            # 範囲をクリップの中に収める 右クリックの範囲は人が目盛りで決めた物で、クリップの
            # 端をまたいでいても、そのクリップに見えている所だけに付けるのが自然
            first = max(start, clip.timeline_start)
            last = min(end, clip.timeline_end)
            if last - first < 2:
                continue
            request = EmphasisRequest(
                choice.kind,
                first - clip.timeline_start,
                last - clip.timeline_start,
                strength=float(choice.strength),
                ramp_ms=choice.ramp_ms,
                easing=choice.easing,
                offset=(offset[0] * choice.strength, offset[1] * choice.strength),
            )
            try:
                planned, _shape = emphasis_commands(clip, request, rate)
            except EmphasisError as exc:
                self.statusBar().showMessage(
                    tr("強調の動きを付けられません: {error}", error=exc), 8000
                )
                return False
            commands.extend(planned)
        if not commands:
            self.statusBar().showMessage(
                tr("選んだクリップが{span}と重なっていません", span=span), 5000
            )
            return False
        return self.execute_all(commands, emphasis_label(choice.kind))

    # --- 速度とつなぎ目（#332 タイムラインの右クリック） ---

    def change_speed(self, clip_ids: list[ClipId]) -> bool:
        """〔速度を変える…〕 速度と変え方を尋ね、AI の ``set_speed`` と同じ命令で変える

        何本選んでいても取り消し 1 回で戻る ぶつかる・ロックした相手などで断られたら、理由を
        ステータスバーに出して何も変えない 変えられたら真
        """
        project = self.view_project
        targets: list[Clip] = []
        for clip_id in clip_ids:
            located = project.timeline.locate_clip(clip_id)
            if located is not None and can_change_speed(project, *located):
                targets.append(located[1])
        if not targets:
            self.statusBar().showMessage(
                tr("動画・音声・シーンのクリップを選んでください（ロックは外す）"), 5000
            )
            return False
        # 窓の最初の速度は選んだ最後のクリップの今の速度 100% から始めると、今の速度を
        # 知らずに少しだけ変えたい人が、元の速度を探すことになる
        current = round(float(targets[-1].speed * 100))
        choice = ask_speed(self, max(1, min(current, 1000)))
        if choice is None:
            return False
        command = ChangeSpeed(
            tuple(clip.id for clip in targets), choice.speed, keep_length=choice.keep_length
        )
        return self.execute_all([command], command.label)

    def smooth_seams(self, clip_ids: list[ClipId]) -> bool:
        """〔つなぎ目を目立たなくする…〕 選んだクリップの頭と終わりにあるジャンプカットの
        つなぎ目へ、AI の ``smooth_cuts`` と同じ処理を付ける

        既定は本人の設定で、窓で変えた値はその 1 回だけ 取り消し 1 回で戻る 付けられたら真
        """
        project = self.view_project
        frames = seams_touching(project, tuple(clip_ids))
        if not frames:
            self.statusBar().showMessage(
                tr("選んだクリップの端に、同じ素材を飛び飛びにつないだ所がありません"), 5000
            )
            return False
        style = ask_seams(
            self, self._preferences.seam_style, tr("つなぎ目 {count} か所に", count=len(frames))
        )
        if style is None:
            return False
        if style.video == SEAM_NONE and style.audio_fade_ms == 0:
            self.statusBar().showMessage(tr("映像も音も処理しない設定です"), 5000)
            return False
        plan = plan_smoothing(
            project,
            frames,
            style,
            seam_transition(style),
            touching_scope(project, tuple(clip_ids)),
        )
        if not plan.commands:
            reasons = tr("、").join(dict.fromkeys(reason for _, reason in plan.skipped))
            # 理由はつなぎ目ごとに plan_smoothing が残す 空なら前後のクリップが接していない
            # （AI の smooth_cuts と同じ文） 空の括弧を出すと、何を変えればよいか分からない
            detail = reasons or tr("前後のクリップが接している所がありません")
            self.statusBar().showMessage(
                tr("つなぎ目に付けられませんでした（{reason}）", reason=detail), 8000
            )
            return False
        return self.execute_all(
            list(plan.commands),
            fill_later("つなぎ目を目立たなくする: {count} か所", count=len(plan.handled)),
        )

    # --- 色と雑音の自動補正（#336 タイムラインの右クリック） ---

    def auto_color_clips(self, clip_ids: list[ClipId]) -> bool:
        """〔色を自動で整える…〕 強さと直し方を尋ね、AI の ``auto_color`` と同じ計算
        （:func:`plan_color_fix`）で拡張色調補正を積む

        既定の強さは本人の設定で、窓で変えた値はその 1 回だけ 何本選んでいても取り消し 1 回で
        戻る サムネイルがまだ無いなどで断られたら、理由をステータスバーに出して何も変えない
        変えられたら真
        """
        project = self.view_project
        targets: list[Clip] = []
        for clip_id in clip_ids:
            located = project.timeline.locate_clip(clip_id)
            if located is not None and can_auto_color(project, *located):
                targets.append(located[1])
        if not targets:
            self.statusBar().showMessage(
                tr("動画か画像のクリップを選んでください（ロックは外す）"), 5000
            )
            return False
        chosen = {clip.id for clip in targets}
        # 合わせる相手の候補は、選んでいない絵のクリップ（自分に合わせても何も変わらない）
        partners = [
            (clip.id, f"{track.name} {format_timecode(clip.timeline_start, project.rate)}")
            for track in project.timeline.tracks
            for clip in track.clips
            if clip.id not in chosen and can_auto_color(project, track, clip, editing=False)
        ]
        choice = ask_color(self, self._preferences.auto_color_strength, partners)
        if choice is None:
            return False
        try:
            fix = plan_color_fix(self, project, targets, choice)
        except ToolError as exc:
            self.statusBar().showMessage(
                tr("色を整えられません: {error}", error=tr_error(exc)), 8000
            )
            return False
        if not fix.commands:
            self.statusBar().showMessage(tr("どのクリップもすでに整っています"), 5000)
            return False
        label = (
            tr_later("色を合わせる") if choice.match is not None else tr_later("色を自動で整える")
        )
        return self.execute_all(
            list(fix.commands), fill_later("{label}: {count} 本", label=label, count=len(fix.rows))
        )

    def reduce_noise_clips(self, clip_ids: list[ClipId]) -> bool:
        """〔ノイズを自動で減らす…〕 量を尋ね、AI の ``reduce_noise`` と同じ計算
        （:func:`plan_noise_fix`）でノイズ除去を積む

        既定の量は本人の設定で、窓で変えた値はその 1 回だけ 掛けなかったクリップの訳は
        ステータスバーに出す 取り消し 1 回で戻る 変えられたら真
        """
        targets = self._sound_targets(clip_ids)
        if not targets:
            self.statusBar().showMessage(tr("音を鳴らすクリップを選んでください"), 5000)
            return False
        choice = ask_noise(self, self._preferences.denoise_reduction_db)
        if choice is None:
            return False
        try:
            fix = plan_noise_fix(self, self.view_project, targets, choice)
        except ToolError as exc:
            self.statusBar().showMessage(
                tr("ノイズを減らせません: {error}", error=tr_error(exc)), 8000
            )
            return False
        reasons = tr("、").join(dict.fromkeys(row["reason"] for row in fix.skipped))
        if not fix.commands:
            self.statusBar().showMessage(
                tr("どのクリップにも掛けませんでした（{reasons}）", reasons=reasons), 8000
            )
            return False
        if not self.execute_all(
            list(fix.commands), fill_later("ノイズを減らす: {count} 本", count=len(fix.rows))
        ):
            return False
        if reasons:
            self.statusBar().showMessage(
                tr(
                    "{done} 本に掛け、{skipped} 本は掛けませんでした（{reasons}）",
                    done=len(fix.rows),
                    skipped=len(fix.skipped),
                    reasons=reasons,
                ),
                8000,
            )
        return True

    def duck_clips(self, clip_ids: list[ClipId]) -> bool:
        """〔BGM を声に合わせて下げる…〕 声のトラックと下げ方を尋ね、話している間だけ下げる

        AI の ``duck_audio`` と同じ所（話している所は :func:`voice_speech`、線は
        :func:`plan_ducking`）を通す 下げられたら真
        """
        project = self.view_project
        targets = self._sound_targets(clip_ids)
        if not targets:
            self.statusBar().showMessage(tr("音を鳴らすクリップを選んでください"), 5000)
            return False
        chosen = {clip.id for _, clip in targets}
        # 声のトラックの候補は、下げるクリップ以外の音を持つトラック 自分の声で自分を下げると、
        # 話している所だけ声が小さくなる
        # 書き出しで鳴る声だけ（ミュート・ソロで外れたトラックと無効のクリップは外す AI と同じ）
        voices = [
            track
            for track in project.timeline.tracks
            if any(
                clip.id not in chosen and sounds_now(project, track, clip) and speaks(project, clip)
                for clip in track.clips
            )
        ]
        if not voices:
            self.statusBar().showMessage(tr("声のクリップを置いたトラックがありません"), 5000)
            return False
        choice = ask_duck(self, voices, self._preferences.duck_shape)
        if choice is None:
            return False
        voice_track = project.timeline.find_track(choice.voice_track)
        if voice_track is None:
            return False
        voice_clips = [
            (voice_track, clip)
            for clip in voice_track.clips
            if clip.id not in chosen
            and sounds_now(project, voice_track, clip)
            and speaks(project, clip)
        ]
        try:
            speech = voice_speech(project, voice_clips, self.waveform)
        except WaveformPendingError as exc:
            self.analyze(exc.media)
            self.statusBar().showMessage(str(exc), 8000)
            return False
        except SpeechError as exc:
            self.statusBar().showMessage(str(exc), 8000)
            return False
        plan = plan_ducking(
            [clip for _, clip in targets], speech, shape=choice.shape, rate=project.rate
        )
        if not plan.commands:
            self.statusBar().showMessage(
                tr("下げるクリップの範囲に、話している所がありません"), 5000
            )
            return False
        if not self.execute_all(list(plan.commands), tr_later("BGM を声に合わせて下げる")):
            return False
        self.statusBar().showMessage(
            tr(
                "BGM を {count} 本、話している間だけ {depth:g} dB 下げた",
                count=len(plan.commands),
                depth=choice.shape.depth_db,
            ),
            5000,
        )
        return True

    def normalize_clips(self, clip_ids: list[ClipId]) -> bool:
        """〔音量を基準にそろえる…〕 基準を尋ね、選んだクリップを混ぜて裏で測り始める

        AI の ``normalize_loudness`` と同じ検査（:class:`CheckJob`）で測り、測り終えたら
        :meth:`_finish_loudness` が同じ量（:func:`loudness_gain`）を掛ける 測り始めたら真
        """
        project = self.view_project
        targets = self._sound_targets(clip_ids)
        if not targets:
            self.statusBar().showMessage(tr("音を鳴らすクリップを選んでください"), 5000)
            return False
        choice = ask_loudness(
            self,
            float(self._preferences.check_loudness_target),
            self._preferences.loudness_limiter,
            self.loudness_depth,
        )
        if choice is None:
            return False
        # 無効のクリップはミキサが鳴らさず測りに入らない 掛けると有効に戻したときにずれる
        enabled = [(track, clip) for track, clip in targets if clip.enabled]
        clips = [clip for _, clip in enabled]
        if not clips:
            self.statusBar().showMessage(tr("選んだクリップはどれも無効です"), 5000)
            return False
        redo = redoable_limiters(enabled, choice.ceiling) if choice.limiter else frozenset()
        # 人の整えたリミッターは抑えた後の音を測るので、もう 1 度抑えると上限を越えて重なる
        # そろえたときのリミッター（redo）は外して測るので重ならない（#494）
        stacks = not redo and any(has_limiter(c) for c in clips)
        squeeze = self.loudness_depth if choice.limiter and not stacks else 0.0
        request = CheckRequest(
            CheckLimits(loudness_target=choice.target, kinds=frozenset({LOUDNESS})),
            project=measure_project(project, (clip.id for clip in clips), redo),
            start=min(clip.timeline_start for clip in clips),
            end=max(clip.timeline_end for clip in clips),
            scene=self._scene_name(),
            # 抑えないなら組の手がかりは使わない 測ると待ちだけが延びる（AI の道具と同じ）
            separate=squeeze > 0 and measures_apart(enabled, choice.ceiling),
        )
        self._pending_loudness = _PendingLoudness(
            request, project, tuple(enabled), choice.ceiling, squeeze, redo
        )
        # 前の頼みの見積もりが裏で残っていても、その答えは当てない 新しく選んだ基準と食い違う
        # 止めもする 止めないと、選び直す度に 3 時間分で数秒ずつ裏の仕事が重なる
        if self._planning is not None and self._planning.job is not None:
            self._planning.job.abandon()
        self._planning = None
        self.request_check(request)
        # 同じ頼みを前に測り終えていれば、知らせを待たずにそのまま当てる
        self._finish_loudness()
        return True

    def _finish_loudness(self) -> None:
        """測り終えたら、選んだクリップの音量の線へ同じ dB を掛ける 途中なら何もしない"""
        pending = self._pending_loudness
        if pending is None:
            return
        state = self._checks.state()
        if state.request != pending.request:
            # AI が別の検査を始めると、こちらの測りは止まる 黙って待ち続けない
            self._pending_loudness = None
            self.statusBar().showMessage(
                tr("別の検査に替わったので、音量をそろえるのをやめた"), 8000
            )
            return
        if state.running:
            return
        self._pending_loudness = None
        report = state.report
        if state.failure is not None or state.stopped or report is None or report.loudness is None:
            reason = (
                tr("止めた")
                if state.stopped
                else (state.failure or tr("静かすぎるか 0.4 秒より短い音で、測れなかった"))
            )
            self.statusBar().showMessage(
                tr("音量をそろえられなかった: {reason}", reason=reason), 8000
            )
            return
        if self.view_project != pending.project:
            # 測った後に足した音まで同じだけ上げると、測った音量と合わなくなる
            self.statusBar().showMessage(
                tr("測るあいだに作品が変わったので、音量を変えなかった もう 1 度選んでください"),
                8000,
            )
            return
        # 抑えた後の見積もりは長い作品で数秒かかる（3 時間分で 1.6 秒、重なると 3.6 秒）
        # ここで数えると、その間は画面が描き直されず操作も効かない 裏で数え、終わりを知らせで
        # 受ける（#497）
        # 前に積んだリミッターの上限より上へは上げない（AI の normalize_loudness と同じ）
        planning = _PlanningLoudness(pending, report)
        planning.job = PlanJob(
            functools.partial(
                plan_loudness,
                report,
                pending.targets,
                target=pending.request.limits.loudness_target,
                ceiling=pending.ceiling,
                squeeze=pending.squeeze,
                raise_ceiling=None if pending.redo else raise_cap(pending.targets, pending.ceiling),
            ),
            done=functools.partial(self._tell_planned, planning),
        )
        self._planning = planning
        self.statusBar().showMessage(tr("抑えた後の音量を見積もっています…"))

    def _scene_name(self) -> str | None:
        """検査の頼み（:attr:`CheckRequest.scene`）と同じ形の、今の場面"""
        return str(self._active_scene) if self._active_scene is not None else None

    def _tell_planned(self, planning: _PlanningLoudness) -> None:
        """見積もりの裏のスレッドから、終わりを画面のスレッドへ渡す"""
        try:
            self._loudness_planned.emit(planning)
        except RuntimeError:
            # 見積もる間に窓を閉じた 受け取る所が無い
            return

    def _on_loudness_planned(self, planning: _PlanningLoudness) -> None:
        """見積もり終えたら、まだその頼みのままで作品も変わっていなければ当てる"""
        if self._planning is not planning or planning.job is None:
            # 見積もる間に別の頼みに替わった 古い答えを当てると、選び直した基準と食い違う
            return
        self._planning = None
        try:
            plan = planning.job.take()
        except Exception as error:
            _log.exception("抑えた後の音量を見積もれなかった")
            self.statusBar().showMessage(
                tr("音量をそろえられなかった: {reason}", reason=tr_error(error)), 8000
            )
            return
        assert plan is not None
        if self._checks.state().request != planning.pending.request:
            # 見積もる間に別の検査が始まった 測り終えたときだけ見ると、見積もりの数秒が抜ける
            # （PR #498 の Sourcery の指摘）
            self.statusBar().showMessage(
                tr("別の検査に替わったので、音量をそろえるのをやめた"), 8000
            )
            return
        if (
            self.view_project != planning.pending.project
            or self._scene_name() != planning.pending.request.scene
        ):
            # 見積もる間に足した音まで同じだけ上げると、測った音量と合わなくなる 同じ中身の
            # 別の場面へ切り替えたときは作品の比べでは分からず、測っていない場面を変える
            self.statusBar().showMessage(
                tr(
                    "見積もるあいだに作品か場面が変わったので、音量を変えなかった"
                    " もう 1 度選んでください"
                ),
                8000,
            )
            return
        self._apply_loudness_plan(planning.pending, planning.report, plan)

    def _apply_loudness_plan(
        self, pending: _PendingLoudness, report: CheckReport, plan: LoudnessPlan
    ) -> None:
        """見積もった計画どおりに音量の線とリミッターを変え、何をしたかを知らせる"""
        assert report.loudness is not None
        clips = [clip for _, clip in pending.targets]
        decided = plan.decided
        moved = abs(decided.gain_db) >= 0.05
        # 音量を変えなくても、山が天井を越えていればリミッターは積む
        squeezed = decided.squeeze_db >= 0.05
        target = pending.request.limits.loudness_target
        settled = (
            squeezed
            and bool(pending.redo)
            and limiters_match(pending.targets, pending.ceiling - plan.lowered)
        )
        # 抑える量が 0 でも、外して測った低い上限を残すと書き出しでは効く 測った形へ戻す
        left = [] if squeezed else left_limiters(pending.targets, pending.ceiling, pending.redo)
        unsure = bool(pending.redo) and plan.unchecked
        if not moved and not left and (not squeezed or settled):
            after = decided.limited_lufs
            short = target - (report.loudness if after is None else after)
            if ((settled and after is None) or unsure) and not decided.limited_by:
                # 測ったのは抑える前の音 基準に合っていると言い切らない
                self.statusBar().showMessage(
                    tr(
                        "そろえたときのままなので変えなかった 重なって鳴る音は抑えた後の音量を"
                        "見積もれないので、仕上がりの検査で確かめてください"
                    ),
                    8000,
                )
            elif abs(short) < 0.05 or not decided.limited_by:
                self.statusBar().showMessage(tr("すでに基準の音量です"), 5000)
            else:
                # 上限で 1 dB も上げられなかったのを「基準の音量」と言うと、足りないまま進める
                self.statusBar().showMessage(
                    tr(
                        "音量を変えなかった 基準まで {short:.1f} LU 足りないが、音の山か前に積んだ"
                        "リミッターの上限、または音量の欄の上限でこれ以上上がらない"
                        " リミッターの上限か、山の出るクリップの音量を見直してください",
                        short=short,
                    ),
                    10000,
                )
            return
        commands = gain_commands(clips, decided.gain_db) if moved else []
        try:
            if squeezed:
                commands += limiter_commands(pending.targets, pending.ceiling, plan.lowered)
            elif left:
                commands += limiter_commands(left, pending.ceiling)
        except ToolError as error:
            self.statusBar().showMessage(
                tr("音量をそろえられなかった: {reason}", reason=tr_error(error)), 8000
            )
            return
        if not self.execute_all(
            commands, fill_later("音量を {target:g} LUFS へそろえる", target=target)
        ):
            return
        # 添える文はどれも頭に区切りの空白を持つ 1 文ずつ訳し、英語でも文の切れ目で並ぶ
        stopped = tr(" 音の山か音量の上限で、基準の手前で止めた") if decided.limited_by else ""
        if squeezed:
            stopped += tr(" 山はリミッターで {amount:.1f} dB 抑えた", amount=decided.squeeze_db) + (
                tr("（その分、音量は少し下がる）")
                if decided.limited_lufs is None
                else tr("（抑えた後は約 {lufs:.1f} LUFS）", lufs=decided.limited_lufs)
            )
            held = limited_peak(pending.targets, pending.ceiling)
            if held > pending.ceiling + 0.05:
                stopped += tr(" トラックの音量で、山は {peak:g} dBFS まで上がる", peak=held)
            if plan.lowered > 0:
                stopped += tr(
                    " 重なって鳴る分、上限は {amount:.1f} dB 低く置いた", amount=plan.lowered
                )
            if plan.held_db is not None and plan.held_db > pending.ceiling + 0.05:
                stopped += tr(" 重なって鳴る所の山は {peak:g} dBFS までに収めた", peak=plan.held_db)
            if clips_overlap(clips) and plan.held_db is None:
                # リミッターはクリップごと 重なって鳴る音の和は上限を越えうる
                stopped += tr(
                    " 重なって鳴る所は音が割れることがある AI アシスタントの check_output で"
                    "音割れを確かめてください"
                )
        elif left:
            stopped += tr(" 前に下げたリミッターの上限は、もう要らないので戻した")
            if unsure:
                stopped += tr(" 重なって鳴る音なので、仕上がりの検査で音量を確かめてください")
        elif unsure or (moved and not pending.redo and any(has_limiter(c) for c in clips)):
            stopped += tr(" 前に積んだリミッターを通る音なので、音量は変えた量どおりには動かない")
        changed = (
            tr("音量を {amount:+.1f} dB 変えた", amount=decided.gain_db)
            if moved
            else tr("音量は変えていない")
        )
        self.statusBar().showMessage(
            tr(
                "{changed}（測った音量 {lufs:.1f} LUFS）{notes}",
                changed=changed,
                lufs=report.loudness,
                notes=stopped,
            ),
            8000,
        )

    def _show_check_progress(self) -> None:
        """検査の進み具合をステータスバーへ 終わったら隠す"""
        state = self._checks.state()
        if not state.running:
            self._check_indicator.hide()
            return
        self._check_indicator.show_progress(
            tr("仕上がりを調べている {percent}%", percent=round(state.progress * 100)),
            state.progress,
            tooltip=tr("AI アシスタントが黒いコマ・無音・音割れ・音量・字幕のはみ出しを調べている"),
        )

    @property
    def project_path(self) -> Path | None:
        return self._path

    @property
    def export_folder(self) -> Path | None:
        folder = self._preferences.export_folder
        return Path(folder) if folder else None

    def _noted(self, paths: list[Path]) -> str:
        """知らせに出す場所を並べ、AI へ渡す時に伏せるよう全体を覚える（:meth:`remembered_names`）

        画面には本当の場所を出す 覚えないと、AI へは場所の形で見分けて伏せる所に任され、空白の
        入ったユーザー名（``C:\\Users\\Review User\\...``）では空白の前までしか伏せられない
        """
        self._noted_places.update(str(path) for path in paths)
        return "、".join(place_text(path) for path in paths)

    def remembered_names(self) -> tuple[str, ...]:
        """アプリが作品の外で覚えている名前と場所（#342 :class:`EditorHost` を参照）

        AI の道具が返しうる物の出どころを全部ここへ集める 字幕起こしの知らせに書いた素材、
        前に開いていた作品の場所、設定に入った置き場（退避・バックアップと書き出しのフォルダ）
        """
        names = set(self._subtitles.remembered_names()) | self._left_paths | self._ai_written
        names |= self._noted_places
        names.update(self._assistant_export.remembered_names())
        # パッケージの書き出し先と開いたパッケージ（#423） 様子（package_status）に残る
        names.update(self._package.remembered_names())
        if self._path is not None:
            names.add(str(self._path))
        # エクスプローラーに登録したフォルダ（#520） 設定の写しと search_library に出る
        names.update(folder.path for folder in self._preferences.explorer_folders)
        # お気に入りと前回の場所も、設定の写しに場所として載る
        names.update(self._preferences.explorer_favorite_paths)
        names.update(
            place
            for place in (
                self._preferences.explorer_last_folder,
                self._preferences.explorer_last_file,
                *self._explorer_location,
            )
            if place
        )
        names.update(
            folder
            for folder in (
                self._preferences.state_folder,
                self._preferences.export_folder,
                self._preferences.package_folder,
                self._preferences.report_folder,
                str(package_root(self._preferences)),
            )
            if folder
        )
        return tuple(sorted(names))

    def app_settings(self) -> dict[str, object]:
        """アプリ自身の設定の写し AI は読むだけ（2026-10-14 利用者の決定 #350）

        人が画面で見られる値をそのまま渡す 変える口は作らない（:class:`EditorHost` を参照）
        """
        # 名前（objectName）で引く 題は AI の実行中に印が付いて変わる
        docks = {
            dock.objectName() or dock.windowTitle(): {
                "title": dock.windowTitle(),
                "visible": dock.isVisible(),
                "floating": dock.isFloating(),
            }
            for dock in self.findChildren(QDockWidget)
        }
        preferences = asdict(self._preferences)
        # HTTP の API の合言葉（#507）は載せない 写しは道具の結果として AI へ送られ、合言葉を
        # 知る物は作品を読み、編集を頼める 入切とポートは秘密ではないので残す
        del preferences["http_api_token"]
        # AI に使わせない分類の登録したフォルダは、名前と場所を送ると決めた人の所でも載せない
        # 本人が「AI に見せない」と選んだ物の場所まで外へ出さないため
        preferences["explorer_folders"] = [
            folder
            for folder in preferences["explorer_folders"]
            if folder["category"] in self._preferences.explorer_ai_categories
        ]
        # お気に入りと前回の場所も、AI に使わせない分類の登録したフォルダの中の物は載せない
        # 登録の行だけを除いても、その中の場所がここから外へ出る
        hidden = self._hidden_from_ai
        preferences["explorer_favorite_paths"] = [
            place for place in self._preferences.explorer_favorite_paths if not hidden(place)
        ]
        for key in ("explorer_last_folder", "explorer_last_file"):
            if hidden(str(preferences[key])):
                preferences[key] = ""
        # 新しい作品の編集の方針（#343）は本人の文 アプリの設定は同意なしで送るので、ここに
        # 載せると字幕と文字を送らないと決めた人の文まで外へ出る 有る無しだけを残す
        # （作品の方針は get_style_guide が字幕と文字として同意を取って読む）
        preferences["new_project_style_guide"] = not self._preferences.new_project_style_guide.empty
        updates = self._updates
        return {
            "version": __version__,
            # ヘルプの〔更新を確かめる…〕〔前の版に戻す…〕で人が見る物（#352）
            # 版の数字だけ 置き場の場所は返さない
            "update": {
                "checks": updates.configured and self._preferences.update_check,
                "checking": updates.busy,
                "ready_version": updates.ready_version(),
                "can_roll_back": updates.can_roll_back(),
            },
            "preferences": preferences,
            "shortcuts": {
                name: action.shortcut().toString(_PORTABLE)
                for name, (action, _default) in self._actions.items()
            },
            "layout": {"docks": docks},
            # 診断情報（#516）は作って見せるだけで送らない 置き場は設定の report_folder
            "help": {"manual": MANUAL_URL, "report": REPORT_URL, "diagnostics": "送らない"},
            "note": (
                "読むだけです 変えるのは人だけです（表示 → 設定… / ショートカットの設定… など）"
            ),
        }

    def _hidden_from_ai(self, place: str) -> bool:
        """``place`` を AI へ見せないか（AI に使ってよい分類の登録したフォルダの中の物だけ見せる）

        中に別の登録があれば、場所を含む登録のうち一番深い物の分類で決める（AI の見て回り方と同じ）
        どの登録の中でもない場所（登録を外した後に残ったお気に入りなど）も見せない
        見せると、外した登録の中の場所がここから外へ出る
        """
        if not place:
            return False
        # 含むかと深さは同じそろえ方の場所で比べる（`..` を含む書き方の登録でも深さを誤らない）
        deepest = MaterialLibrary(folders=self._preferences.explorer_folders).owner_of(place)
        return deepest is None or deepest.category not in self._preferences.explorer_ai_categories

    def view_state(self) -> ViewState:
        """人が画面で見ている表示の状態（#352 :class:`EditorHost` を参照） 読むだけ"""
        timeline = self._timeline
        layout = timeline.view_layout
        segments = self._subtitles.selected_segments()
        dialog = self._person_export
        return ViewState(
            visible_frames=layout.visible_range(timeline.width()),
            pixels_per_frame=layout.pixels_per_frame,
            playing=self._playback.is_playing,
            # isHidden で見る 窓を最小化している間も、出してあるパネルは出してある
            graph_shown=not self._graph_dock.isHidden(),
            graph_path=self._graph.path,
            pool_media=self._media_pool.selected_media_id(),
            subtitle_media=self._subtitles.media_id,
            subtitle_stream=self._subtitles.stream,
            subtitle_rows=segments,
            person_export=dialog.export_progress if dialog is not None else None,
        )

    def compat_report(self) -> CompatReport:
        """互換性レポートの写し（#352） 〔互換〕→〔互換性レポート…〕と同じ記録とスクリプトの一覧"""
        # 窓と同じく使うときに読み込む（〔スクリプトを読み直す〕と同じ）
        from sashimono.compat.aviutl import report as report_module
        from sashimono.compat.aviutl.catalog import script_catalog

        catalog = script_catalog()
        return CompatReport.of(
            report_module.global_report,
            scripts=len(catalog.all()),
            folders=tuple(str(root) for root in catalog.roots),
        )

    def field_lua_records(self, frame: int) -> ReportRecords | None:
        """今のシーンの ``frame`` を新しい描き手で 1 枚描き直し、その 1 回で出た互換の記録

        画面と AI の絵の描き手は使わない 描き手は配布スクリプトのランタイムと覚え（絵の控え・
        先読み）を持ち越すので、前のフレームや前の中身から出た値が今の記録に混ざる
        （:mod:`~sashimono.engine.render.field_lua_probe`） 重さは 1 枚分
        そのコマに欄の Lua が無ければ描かない
        """
        return probe_field_lua_records(self.view_project, frame)

    # --- AI の保存と書き出し（B1 #327） ---

    def write_project(self, path: Path, *, adopt: bool, expect: Expected) -> str:
        """AI の保存 画面の〔保存〕と同じ控えと書き方を通す 窓は出さない

        確かめの窓は AI パネルが出し終えている ここで窓を出すと、人が許した後にもう 1 度
        聞くことになり、「変更を自動で承認」で席を外した人の前で止まる 断るときは
        :class:`ToolError` で AI に理由を返す
        """
        scope = self.model_scope()
        try:
            return self._write_project(path, adopt=adopt, expect=expect)
        finally:
            self._redraw_if_scope_changed(scope)

    def _write_project(self, path: Path, *, adopt: bool, expect: Expected) -> str:
        """:meth:`write_project` の中身"""
        previous = self._path
        previous_lock = self._project_lock
        if adopt and path != previous:
            folder = project_presence_dir(path)
            if others_holding(folder):
                # 画面の〔名前を付けて保存〕は尋ねるが、AI には尋ねさせない 両方で保存すると
                # 後から保存した方だけが残る 人が決めることなので断る
                raise ToolError(
                    fill_later(
                        "{name} は別の Sashimono の窓で開かれています "
                        "別の名前にするか、人に〔名前を付けて保存〕で選んでもらってくださ"
                        "い",
                        name=path.name,
                    )
                )
            self._project_lock = hold_new(folder)
            self._path = path
        try:
            note = self._write_project_file(path, expect=expect)
        except OSError as exc:
            if self._path != previous:
                # 書けなかったら元の名前と錠へ戻す 戻さないと、タイトルと次の保存先が書けなかった
                # 場所を指したままになる
                if self._project_lock is not None:
                    self._project_lock.release()
                self._project_lock = previous_lock
                self._path = previous
                self._update_title()
            raise ToolError(
                fill_later("保存できませんでした: {path} ({exc})", path=path, exc=exc)
            ) from exc
        if previous_lock is not None and self._project_lock is not previous_lock:
            previous_lock.release()
        self._remember_written(path, expect)
        self.statusBar().showMessage(
            tr("AI アシスタントが保存した: {path}{note}", path=path, note=note), 5000
        )
        return note

    def _remember_written(self, path: Path, expect: Expected) -> None:
        """AI が書いた場所と、置き換える前のファイルを残した場所を覚える（#342 伏せ字の表へ）

        ``expect`` の ``kept`` は書く処理が足した残し場所（書く口が ``replace`` で写しても
        同じ並びを持つ） 作品を開き直した後も、AI へ返す知らせにこの場所が残りうる
        """
        self._ai_written.add(str(path))
        self._ai_written.update(str(kept) for kept in expect.kept)

    def write_subtitles(
        self, path: Path, *, frame_range: tuple[int, int] | None, expect: Expected
    ) -> Path:
        """AI の字幕の書き出し 画面の字幕パネルの〔書き出し…〕と同じ形式・同じ処理

        相手は字幕パネルと同じく開いているタイムライン 窓は出さない
        """
        try:
            written = save_subtitles(
                self.view_project,
                path,
                frame_range=frame_range,
                expect=replace(expect, keep=self._preferences.backup_generations),
            )
        except OSError as exc:
            raise ToolError(
                fill_later("字幕を書き出せませんでした: {path} ({exc})", path=path, exc=exc)
            ) from exc
        self._remember_written(path, expect)
        self.statusBar().showMessage(
            tr("AI アシスタントが字幕を書き出した: {path}", path=written), 5000
        )
        return written

    def write_snapshot(self, path: Path, frame: int, *, expect: Expected) -> int:
        """AI の静止画の保存 画面の〔静止画を保存…〕と同じ描き方と書き方で、窓は出さない"""
        from sashimono.ui.snapshot import encode_png, snapshot_frame

        # 画面と同じく止めてから、開いているシーンを書き出しと同じ描き方で描く
        self._playback.stop()
        project = self.view_project
        drawn = snapshot_frame(project, frame)
        data = encode_png(self.snapshot_image(drawn))
        if data is None:
            raise ToolError(fill_later("静止画を PNG にできませんでした: {path}", path=path))
        # 画面の保存（QSaveFile）と同じ PNG を、書いてから置き換える書き方で置く 描いている間に
        # 同じ名前が現れたり中身が変わったりしていれば、置かずに断る（#327）
        write_atomic_bytes(
            path, data, expect=replace(expect, keep=self._preferences.backup_generations)
        )
        self._remember_written(path, expect)
        self.statusBar().showMessage(
            tr("AI アシスタントが静止画を保存した: {path}", path=path), 5000
        )
        return drawn

    def create_narration(self) -> None:
        """〔字幕〕→〔ナレーションを作る…〕 台本と声を窓で選び、AI と同じ処理で作って置く（#335）

        取り消せない操作（WAV を書く）の確かめは、人が窓で〔作る〕を押したことで足りる
        （2026-10-20 利用者の決定） 声を作る間は画面を止めず、裏で作ってタイマーで終わりを見る
        置いた物は人の段（``Author.PERSON``）として積み、取り消し 1 回で戻る
        """
        if self._narration_job is not None:
            self.statusBar().showMessage(tr("ナレーションの声を作っている途中です"), 4000)
            return
        if self._path is None:
            QMessageBox.information(
                self,
                tr("ナレーションを作る"),
                tr(
                    "作品をまだ保存していません WAV は作品のフォルダの narration へ書くので、"
                    "先に〔名前を付けて保存〕で保存してください"
                ),
            )
            return
        self._playback.stop()
        answer = ask_narration(self, self._preferences.narration_settings)
        if answer is None:
            return
        choice, catalog = answer
        remember_voice_catalog(catalog)
        arguments = choice.arguments(self.playhead)
        try:
            plan = narration_plan(self, arguments, person=True)
            consent = narration_consent(self, arguments, person=True)
            job = NarrationJob(plan)
        except ToolError as exc:
            QMessageBox.warning(self, tr("ナレーションを作る"), tr_error(exc))
            return
        self._narration_job = (job, consent)
        self.statusBar().showMessage(tr("ナレーションの声を作っています…"))
        self._narration_timer.start()

    def _check_narration(self) -> None:
        """裏で作っている声が終わったら、書いて置く 終わるまでは次の回を待つ"""
        running = self._narration_job
        if running is None:
            self._narration_timer.stop()
            return
        job, consent = running
        if not job.wait(0):
            return
        self._narration_timer.stop()
        self._narration_job = None
        try:
            result = write_and_place_narration(
                self, job.plan, consent, job.take(), self._apply_as_person
            )
        except ToolError as exc:
            self.statusBar().clearMessage()
            QMessageBox.warning(self, tr("ナレーションを作る"), tr_error(exc))
            return
        self.statusBar().showMessage(
            tr(
                "ナレーションを置いた: {name} 表記: {credit}（書き出しのときにも知らせます）",
                name=Path(str(result["file"])).name,
                credit=result["credit"],
            ),
            8000,
        )

    def _stop_narration(self) -> None:
        """作っている途中の声を止めて捨てる エンジンには次の文から頼まない 何も書かない"""
        self._narration_timer.stop()
        running = self._narration_job
        self._narration_job = None
        if running is not None:
            running[0].abandon()

    def _apply_as_person(self, commands: list[Command], label: str) -> None:
        """人の操作として 1 段で当てる 断られたら :class:`ToolError`（呼んだ側が知らせる）"""
        try:
            with self._document.checkpoint(label, by=Author.PERSON):
                for command in commands:
                    self._document.execute(self._in_active_scene(command))
        except (ValueError, KeyError) as exc:
            raise ToolError(reason_of(exc)) from exc
        finally:
            self._on_project_changed()

    def still_to_media(self, *, place: bool = False) -> None:
        """〔静止画を素材にする〕〔静止画をタイムラインへ置く〕（#525）

        AI の snapshot_to_media と同じ関数で、作品のフォルダの stills へ PNG を書いて読み込む
        確かめの窓は出さない メニューを押したことが確かめに当たり、書くのは作品のフォルダの下の
        決まった場所の新しい名前だけ（前の物を上書きしない）
        """
        if self._path is None:
            QMessageBox.information(
                self,
                tr("静止画を素材にする"),
                tr(
                    "作品をまだ保存していません 静止画は作品のフォルダの {folder} へ書くので、"
                    "先に〔名前を付けて保存〕で保存してください",
                    folder=STILLS_FOLDER,
                ),
            )
            return
        # 再生を止めてから再生ヘッドを 1 度だけ読む（〔静止画を保存…〕と同じ）
        arguments: dict[str, object] = {"frame": self._snapshot_frame(), "place": place}
        try:
            plan = still_plan(self, arguments)
            consent = still_consent(self, arguments)
            result = write_and_import_still(self, plan, consent, self._apply_as_person)
        except ToolError as exc:
            QMessageBox.warning(self, tr("静止画を素材にする"), tr_error(exc))
            return
        name = Path(str(result["file"])).name
        done = (
            tr("静止画をタイムラインへ置いた: {name}", name=name)
            if place
            else tr("静止画を素材にした: {name}", name=name)
        )
        self.statusBar().showMessage(done, 5000)

    def freeze_at_playhead(self, clip_id: ClipId) -> None:
        """右クリック〔このコマで止める〕（#525） 再生ヘッドで割り、後ろをそのコマで止める"""
        self._playback.stop()
        self.execute(FreezeFrame(clip_id, self._timeline.playhead))

    def make_still_folder(self) -> Path:
        """静止画を素材にする（#525）ときに書くフォルダ 作品のフォルダの下の stills だけを作る

        まだ無い子フォルダは許すときに身元を覚えられない 許した後に親を替えられる場合は守る
        範囲の外（docs/development.md の「守る範囲」）
        """
        if self._path is None:
            raise ToolError(tr_later("作品をまだ保存していないので、静止画を書く場所がありません"))
        folder = self._path.parent / STILLS_FOLDER
        try:
            # 上のフォルダは作らない 作品のフォルダが消えていたら、そこへは書かない
            folder.mkdir(exist_ok=True)
        except OSError as exc:
            raise ToolError(
                fill_later(
                    "静止画を書くフォルダを作れませんでした: {folder} ({exc})",
                    folder=folder,
                    exc=exc,
                )
            ) from exc
        if not folder.is_dir():
            raise ToolError(
                fill_later("{folder} はフォルダではないので、静止画を書けません", folder=folder)
            )
        return folder

    @property
    def still_frames(self) -> int:
        # 本人の設定は秒 作品のフレームの数え方へ直す（30fps と 60fps で同じ秒の長さにする）
        rate = self._document.project.rate
        return max(1, round(self._preferences.still_seconds * rate.num / rate.den))

    def make_narration_folder(self) -> Path:
        """AI のナレーション（#335）を書くフォルダ 作品のフォルダの下の narration だけを作る

        まだ無い子フォルダは許すときに身元を覚えられない 許した後に親を替えられる場合は守る
        範囲の外（docs/development.md の「守る範囲」）
        """
        if self._path is None:
            raise ToolError(
                tr_later("作品をまだ保存していないので、ナレーションを書く場所がありません")
            )
        folder = self._path.parent / NARRATION_FOLDER
        try:
            # 上のフォルダは作らない 作品のフォルダが消えていたら、そこへは書かない
            folder.mkdir(exist_ok=True)
        except OSError as exc:
            raise ToolError(
                fill_later(
                    "ナレーションを書くフォルダを作れませんでした: {folder} ({exc})",
                    folder=folder,
                    exc=exc,
                )
            ) from exc
        if not folder.is_dir():
            raise ToolError(
                fill_later(
                    "{folder} はフォルダではないので、ナレーションを書けません", folder=folder
                )
            )
        return folder

    def write_narration(self, path: Path, data: bytes, *, expect: Expected) -> None:
        """AI が作ったナレーションの WAV を、書いてから名前を付ける書き方で置く（#335）

        新しい名前にだけ書く（:mod:`sashimono.ai.operations` が空いた番号を選ぶ） 許した後に
        同じ名前が現れていれば置かずに断る（``expect``） 窓は出さない
        """
        try:
            write_atomic_bytes(
                path, data, expect=replace(expect, keep=self._preferences.backup_generations)
            )
        except OSError as exc:
            raise ToolError(
                fill_later(
                    "ナレーションの WAV を書けませんでした: {path} ({exc})", path=path, exc=exc
                )
            ) from exc
        self._remember_written(path, expect)
        self.statusBar().showMessage(
            tr("AI アシスタントがナレーションを書いた: {path}", path=path), 5000
        )

    def start_export(self, request: ExportRequest) -> None:
        """AI の書き出し 画面の書き出しの窓と同じ作り方の設定で、同じ書き出しの処理を裏で回す"""
        if self._assistant_export.running:
            raise ToolError(tr_later("書き出しがもう走っています"))
        try:
            target = export_target(self._document.project, request.scene_id)
            settings = build_settings(
                request.path,
                codec=request.codec,
                bitrate_mbps=request.bitrate_mbps,
                frame_range=chosen_range(target, request.range_choice),
                pipeline_depth=self._preferences.export_pipeline_depth,
                decode_threads=self._preferences.decode_threads,
                smooth_history=self._preferences.smooth_audio_motion,
                gpu_color=self._preferences.export_gpu_color,
                chapters=self._preferences.export_chapters,
                encoder_priority=self._preferences.encoder_priority,
                audio_kbps=request.audio_kbps,
            )
        except (KeyError, ValueError) as exc:
            raise ToolError(reason_of(exc)) from exc
        # 書き終えたときの確かめは、始めた時の作品の場所と素材で行う 書いている数分の間に
        # 作品を別の場所へ保存し直しても、人が許した書き出し先はこの場所のまま
        project_path, export_folder = self._path, self.export_folder
        protected = tuple(media.path for media in self._document.project.media)
        raw = str(request.path)
        self._playback.stop()
        self._assistant_export.start(
            target,
            settings,
            lambda: check_writable(
                raw,
                project_path=project_path,
                export_folder=export_folder,
                protected=protected,
            ),
            replace(request.expect, keep=self._preferences.backup_generations),
            match_bitrate=request.match_bitrate,
            separate_process=self._preferences.export_process,
        )

    def start_package_export(self, request: PackageRequest) -> None:
        """AI の〔持ち出し用に書き出す…〕（#423） 画面と同じ書き方を裏で回す

        書き出し先は、始めた時の作品の場所と素材で確かめ直す（:meth:`start_export` と同じ訳）
        """
        if self._package.running:
            raise ToolError(tr_later("持ち出し用パッケージの書き出しか展開がもう走っています"))
        project_path, export_folder = self._path, self.export_folder
        protected = tuple(media.path for media in self._document.project.media)
        raw = str(request.path)
        self._playback.stop()
        self._start_package_export(
            self._document.project,
            request.path,
            PackOptions(
                whole=request.whole,
                margin=request.margin,
                keep_metadata=request.keep_metadata,
                reencode=request.reencode,
            ),
            expect=replace(request.expect, keep=self._preferences.backup_generations),
            check=lambda: check_writable(
                raw, project_path=project_path, export_folder=export_folder, protected=protected
            ),
            by_assistant=True,
        )

    def start_package_open(self, path: Path) -> None:
        """AI の〔持ち出し用パッケージを開く…〕（#423） 展開し終えたら作品へ差し替える

        保存していない変更があれば断る（:meth:`open_project_file` と同じ 2026-10-20 利用者の決定）
        """
        if self.is_modified:
            raise ToolError(UNSAVED_REFUSAL)
        if self._package.running:
            raise ToolError(tr_later("持ち出し用パッケージの書き出しか展開がもう走っています"))
        self._playback.stop()
        self._start_package_open(path, by_assistant=True)

    def package_status(self) -> dict[str, object]:
        return self._package.status()

    def package_waiter(self) -> Callable[[float], bool]:
        # 窓を閉じた後に呼ばれても、閉じた係は待たずに返す（PackageJob.shutdown）
        return self._package.wait

    def export_status(self) -> dict[str, object]:
        return self._assistant_export.status()

    def export_waiter(self) -> Callable[[float], bool]:
        # 窓を閉じた後に呼ばれても、閉じた係は待たずに返す（AssistantExport.shutdown）
        return self._assistant_export.wait

    def cancel_export(self) -> bool:
        return self._assistant_export.cancel()

    def _show_assistant_export(self) -> None:
        """AI の書き出しの進み具合をステータスバーへ出す 終わったら知らせて隠す"""
        job = self._assistant_export
        status = job.status()
        indicator = self._assistant_export_indicator
        if job.running:
            progress = status.get("progress")
            fraction = float(progress) if isinstance(progress, float | int) else 0.0
            percent = round(fraction * 100)
            text = (
                tr("AI が置いています {percent}%", percent=percent)
                if status.get("state") == "placing"
                else tr("AI の書き出し中 {percent}%", percent=percent)
            )
            indicator.show_progress(text, fraction, tooltip=str(status.get("path")))
            cancel = indicator.cancel_button
            if cancel is not None:
                cancel.setEnabled(status.get("state") == "rendering")
            return
        # isVisible ではなく isHidden で見る 窓をしまっている間（最小化など）は isVisible が偽で、
        # 終わったのに次に窓を出したとき進み具合が出たまま残る
        if not indicator.isHidden():
            indicator.hide()
            message = _shown_message(status.get("message", ""))
            credits = self._document.project.credits
            if status.get("state") == "done" and credits:
                # 作った声の表記（#335） AI が書き出したときも人へ知らせる AI の返事だけに
                # 載せると、読み飛ばした人が表記を入れ忘れる（規約に反するのは本人）
                message += tr(
                    " 概要欄などに表記を入れてください: {credit}", credit=credit_text(credits)
                )
            self.statusBar().showMessage(message, 15000 if credits else 8000)

    def show_chat(self) -> None:
        """AI パネルを前へ出す"""
        self._chat_dock.show()
        self._chat_dock.raise_()

    # --- 終了 ---

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt の命名規約
        if not self._confirm_discard():
            event.ignore()
            return
        # exe の隣のスクリプトを裏で移していれば、今の束を終えるまで待つ（束の途中で止めない）
        self._updates.shutdown()
        # 並びを保存できなくても終了は止めない 次の起動が既定の並びになるだけ
        with contextlib.suppress(OSError):
            self._workspace.save(self)
        # ここまで来たら変更は保存したか、捨てると決めたもの 退避は要らない
        self._autosave_timer.stop()
        # 置き場のドライブを抜いたなどで退避を消せなくても、閉じるのは止めない
        # 消せなかった退避は次の起動で復元を勧められるだけで、作業は失わない
        with contextlib.suppress(OSError):
            self._recovery.close()
        self._release_lock()

        # 解放の順番が大事 GL 資源はコンテキストが生きているうちに、
        # 再生スレッドはウィジェットが消える前に畳む
        self._refresh_timer.stop()
        # 調べている最中の読み込みは捨てる 閉じた窓へ置きに来させない
        self._drop_imports()
        self._chat.close_session()
        # AI が始めた書き出しを止めてから閉じる 走っているスレッドを持ったまま窓が壊れると落ちる
        # 書きかけは捨てる 書き出し先は前のまま残る
        self._assistant_export.shutdown()
        # パッケージの書き出しと展開も止めてから閉じる 書きかけと展開しかけは消え、
        # 前のファイルは残る
        self._package.shutdown()
        # 起こしの終わりを待っている AI を放す 窓を閉じると見張りのタイマーも止まり、片付いた
        # 知らせが来ないまま待つ秒の上限まで残る
        self._subtitles.release_transcription_waiters()
        # 人の窓で作っている途中の声も、AI の書き出しと同じく止めて捨てる（#335） 残すと、
        # 閉じた後もイベントループが回る場面で、閉じた窓へ WAV を書いて声を置きに来る
        self._stop_narration()
        self._explorer.shutdown()
        self._explorer_measures.save()
        self._remember_explorer_location()
        self._playback.close()
        if self._ai_renderer is not None:
            self._ai_renderer.close()
            self._ai_renderer = None
        # 検査の走り係は自分のレンダラとコンテキストを持つ 止まるまで待ってから窓を壊す
        self._checks.close()
        self._screen.close()
        self._analyzer.close()
        self._proxies.close()
        # 取り消しの届かない子（係のスレッドが待っている途中の物）も止める 残すと、窓を
        # 閉じた後も控えを作り続ける子がタスクマネージャーに残る
        stop_workers()
        self._stall_monitor.stop()
        self._idle_collect.close()
        self._preview.shutdown()
        super().closeEvent(event)


@dataclass(frozen=True, slots=True)
class _PendingLoudness:
    """右クリックの〔音量を基準にそろえる…〕が測り終えるのを待つ頼み（#329）"""

    request: CheckRequest
    #: 測り始めたときの作品 測る間に変わったら当てない
    project: Project
    #: そろえるクリップと、その置かれたトラック（リミッターの後に掛かる音量を見る）
    targets: tuple[tuple[Track, Clip], ...]
    ceiling: float
    #: リミッターで抑えてよい山の量（dB #414） 0 なら抑えない
    squeeze: float = 0.0
    #: 外して測ったリミッター（#494） 測った値は抑える前の音
    redo: frozenset[EffectId] = frozenset()


@dataclass(eq=False)
class _PlanningLoudness:
    """測り終えて、抑えた後の音量を裏で見積もっている頼み（#497）

    同じ物かは ``is`` で比べる 中身で比べると、同じ基準で選び直した頼みへ古い答えを当てる
    """

    pending: _PendingLoudness
    report: CheckReport
    #: 裏の見積もり 作ってから入れる（終わりの知らせがこの頼みを指すため）
    job: PlanJob | None = field(default=None)


def _shown_message(value: object) -> str:
    """AI の書き出しとパッケージの状態の文を、人の画面に出す形にする

    状態の文は AI へも返すので日本語のまま持つ 文字なら訳し、印の付いた形ならその形で訳す
    """
    return tr_filled(value) if isinstance(value, str) else str(value)
