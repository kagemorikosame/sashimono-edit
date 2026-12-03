"""本人の好みで変わる設定

プロジェクトの設定（解像度やフレームレート）とは分ける あちらは作品の持ち物で、
こちらは**その人とその機械**の持ち物 同じプロジェクトを速い機械で開いたら、
等倍で見たいことがある
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from sashimono.ai.budget import IMAGE_EDGES, LimitAction
from sashimono.ai.fixes import FIX_ROUNDS_RANGE
from sashimono.ai.models import EFFORTS as AI_EFFORTS
from sashimono.ai.models import MODELS as AI_MODELS
from sashimono.ai.models import find_model
from sashimono.ai.outbound import ASKED, DESTINATION, Outbound, SendChoice
from sashimono.ai.remote_clients import time_text
from sashimono.ai.send_log import KEEP_DAYS, SendLog
from sashimono.asr.backend import MODELS as ASR_MODELS
from sashimono.core.direction_recipes import GENRES, STRENGTHS
from sashimono.core.emphasis import (
    EMPHASIS_EASING_NAMES,
    EMPHASIS_EASINGS,
    EMPHASIS_PAN_PX_RANGE,
    EMPHASIS_POP_PERCENT_RANGE,
    EMPHASIS_RAMP_MS_RANGE,
    EMPHASIS_SHAKE_PX_RANGE,
    EMPHASIS_ZOOM_PERCENT_RANGE,
)
from sashimono.core.io.recovery import TrimItem
from sashimono.core.material_library import (
    CATEGORIES as LIBRARY_CATEGORIES,
)
from sashimono.core.material_library import (
    PLACE_VOLUME_RANGE,
    SOUND_CATEGORIES,
    LibraryFolder,
    add_folder,
    chosen_volumes,
    place_volume,
    remove_folder,
    set_category,
)
from sashimono.core.mixing import (
    DUCK_ATTACK_MS_RANGE,
    DUCK_DEPTH_DB_RANGE,
    DUCK_RELEASE_MS_RANGE,
    LIMITER_DEPTHS,
)
from sashimono.core.reframe import (
    REFRAME_FOLLOW_NAMES,
    REFRAME_FOLLOWS,
    REFRAME_SIZE_NAMES,
    REFRAME_SIZES,
    REFRAME_SMOOTH_MS_RANGE,
)
from sashimono.core.seams import (
    SEAM_AUDIO_FADE_MS_RANGE,
    SEAM_CROSSFADE_MS_RANGE,
    SEAM_VIDEO_NAMES,
    SEAM_VIDEOS,
    SEAM_ZOOM_PERCENT_RANGE,
)
from sashimono.effects.denoise import AUTO_REDUCTION_DB_RANGE
from sashimono.engine.audio.voicevox import (
    AIVIS_ENGINE_URL,
    AUTO_VOICE,
    DEFAULT_ENGINE_URL,
    SPEED_PERCENT_RANGE,
    VOLUME_PERCENT_RANGE,
    Catalog,
    EngineError,
    check_engine_url,
)
from sashimono.engine.auto_color import AUTO_COLOR_STRENGTH_RANGE
from sashimono.engine.cache.analyzer import MEASURED_ANALYSIS
from sashimono.engine.cache.proxy import (
    BUDGET_MS,
    KEYFRAME_GAP_LIMIT,
    MEASURED_KEYFRAME_SEEK_MS,
    MEASURED_ONE_LAYER_MS,
    MEASURED_PREFETCH_MS,
    MEASURED_PROXY_SPEED,
    MEASURED_THREE_LAYERS_MS,
)
from sashimono.engine.checks import LOUDNESS_TARGETS
from sashimono.engine.encode import (
    BITRATE_RANGE_MBPS,
    MATCH_HEADROOM,
    MEASURED_DECODE_MS,
    MEASURED_EXPORT_MS,
    MEASURED_EXPORT_TOTAL_MS,
    MEASURED_GPU_COLOR_MS,
)
from sashimono.engine.encode.export_job import MEASURED_EXPORT_SPEED
from sashimono.engine.encoders import (
    PRIORITY_AMD,
    PRIORITY_AUTO,
    PRIORITY_CPU,
    PRIORITY_INTEL,
)
from sashimono.engine.render.backdrop import (
    FILL_BLACK,
    FILL_CHECKER,
    FILL_DARK,
    FILL_LIGHT,
    MARGIN_BLACK,
    MARGIN_GRAY,
    MARGIN_THEME,
)
from sashimono.engine.render.background import MEASURED_PREFETCH_STALL_MS
from sashimono.engine.render.look_preview import MEASURED_LOOK_MS
from sashimono.engine.render.prefetch import BYTES_PER_FRAME_PIXEL
from sashimono.engine.scenes import MEASURED_SCENE_SECONDS
from sashimono.engine.vision.parts import (
    MEASURED_DECORATED_RATE,
    MEASURED_FALSE_LINES,
    MEASURED_OCR_SECONDS,
    OCR_RAPID,
    OCR_WINDOWS,
)
from sashimono.engine.vision.sampling import MEASURED_SCREEN_SAMPLE
from sashimono.external.limits import DEFAULT_WAIT_SECONDS as DEFAULT_EXTERNAL_WAIT
from sashimono.external.limits import HTTP_API_DEFAULT_PORT, HTTP_API_PORT_RANGE
from sashimono.external.limits import WAIT_CHOICES as EXTERNAL_WAIT_CHOICES
from sashimono.external.setup_text import claude_code_command, codex_config, mcp_command
from sashimono.gc_policy import IDLE_S, MAX_DEFER_S
from sashimono.http_api import new_api_token
from sashimono.stall_watch import DEFAULT_THRESHOLD_MS, default_log_path
from sashimono.ui import system_clipboard
from sashimono.ui.backup_settings import BackupSection, confirm_backup_changes
from sashimono.ui.diagnostic_dialog import ReportFolderField
from sashimono.ui.encoder_recheck import EncoderRecheck
from sashimono.ui.flow_layout import FlowLayout
from sashimono.ui.library_thumbnails import THUMBNAILS_FULL, THUMBNAILS_OFF, THUMBNAILS_SIMPLE
from sashimono.ui.library_view import BACKDROP_CHECKER, BACKDROP_DARK, BACKDROP_LIGHT
from sashimono.ui.media_match import MATCH_CHOICES
from sashimono.ui.media_pool import VIEW_ICONS, VIEW_LIST
from sashimono.ui.package_dialog import PackageFolderField
from sashimono.ui.preview_handles import KEYFRAME_DRAG_CHOICES
from sashimono.ui.project_settings_dialog import LAYER_MODE_CHOICES
from sashimono.ui.style_guide_dialog import StyleGuideRow
from sashimono.ui.subtitle.timing import offset_box
from sashimono.ui.theme import THEME_CHOICES
from sashimono.ui.voice_fetch import BUSY_TEXT, Fetched, VoiceFetch, fetch_voices, terms_text
from sashimono.ui.workspace import (
    AI_IMAGE_LIMITS,
    AI_MINUTE_LIMITS,
    AI_TOKEN_LIMITS,
    AUTO_QUALITY_HEIGHT,
    DETAIL_MIN_WIDTHS,
    DOCK_TABS_BOTTOM,
    DOCK_TABS_TOP,
    EXPLORER_PREVIEW_VOLUME_RANGE,
    INSERT_ALL_TRACKS,
    INSERT_TARGET_TRACKS,
    MEASURED_SWITCH,
    MEDIA_SPLIT,
    MEDIA_TOGETHER,
    PROXY_UNUSED_LATER,
    PROXY_UNUSED_ON_USE,
    SCENES_ALWAYS,
    SCENES_ON_DEMAND,
    SCENES_WITH_AI,
    SCREEN_ON_DEMAND,
    SCREEN_ON_IMPORT,
    SCRIPTS_MOVE_ASK,
    SCRIPTS_MOVE_AUTO,
    SCRIPTS_MOVE_OFF,
    SNAP_DISTANCES,
    STILL_SECONDS_RANGE,
    SUBTITLE_WRAP_PERCENTS,
    Preferences,
)

__all__ = [
    "AUTO_QUALITY_TEXT",
    "DECODE_THREADS",
    "ENCODER_PRIORITY_CHOICES",
    "PIPELINE_DEPTHS",
    "PREFETCH_BUDGETS",
    "PREVIEW_FILL_CHOICES",
    "PREVIEW_MARGIN_CHOICES",
    "PROXY_HEIGHTS",
    "QUALITY_DIVISORS",
    "SCENE_ANALYSIS_CHOICES",
    "SCENE_THREADS",
    "PreferencesDialog",
]

#: どの作り手のエンコーダを先に試すか（#365）
#: 並びは :data:`~sashimono.engine.encoders.ENCODER_PRIORITIES` と同じ
#: NVIDIA を先にする項目は置かない 自動がすでに NVIDIA を先に試す
ENCODER_PRIORITY_CHOICES: tuple[tuple[str, str], ...] = (
    ("自動（NVIDIA → AMD → Intel → CPU 既定）", PRIORITY_AUTO),
    ("AMD の GPU を先に", PRIORITY_AMD),
    ("Intel の GPU を先に", PRIORITY_INTEL),
    ("CPU を先に（画質を取る）", PRIORITY_CPU),
)

#: 控えの大きさ 小さいほど軽いが、文字の読みやすさが落ちる
PROXY_HEIGHTS: tuple[tuple[str, int], ...] = (
    ("360p（一番軽い）", 360),
    ("540p（既定）", 540),
    ("720p（きれい）", 720),
)

#: 自動で画質を落とす項目の文言 数は判定（:meth:`Preferences.quality_for`）の境目から作る
#: 前は「画面より大きい素材では」と書いていたが、実際に見ているのは画面の大きさではなく
#: 読み込んだ素材の高さで、1080 を超える物が 1 つでもあれば落とす 文言と動きが食い違うと、
#: 1080p の画面で 1080p の素材を置いた人が「画面と同じなのに下がらない」と迷う
AUTO_QUALITY_TEXT = (
    f"高さが {AUTO_QUALITY_HEIGHT - 1} を超える素材があれば、プレビューの画質を下げる"
)

#: キーフレームの間隔が長い素材にも控えを作る項目の文言 線は控えの側の定数から作る
#: 「録画」と書くのは、どんな素材が当たるのかを知らない人にも見当が付くように
PROXY_LONG_GOP_TEXT = (
    f"キーフレームが {float(KEYFRAME_GAP_LIMIT):g} 秒より長く空く素材（録画など）にも控えを作る"
)

#: 使っていない素材の控えの扱い（#441） 値と画面の文言
PROXY_UNUSED_CHOICES: tuple[tuple[str, str], ...] = (
    (PROXY_UNUSED_LATER, "使っている素材の後で作る（既定）"),
    (PROXY_UNUSED_ON_USE, "タイムラインに置いたときに作る"),
)

#: 自動で落とすときの分母
QUALITY_DIVISORS: tuple[tuple[str, int], ...] = (
    ("1/2 画質", 2),
    ("1/4 画質", 4),
)

#: 先読みに使うメモリ（MB） 1080p の 1 枚が 8MB
PREFETCH_BUDGETS: tuple[tuple[str, int], ...] = (
    ("512MB（控えめ）", 512),
    ("1GB（既定）", 1024),
    ("2GB", 2048),
    ("4GB（たくさん貯める）", 4096),
)

#: 書き出しで、合成を書き込みの何枚ぶん先へ進めるか
#: 1 枚は画面 1 枚の RGBA（1080p で 8MB、4K で 33MB）
PIPELINE_DEPTHS: tuple[tuple[str, int], ...] = (
    ("重ねない（1 枚ずつ）", 0),
    ("2 枚先まで（既定）", 2),
    ("4 枚先まで", 4),
)

#: 重ねたレイヤーの映像デコードを、同時にいくつまで走らせるか
#: 1 なら並べない 相手になるのは**別の素材**なので、重ねた枚数より多くしても効かない
DECODE_THREADS: tuple[tuple[str, int], ...] = (
    ("並べない（1 本ずつ）", 1),
    ("2 本まで", 2),
    ("4 本まで（既定）", 4),
    ("8 本まで", 8),
)


#: 読み込んだときに場面を調べるか（:attr:`Preferences.scene_analysis`）
SCENE_ANALYSIS_CHOICES: tuple[tuple[str, str], ...] = (
    (SCENES_WITH_AI, "AI アシスタントが入っているときだけ（既定）"),
    (SCENES_ALWAYS, "いつも調べる"),
    (SCENES_ON_DEMAND, "調べない（AI が頼んだときだけ）"),
)

#: 画面の中身（文字と顔の位置 #324）をいつ調べるか（:attr:`Preferences.screen_analysis`）
SCREEN_ANALYSIS_CHOICES: tuple[tuple[str, str], ...] = (
    (SCREEN_ON_DEMAND, "AI が頼んだときだけ（既定）"),
    (SCREEN_ON_IMPORT, "読み込んだときに調べる（部品が入っていれば）"),
)

#: プレビューで何も描いていない所の地（:attr:`Preferences.preview_fill` #456）
#: 色は見本の絵の地（「見本の地」）と同じ 黒は書き出しと同じ見え方なので既定にする
PREVIEW_FILL_CHOICES: tuple[tuple[str, str], ...] = (
    (FILL_BLACK, "黒（既定 書き出しと同じ）"),
    (FILL_CHECKER, "市松模様"),
    (FILL_DARK, "暗い地"),
    (FILL_LIGHT, "明るい地"),
)

#: プレビューの画面の外の余白（:attr:`Preferences.preview_margin` #456）
PREVIEW_MARGIN_CHOICES: tuple[tuple[str, str], ...] = (
    (MARGIN_GRAY, "暗い灰色（既定）"),
    (MARGIN_BLACK, "黒"),
    (MARGIN_THEME, "テーマに合わせる"),
)

#: 画面の中の文字を読む方式（:attr:`Preferences.ocr_engine` 2026-10-21 本人の決定）
OCR_CHOICES: tuple[tuple[str, str], ...] = (
    (OCR_WINDOWS, "Windows の OCR（速い 既定）"),
    (OCR_RAPID, "飾った文字も読む（遅い RapidOCR）"),
)

#: 場面ごとに画面の中身を調べる枚数（:attr:`Preferences.screen_samples`）
SCREEN_SAMPLES: tuple[tuple[str, int], ...] = (
    ("2 枚（速い）", 2),
    ("4 枚（既定）", 4),
    ("8 枚（場面の中の動きを拾う）", 8),
)

#: 場面を調べるのに使うデコードのスレッドの数 0 はすべて 名前の（）の前は実測の説明にも使う
SCENE_THREADS: tuple[tuple[str, int], ...] = (
    ("1 本（いちばん軽い）", 1),
    ("2 本（既定）", 2),
    ("4 本", 4),
    ("すべて（いちばん速い）", 0),
)


#: AI の上限のトークンの欄の 1 目盛り（#344） 欄は万の単位で出す
TOKENS_PER_STEP = 10_000

#: 目安を出すときの物差し **プロジェクトの解像度ではなく 1920x1080 で固定する**
#: 実際の 1 枚は画質の設定でも変わるが、設定を開く前から見当が付く数でないと
#: 「どれを選べばいいか」の助けにならない
FULL_HD_FRAME_BYTES = 1920 * 1080 * BYTES_PER_FRAME_PIXEL

#: 1GB に入る枚数と、30fps での秒数 設定の画面で目安として出す
PREFETCH_FRAMES_PER_GB = 1024 * 1024 * 1024 // FULL_HD_FRAME_BYTES
PREFETCH_SECONDS_PER_GB = PREFETCH_FRAMES_PER_GB // 30


def _copy_text(text: str) -> None:
    """設定の文をクリップボードへ写す 外の AI の側の端末や設定のファイルへ貼る

    アプリのクリップボードの口（:mod:`sashimono.ui.system_clipboard`）を通す Qt の物を直に
    使うと、試験が偽物へ差し替えられず、走らせるたびに本人がコピーしていた物を消す
    """
    system_clipboard.copy_text(text)


def _tokens(box: QSpinBox, given: int) -> int:
    """万の単位の欄からトークンの数へ 欄を触っていなければ開いたときの値のまま返す

    設定ファイルに万で割り切れない値（手で書いた 123456 など）があると、欄は 12 万と出す
    そのまま掛け直すと、触っていない項目が OK だけで 120000 に変わる
    """
    if box.value() == given // TOKENS_PER_STEP:
        return given
    return box.value() * TOKENS_PER_STEP


def _megabytes(size: int) -> float:
    """バイトを MB へ 小数で返す 切り捨てると 7.9MB が 7MB になり、
    1GB に何枚入るかの見当が合わなくなる
    """
    return size / (1024 * 1024)


class PreferencesDialog(QDialog):
    """プレビューの重さに関わる設定を変える"""

    def _fit_to_screen(self, body: QWidget) -> None:
        """中身が収まる大きさで開く ただし画面の 9 割より大きくはしない（残りは巻物で見る）

        巻物にすると中身の大きさを窓が知らず、小さな窓で開く 横は項目が切れない幅にする
        """
        wanted = body.sizeHint()
        width = wanted.width() + self._scroll.verticalScrollBar().sizeHint().width() + 24
        height = wanted.height() + 64
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            width = min(width, int(available.width() * 0.9))
            height = min(height, int(available.height() * 0.9))
        self.resize(width, height)

    def __init__(
        self,
        preferences: Preferences,
        parent: QWidget | None = None,
        *,
        send_log: SendLog | None = None,
        external_command: Sequence[str] | None = None,
    ) -> None:
        """今の設定から項目を並べる ``send_log`` があれば送った物を見るボタンを出す

        ``external_command`` は外の AI に貼る設定の文の起動のコマンド（#561） 省くと今の起動の
        場所から組む 画面の写真（``tools/shots.py``）は見本の場所を渡す 渡さないと、撮った人の
        python の場所（本人の名前を含みうる）が写真に写る
        """
        super().__init__(parent)
        self._external_command = (
            list(external_command) if external_command is not None else mcp_command()
        )
        #: 開いたときの設定 :meth:`preferences` はここから画面の項目だけを変える
        self._given = preferences
        #: AI へ送った物の記録（#425） 渡されなければ記録を見るボタンを出さない（AI の欄の無い所）
        self._send_log = send_log
        self.setWindowTitle("設定")

        form = QFormLayout()

        self._use_proxy = QCheckBox("プレビューに低解像度の控えを使う", self)
        self._use_proxy.setChecked(preferences.use_proxy)
        self._use_proxy.setToolTip(
            "大きい素材を読み込んだときに、裏で低解像度の控えを作って"
            "プレビューだけ差し替える 書き出しは必ず元の素材から行う"
        )
        form.addRow(self._use_proxy)

        self._proxy_height = QComboBox(self)
        for label, height in PROXY_HEIGHTS:
            self._proxy_height.addItem(label, height)
        self._select(self._proxy_height, preferences.proxy_height)
        form.addRow("控えの大きさ", self._proxy_height)

        self._proxy_long_gop = QCheckBox(PROXY_LONG_GOP_TEXT, self)
        self._proxy_long_gop.setChecked(preferences.proxy_long_gop)
        # 数は控えの側（sashimono.engine.cache.proxy）から取る 理由は下の説明の欄と同じ
        short, long, longest, proxied = MEASURED_KEYFRAME_SEEK_MS
        self._proxy_long_gop.setToolTip(
            f"キーフレームが {float(KEYFRAME_GAP_LIMIT):g} 秒より長く空く素材"
            "（録画ソフトの既定で撮った物など）は、1080p 以下でも控えを作る\n"
            "飛ぶたびに遠くのキーフレームから読み直すので、再生位置を動かすと待たされる\n"
            f"1080p で飛んで 1 コマ出すまでの実測: 2 秒間隔 {short}ms ／ 8 秒間隔 {long}ms ／"
            f" 50 秒間隔 {longest}ms ／ 控え {proxied}ms\n"
            "控えを作る間は CPU か GPU を使う 切ると作らず、作った控えも使わない"
        )
        form.addRow(self._proxy_long_gop)

        thread_speed, process_speed = MEASURED_PROXY_SPEED
        self._proxy_process = QCheckBox("控えを別のプロセスで作る（速く、操作を止めない）", self)
        self._proxy_process.setChecked(preferences.proxy_process)
        self._proxy_process.setToolTip(
            "控えをアプリの中のスレッドで作ると、画面や先読みと取り合って遅くなり、"
            "作っている間は操作も重くなる\n"
            "画面を操作しながら、裏で先読みや解析が動いている所で作った実測: "
            f"スレッド {thread_speed:g} 倍速 ／ "
            f"別のプロセス {process_speed:g} 倍速\n"
            "子のプロセスを起こせない機械では、入れたままでもスレッドで作る"
        )
        form.addRow(self._proxy_process)

        analysis_thread, analysis_process = MEASURED_ANALYSIS
        self._analysis_process = QCheckBox(
            "素材の解析（波形・サムネイル・場面）を別のプロセスで行う", self
        )
        self._analysis_process.setChecked(preferences.analysis_process)
        self._analysis_process.setToolTip(
            "解析をアプリの中のスレッドで行うと、先読みや画面と取り合って遅くなり、"
            "解析している間は操作も重くなる\n"
            "先読みを回しながら場面を解析した実測: "
            f"スレッド {analysis_thread:g} 倍速 ／ 別のプロセス {analysis_process:g} 倍速\n"
            "子のプロセスを起こせない機械では、入れたままでもスレッドで行う"
        )
        form.addRow(self._analysis_process)

        export_thread, export_process = MEASURED_EXPORT_SPEED
        self._export_process = QCheckBox("書き出しを別のプロセスで行う", self)
        self._export_process.setChecked(preferences.export_process)
        self._export_process.setToolTip(
            "書き出しをアプリの中のスレッドで行うと、先読みや画面と取り合って遅くなる\n"
            "先読みを回しながら書き出した実測: "
            f"スレッド {export_thread:g} 倍速 ／ 別のプロセス {export_process:g} 倍速\n"
            "子のプロセスで GPU を使えない機械では、入れたままでもスレッドで書き出す "
            "書き出した絵が乱れるときは切る"
        )
        form.addRow(self._export_process)

        self._proxy_unused = QComboBox(self)
        for value, text in PROXY_UNUSED_CHOICES:
            self._proxy_unused.addItem(text, value)
        self._proxy_unused.setCurrentIndex(
            max(0, self._proxy_unused.findData(preferences.proxy_unused))
        )
        self._proxy_unused.setToolTip(
            "控えは、タイムラインで使っている素材（再生位置に近い所を使う物から）を先に作る\n"
            "使っていない素材の控えを、その後で作るか、タイムラインに置いたときに作るか\n"
            "置いたときに作ると CPU・GPU と置き場を使わずに済むが、置いた直後は控えが無い"
        )
        form.addRow("使っていない素材の控え", self._proxy_unused)

        self._auto_quality = QCheckBox(AUTO_QUALITY_TEXT, self)
        self._auto_quality.setChecked(preferences.auto_quality)
        self._auto_quality.setToolTip(
            f"読み込んだ素材のどれかの高さ（縦の画素数 縦撮りは回した後の高さ）が "
            f"{AUTO_QUALITY_HEIGHT - 1} を超えると、プレビューを「下げたときの画質」で描く "
            "書き出しは変わらない\n"
            "切ると、4K の素材でも等倍で描く 画質は上がるが、再生が追いつかなくなる"
        )
        form.addRow(self._auto_quality)

        self._auto_divisor = QComboBox(self)
        for label, divisor in QUALITY_DIVISORS:
            self._auto_divisor.addItem(label, divisor)
        self._select(self._auto_divisor, preferences.auto_quality_divisor)
        form.addRow("下げたときの画質", self._auto_divisor)

        self._prefetch = QCheckBox("手が止まっている間に、先のコマを描いておく", self)
        self._prefetch.setChecked(preferences.prefetch)
        self._prefetch.setToolTip(
            "編集していない間に、再生ヘッドの先を描いて取っておく 貯まった所は"
            "出すだけで済むので、重い所でも再生が止まらない 描いている間は"
            "GPU を使うので、ほかの作業が重くなるなら切る"
        )
        form.addRow(self._prefetch)

        self._prefetch_budget = QComboBox(self)
        for label, budget in PREFETCH_BUDGETS:
            self._prefetch_budget.addItem(label, budget)
        self._select(self._prefetch_budget, preferences.prefetch_budget_mb)
        form.addRow("先読みに使うメモリ", self._prefetch_budget)

        same_thread_ms, other_thread_ms = MEASURED_PREFETCH_STALL_MS
        self._prefetch_thread = QCheckBox("先読みを別のスレッドで描く（操作を止めない）", self)
        self._prefetch_thread.setChecked(preferences.prefetch_thread)
        self._prefetch_thread.setToolTip(
            "画面と同じスレッドで先読みすると、1 コマ描く間は操作を受け付けない "
            f"4K を 3 枚重ねて効果を積んだ所で、操作が {same_thread_ms}ms 待たされる所が、"
            f"別のスレッドなら {other_thread_ms}ms で済む（どちらも 95 パーセンタイル） "
            "GPU のドライバとの相性で先読みした絵が乱れるときは切る "
            "共有した GL を作れない機械では、入れたままでも画面のスレッドで先読みする"
        )
        form.addRow(self._prefetch_thread)

        self._prefetch_yield = QCheckBox("操作している間は先読みを止める", self)
        self._prefetch_yield.setChecked(preferences.prefetch_yield)
        self._prefetch_yield.setToolTip(
            "タイムラインとプレビューを触っている間は先読みを貯めず、手が止まってから貯める\n"
            "先読みは別のスレッドでも Python を動かすので、操作の最中に貯めると"
            "クリックの応答が遅れることがある\n"
            "切ると操作中も貯め続ける（操作の直後の再生で先読みが効くのが少し早い）"
        )
        form.addRow(self._prefetch_yield)

        (slow_click, slow_proxy), (quick_click, quick_proxy) = MEASURED_SWITCH
        self._responsive_switch = QCheckBox("裏の処理より画面の応答を優先する", self)
        self._responsive_switch.setChecked(preferences.responsive_switch)
        self._responsive_switch.setToolTip(
            "アプリの中の裏の処理（先読み・解析）と画面が取り合うとき、画面へ早く順番を回す\n"
            f"裏で Python が回り続けている間に 1 本選ぶ実測: {slow_click:g}ms → {quick_click:g}ms\n"
            f"そのぶん裏の処理は遅くなる（同じ所でスレッドで作る控え: {slow_proxy:g} 倍速 → "
            f"{quick_proxy:g} 倍速） 別のプロセスで作る控えには影響しない"
        )
        form.addRow(self._responsive_switch)

        self._gc_manual = QCheckBox("ごみ集めの全体回を、手が止まってから回す", self)
        self._gc_manual.setChecked(preferences.gc_manual)
        self._gc_manual.setToolTip(
            "Python のメモリの片付けのうち、全部を見て回る回（大きなプロジェクトで 1 回 30ms 前後）"
            f"を自動で走らせず、操作が {IDLE_S:g} 秒止まったときに回す\n"
            "選ぶ・動かす最中の 1〜2 コマの止まりが減る代わりに、操作し続ける間は片付けが遅れて"
            f"メモリが少し増える（遅らせるのは長くて {MAX_DEFER_S:g} 秒）\n"
            "画面の止まりの記録に、ごみ集めの世代 2 が多く出たときに入れる"
        )
        form.addRow(self._gc_manual)

        self._pipeline_depth = QComboBox(self)
        for label, depth in PIPELINE_DEPTHS:
            self._pipeline_depth.addItem(label, depth)
        self._select(self._pipeline_depth, preferences.export_pipeline_depth)
        self._pipeline_depth.setToolTip(
            "書き出しで、GPU の合成と、CPU の色変換・エンコード・多重化を重ねて進める "
            "合成済みの絵を貯めるぶんメモリを使う（1080p で 1 枚 8MB、4K で 33MB）ので、"
            "深くすれば速いとは限らない 実測では 4K で 4 枚先まで貯めると 2 枚より遅くなった "
            "メモリが足りない機械では「重ねない」にする"
        )
        form.addRow("書き出しの先読み", self._pipeline_depth)

        cpu_ms, gpu_ms = MEASURED_GPU_COLOR_MS
        self._export_gpu_color = QCheckBox("書き出しの色変換を GPU で行う（速い）", self)
        self._export_gpu_color.setChecked(preferences.export_gpu_color)
        self._export_gpu_color.setToolTip(
            "合成した絵を動画用の色（BT.709）へ直す所を GPU で行い、運ぶ量も減らす "
            f"1080p で素材を 3 枚重ねた書き出しが、1 コマ {cpu_ms}ms から {gpu_ms}ms になった "
            "色の差は 8bit の丸めの 1 まで "
            "書き出す前に、縞と乱数の試験の絵を書き出しと同じ大きさで CPU の変換と比べ、"
            "食い違えば自分で CPU に戻る（暗転で始まる動画でも確かめられる） "
            "書き出した動画の色や絵が乱れるときは切る"
        )
        form.addRow(self._export_gpu_color)

        self._export_chapters = QCheckBox("マーカーをチャプターとして埋める", self)
        self._export_chapters.setChecked(preferences.export_chapters)
        self._export_chapters.setToolTip(
            "名前の付いた目印（目盛りの旗）を、書き出す動画の章にする プレーヤーで章送りができる "
            "効くのは mp4・mov・mkv だけ 書き出しの窓でも替えられ、替えた値はここに残る"
        )
        form.addRow(self._export_chapters)

        # 書き出しのビットレート（#414） 大きさと画質の釣り合いは人と作品で違う
        self._export_bitrate_auto = QCheckBox("書き出しのビットレートを素材に合わせる", self)
        self._export_bitrate_auto.setChecked(preferences.export_bitrate_auto)
        self._export_bitrate_auto.setToolTip(
            "書き出しの窓と AI の書き出しのビットレートの初めの値を、置いた素材のビットレート"
            f"（作品の大きさと fps に直して {MATCH_HEADROOM:g} 倍）にする 下の値を上限にする "
            "書き出すたびに圧縮し直すので、素材より少し高い値にしておくと崩れを抑えられる "
            "それより上げても見た目はほとんど変わらず、ファイルだけが大きくなる "
            "色を大きく変える・細かい図形を重ねるなど、素材より細かい絵を書き出すときや、"
            "大きさより画質を取りたいときは切る"
        )
        form.addRow(self._export_bitrate_auto)
        self._export_bitrate = QSpinBox(self)
        self._export_bitrate.setRange(*BITRATE_RANGE_MBPS)
        self._export_bitrate.setSuffix(" Mbps")
        self._export_bitrate.setValue(preferences.export_bitrate_mbps)
        self._export_bitrate.setToolTip(
            "素材に合わせるときは上限、合わせないときはこの値で書き出す "
            "1080p の 30fps なら 8〜12 Mbps で、配信の多くが勧める範囲に入る"
        )
        form.addRow("書き出しのビットレート", self._export_bitrate)

        self._encoder_priority = QComboBox(self)
        for label, value in ENCODER_PRIORITY_CHOICES:
            self._encoder_priority.addItem(label, value)
        # 読み込みで知らない値は自動へ直してある（workspace の _choice） ここで足す項目は要らない
        self._encoder_priority.setCurrentIndex(
            max(0, self._encoder_priority.findData(preferences.encoder_priority))
        )
        self._encoder_priority.setToolTip(
            "書き出しの「自動」と控えの作成で、どのエンコーダを先に試すか "
            "選んだ側がこの機械で使えなければ、次の候補へ落ちる "
            "GPU は速く CPU が空くので編集を続けながら書き出せる "
            "同じビットレートなら CPU（libx264）の方がきれいなことが多い "
            "書き出しの窓でコーデックを名指しすれば、そちらが勝つ"
        )
        recheck = QPushButton("エンコーダを確かめ直す", self)
        recheck.setToolTip(
            "どのエンコーダが使えるかは、起動して最初に書き出すときに 1 度だけ確かめて覚えている "
            "GPU の駆動の不調で使えなかった物が、PC の再起動や駆動の入れ直しで直ったときに押す"
        )
        recheck.clicked.connect(self._recheck_encoders)
        encoder_row = QHBoxLayout()
        encoder_row.addWidget(self._encoder_priority, 1)
        encoder_row.addWidget(recheck)
        form.addRow("エンコーダの優先", encoder_row)
        self._encoder_status = QLabel("", self)
        self._encoder_status.setWordWrap(True)
        form.addRow("", self._encoder_status)
        #: 確かめ直しを裏で進める係 壊れた駆動で固まっても設定の窓を固めない
        self._encoder_recheck = EncoderRecheck(self)

        self._decode_threads = QComboBox(self)
        for label, threads in DECODE_THREADS:
            self._decode_threads.addItem(label, threads)
        self._select(self._decode_threads, preferences.decode_threads)
        self._decode_threads.setToolTip(
            "重ねたクリップの映像デコードを、素材ごとに分けて同時に走らせる "
            "並べられるのは別の素材どうしだけなので、重ねた枚数より多くしても増えない "
            "デコード中の絵を素材の数だけ抱える（4K で 1 枚 33MB）ので、"
            "メモリの少ない機械では減らす 書き出しとプレビューの両方に効く"
        )
        form.addRow("レイヤーの並列デコード", self._decode_threads)

        self._smooth_audio_motion = QCheckBox(
            "リバーブ・ディレイ・音程のキーフレームをなめらかに動かす", self
        )
        self._smooth_audio_motion.setChecked(preferences.smooth_audio_motion)
        self._smooth_audio_motion.setToolTip(
            "前の音を読む音の効果は 0.34 秒ごとの区切りで掛ける 入れると区切りの中でも値を"
            "少しずつ移す 切ると区切りの頭の値のまま掛け、動きが最大 0.34 秒遅れて段になる "
            "値の動く所だけ手間が倍になるので、遅い機械で再生が途切れるときは切る "
            "書き出しとプレビューの両方に効く"
        )
        form.addRow(self._smooth_audio_motion)

        self._native_modules = QCheckBox("AviUtl2 のスクリプトモジュール（DLL）を読み込む", self)
        self._native_modules.setChecked(preferences.native_modules)
        self._native_modules.setToolTip(
            "テレビ字幕のように、処理を DLL に切り出した配布スクリプトを動かす "
            "合成フォントのように、AviUtl2 の汎用プラグイン（.aux2）が出す "
            "モジュールもここで読む 読み込むのはスクリプトフォルダに自分で置いた物と、"
            "AviUtl2 の Plugin フォルダの物だけ DLL は Sashimono と"
            "同じ権限で動くので、信頼できない物は置かない"
        )
        form.addRow(self._native_modules)

        self._pool_progress = QCheckBox("控えと解析の進み具合を、素材一覧の行にも出す", self)
        self._pool_progress.setChecked(preferences.pool_progress)
        self._pool_progress.setToolTip(
            "素材ごとに、控え（プロキシ）と波形・サムネイルを作っている途中の割合と、"
            "作れなかったことを行の後ろに添える 切ってもステータスバーには全体の"
            "進み具合が出て、作れなかった理由も終わったときに出る"
        )
        form.addRow(self._pool_progress)

        self._hdr_notice = QCheckBox("HDR の素材を読み込んだら知らせる", self)
        self._hdr_notice.setChecked(preferences.hdr_notice)
        self._hdr_notice.setToolTip(
            "HDR（PQ・HLG）や広い色域（BT.2020）の印が付いた素材を読み込んだときに、"
            "SDR（Rec.709）として扱うので白っぽく表示・書き出しされることを知らせる "
            "切っても素材一覧の行には印が付く"
        )
        form.addRow(self._hdr_notice)

        self._stall_watch = QCheckBox("画面の止まりを記録する（カクつきの報告用）", self)
        self._stall_watch.setChecked(preferences.stall_watch)
        self._stall_watch.setToolTip(
            f"操作を {DEFAULT_THRESHOLD_MS:g}ms より長く受け付けなかった所を、その瞬間の"
            "処理の並びとごみ集めの時間と一緒に書き残す\n"
            f"置き場: {default_log_path()}\n"
            "カクつきを報告するときに入れて、起きた後にこのファイルを添えてもらう 普段は切る"
            "（見張りの分だけ少し重くなり、記録も溜まる）"
        )
        form.addRow(self._stall_watch)

        # 診断情報（#516）は送らずに本人が保存する 保存の窓を初めに開く所だけを選ぶ
        self._report_folder = ReportFolderField(preferences.report_folder, self)
        self._report_folder.setToolTip(
            "ヘルプ → 診断情報を作る… で作った報告を保存するときに、初めに開くフォルダ "
            "空は「ドキュメント」 保存した所は次に開く所として覚える\n"
            "診断情報は自動では送らない 中身を見て、保存したファイルを本人が報告に添える"
        )
        form.addRow("診断情報を保存する場所", self._report_folder)

        # 一覧の上のボタンでも切り替えられる ここにも置くのは、設定を開いて OK を
        # 押したときに、ボタンで選んだ表示を黙って既定へ戻さないため
        self._media_view = QComboBox(self)
        self._media_view.addItem("一覧（名前・長さ・大きさを 1 行ずつ）", VIEW_LIST)
        self._media_view.addItem("アイコン（サムネイルを並べる）", VIEW_ICONS)
        self._media_view.setCurrentIndex(max(0, self._media_view.findData(preferences.media_view)))
        self._media_view.setToolTip("素材一覧の上の「一覧」「アイコン」のボタンと同じ")
        form.addRow("素材一覧の表示", self._media_view)

        self._match_video = QComboBox(self)
        for value, text in MATCH_CHOICES:
            self._match_video.addItem(text, value)
        self._match_video.setCurrentIndex(
            max(0, self._match_video.findData(preferences.match_video))
        )
        self._match_video.setToolTip(
            "空のプロジェクトへ最初の動画を置いたとき、プロジェクトの解像度とフレームレートが"
            "動画と違えばどうするか フレームレートを変えられるのはタイムラインが空のときだけ"
        )
        form.addRow("最初の動画に合わせる", self._match_video)
        self._new_project_layers = QComboBox(self)
        for value, text in LAYER_MODE_CHOICES:
            self._new_project_layers.addItem(text, value)
        self._new_project_layers.setCurrentIndex(
            max(0, self._new_project_layers.findData(preferences.new_project_layers))
        )
        self._new_project_layers.setToolTip(
            "新しく作るプロジェクトと、起動した直後の空のプロジェクトの方式 "
            "新規作成の窓でもプロジェクトごとに選べる 開いたプロジェクトの方式は変えない"
        )
        form.addRow("新しいプロジェクトの置き方", self._new_project_layers)
        self._new_project_style = StyleGuideRow(
            preferences.new_project_style_guide, self, title="新しい作品の編集の方針"
        )
        self._new_project_style.setToolTip(
            "新しく作る作品と、起動した直後の空の作品に入れる編集の方針（AI アシスタントが従う"
            "書体・色・字幕の見た目・テンポ・使ってよい効果）\n開いている作品の方針は変えない"
            " 作品ごとの方針は ファイル → プロジェクト設定… で変える"
        )
        form.addRow("新しい作品の編集の方針", self._new_project_style)
        self._media_split = QComboBox(self)
        self._media_split.addItem("映像と音声を別のレイヤーに分ける（既定）", MEDIA_SPLIT)
        self._media_split.addItem("1 本のクリップにまとめる", MEDIA_TOGETHER)
        self._media_split.setCurrentIndex(
            max(0, self._media_split.findData(preferences.media_split))
        )
        self._media_split.setToolTip(
            "音声のある動画を置いたとき 分けると、置いたレイヤーに映像、その次のレイヤーから"
            "音声を 1 本ずつ並べ（ゲームの録画のマイクの声のように音声が何本あっても）、"
            "足りなければレイヤーを足す どれも一緒に動く（映像と音声のトラックを分ける方式では"
            "音声トラックを音声ごとに使う） まとめると映像と音声を 1 本のクリップで持ち、"
            "音声が 2 本以上あれば 1 本目だけを置く"
        )
        form.addRow("動画の映像と音声", self._media_split)
        self._dock_tabs = QComboBox(self)
        self._dock_tabs.addItem("上（既定）", DOCK_TABS_TOP)
        self._dock_tabs.addItem("下", DOCK_TABS_BOTTOM)
        self._dock_tabs.setCurrentIndex(max(0, self._dock_tabs.findData(preferences.dock_tabs)))
        self._dock_tabs.setToolTip(
            "オブジェクト設定と AI アシスタント、メディアと字幕のように、"
            "重ねたパネルを切り替えるタブをどちらの辺に出すか"
        )
        form.addRow("重ねたパネルのタブ", self._dock_tabs)
        self._theme = QComboBox(self)
        for value, text in THEME_CHOICES:
            self._theme.addItem(text, value)
        self._theme.setCurrentIndex(max(0, self._theme.findData(preferences.theme)))
        self._theme.setToolTip(
            "画面の色 OK を押すとその場で切り替わる（再起動は要らない） "
            "「Windows の設定に合わせる」は、Windows の 設定 → 個人用設定 → 色 の"
            "アプリの明るい・暗い（アプリ モード）に合わせ、変えたときも付いていく "
            "プレビューの絵そのもの（書き出す色）はテーマで変わらない"
        )
        form.addRow("画面の色（テーマ）", self._theme)
        self._splash_motion = QCheckBox("起動画面で進み具合の文字を切り替える", self)
        self._splash_motion.setChecked(preferences.splash_motion)
        self._splash_motion.setToolTip(
            "起動している間、起動画面の下の文字を「部品を読んでいます」「作品を開いています」の"
            "ように段ごとに切り替える 切ると「起動しています」のまま動かない "
            "起動画面そのものはどちらでも出る 次の起動から効く"
        )
        form.addRow(self._splash_motion)
        self._preview_fill = QComboBox(self)
        for value, text in PREVIEW_FILL_CHOICES:
            self._preview_fill.addItem(text, value)
        self._preview_fill.setCurrentIndex(
            max(0, self._preview_fill.findData(preferences.preview_fill))
        )
        self._preview_fill.setToolTip(
            "プレビューの画面の中で、どのクリップも描いていない所に敷く地 "
            "黒い映像と見分けたいときに市松などへ変える "
            "書き出しとスナップショットはどれを選んでも黒 "
            "黒以外のときはプレビューの左下に「書き出しでは黒」の印が出る 地は見本の絵の地と同じ色"
        )
        form.addRow("プレビューの何も無い所", self._preview_fill)
        self._preview_margin = QComboBox(self)
        for value, text in PREVIEW_MARGIN_CHOICES:
            self._preview_margin.addItem(text, value)
        self._preview_margin.setCurrentIndex(
            max(0, self._preview_margin.findData(preferences.preview_margin))
        )
        self._preview_margin.setToolTip(
            "プレビューの枠と作品の縦横比が違うときにできる、画面の外の帯の色 "
            "書き出しには入らない 「テーマに合わせる」はプレビューの周りと同じ色"
        )
        form.addRow("プレビューの画面の外", self._preview_margin)
        self._preview_handles = QCheckBox("プレビューで外枠を出して直接動かす", self)
        self._preview_handles.setChecked(preferences.preview_handles)
        self._preview_handles.setToolTip(
            "選んだクリップの外枠をプレビューに出す 中をドラッグで位置、角で拡大率"
            "（Alt で縦横別々）、角の外で回転 Shift で縦か横の一方だけ・15 度刻み"
        )
        form.addRow(self._preview_handles)
        self._keyframe_drag = QComboBox(self)
        for value, text in KEYFRAME_DRAG_CHOICES:
            self._keyframe_drag.addItem(text, value)
        self._keyframe_drag.setCurrentIndex(
            max(0, self._keyframe_drag.findData(preferences.keyframe_drag))
        )
        form.addRow("キーフレームのある値を動かしたとき", self._keyframe_drag)
        self._preview_handles.toggled.connect(self._keyframe_drag.setEnabled)
        self._keyframe_drag.setEnabled(preferences.preview_handles)

        self._value_lines = QCheckBox("タイムラインのクリップに不透明度・音量の線を出す", self)
        self._value_lines.setChecked(preferences.value_lines)
        self._value_lines.setToolTip(
            "絵のクリップには不透明度、音のクリップには音量の線を引く 線を上下にドラッグで値、"
            "Ctrl+クリックでキーフレーム、点をドラッグで移動、点の右クリックで削除 "
            "音付きの動画は右クリックでどちらの線を出すか切り替える"
        )
        form.addRow(self._value_lines)
        self._detail_min_width = QSpinBox(self)
        self._detail_min_width.setRange(*DETAIL_MIN_WIDTHS)
        self._detail_min_width.setSuffix(" px")
        self._detail_min_width.setValue(preferences.detail_min_width)
        self._detail_min_width.setToolTip(
            "タイムラインでこれより細いクリップは、名前・サムネイル・波形を描かず細い帯にする "
            "細い帯には絵の平均の色と音の大きさだけを描き、マウスを載せると名前と長さが出る "
            "下げると引いた表示でも中身を細かく見られ、上げると短いクリップが多いときに描くのが軽い"
        )
        form.addRow("中身を描くクリップの最小の幅", self._detail_min_width)
        self._stretch_waves = QCheckBox(
            "ズーム中は波形を伸ばして仮に描き、止まってから描き直す", self
        )
        self._stretch_waves.setChecked(preferences.stretch_waves)
        self._stretch_waves.setToolTip(
            "初めて見る倍率の波形を作らず、近い倍率で作った波形を伸ばして描く 止まってから"
            "（0.2 秒）正しい波形に描き直す 伸ばした間は細かい山が少しずれて見える "
            "短いクリップ 2000 本で細い帯との境を越えた先の初めての倍率の 1 段で、波形を作る "
            "3〜6ms（遅い機械ではその数倍）を省ける"
        )
        form.addRow(self._stretch_waves)

        self._double_click_reset = QCheckBox("設定パネルの名前のダブルクリックで初期値に戻す", self)
        self._double_click_reset.setChecked(preferences.double_click_reset)
        self._double_click_reset.setToolTip(
            "オブジェクト設定の行の名前（数の値はスライダーも）をダブルクリックすると、"
            "その値を初期値に戻す キーフレームのある値は再生位置のキーだけを戻す "
            "戻しても取り消せる"
        )
        form.addRow(self._double_click_reset)

        # プリセットの当て方 どれも既定は切（当てる先の文字・位置・エフェクトを残す側）
        self._preset_with_text = QCheckBox("プリセットを当てるとき、文字も一緒に当てる", self)
        self._preset_with_text.setChecked(preferences.preset_with_text)
        self._preset_with_text.setToolTip(
            "切っていると、見た目（書体・色・大きさ・縁取り・影など）だけを当て、"
            "打ってある文字はそのまま残す 入れると、保存したときの文字に置き換える"
        )
        form.addRow(self._preset_with_text)
        self._preset_with_position = QCheckBox("プリセットを当てるとき、位置（X・Y）も当てる", self)
        self._preset_with_position.setChecked(preferences.preset_with_position)
        self._preset_with_position.setToolTip(
            "切っていると、当てる先のクリップの画面の中の位置と、グループ制御の対象レイヤー数は"
            "そのまま残す 入れると、保存したクリップと同じ値にする"
            "（クリップの長さはどちらでも変えない）"
        )
        form.addRow(self._preset_with_position)
        self._preset_keep_effects = QCheckBox(
            "プリセットを当てるとき、足してあるエフェクトを残して足す", self
        )
        self._preset_keep_effects.setChecked(preferences.preset_keep_effects)
        self._preset_keep_effects.setToolTip(
            "切っていると、当てる先に足してあるエフェクトをプリセットの物と入れ替え、"
            "保存したクリップと同じ見た目にする 入れると、残したまま後ろへ足す "
            "前の版で保存したプリセット（エフェクトだけの物）は、どちらでも足す"
        )
        form.addRow(self._preset_keep_effects)

        # プリセットとエイリアスの一覧（#276 #277）の見せ方
        gpu_ms, simple_ms = MEASURED_LOOK_MS
        self._library_thumbnails = QComboBox(self)
        self._library_thumbnails.addItem("エフェクトも描く（GPU 既定）", THUMBNAILS_FULL)
        self._library_thumbnails.addItem("文字と図形だけ（軽い）", THUMBNAILS_SIMPLE)
        self._library_thumbnails.addItem("出さない（名前だけ）", THUMBNAILS_OFF)
        self._library_thumbnails.setCurrentIndex(
            max(0, self._library_thumbnails.findData(preferences.library_thumbnails))
        )
        self._library_thumbnails.setToolTip(
            "プリセットとエイリアスの一覧に出す見本の絵 どちらも別のスレッドで、"
            "見えている物から描くので、一覧はすぐ開く "
            f"1 枚描くのに GPU で {gpu_ms}ms、文字と図形だけで {simple_ms}ms（RTX 5060 Ti） "
            "GPU の方は描き始めの 1 回だけ 0.4 秒ほど準備に掛かる "
            "文字と図形だけにすると、縁取りやグローなどのエフェクトは見本に出ない "
            "描いた絵は覚えておき、中身が変わったときだけ描き直す"
        )
        form.addRow("プリセットの見本", self._library_thumbnails)
        self._library_backdrop = QComboBox(self)
        self._library_backdrop.addItem("市松模様（既定）", BACKDROP_CHECKER)
        self._library_backdrop.addItem("暗い地", BACKDROP_DARK)
        self._library_backdrop.addItem("明るい地", BACKDROP_LIGHT)
        self._library_backdrop.setCurrentIndex(
            max(0, self._library_backdrop.findData(preferences.library_backdrop))
        )
        self._library_backdrop.setToolTip(
            "見本の絵の下に敷く地 市松模様なら白い文字も黒い文字も見え、透けている所も分かる"
        )
        form.addRow("見本の地", self._library_backdrop)
        self._library_confirm_delete = QCheckBox(
            "プリセットやエイリアスを一覧から消すときに確かめる", self
        )
        self._library_confirm_delete.setChecked(preferences.library_confirm_delete)
        self._library_confirm_delete.setToolTip(
            "消した物はどちらでも一覧のごみ箱へ移り、〔元に戻す〕で戻せる "
            "続けて何件も整理するときに確かめが煩わしければ切る"
        )
        form.addRow(self._library_confirm_delete)
        self._shelf_thumbnails = QCheckBox("テンプレートの棚にも見本の絵を出す", self)
        self._shelf_thumbnails.setChecked(preferences.shelf_thumbnails)
        self._shelf_thumbnails.setToolTip(
            "棚の一覧の名前の横に小さな見本を出す 描き方は「プリセットの見本」と同じで、"
            "見えている物から別のスレッドで描き、描いた絵と読めなかった印は覚えておく "
            "切っても、選んだ 1 本の大きな下絵は出る"
        )
        form.addRow(self._shelf_thumbnails)
        self._save_overwrite = QCheckBox(
            "プリセットやエイリアスを保存するとき、同じ名前なら確認せず上書きする", self
        )
        self._save_overwrite.setChecked(preferences.save_overwrite_without_asking)
        self._save_overwrite.setToolTip(
            "切っていると、保存の窓で同じ名前を選んだときに「上書きする」の印を入れるまで"
            "保存できない 入れると印が最初から入る どちらでも前の内容はごみ箱へ移り、戻せる"
        )
        form.addRow(self._save_overwrite)

        # 持ち出し用パッケージ（#423）は素材ごと展開するので数十 GB になりうる 空きのある
        # 別のドライブへ移したい人がいる 空は既定（本人の置き場の下）
        self._package_folder = PackageFolderField(preferences.package_folder, self)
        self._package_folder.setToolTip(
            "〔持ち出し用パッケージを開く…〕で素材ごと取り出す場所 開くたびに作品ごとのフォルダを"
            "作る 要らなくなったフォルダは手で消してよい"
        )
        form.addRow("持ち出し用パッケージを開く場所", self._package_folder)

        # 作品のフォルダを写して別の作品にした人は、写した先の素材を指してほしいことがあり、
        # 元の素材を指してほしい人もいる（#447） 既定は前の版と同じ物を開く側
        self._media_relative_first = QCheckBox(
            "作品を開くとき、素材を作品のフォルダから見た場所で先に探す", self
        )
        self._media_relative_first.setChecked(preferences.media_relative_first)
        self._media_relative_first.setToolTip(
            "切っていると、保存したときの場所を先に見て、無ければ作品のフォルダから見た同じ並びの"
            "場所を見る 入れると逆の順にする（作品と素材をフォルダごと写して別の作品にしたとき、"
            "写した先の素材を開く）"
        )
        form.addRow(self._media_relative_first)

        # 素材の既定（#524）を作品をまたいで覚えるか 作品ごとに置き方を変えたい人がいる
        self._media_defaults_global = QCheckBox(
            "素材の既定（位置・大きさ・音量・頭のずれ）をほかの作品でも使う", self
        )
        self._media_defaults_global.setChecked(preferences.media_defaults_global)
        self._media_defaults_global.setToolTip(
            "クリップの右クリック〔この設定を素材の既定にする〕で覚えた既定を、作品の外にも覚え、"
            "別の作品で同じ素材を読み込んだときにも初めの値にする 素材は中身で見分けるので、"
            "場所や名前を変えても効く 切ると、覚えるのも使うのもその作品の中だけになる"
        )
        form.addRow(self._media_defaults_global)

        # 〔静止画をタイムラインへ置く〕の長さ（#525） 止め絵とサムネイルで欲しい長さが違う
        self._still_seconds = QSpinBox(self)
        self._still_seconds.setRange(*STILL_SECONDS_RANGE)
        self._still_seconds.setSuffix(" 秒")
        self._still_seconds.setValue(preferences.still_seconds)
        self._still_seconds.setToolTip(
            "編集メニューとプレビューの右クリックの〔静止画をタイムラインへ置く〕で置く長さ"
            " 置いた後はふつうのクリップと同じく端をドラッグして変えられる"
        )
        form.addRow("静止画をタイムラインへ置く長さ", self._still_seconds)

        self._wheel_unfocused = QCheckBox(
            "設定パネルで、クリックしていない欄でもホイールで値を変える", self
        )
        self._wheel_unfocused.setChecked(preferences.wheel_unfocused)
        self._wheel_unfocused.setToolTip(
            "切っていると、選択の欄・数値の欄・スライダーはクリックしてからホイールで値を変え、"
            "クリックしていない欄の上のホイールはパネルを送る "
            "入れると、カーソルを載せて回すだけで値が変わる（パネルを送る途中で通った欄も変わる）"
        )
        form.addRow(self._wheel_unfocused)

        self._timeline_snap = QCheckBox("タイムラインで近くの位置へ吸い付く（磁石）", self)
        self._timeline_snap.setChecked(preferences.timeline_snap)
        self._timeline_snap.setToolTip(
            "クリップを動かす・端を伸び縮みさせる・置くときに、ほかのクリップの頭と終わり・"
            "再生位置・キーフレーム・書き出し範囲の端へ吸い付く タイムラインの上の〔磁石〕と同じ "
            "動かしている途中で Shift を押している間は吸い付かない "
            "目盛りで再生ヘッドを動かすときは下の「再生ヘッドの吸い付き」に従う（こちらとは別）"
        )
        form.addRow(self._timeline_snap)
        self._snap_distance = QSpinBox(self)
        self._snap_distance.setRange(*SNAP_DISTANCES)
        self._snap_distance.setSuffix(" px")
        self._snap_distance.setValue(preferences.snap_distance)
        self._snap_distance.setToolTip("画面の画素で数える 拡大しても縮小しても同じ近さで吸い付く")
        form.addRow("吸い付く距離", self._snap_distance)
        self._preview_snap = QCheckBox("プレビューで位置を動かすときに吸い付く（磁石）", self)
        self._preview_snap.setChecked(preferences.preview_snap)
        self._preview_snap.setToolTip(
            "プレビューで絵を動かすときに、画面の端と中央・ほかの物の端と中央へ吸い付く"
            " タイムラインの磁石とは別に切れる 距離は上の「吸い付く距離」 "
            "動かしている途中で Shift を押している間は吸い付かない"
        )
        form.addRow(self._preview_snap)
        # タイムラインの上の〔磁石〕の隣のボタンと同じ入切（#313） 前は 3 択だったが、
        # ボタンと二重になるので入切 1 つに寄せた どちらで変えても、もう片方がそろう
        self._playhead_snap = QCheckBox("目盛りで再生ヘッドを動かすときに吸い付く", self)
        self._playhead_snap.setChecked(preferences.playhead_snap)
        self._playhead_snap.setToolTip(
            "目盛りで再生ヘッドをドラッグするときに、近くのクリップの端などへ吸い付く "
            "タイムラインの上の〔磁石〕の隣のボタンと同じ 〔磁石〕とは別に入り切りする "
            "ドラッグを始めてから Shift を押している間は外す（押してから目盛りを押すと"
            "書き出し範囲の指定になる） 距離は上の「吸い付く距離」"
        )
        form.addRow("再生ヘッドの吸い付き", self._playhead_snap)
        # 吸い付く先は 1 行に並べる 4 行に分けると、設定の窓が縦に伸びて狭い画面で欠ける
        self._playhead_snap_clips = QCheckBox("クリップの端", self)
        self._playhead_snap_clips.setChecked(preferences.playhead_snap_clips)
        self._playhead_snap_keyframes = QCheckBox("キーフレーム", self)
        self._playhead_snap_keyframes.setChecked(preferences.playhead_snap_keyframes)
        self._playhead_snap_work_area = QCheckBox("書き出し範囲の端", self)
        self._playhead_snap_work_area.setChecked(preferences.playhead_snap_work_area)
        self._playhead_snap_markers = QCheckBox("目印（マーカー）", self)
        self._playhead_snap_markers.setChecked(preferences.playhead_snap_markers)
        self._playhead_snap_markers.setToolTip(
            "目盛りの上の旗（マーカー） 目盛りの右クリックか AI アシスタントで置く"
        )
        targets = QWidget(self)
        target_row = FlowLayout(targets)
        target_row.setContentsMargins(0, 0, 0, 0)
        self._playhead_snap_targets = (
            self._playhead_snap_clips,
            self._playhead_snap_keyframes,
            self._playhead_snap_work_area,
            self._playhead_snap_markers,
        )
        for box in self._playhead_snap_targets:
            target_row.addWidget(box)
        form.addRow("再生ヘッドの吸い付く先", targets)
        self._playhead_snap.toggled.connect(self._show_playhead_snap_targets)
        self._show_playhead_snap_targets()
        self._insert_paste = QComboBox(self)
        self._insert_paste.addItem("全トラック（既定）", INSERT_ALL_TRACKS)
        self._insert_paste.addItem("貼り先と、一緒に動く相手のトラックだけ", INSERT_TARGET_TRACKS)
        self._insert_paste.setCurrentIndex(
            max(0, self._insert_paste.findData(preferences.insert_paste))
        )
        self._insert_paste.setToolTip(
            "貼り付け（挿入 Ctrl+Shift+V）で、再生ヘッドから後ろを貼る長さぶん押し出すトラック "
            "全トラックなら、ほかのトラックの字幕や BGM とマーカーも一緒に押す "
            "貼り先だけなら、コピー元のトラックと、そこで押すクリップのリンクの相手・"
            "グループの仲間・焼き込んだ字幕のトラックだけを押す どちらもロックしたトラックに"
            "押す物があれば貼らずに止める"
        )
        form.addRow("挿入貼り付けで押し出す", self._insert_paste)

        self._all_plugins = QCheckBox("AviUtl2 の汎用プラグインを全部読んで探す", self)
        self._all_plugins.setChecked(preferences.all_aviutl_plugins)
        self._all_plugins.setToolTip(
            "切っている間は、スクリプトが引くモジュールを出すと分かっている汎用プラグイン"
            "（合成フォントの comfont.aux2）だけを読む "
            "入れると AviUtl2 の Plugin フォルダの .aux2 を全部読み、ほかのプラグインが"
            "出すモジュールも探す 読んだプラグインは初期化で自分の処理を走らせる"
            "（ウィンドウを作る、Python を起動して AviUtl2 の置き場へ書く、など）ので、"
            "要る物が無いときだけ入れる"
        )
        form.addRow(self._all_plugins)

        # アシスタントの欄の上でも選べる ここにも置くのは、設定を開いて OK を
        # 押したときに、欄の上で選んだモデルを黙って既定へ戻さないため
        self._ai_model = QComboBox(self)
        for model in AI_MODELS:
            self._ai_model.addItem(model.label, model.id)
        self._ai_model.setCurrentIndex(max(0, self._ai_model.findData(preferences.ai_model)))
        self._ai_model.setToolTip("「既定」は Claude Code がアカウントに合わせて選ぶモデル")
        form.addRow("アシスタントのモデル", self._ai_model)

        self._ai_effort = QComboBox(self)
        for effort in AI_EFFORTS:
            self._ai_effort.addItem(effort.label, effort.value)
        self._ai_effort.setCurrentIndex(max(0, self._ai_effort.findData(preferences.ai_effort)))
        self._ai_effort.setToolTip(
            "高くするほどよく考えてから答える代わりに、遅く、使う量も増える "
            "Claude Haiku 4.5 はこの指定を受け付けないので、選んでも渡さない"
        )
        form.addRow("アシスタントの考える深さ", self._ai_effort)
        # 受け付けないモデルでは選べなくする アシスタント欄の上と同じ振る舞い
        # 選べたままだと、変えても応答に何も効かない
        self._ai_model.currentIndexChanged.connect(self._update_effort_enabled)
        self._update_effort_enabled()

        self._chat_enter_sends = QCheckBox(
            "アシスタントの入力欄で Enter だけで送る（改行は Shift+Enter）", self
        )
        self._chat_enter_sends.setChecked(preferences.chat_enter_sends)
        self._chat_enter_sends.setToolTip(
            "切ると Ctrl+Enter で送り、Enter は改行になる 日本語の変換を確定する Enter では送らない"
        )
        form.addRow(self._chat_enter_sends)

        self._ai_busy_animation = QCheckBox("アシスタントの実行中を動く印で見せる", self)
        self._ai_busy_animation.setChecked(preferences.ai_busy_animation)
        self._ai_busy_animation.setToolTip(
            "入力欄の上の状態の行に、回る印を添える 切っても「実行中」などの文字は出る"
        )
        form.addRow(self._ai_busy_animation)

        self._ai_done_alert = QCheckBox("アシスタントが終えたらタスクバーで知らせる", self)
        self._ai_done_alert.setChecked(preferences.ai_done_alert)
        self._ai_done_alert.setToolTip(
            "送った指示がすべて終わったとき、別の窓を触っていたらタスクバーのボタンを光らせる"
        )
        form.addRow(self._ai_done_alert)

        self._ai_handoff = QCheckBox("アシスタントが途中で止まったら引き継ぎの要約を出す", self)
        self._ai_handoff.setChecked(preferences.ai_handoff)
        self._ai_handoff.setToolTip(
            "エラー・中断・上限・許可しなかった操作などで止まったとき、変えた物・取り消し方・"
            "残りを AI の欄に出す 切っても要約は作り、AI に続きを頼むと読める"
        )
        form.addRow(self._ai_handoff)

        self._ai_auto_update = QCheckBox("AI の部品を自動で新しくする", self)
        self._ai_auto_update.setChecked(preferences.ai_auto_update)
        self._ai_auto_update.setToolTip(
            "配布版で、1 日に 1 回まで PyPI に AI の部品（Claude Agent SDK と同梱の Claude Code）の"
            "新しい版を確かめ、試した範囲の中の版を裏で入れる 新しいモデルは古い部品では使えない"
            " 切ると確かめも入れ替えもしない（導入の欄から手で更新できる）"
        )
        form.addRow(self._ai_auto_update)

        self._update_check = QCheckBox("起動したときに新しい版を確かめる", self)
        self._update_check.setChecked(preferences.update_check)
        self._update_check.setToolTip(
            "確かめるのは数時間に 1 回まで 見つけたら裏で落とし、署名と中身を確かめてから"
            "知らせる 繋がらないときは何も言わない 切ると今の版に留まる"
            "（ヘルプの〔更新を確かめる…〕で手で確かめられる）"
        )
        form.addRow(self._update_check)

        self._update_beta = QCheckBox("ベータ版も受け取る", self)
        self._update_beta.setChecked(preferences.update_beta)
        self._update_beta.setToolTip(
            "正式版より先に出す版 新しい機能を早く使える代わりに、作りが大きく変わることがある"
        )
        form.addRow(self._update_beta)

        self._update_confirm = QCheckBox("新しい版を入れる前に尋ねる", self)
        self._update_confirm.setChecked(preferences.update_confirm)
        self._update_confirm.setToolTip(
            "入れるには再起動が要る 切ると、落として確かめた版を、尋ねずに次の起動の頭で入れる"
            " どちらでも、編集や書き出しの途中で勝手に再起動はしない"
        )
        form.addRow(self._update_confirm)

        self._scripts_move = QComboBox(self)
        for value, text in (
            (SCRIPTS_MOVE_AUTO, "起動したときに自動で移す"),
            (SCRIPTS_MOVE_ASK, "移すかを尋ねる（同じ物は 1 度だけ）"),
            (SCRIPTS_MOVE_OFF, "何もしない"),
        ):
            self._scripts_move.addItem(text, value)
        self._scripts_move.setCurrentIndex(
            max(0, self._scripts_move.findData(preferences.scripts_move))
        )
        self._scripts_move.setToolTip(
            "配布版の Sashimono.exe の隣の scripts に自分で置いた物を、"
            "%APPDATA%\\Sashimono\\scripts へ移すか 自動更新では新しい版へ写すが、"
            "zip を手で展開し直してフォルダごと入れ替えると消える 移し先に同じ名前の物があれば"
            "上書きせずに残し、移した物と残した物を 1 度知らせる"
            " どれを選んでも〔互換〕→〔exe の隣のスクリプトを移す…〕から移せる"
        )
        form.addRow("exe の隣の scripts に置いた物", self._scripts_move)

        self._subtitle_wrap = QCheckBox("新しい字幕を画面の幅で自動で折り返す", self)
        self._subtitle_wrap.setChecked(preferences.subtitle_wrap)
        self._subtitle_wrap.setToolTip(
            "字幕の〔焼き込み〕で作るテキストに、画面の幅に合わせた折り返しの幅を入れる"
            " 長い字幕が画面の端で切れず、字の大きさや書体を変えても折り返し直す"
            " 句読点や閉じ括弧を行の頭に置かず、英単語は途中で切らない"
            " 既にあるテキストは変えない（テキストの設定の「折り返しの幅」で 1 本ずつ変えられる）"
            " 字幕の整形で入れた改行はそのまま残し、それでも幅を超える行だけをさらに折り返す"
        )
        form.addRow(self._subtitle_wrap)
        self._subtitle_wrap_percent = QSpinBox(self)
        self._subtitle_wrap_percent.setRange(*SUBTITLE_WRAP_PERCENTS)
        self._subtitle_wrap_percent.setSuffix(" %")
        self._subtitle_wrap_percent.setValue(preferences.subtitle_wrap_percent)
        self._subtitle_wrap_percent.setToolTip(
            "画面の幅の何 % で折り返すか 90 で左右に 5% ずつ余白が残り、縁取りや影が端に掛からない"
        )
        form.addRow("字幕を折り返す幅", self._subtitle_wrap_percent)
        self._subtitle_wrap.toggled.connect(self._subtitle_wrap_percent.setEnabled)
        self._subtitle_wrap_percent.setEnabled(preferences.subtitle_wrap)
        self._subtitle_look_remember = QCheckBox(
            "字幕を置くとき、最後に使った見た目を選んでおく", self
        )
        self._subtitle_look_remember.setChecked(preferences.subtitle_look_remember)
        # 覚えた見た目は画面に欄を持たない 持ち越さないと、設定を開いて OK を押しただけで忘れる
        self._subtitle_look_last = preferences.subtitle_look_last
        self._subtitle_look_remember.setToolTip(
            "字幕の〔焼き込み〕と〔選んだ行を置く〕の窓で、前に置いたときの見た目"
            "（プリセット・エイリアス・テンプレート）を最初から選んでおく"
            " 切っていると、タイムラインで選んでいるテキストがあればそれ、無ければ既定の見た目"
            " 話し手ごとに分けた見た目は覚えない（全員の見た目だけ）"
        )
        form.addRow(self._subtitle_look_remember)
        self._speakers_after_transcribe = QCheckBox(
            "字幕を起こし終えたら、続けて話者を分ける", self
        )
        self._speakers_after_transcribe.setObjectName("speakers_after_transcribe")
        self._speakers_after_transcribe.setChecked(preferences.speakers_after_transcribe)
        self._speakers_after_transcribe.setToolTip(
            "起こした字幕に、誰が話しているか（話者 1・話者 2 …）を続けて付ける"
            " 字幕パネルの〔話者を分ける…〕で部品を入れてから使う この機械で動き、音は外へ送らない"
            " 2 時間の素材で CPU で 10 分ほど（日本語の合成の声 1 分を 4 秒で分けた）"
            " 1 人で話す動画しか作らないなら切ったままでよい"
        )
        form.addRow(self._speakers_after_transcribe)

        # 退避とバックアップの欄は塊ごと別のファイルに置く（決めたことも向こうの説明にある）
        self._backups = BackupSection(preferences, self)
        self._backups.add_rows(form)
        #: OK で消してよいと確かめた物（容量の上限） 設定を当てる側はこの中だけを消す
        self.approved_trim: list[TrimItem] = []
        self._restyle_keep_wrap = QCheckBox(
            "テンプレートを着せ替えても、テキストの折り返しの幅を残す", self
        )
        self._restyle_keep_wrap.setChecked(preferences.restyle_keep_wrap)
        self._restyle_keep_wrap.setToolTip(
            "テンプレートの棚の〔選択中のクリップに適用〕で、今のテキストの「折り返しの幅」を"
            "そのまま残す 切っていると、テンプレートが持たない項目はどれも既定に戻り、"
            "棚の見本と同じ見た目になる（AviUtl と YMM4 のテンプレートの多くは折り返しの幅を"
            "持たないので、折り返さない） 字幕の枠の幅を先に決めてから着せ替える人は入れる"
            " 幅を使っているテキストでは、折り返しが効くように組み方も今のまま残す"
            "（AviUtl のテンプレートの組み方「AviUtl2 と同じ」は折り返さないため）"
            " 文字と文字送りは、どちらでも今のまま残す"
        )
        form.addRow(self._restyle_keep_wrap)

        self._ai_ask_questions = QCheckBox("あいまいなときは、AI が質問する", self)
        self._ai_ask_questions.setChecked(preferences.ai_ask_questions)
        self._ai_ask_questions.setToolTip(
            "指示があいまいで、どう受け取るかで結果が大きく変わるときだけ、AI アシスタントが"
            "作業の前に選択肢つきで質問する（1 つの話題で 1 回） 確かめれば分かることや、"
            "後で簡単に直せることは聞かない 切ると聞き返さずに進める"
            " 変えると、次の指示から新しい会話になる"
        )
        form.addRow(self._ai_ask_questions)

        self._ai_plan_first = QCheckBox("長い作業は、AI が先に計画を示す", self)
        self._ai_plan_first.setChecked(preferences.ai_plan_first)
        self._ai_plan_first.setToolTip(
            "手順が 3 つ以上かかる頼みは、AI アシスタントが始める前に目標と手順を AI のパネルに"
            "出し、手順ごとに進み具合を書く 〔区切りで止める〕で今の手順を終えた所で止め、"
            "〔続ける〕で止めた所から続きを頼める 計画を書く分だけ道具の呼び出しが増える"
            "（手順 1 つに 2 回ほど） 切ると計画を書かずに進める"
            " 変えると、次の指示から新しい会話になる"
        )
        form.addRow(self._ai_plan_first)

        self._ai_ask_before_ungroup = QCheckBox("AI がグループを解く前に聞く", self)
        self._ai_ask_before_ungroup.setChecked(preferences.ai_ask_before_ungroup)
        self._ai_ask_before_ungroup.setToolTip(
            "AI アシスタントがグループを解除する前に、解除してよいかを AI のパネルで尋ねる"
            "〔変更を自動で承認〕を入れていても尋ねる 〔解除しない〕を選ぶと、AI はグループを"
            "残したまま続ける 切ると、ほかの編集と同じ許可の確かめだけになる"
        )
        form.addRow(self._ai_ask_before_ungroup)

        self._ai_auto_approve = QCheckBox("〔変更を自動で承認〕を入れた状態で始める", self)
        self._ai_auto_approve.setChecked(preferences.ai_auto_approve)
        self._ai_auto_approve.setToolTip(
            "AI のパネルの〔変更を自動で承認〕を、起動したときから入れておく 取り消せる編集を"
            "1 つずつ確かめずに進める 保存・書き出しなど取り消せない操作と、AI へ送る物の"
            "確かめは入れていても出る 確かめの箱の〔この指示の間は許可〕で、指示 1 回分だけ"
            "任せることもできる"
        )
        form.addRow(self._ai_auto_approve)

        self._ai_external_access = QCheckBox("外の AI からの接続を受け付ける", self)
        self._ai_external_access.setChecked(preferences.ai_external_access)
        self._ai_external_access.setToolTip(
            "Claude Code や Codex などの外の AI から、起動中のこのアプリで開いている作品を"
            "読み、取り消せる編集をできるようにする 外の AI の MCP の設定に"
            "「Sashimono.exe --mcp」を書くと繋がる 保存していない編集も読まれる 作品を変える"
            "頼みは、許可の窓で許したときだけ行い、〔元に戻す〕で戻せる 保存・書き出しなど"
            "取り消せない操作は外からはできない"
            " 繋げるのはこの PC の今のユーザーのプログラムだけ AI へ送る物の確かめは、アプリの中の"
            " AI と同じく出る 初めて道具を呼んだ接続は、許すかを窓で尋ねる 切のときは受け口を"
            "開かず、繋がっている接続も切る"
        )
        form.addRow(self._ai_external_access)

        self._ai_external_auto_approve = QCheckBox("外の AI の変更を自動で承認する", self)
        self._ai_external_auto_approve.setChecked(preferences.ai_external_auto_approve)
        self._ai_external_auto_approve.setToolTip(
            "外の AI からの取り消せる編集を、許可の窓を出さずに行う アプリの中の AI の"
            "〔変更を自動で承認〕とは別の設定 入れると、窓を見ていない間にも外から作品が変わる"
            "（〔元に戻す〕で戻せる 取り消しの名前の頭に〔外の AI …〕と出る） AI へ送る物の"
            "確かめは入れていても出る"
        )
        form.addRow(self._ai_external_auto_approve)

        self._ai_external_wait = QComboBox(self)
        for seconds in EXTERNAL_WAIT_CHOICES:
            name = f"{seconds // 60} 分" if seconds >= 60 and seconds % 60 == 0 else f"{seconds} 秒"
            if seconds == DEFAULT_EXTERNAL_WAIT:
                name += "（既定）"
            self._ai_external_wait.addItem(name, seconds)
        self._ai_external_wait.setCurrentIndex(
            max(0, self._ai_external_wait.findData(preferences.ai_external_wait_seconds))
        )
        self._ai_external_wait.setToolTip(
            "外の AI からの頼み 1 回で、許可の窓と送ってよいかの窓の返事、アプリの中の AI の"
            "作業の終わりを待つ長さ 過ぎたら作品を変えずに断る 外の AI にも待つ長さがあり"
            "（Codex は既定で約 60 秒）、それより長くすると、窓に答えても結果が外の AI へ届かない"
            " 長くするときは外の AI の側の待ち（Codex なら config.toml の"
            " tool_timeout_sec）も伸ばす"
        )
        form.addRow("外の AI の頼みを待つ長さ", self._ai_external_wait)
        self._add_external_clients(form, preferences)
        self._add_external_setup(form)
        self._add_http_api(form, preferences)
        self._check_loudness = QComboBox(self)
        for target, name in LOUDNESS_TARGETS:
            self._check_loudness.addItem(name, target)
        self._check_loudness.setCurrentIndex(
            max(0, self._check_loudness.findData(preferences.check_loudness_target))
        )
        self._check_loudness.setToolTip(
            "AI アシスタントが仕上がりを調べる（check_output）ときに比べる、全体の音量"
            "（積分ラウドネス ITU-R BS.1770）の基準 出す先に合わせて選ぶ 配信の多くは"
            " -14 LUFS にそろえて再生し、欧州の放送は -23、日本の放送は -24 を求める"
            " 基準から 1 LU を超えて外れると知らせる AI に別の基準を頼めばその値で調べる"
        )
        form.addRow("仕上がりを調べる音量の基準", self._check_loudness)
        # 山を抑えるか（#414） 山の立ち上がりを残したい作品（音楽・効果音）もある
        self._loudness_limiter = QCheckBox(
            "音量をそろえるとき、届かなければ山をリミッターで抑える", self
        )
        self._loudness_limiter.setChecked(preferences.loudness_limiter)
        self._loudness_limiter.setToolTip(
            "AI アシスタントが全体の音量を基準へそろえるとき、一瞬の山が上限（-1 dBFS）に当たって"
            "基準に届かなければ、音のクリップの最後にリミッターを積んで山だけを抑え、基準まで上げる"
            " 抑える量は下の上限まで それでも届かなければ届かないことを伝える 抑えて下がる分は"
            "見込んで掛け、もう 1 度そろえても抑える前の音から数え直す 自分で値を変えた"
            "リミッターがあれば重ねて抑えず、その上限より上へは上げない 切ると山の手前で止め、"
            "届かないことを伝える リミッターは設定パネルの「リミッター」で直せる"
        )
        form.addRow(self._loudness_limiter)
        self._loudness_depth = QComboBox(self)
        for depth, name in LIMITER_DEPTHS:
            self._loudness_depth.addItem(name, depth)
        self._loudness_depth.setCurrentIndex(
            max(0, self._loudness_depth.findData(preferences.loudness_depth))
        )
        self._loudness_depth.setToolTip(
            "上限いっぱいではなく、基準へ届くのに要る量だけを抑える 59 分の話し声の配信から"
            "作った 2 本では、-14 LUFS に届くのに 8.1 dB と 9.8 dB 要った（6 dB では -15.4 と"
            " -16.6 に止まった） 6 dB より深く抑えた所は全体の 0.3% ほどだった"
            " 深いほど大声や破裂音の立ち上がりが丸くなる"
        )
        self._loudness_depth.setEnabled(preferences.loudness_limiter)
        self._loudness_limiter.toggled.connect(self._loudness_depth.setEnabled)
        form.addRow("音量をそろえるときに抑える山の上限", self._loudness_depth)
        # AI の起こしのモデル（#469） 速さと精度の釣り合いは機械と素材で答えが違う
        self._ai_transcribe_model = QComboBox(self)
        for info in ASR_MODELS:
            self._ai_transcribe_model.addItem(info.describe(), info.name)
        self._ai_transcribe_model.setCurrentIndex(
            max(0, self._ai_transcribe_model.findData(preferences.ai_transcribe_model))
        )
        self._ai_transcribe_model.setToolTip(
            "AI アシスタントが字幕を起こすとき、モデルを頼まれなければ使うモデル"
            " AI は自分の判断で小さいモデルへ下げない 「速く下書きで」「small で」と頼めば"
            "その起こしだけ従う large-v3 が一番正確 GPU の無い PC では長い素材に時間が掛かるので、"
            "下書きだけでよければ large-v3-turbo（速度重視）へ下げる"
            " 字幕パネルの窓から起こすときは窓で選んだモデルを使う"
        )
        form.addRow("AI が字幕を起こすモデル", self._ai_transcribe_model)
        # 語の時刻（#420） 起こす時間と切る位置の確かさの釣り合いは人で違う
        self._word_timestamps = QCheckBox("字幕起こしで語の時刻も取る", self)
        self._word_timestamps.setChecked(preferences.word_timestamps)
        self._word_timestamps.setToolTip(
            "語ごとの時刻を取ると、AI アシスタントが切る前に語の境目を確かめ、言葉の途中で切れた"
            "所と字幕の文言と音の食い違いを調べられる 起こす時間は素材によって変わり、長いときは"
            "2 倍ほどになる 切っても、語の時刻が要るときは AI が今の字幕へ足せる"
        )
        form.addRow(self._word_timestamps)
        # 字幕の時刻（#426） 寄せ方が合う素材と、字幕を出す早さの好みは人で違う
        self._subtitle_fit_voice = QCheckBox("起こした字幕の時刻を声に合わせる", self)
        self._subtitle_fit_voice.setChecked(preferences.subtitle_fit_voice)
        self._subtitle_fit_voice.setToolTip(
            "字幕起こしの後で、行の頭と終わりを近く（前後 0.5 秒）の声の出だしと終わりへ寄せる"
            " 寄せないと字幕が声より 0.2〜0.3 秒早く出ることがある（合成の声で測った値）"
            " 寄せると頭のずれは 9 割が 0.09 秒以内"
            " 音楽や大きな雑音の上で話す素材で合わないときは切る"
        )
        form.addRow(self._subtitle_fit_voice)
        self._subtitle_start_offset = offset_box(self, preferences.subtitle_start_offset_ms)
        self._subtitle_start_offset.setToolTip(
            "起こした字幕を出す時刻をずらす 負は声より早く出す（読み始めやすい人向け）"
            " 0 で声の出だし"
        )
        form.addRow("起こした字幕を出す時刻", self._subtitle_start_offset)
        self._subtitle_end_offset = offset_box(self, preferences.subtitle_end_offset_ms)
        self._subtitle_end_offset.setToolTip(
            "起こした字幕を消す時刻をずらす 正は声より遅く消す（読み切れない人向け） 0 で声の終わり"
            " 次の行の頭は越えない"
        )
        form.addRow("起こした字幕を消す時刻", self._subtitle_end_offset)
        # 検査の直しの回数（#339） どこまで AI に任せるかは人で違う
        self._ai_fix_rounds = QSpinBox(self)
        self._ai_fix_rounds.setRange(*FIX_ROUNDS_RANGE)
        self._ai_fix_rounds.setSuffix(" 回")
        self._ai_fix_rounds.setSpecialValueText("直さない（調べるだけ）")
        self._ai_fix_rounds.setValue(preferences.ai_fix_rounds)
        self._ai_fix_rounds.setToolTip(
            "AI アシスタントが仕上がりを調べて（check_output）見つけた問題を、直して調べ直す回数の"
            "上限 上限に達すると、その指示ではもう編集せず、残った問題を伝えて止まる"
            " 直すのは音量の基準・混ぜた音の音割れ・止まった字幕のはみ出しだけで、隙間を詰める・"
            "無音を削るなどは尋ねてから直す 直した回ごとに〔元に戻す〕1 回で戻せる"
            " 0 にすると調べるだけで直さない"
        )
        form.addRow("AI が仕上がりを直す回数", self._ai_fix_rounds)
        # ダッキング（#329）の既定 声を聞かせたい量と BGM の動き方の好みは人と作品で違う
        # AI が値を言わなければこれを使う 道具の引数で 1 回ごとに変えることもできる
        self._duck_depth = QSpinBox(self)
        self._duck_depth.setRange(*DUCK_DEPTH_DB_RANGE)
        self._duck_depth.setSuffix(" dB")
        self._duck_depth.setValue(preferences.duck_depth_db)
        self._duck_depth.setToolTip(
            "AI アシスタントが BGM を話している間だけ下げる（ダッキング）ときに下げる量"
            " 6 dB でおよそ半分の大きさ、12 dB で 4 分の 1、20 dB で 10 分の 1"
            " 声が BGM に埋もれるなら大きく、BGM が消えたように感じるなら小さくする"
        )
        form.addRow("BGM を声の間に下げる量", self._duck_depth)
        self._duck_attack = QSpinBox(self)
        self._duck_attack.setRange(*DUCK_ATTACK_MS_RANGE)
        self._duck_attack.setSingleStep(50)
        self._duck_attack.setSuffix(" ms")
        self._duck_attack.setValue(preferences.duck_attack_ms)
        self._duck_attack.setToolTip(
            "話し始める前から BGM を下げ始め、話し始めで下がり切るまでの長さ"
            " 短いと BGM がぶつりと切れたように聞こえ、長いと下げ始めが早く目立つ"
        )
        form.addRow("BGM を下げる速さ", self._duck_attack)
        self._duck_release = QSpinBox(self)
        self._duck_release.setRange(*DUCK_RELEASE_MS_RANGE)
        self._duck_release.setSingleStep(100)
        self._duck_release.setSuffix(" ms")
        self._duck_release.setValue(preferences.duck_release_ms)
        self._duck_release.setToolTip(
            "話し終えてから BGM が元の大きさへ戻るまでの長さ 文と文の間がこれと下げる速さの和より"
            "短ければ、間でも戻さずに下げたままにする 短いと文の間で BGM が出入りして落ち着かない"
        )
        form.addRow("BGM が戻る速さ", self._duck_release)
        self._add_emphasis_rows(form, preferences)
        self._add_direction_rows(form, preferences)
        self._add_explorer_rows(form, preferences)
        self._add_seam_rows(form, preferences)
        self._add_narration_rows(form, preferences)
        self._add_auto_fix_rows(form, preferences)
        self._add_reframe_rows(form, preferences)

        # AI へ送る物（#342） 何が外へ出るかを、送る前に本人が決められるようにする
        # 尋ねる物ごとに 1 行 いつも送る物と送り先は、選べないので下の説明に書く
        self._ai_sends: dict[Outbound, QComboBox] = {}
        current = preferences.send_choices()
        for kind in ASKED:
            send_box = QComboBox(self)
            for choice in SendChoice:
                send_box.addItem(choice.label, choice.value)
            send_box.setCurrentIndex(max(0, send_box.findData(current[kind].value)))
            send_box.setToolTip(f"{kind.detail}\n送り先: {DESTINATION}")
            self._ai_sends[kind] = send_box
            form.addRow(f"AI へ送る物: {kind.label}", send_box)
        always = "・".join(kind.label for kind in Outbound if not kind.asked)
        sends_note = QLabel(
            f"AI アシスタントは、道具の結果を {DESTINATION} へ送る"
            f" {always}は、AI に編集を頼むといつも送る"
            " 上の 3 つは、初めて送るときに尋ねる（「送る前に尋ねる」）"
            " 窓で「送る」と答えるとここが「尋ねずに送る」になる"
            " 「送らない」にした絵と文字を使う道具は動かさず、名前と場所は伏せ字にして送る"
            " Claude Code の自動メモは渡さず、会話の全文と絵はこの機械に残さない",
            self,
        )
        sends_note.setWordWrap(True)
        form.addRow(sends_note)
        self._add_sent_rows(form, preferences)
        self._add_limit_rows(form, preferences)
        self._scene_analysis = QComboBox(self)
        for value, text in SCENE_ANALYSIS_CHOICES:
            self._scene_analysis.addItem(text, value)
        self._scene_analysis.setCurrentIndex(
            max(0, self._scene_analysis.findData(preferences.scene_analysis))
        )
        self._scene_analysis.setToolTip(
            "素材を読み込んだときと、プロジェクトを開いたときに、動画の場面の切り替わりを"
            "裏で調べて覚えておくか AI アシスタントが「場面ごとに切る」などで使う "
            "覚えた結果は次からは読み直さない（素材を差し替えたら調べ直す） "
            "素材を全フレーム読むので、長い動画では CPU をしばらく使う "
            "「作らない」でも、AI が頼んだ素材はその場で調べる（終わるまで AI が待つ）"
        )
        form.addRow("読み込んだときに場面を調べる", self._scene_analysis)

        self._scene_threads = QComboBox(self)
        for label, threads in SCENE_THREADS:
            self._scene_threads.addItem(label, threads)
        self._select(self._scene_threads, preferences.scene_threads)
        self._scene_threads.setToolTip(
            "場面を調べるときに、動画のデコードに使うスレッドの数 多いほど早く終わるが、"
            "その間は編集と再生に回る CPU が減る 4K 30fps の 154 秒の動画での実測は "
            + " ／ ".join(
                f"{label.split('（')[0]} {MEASURED_SCENE_SECONDS[threads]:g} 秒"
                for label, threads in SCENE_THREADS
            )
            + "（論理 20 コアの機械） 次に調べる素材から効く"
        )
        form.addRow("場面を調べるのに使う CPU", self._scene_threads)
        self._add_screen_rows(form, preferences)

        self._ripple_playhead = QCheckBox(
            "削除して詰めたあと、再生ヘッドを削除した位置の頭へ動かす", self
        )
        self._ripple_playhead.setChecked(preferences.ripple_playhead)
        self._ripple_playhead.setToolTip(
            "Shift+Delete と右クリックの「削除して詰める」で、消したクリップ（リンクした映像と"
            "音声も）の一番早い頭へ再生ヘッドを動かす そのまま再生すればつなぎ目の前後が見える"
            " 再生中に消したときは、止めずに頭から続ける 末尾を消したときは新しい末尾へ寄せ、"
            "再生中でもそこで止める（続きが無いので）"
            " 詰めない削除（Delete）と取り消しでは動かさない 切ると再生ヘッドは元の位置に残る"
        )
        form.addRow(self._ripple_playhead)

        self._ripple_layers = QCheckBox(
            "削除して詰めたとき、別のトラックの字幕と重ねの層も一緒に詰める", self
        )
        self._ripple_layers.setChecked(preferences.ripple_layers)
        self._ripple_layers.setToolTip(
            "「削除して詰める」と AI の詰める削除で、番組の時間が抜けるとき（同じ時間に別の絵が"
            "残らないとき）だけ、ほかのトラックの字幕・テロップ・場面切り替え・効果音も同じだけ"
            "前へ動かす 消した所に掛かった字幕とテロップは一緒に消え、場面切り替えは外れる"
            " 消した所の前後へ曲がまたいでいるトラックとロックしたトラックは動かさない"
            " 消した所で終わる音はそこで切って一緒に動かし、消した所に収まる音は一緒に消える"
            "（消えたら状態の行で知らせる）"
            " 切ると、消したクリップのトラックだけが詰まる"
        )
        form.addRow(self._ripple_layers)

        # 測った値をそのまま置く 「なんとなく軽くなる」ではなく、
        # どの組が 60fps に入るのかを見て選べるようにする
        # 数は控えの側（sashimono.engine.cache.proxy）から取る ここへ直に書くと、
        # 測り直したときに画面の側だけ古くなる
        plain, proxied, both = MEASURED_THREE_LAYERS_MS
        filling, showing = MEASURED_PREFETCH_MS
        compose, readback, convert, muxing = MEASURED_EXPORT_MS
        serial_ms, pipelined_ms = MEASURED_EXPORT_TOTAL_MS
        cpu_ms, gpu_ms = MEASURED_GPU_COLOR_MS
        one_thread, many_threads = MEASURED_DECODE_MS
        note = QLabel(
            f"4K を 3 枚重ねたときの実測（1 コマ {BUDGET_MS:.1f}ms が 60fps の目安）\n"
            f"元のまま {plain}ms ／ 控えを使う {proxied}ms ／ さらに画質を下げる {both}ms\n"
            "効果を積むと余裕が減る ぼかしまでなら控えのままでぎりぎり入り、"
            "画質も下げると余裕が出る ぼかしと発光まで積むとどの組でも入らない"
            f"（4K を 1 枚置いただけなら、元のままでも {MEASURED_ONE_LAYER_MS}ms で収まる）\n"
            "この機械で測るには tools\\bench_proxy.py\n"
            f"先読みは 1 枚 {_megabytes(FULL_HD_FRAME_BYTES):.1f}MB（1920x1080）"
            f" 1GB でおよそ {PREFETCH_FRAMES_PER_GB} 枚＝{PREFETCH_SECONDS_PER_GB} 秒ぶん\n"
            f"貯めるのに 1 枚 {filling}ms 掛かる代わりに、貯まった所は {showing}ms で出せる"
            "（上と同じ 4K 3 枚 + blur）\n"
            f"書き出しの内訳は 1 枚あたり 合成 {compose}ms ／ 読み戻し {readback}ms ／"
            f" 色変換 {convert}ms ／ エンコード + 多重化 {muxing}ms"
            "（1920x1080 を 3 枚重ね、NVIDIA GPU）\n"
            f"後ろの 2 つを重ねると、書き出し全体で 1 枚 {serial_ms:.1f}ms の所が"
            f" {pipelined_ms:.1f}ms になる\n"
            f"色変換を GPU で行うと、同じ書き出しが 1 枚 {cpu_ms}ms の所が {gpu_ms}ms になる\n"
            f"レイヤーを並べてデコードすると、同じ素材の合成が 1 枚 {one_thread:.1f}ms の所が"
            f" {many_threads:.1f}ms になる この機械で測るには tools\\bench_export.py",
            self,
        )
        note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        # 項目は縦に長く、ノートの画面では下の項目と OK が画面の外へはみ出していた
        # 項目と説明だけを巻物にし、OK と取り消しはいつも見える下に置く
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.addLayout(form)
        body_layout.addWidget(note)
        body_layout.addStretch(1)
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidget(body)

        layout = QVBoxLayout(self)
        layout.addWidget(self._scroll, 1)
        layout.addWidget(buttons)
        self._fit_to_screen(body)

        self._use_proxy.toggled.connect(self._proxy_height.setEnabled)
        # 控えを切っていれば、どの素材にも作らない 選べても効かない項目は出さない
        self._use_proxy.toggled.connect(self._proxy_long_gop.setEnabled)
        self._proxy_long_gop.setEnabled(preferences.use_proxy)
        self._prefetch.toggled.connect(self._prefetch_budget.setEnabled)
        self._prefetch_budget.setEnabled(preferences.prefetch)
        self._prefetch.toggled.connect(self._prefetch_thread.setEnabled)
        self._prefetch_thread.setEnabled(preferences.prefetch)
        self._prefetch.toggled.connect(self._prefetch_yield.setEnabled)
        self._prefetch_yield.setEnabled(preferences.prefetch)
        self._use_proxy.toggled.connect(self._proxy_process.setEnabled)
        self._proxy_process.setEnabled(preferences.use_proxy)
        self._use_proxy.toggled.connect(self._proxy_unused.setEnabled)
        self._proxy_unused.setEnabled(preferences.use_proxy)
        self._auto_quality.toggled.connect(self._auto_divisor.setEnabled)
        self._proxy_height.setEnabled(preferences.use_proxy)
        self._auto_divisor.setEnabled(preferences.auto_quality)
        # DLL を読まない設定では汎用プラグインも読まないので、選んでも効かない
        self._native_modules.toggled.connect(self._all_plugins.setEnabled)
        self._all_plugins.setEnabled(preferences.native_modules)

    def _update_effort_enabled(self, _index: int = -1) -> None:
        choice = find_model(str(self._ai_model.currentData()))
        self._ai_effort.setEnabled(choice is None or choice.effort)

    def _show_playhead_snap_targets(self, _checked: bool = False) -> None:
        """吸い付きを切ったら、吸い付く先を触れなくする 選んでも何も変わらない欄を残さない"""
        active = self._playhead_snap.isChecked()
        for box in self._playhead_snap_targets:
            box.setEnabled(active)

    @staticmethod
    def _select(box: QComboBox, value: int) -> None:
        """その値の項目を選ぶ 一覧に無ければ、その値の項目を足してから選ぶ

        設定ファイルを手で書き換えた人が、一覧に無い値を入れていることがある
        先頭のままにすると、設定を開いて OK を押しただけで**黙って別の値に
        置き換わる** 触っていない項目が変わるのは、壊したのと同じ
        """
        index = box.findData(value)
        if index < 0:
            box.addItem(f"{value}（設定ファイルの値）", value)
            index = box.findData(value)
        box.setCurrentIndex(index)

    # --- 外の AI の接続（#561） ---

    def _add_external_clients(self, form: QFormLayout, preferences: Preferences) -> None:
        """「次からも」と許した外の AI の一覧と〔取り消す〕 取り消しは OK で効く"""
        self.external_clients = QListWidget(self)
        self.external_clients.setMaximumHeight(96)
        for name, stamp in preferences.ai_external_clients:
            item = QListWidgetItem(
                f"{name or '名乗り無し'}（初めて繋いだ時刻 {time_text(stamp)}）",
                self.external_clients,
            )
            item.setData(Qt.ItemDataRole.UserRole, (name, stamp))
        self.external_clients.setToolTip(
            "外の AI の接続を許すかの窓で「次からも許す」と答えた名乗り 同じ名乗りの接続は"
            "尋ねずに通す 取り消すと、次からはもう 1 度尋ね、同じ名乗りで繋がっている接続も"
            "切る 名乗りは外の AI が自分で書く名前で、確かな見分けにはならない（この PC の"
            "今のユーザーのプログラムなら同じ名前を名乗れる）"
        )
        self.revoke_external = QPushButton("取り消す", self)
        self.revoke_external.setToolTip("選んだ名乗りの許しを取り消す OK を押すと効く")
        self.revoke_external.clicked.connect(self._revoke_external)
        self.revoke_external.setEnabled(False)
        self.external_clients.itemSelectionChanged.connect(
            lambda: self.revoke_external.setEnabled(bool(self.external_clients.selectedItems()))
        )
        row = QHBoxLayout()
        row.addWidget(self.external_clients, 1)
        row.addWidget(self.revoke_external, 0, Qt.AlignmentFlag.AlignTop)
        self.external_clients_empty = QLabel("まだありません", self)
        self.external_clients_empty.setVisible(not preferences.ai_external_clients)
        holder = QVBoxLayout()
        holder.addLayout(row)
        holder.addWidget(self.external_clients_empty)
        form.addRow("許した外の AI", holder)

    def _revoke_external(self) -> None:
        for item in self.external_clients.selectedItems():
            self.external_clients.takeItem(self.external_clients.row(item))
        self.external_clients_empty.setVisible(self.external_clients.count() == 0)

    def kept_external_clients(
        self, current: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, str], ...]:
        """OK を押した時点の「許した外の AI」から、窓で取り消した名乗りだけを外した物

        窓の一覧をそのまま使うと、窓を開いている間に接続の窓で「次からも許す」と答えた名乗りが
        OK で消え、その接続も切れる（PR #568 の指摘）
        """
        kept = {name for name, _stamp in self._external_clients_kept()}
        revoked = {name for name, _stamp in self._given.ai_external_clients} - kept
        return tuple(entry for entry in current if entry[0] not in revoked)

    def _external_clients_kept(self) -> tuple[tuple[str, str], ...]:
        kept: list[tuple[str, str]] = []
        for row in range(self.external_clients.count()):
            entry = self.external_clients.item(row).data(Qt.ItemDataRole.UserRole)
            if isinstance(entry, tuple) and len(entry) == 2:
                kept.append((str(entry[0]), str(entry[1])))
        return tuple(kept)

    def _add_external_setup(self, form: QFormLayout) -> None:
        """Claude Code と Codex にそのまま貼れる設定の文と〔写す〕

        文は今の起動の場所から組む（配る版は Sashimono.exe 開発の環境は python と -m sashimono）
        Codex の待ちは「外の AI の頼みを待つ長さ」に合わせるので、選び直したら書き直す
        """
        command = self._external_command
        self.claude_setup = QLineEdit(claude_code_command(command), self)
        self.claude_setup.setReadOnly(True)
        self.claude_setup.setCursorPosition(0)
        self.claude_setup.setToolTip(
            "PowerShell にそのまま貼って実行する（コマンドプロンプトと Git Bash では使えない）"
            " Claude Code を"
            "起動し直すと道具が見える 繋がるのはこのアプリを起動して、上の「外の AI からの"
            "接続を受け付ける」を入れている間だけ"
        )
        copy_claude = self.copy_claude = QPushButton("写す", self)
        copy_claude.clicked.connect(lambda: _copy_text(self.claude_setup.text()))
        claude_row = QHBoxLayout()
        claude_row.addWidget(self.claude_setup, 1)
        claude_row.addWidget(copy_claude)
        form.addRow("Claude Code に繋ぐ", claude_row)

        self.codex_setup = QPlainTextEdit(self)
        self.codex_setup.setReadOnly(True)
        self.codex_setup.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        # 節の全部（10 行）が巻物にせずに見える高さ 切れると、写す前に最後の行が見えない
        lines = self.codex_setup.fontMetrics().lineSpacing()
        self.codex_setup.setFixedHeight(lines * 10 + 2 * self.codex_setup.frameWidth() + 12)
        self.codex_setup.setToolTip(
            "Codex の設定のファイル（%USERPROFILE%\\.codex\\config.toml）の終わりに足す すでに"
            "[mcp_servers.sashimono] の節があるなら、足さずにその節を丸ごと置き換える（同じ節が"
            " 2 つあると読めず、ほかの MCP の設定も効かなくなる） 足したら Codex を起動し直す"
            " tool_timeout_sec は上の「外の AI の頼みを待つ長さ」に合わせてあるので、待つ長さを"
            "変えたら写し直す"
        )

        def refresh_codex() -> None:
            self.codex_setup.setPlainText(
                codex_config(command, int(self._ai_external_wait.currentData()))
            )

        refresh_codex()
        self._ai_external_wait.currentIndexChanged.connect(lambda _index: refresh_codex())
        copy_codex = self.copy_codex = QPushButton("写す", self)
        copy_codex.clicked.connect(lambda: _copy_text(self.codex_setup.toPlainText()))
        codex_row = QHBoxLayout()
        codex_row.addWidget(self.codex_setup, 1)
        codex_row.addWidget(copy_codex, 0, Qt.AlignmentFlag.AlignTop)
        form.addRow("Codex に繋ぐ", codex_row)
        guide = self.external_guide = QLabel(
            "繋ぎ方と、繋がらないときの直し方は、Wiki の「外の AI から操作する」に書いてあります",
            self,
        )
        guide.setWordWrap(True)
        form.addRow("", guide)

    def _add_http_api(self, form: QFormLayout, preferences: Preferences) -> None:
        """HTTP の API（#507）の入切・ポート・合言葉（作り直す・写す）

        入れたときに合言葉が空なら作る 空のまま入れると受け口を開けず、入れたのに繋がらない
        合言葉は伏せて見せる 設定画面を画面の共有や録画に映したときに漏れないように
        """
        self.http_api_enabled = QCheckBox("HTTP の API を受け付ける", self)
        self.http_api_enabled.setChecked(preferences.http_api_enabled)
        self.http_api_enabled.setToolTip(
            "同じ PC の中のプログラム（自作の道具・Node.js や TypeScript など）から、HTTP で"
            "起動中のこのアプリの作品を読み、取り消せる編集をできるようにする 受けるのは"
            " 127.0.0.1 だけで、下の合言葉を知るプログラムだけが呼べる 保存していない編集も"
            "読まれる 作品を変える頼みは、外の AI と同じく許可の窓で許したときだけ行う（上の"
            "「外の AI の頼みを待つ長さ」に従う） 切のときはポートを開かない"
        )
        form.addRow(self.http_api_enabled)

        self.http_api_auto_approve = QCheckBox("HTTP の API の変更を自動で承認する", self)
        self.http_api_auto_approve.setChecked(preferences.http_api_auto_approve)
        self.http_api_auto_approve.setToolTip(
            "HTTP の API からの取り消せる編集を、許可の窓を出さずに行う 外の AI の自動の承認とは"
            "別の設定 入れると、合言葉を知るどのプログラムも窓無しで作品を変えられる"
            "（〔元に戻す〕で戻せる） AI へ送る物の確かめは入れていても出る"
        )
        form.addRow(self.http_api_auto_approve)

        self.http_api_port = QSpinBox(self)
        self.http_api_port.setRange(*HTTP_API_PORT_RANGE)
        self.http_api_port.setValue(preferences.http_api_port)
        self.http_api_port.setToolTip(
            f"受け口のポート（既定 {HTTP_API_DEFAULT_PORT}） ほかのプログラムが使っていて"
            "開けないときに変える 変えたら、呼ぶ側のポートも合わせる"
        )
        form.addRow("HTTP の API のポート", self.http_api_port)

        self.http_api_token = QLineEdit(preferences.http_api_token, self)
        self.http_api_token.setPlaceholderText("入れると作ります")
        self.http_api_token.setReadOnly(True)

        def make_token(enabled: bool) -> None:
            # 開いただけでは作らない 開いて OK を押しただけで設定が変わると、触っていない項目まで
            # 書き換わったように見える 入れたときに無ければ作る
            if enabled and not self.http_api_token.text():
                self.http_api_token.setText(new_api_token())

        self.http_api_enabled.toggled.connect(make_token)
        make_token(preferences.http_api_enabled)
        self.http_api_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.http_api_token.setToolTip(
            "呼ぶプログラムが Authorization: Bearer <合言葉> で送る 〔写す〕で写せる"
            " 漏れたと思ったら〔作り直す〕 作り直して OK を押すと、前の合言葉では呼べなくなる"
        )
        renew = self.renew_http_token = QPushButton("作り直す", self)
        renew.clicked.connect(lambda: self.http_api_token.setText(new_api_token()))
        copy_token = self.copy_http_token = QPushButton("写す", self)
        copy_token.clicked.connect(lambda: _copy_text(self.http_api_token.text()))
        token_row = QHBoxLayout()
        token_row.addWidget(self.http_api_token, 1)
        token_row.addWidget(renew)
        token_row.addWidget(copy_token)
        form.addRow("HTTP の API の合言葉", token_row)

    def preferences(self) -> Preferences:
        """画面で選ばれた設定

        開いたときの設定から、画面に出している項目だけを変えて返す 一から作り直すと、
        画面に出していない項目（窓の外で覚える書き出しのフォルダなど）が OK で既定へ戻る
        （覚えたフォルダが消え、AI もそこへ書けなくなっていた）
        """
        return replace(
            self._given,
            use_proxy=self._use_proxy.isChecked(),
            proxy_height=int(self._proxy_height.currentData()),
            proxy_long_gop=self._proxy_long_gop.isChecked(),
            proxy_process=self._proxy_process.isChecked(),
            proxy_unused=str(self._proxy_unused.currentData()),
            auto_quality=self._auto_quality.isChecked(),
            auto_quality_divisor=int(self._auto_divisor.currentData()),
            prefetch=self._prefetch.isChecked(),
            prefetch_budget_mb=int(self._prefetch_budget.currentData()),
            prefetch_thread=self._prefetch_thread.isChecked(),
            prefetch_yield=self._prefetch_yield.isChecked(),
            responsive_switch=self._responsive_switch.isChecked(),
            gc_manual=self._gc_manual.isChecked(),
            analysis_process=self._analysis_process.isChecked(),
            export_process=self._export_process.isChecked(),
            export_pipeline_depth=int(self._pipeline_depth.currentData()),
            export_gpu_color=self._export_gpu_color.isChecked(),
            export_chapters=self._export_chapters.isChecked(),
            export_bitrate_auto=self._export_bitrate_auto.isChecked(),
            export_bitrate_mbps=self._export_bitrate.value(),
            encoder_priority=str(self._encoder_priority.currentData()),
            decode_threads=int(self._decode_threads.currentData()),
            smooth_audio_motion=self._smooth_audio_motion.isChecked(),
            native_modules=self._native_modules.isChecked(),
            pool_progress=self._pool_progress.isChecked(),
            hdr_notice=self._hdr_notice.isChecked(),
            stall_watch=self._stall_watch.isChecked(),
            report_folder=self._report_folder.folder(),
            all_aviutl_plugins=self._all_plugins.isChecked(),
            media_view=str(self._media_view.currentData()),
            ai_model=str(self._ai_model.currentData()),
            ai_effort=str(self._ai_effort.currentData()),
            chat_enter_sends=self._chat_enter_sends.isChecked(),
            ai_busy_animation=self._ai_busy_animation.isChecked(),
            ai_done_alert=self._ai_done_alert.isChecked(),
            ai_handoff=self._ai_handoff.isChecked(),
            ai_auto_update=self._ai_auto_update.isChecked(),
            match_video=str(self._match_video.currentData()),
            dock_tabs=str(self._dock_tabs.currentData()),
            preview_handles=self._preview_handles.isChecked(),
            preview_fill=str(self._preview_fill.currentData()),
            preview_margin=str(self._preview_margin.currentData()),
            keyframe_drag=str(self._keyframe_drag.currentData()),
            value_lines=self._value_lines.isChecked(),
            detail_min_width=self._detail_min_width.value(),
            stretch_waves=self._stretch_waves.isChecked(),
            double_click_reset=self._double_click_reset.isChecked(),
            preset_with_text=self._preset_with_text.isChecked(),
            preset_with_position=self._preset_with_position.isChecked(),
            preset_keep_effects=self._preset_keep_effects.isChecked(),
            library_thumbnails=str(self._library_thumbnails.currentData()),
            library_backdrop=str(self._library_backdrop.currentData()),
            library_confirm_delete=self._library_confirm_delete.isChecked(),
            shelf_thumbnails=self._shelf_thumbnails.isChecked(),
            save_overwrite_without_asking=self._save_overwrite.isChecked(),
            package_folder=self._package_folder.folder(),
            media_relative_first=self._media_relative_first.isChecked(),
            media_defaults_global=self._media_defaults_global.isChecked(),
            still_seconds=self._still_seconds.value(),
            wheel_unfocused=self._wheel_unfocused.isChecked(),
            timeline_snap=self._timeline_snap.isChecked(),
            snap_distance=self._snap_distance.value(),
            preview_snap=self._preview_snap.isChecked(),
            playhead_snap=self._playhead_snap.isChecked(),
            playhead_snap_clips=self._playhead_snap_clips.isChecked(),
            playhead_snap_keyframes=self._playhead_snap_keyframes.isChecked(),
            playhead_snap_work_area=self._playhead_snap_work_area.isChecked(),
            playhead_snap_markers=self._playhead_snap_markers.isChecked(),
            insert_paste=str(self._insert_paste.currentData()),
            new_project_layers=str(self._new_project_layers.currentData()),
            new_project_style_guide=self._new_project_style.guide,
            media_split=str(self._media_split.currentData()),
            theme=str(self._theme.currentData()),
            splash_motion=self._splash_motion.isChecked(),
            update_check=self._update_check.isChecked(),
            update_beta=self._update_beta.isChecked(),
            update_confirm=self._update_confirm.isChecked(),
            scripts_move=str(self._scripts_move.currentData()),
            subtitle_wrap=self._subtitle_wrap.isChecked(),
            subtitle_wrap_percent=self._subtitle_wrap_percent.value(),
            subtitle_look_remember=self._subtitle_look_remember.isChecked(),
            subtitle_look_last=self._subtitle_look_last,
            speakers_after_transcribe=self._speakers_after_transcribe.isChecked(),
            autosave=self._backups.autosave.isChecked(),
            autosave_seconds=self._backups.autosave_seconds.value(),
            backup=self._backups.backup.isChecked(),
            backup_generations=self._backups.backup_generations.value(),
            state_folder=self._backups.state_folder.folder(),
            recovery_keep_days=self._backups.recovery_keep_days.value(),
            state_limit_mb=self._backups.state_limit_mb.value(),
            restyle_keep_wrap=self._restyle_keep_wrap.isChecked(),
            ai_ask_questions=self._ai_ask_questions.isChecked(),
            ai_plan_first=self._ai_plan_first.isChecked(),
            ai_ask_before_ungroup=self._ai_ask_before_ungroup.isChecked(),
            ai_auto_approve=self._ai_auto_approve.isChecked(),
            ai_external_access=self._ai_external_access.isChecked(),
            ai_external_auto_approve=self._ai_external_auto_approve.isChecked(),
            ai_external_wait_seconds=int(self._ai_external_wait.currentData()),
            ai_external_clients=self._external_clients_kept(),
            http_api_enabled=self.http_api_enabled.isChecked(),
            http_api_port=self.http_api_port.value(),
            http_api_token=self.http_api_token.text(),
            http_api_auto_approve=self.http_api_auto_approve.isChecked(),
            ripple_playhead=self._ripple_playhead.isChecked(),
            ripple_layers=self._ripple_layers.isChecked(),
            ai_send_frames=self._send_value(Outbound.FRAMES),
            ai_send_text=self._send_value(Outbound.TEXT),
            ai_send_files=self._send_value(Outbound.FILES),
            ai_send_ask_each_call=self._send_each_call.isChecked(),
            ai_send_log=self._send_log_box.isChecked(),
            ai_limit_turn_tokens=_tokens(self._limit_turn_tokens, self._given.ai_limit_turn_tokens),
            ai_limit_turn_images=self._limit_turn_images.value(),
            ai_limit_turn_minutes=self._limit_turn_minutes.value(),
            ai_limit_day_tokens=_tokens(self._limit_day_tokens, self._given.ai_limit_day_tokens),
            ai_limit_day_images=self._limit_day_images.value(),
            ai_limit_action=str(self._limit_action.currentData()),
            ai_image_edge=int(self._image_edge.currentData()),
            check_loudness_target=int(self._check_loudness.currentData()),
            loudness_limiter=self._loudness_limiter.isChecked(),
            loudness_depth=int(self._loudness_depth.currentData()),
            ai_transcribe_model=str(self._ai_transcribe_model.currentData()),
            word_timestamps=self._word_timestamps.isChecked(),
            subtitle_fit_voice=self._subtitle_fit_voice.isChecked(),
            subtitle_start_offset_ms=self._subtitle_start_offset.value(),
            subtitle_end_offset_ms=self._subtitle_end_offset.value(),
            ai_fix_rounds=self._ai_fix_rounds.value(),
            duck_depth_db=self._duck_depth.value(),
            duck_attack_ms=self._duck_attack.value(),
            duck_release_ms=self._duck_release.value(),
            emphasis_zoom_percent=self._emphasis_zoom.value(),
            emphasis_pop_percent=self._emphasis_pop.value(),
            emphasis_shake_px=self._emphasis_shake.value(),
            emphasis_pan_px=self._emphasis_pan.value(),
            emphasis_ramp_ms=self._emphasis_ramp.value(),
            emphasis_easing=str(self._emphasis_easing.currentData()),
            direction_genre=str(self._direction_genre.currentData()),
            direction_strength=str(self._direction_strength.currentData()),
            explorer_folders=self._explorer_folder_values,
            explorer_ai_categories=tuple(
                key for key, box in self._explorer_ai_boxes.items() if box.isChecked()
            ),
            explorer_ai_bgm=self._explorer_ai_bgm.isChecked(),
            explorer_preview_volume=self._explorer_volume.value(),
            explorer_place_volumes=chosen_volumes(
                {key: spin.value() for key, spin in self._explorer_place_boxes.items()}
            ),
            explorer_double_click=str(self._explorer_double_click.currentData()),
            explorer_view=str(self._explorer_view.currentData()),
            explorer_icon_size=self._explorer_icon_size.value(),
            seam_video=str(self._seam_video.currentData()),
            seam_crossfade_ms=self._seam_crossfade.value(),
            seam_zoom_percent=self._seam_zoom.value(),
            seam_audio_fade_ms=self._seam_audio.value(),
            narration_engine_url=self._narration_url_value(),
            narration_voice=int(self._narration_voice.currentData()),
            narration_voice_name=(
                ""
                if self._narration_voice.currentData() == AUTO_VOICE
                else self._narration_voice.currentText()
            ),
            narration_speed_percent=self._narration_speed.value(),
            narration_volume_percent=self._narration_volume.value(),
            narration_ai_picks_voice=self._narration_ai_picks.isChecked(),
            narration_subtitles=self._narration_subtitles.isChecked(),
            auto_color_strength=self._auto_color_strength.value(),
            denoise_reduction_db=self._denoise_reduction.value(),
            reframe_size=str(self._reframe_size.currentData()),
            reframe_follow=str(self._reframe_follow.currentData()),
            reframe_smooth_ms=self._reframe_smooth.value(),
            reframe_faces=self._reframe_faces.isChecked(),
            scene_analysis=str(self._scene_analysis.currentData()),
            scene_threads=int(self._scene_threads.currentData()),
            screen_analysis=str(self._screen_analysis.currentData()),
            screen_samples=int(self._screen_samples.currentData()),
            ocr_engine=str(self._ocr_engine.currentData()),
        )

    def _add_screen_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """画面の中身（文字と顔の位置 #324）をいつ・どれだけ調べるか と、部品の導入の窓

        読み込むたびに裏で調べるか、頼まれてから待つかは、機械の速さと使い方で答えが違う
        """
        self._screen_analysis = QComboBox(self)
        for value, text in SCREEN_ANALYSIS_CHOICES:
            self._screen_analysis.addItem(text, value)
        self._screen_analysis.setCurrentIndex(
            max(0, self._screen_analysis.findData(preferences.screen_analysis))
        )
        self._screen_analysis.setToolTip(
            "AI アシスタントが画面の中の文字（テロップ・看板）と顔の位置を使うときに、"
            "素材を読み込んだ時点で裏で調べておくか 調べるのは場面ごとに数枚で、結果は覚える"
            "（素材を差し替えたら調べ直す） 「読み込んだときに調べる」は画面の解析の部品が"
            "入っているときだけ効く 「AI が頼んだときだけ」でも、頼まれた素材はその場で調べる"
            "（終わるまで AI が待つ）"
        )
        form.addRow("画面の文字と顔を調べる", self._screen_analysis)
        self._screen_samples = QComboBox(self)
        for label, count in SCREEN_SAMPLES:
            self._screen_samples.addItem(label, count)
        self._select(self._screen_samples, preferences.screen_samples)
        self._screen_samples.setToolTip(
            "場面の切り替わりで素材を区切り、1 つの場面で何枚の絵を調べるか 多いほど場面の中の"
            "動き（歩く人・流れるテロップ）を拾うが、その分だけ待つ 1 枚に掛かるのは"
            f" {MEASURED_SCREEN_SAMPLE}（場面の数 x 枚数だけ掛かる）"
            " 変えると、次に調べる素材から効く"
        )
        form.addRow("画面を調べる枚数（場面ごと）", self._screen_samples)
        parts = QPushButton("画面の解析の部品…", self)
        parts.setToolTip(
            "文字を読む Windows の OCR の包みと、顔の検出（onnxruntime と YuNet のモデル）を入れる"
        )
        parts.clicked.connect(self._open_vision_setup)
        form.addRow("", parts)
        self._ocr_engine = QComboBox(self)
        for value, text in OCR_CHOICES:
            self._ocr_engine.addItem(text, value)
        self._ocr_engine.setCurrentIndex(max(0, self._ocr_engine.findData(preferences.ocr_engine)))
        self._ocr_engine.setToolTip(
            "AI アシスタントが画面の中の文字を読むときの方式 "
            f"Windows の OCR は速い（{MEASURED_OCR_SECONDS[OCR_WINDOWS]}）が、飾った文字はほとんど"
            "読めない 「飾った文字も読む」は RapidOCR で読み、遅い"
            f"（{MEASURED_OCR_SECONDS[OCR_RAPID]}） 実素材の飾った題字で読めた字は"
            f" Windows の OCR {MEASURED_DECORATED_RATE[OCR_WINDOWS]}・RapidOCR"
            f" {MEASURED_DECORATED_RATE[OCR_RAPID]} 文字でない物（ゲームの模様など）を文字と読む"
            f"誤りはどちらも同じくらい出る（同じ素材で 1 枚あたり Windows の OCR"
            f" {MEASURED_FALSE_LINES[OCR_WINDOWS]}・RapidOCR {MEASURED_FALSE_LINES[OCR_RAPID]}）"
            " RapidOCR は別の部品で、下のボタンから入れる"
            "（入れずに選ぶと、AI の頼みは理由と入れ方を返して断る）"
        )
        form.addRow("画面の文字を読む方式", self._ocr_engine)
        rapid = QPushButton("飾った文字の読み取りの部品…", self)
        rapid.setToolTip(
            "RapidOCR と OpenCV を入れる（90 MB ほど） 読むモデルは部品の中に入っている"
        )
        rapid.clicked.connect(self._open_rapidocr_setup)
        form.addRow("", rapid)

    def _open_vision_setup(self) -> None:
        from sashimono.ui.vision_setup import VisionSetupDialog

        VisionSetupDialog(self).exec()

    def _open_rapidocr_setup(self) -> None:
        from sashimono.ui.vision_setup import rapidocr_setup

        rapidocr_setup(self).exec()

    def _add_emphasis_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """強調の動き（#331）の既定 どれだけ寄るか・どれだけ速く動くかは人と作品で違う
        AI が値を言わなければこれを使う 道具の引数で 1 回ごとに変えることもできる
        """

        def spin(bounds: tuple[int, int], value: int, suffix: str, step: int = 1) -> QSpinBox:
            box = QSpinBox(self)
            box.setRange(*bounds)
            box.setSingleStep(step)
            box.setSuffix(suffix)
            box.setValue(value)
            return box

        self._emphasis_zoom = spin(
            EMPHASIS_ZOOM_PERCENT_RANGE, preferences.emphasis_zoom_percent, " %", 5
        )
        self._emphasis_zoom.setToolTip(
            "AI アシスタントが話の要所で寄る（ズーム）ときの拡大率 今の大きさからの割合"
            " 大きいほど目立つが、画面の端が欠け、横並びの 2 人の片方が外れやすい"
        )
        form.addRow("強調の動き: 寄る量", self._emphasis_zoom)
        self._emphasis_pop = spin(
            EMPHASIS_POP_PERCENT_RANGE, preferences.emphasis_pop_percent, " %", 5
        )
        self._emphasis_pop.setToolTip("テロップや絵を一瞬ふくらませて戻す（ポップ）ときの拡大率")
        form.addRow("強調の動き: ふくらむ量", self._emphasis_pop)
        self._emphasis_shake = spin(EMPHASIS_SHAKE_PX_RANGE, preferences.emphasis_shake_px, " px")
        self._emphasis_shake.setToolTip(
            "揺らすときの幅（上下左右それぞれ） 大きいと字幕が読みにくくなる"
            " 画面いっぱいの動画を揺らすと、幅だけ画面の端に隙間が出る"
        )
        form.addRow("強調の動き: 揺れの幅", self._emphasis_shake)
        self._emphasis_pan = spin(EMPHASIS_PAN_PX_RANGE, preferences.emphasis_pan_px, " px", 10)
        self._emphasis_pan.setToolTip(
            "パンで向きだけを頼まれたときにずらす長さ 動かす量を頼まれたらその値を使う"
        )
        form.addRow("強調の動き: パンの長さ", self._emphasis_pan)
        self._emphasis_ramp = spin(EMPHASIS_RAMP_MS_RANGE, preferences.emphasis_ramp_ms, " ms", 50)
        self._emphasis_ramp.setToolTip(
            "動き始めてから動き切るまで（と戻るまで）の長さ 短いと急に寄ったように見え、"
            "長いと要所を過ぎてから寄り切る 0 は 1 フレームで切り替える（ジャンプカットの寄り）"
        )
        form.addRow("強調の動き: 動き切る長さ", self._emphasis_ramp)
        self._emphasis_easing = QComboBox(self)
        for easing in EMPHASIS_EASINGS:
            self._emphasis_easing.addItem(EMPHASIS_EASING_NAMES[easing], easing)
        self._emphasis_easing.setCurrentIndex(
            max(0, self._emphasis_easing.findData(preferences.emphasis_easing))
        )
        self._emphasis_easing.setToolTip(
            "動き出しと止まり方 行き過ぎて戻る・ばね・弾むは、着いた所で跳ねる"
        )
        form.addRow("強調の動き: 動き方", self._emphasis_easing)

    def _add_direction_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """演出（#470 #478）のジャンルと強さ どれだけ付けるかは人と作品で違う
        頼みの文で「派手に」などと言えば、その回だけ変えられる
        """
        self._direction_genre = QComboBox(self)
        for key, name in GENRES.items():
            self._direction_genre.addItem(name, key)
        self._direction_genre.setCurrentIndex(
            max(0, self._direction_genre.findData(preferences.direction_genre))
        )
        self._direction_genre.setToolTip(
            "AI アシスタントが演出を付けるときに使う、ジャンルごとの決まりのひとそろい"
        )
        form.addRow("演出: ジャンル", self._direction_genre)
        self._direction_strength = QComboBox(self)
        for key, name in STRENGTHS.items():
            self._direction_strength.addItem(name, key)
        self._direction_strength.setCurrentIndex(
            max(0, self._direction_strength.findData(preferences.direction_strength))
        )
        self._direction_strength.setToolTip(
            "AI アシスタントが付ける演出の多さと強さ 控えめは 1 分に寄る 1 回ほど、派手は 3 回ほど"
            " 付けすぎた演出は 1 つずつ外す手間が要るので、迷ったら控えめから"
        )
        form.addRow("演出: 強さ", self._direction_strength)

    def _add_explorer_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """エクスプローラー（#520 #521 #522）の登録・AI に使わせる分類・BGM・試聴の音量

        登録はエクスプローラーのパネルでもできる ここにも出すのは、AI に使わせる分類と
        並べて見ながら決めたいため（どのフォルダが AI に見えるかが分かる）
        """
        from sashimono.ui.explorer import (
            DOUBLE_CLICK_ACTIONS,
            ICON_SIZE_RANGE,
            VIEW_ICONS,
            VIEW_LIST,
            ask_category,
            ask_folder,
        )

        self._explorer_folder_values: tuple[LibraryFolder, ...] = preferences.explorer_folders
        self._explorer_list = QListWidget(self)
        self._explorer_list.setToolTip(
            "エクスプローラーに登録したフォルダと分類 分類はフォルダごとに 1 つ"
            " 素材はアプリに入っておらず、ネットからも取らない 使う素材の権利は登録する人が確かめる"
        )
        self._explorer_list.setMaximumHeight(110)

        def fill() -> None:
            self._explorer_list.clear()
            for folder in self._explorer_folder_values:
                self._explorer_list.addItem(f"{folder.category_name}｜{folder.path}")

        def chosen() -> LibraryFolder | None:
            row = self._explorer_list.currentRow()
            values = self._explorer_folder_values
            return values[row] if 0 <= row < len(values) else None

        def register(_checked: bool = False) -> None:
            path = ask_folder(self)
            category = ask_category(self) if path is not None else None
            if path is None or category is None:
                return
            self._explorer_folder_values = add_folder(self._explorer_folder_values, path, category)
            fill()

        def remove(_checked: bool = False) -> None:
            folder = chosen()
            if folder is not None:
                self._explorer_folder_values = remove_folder(
                    self._explorer_folder_values, folder.path
                )
                fill()

        def recategorize(_checked: bool = False) -> None:
            folder = chosen()
            category = ask_category(self, folder.category) if folder is not None else None
            if folder is None or category is None:
                return
            self._explorer_folder_values = set_category(
                self._explorer_folder_values, folder.path, category
            )
            fill()

        fill()
        buttons = QHBoxLayout()
        for text, slot in (
            ("フォルダを登録…", register),
            ("外す", remove),
            ("分類を変える…", recategorize),
        ):
            button = QPushButton(text, self)
            button.clicked.connect(slot)
            buttons.addWidget(button)
        buttons.addStretch(1)
        box = QVBoxLayout()
        box.addWidget(self._explorer_list)
        box.addLayout(buttons)
        form.addRow("エクスプローラー: 登録したフォルダ", box)

        # AI に使わせる分類（2026-11-24 本人の決定 既定は効果音と BGM だけ）
        self._explorer_ai_boxes: dict[str, QCheckBox] = {}
        row = QHBoxLayout()
        for key, name in LIBRARY_CATEGORIES.items():
            check = QCheckBox(name, self)
            check.setChecked(key in preferences.explorer_ai_categories)
            check.setToolTip(
                f"{name}の分類で登録したフォルダの素材を、AI アシスタントが探して使ってよい"
                " 切ると AI はそのフォルダの名前も見ない"
            )
            self._explorer_ai_boxes[key] = check
            row.addWidget(check)
        row.addStretch(1)
        form.addRow("エクスプローラー: AI に使わせる分類", row)

        self._explorer_ai_bgm = QCheckBox("AI が頼まれなくても BGM を付ける", self)
        self._explorer_ai_bgm.setChecked(preferences.explorer_ai_bgm)
        self._explorer_ai_bgm.setToolTip(
            "切っていると、AI は BGM を頼まれたときだけ付ける 入れると、編集を任されたときに"
            "登録した BGM から選んで敷き、声と重なる所を下げる"
            "（BGM の分類を AI に使わせるときだけ）"
        )
        form.addRow(self._explorer_ai_bgm)

        self._explorer_volume = QSpinBox(self)
        self._explorer_volume.setRange(*EXPLORER_PREVIEW_VOLUME_RANGE)
        self._explorer_volume.setSuffix(" %")
        self._explorer_volume.setValue(preferences.explorer_preview_volume)
        self._explorer_volume.setToolTip(
            "エクスプローラーの下見で鳴らす大きさ 100 % は作品の再生と同じ大きさ"
            "（素材をそのまま鳴らす）"
        )
        form.addRow("エクスプローラー: 下見の音量", self._explorer_volume)

        # 置くときの音量（#555） 分類ごとに 1 つの数の欄 表にしないのは、分類が 4 つしか無く、
        # 1 行に並べた方が見比べやすいため 狭い窓では折り返す（FlowLayout）
        self._explorer_place_boxes: dict[str, QSpinBox] = {}
        volumes = QWidget(self)
        volume_row = FlowLayout(volumes)
        volume_row.setContentsMargins(0, 0, 0, 0)
        for key in SOUND_CATEGORIES:
            name = LIBRARY_CATEGORIES[key]
            spin = QSpinBox(self)
            spin.setRange(*PLACE_VOLUME_RANGE)
            spin.setSuffix(" %")
            spin.setValue(place_volume(preferences.explorer_place_volumes, key))
            spin.setAccessibleName(f"{name}を置くときの音量")
            spin.setToolTip(
                f"{name}の分類で登録したフォルダの素材を、読み込んで置くときの音量 100 % は"
                "素材のまま その素材だけの既定（〔この設定を素材の既定にする〕）を覚えてあれば"
                "そちらが勝つ 変えても、もう読み込んだ素材には効かない"
            )
            # 幅を数の長さに止める 広がると 4 つが 1 行に収まらず、どの数がどの分類か読みにくい
            spin.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._explorer_place_boxes[key] = spin
            cell = QWidget(volumes)
            pair = QHBoxLayout(cell)
            pair.setContentsMargins(0, 0, 8, 0)
            pair.addWidget(QLabel(name, cell))
            pair.addWidget(spin)
            volume_row.addWidget(cell)
        form.addRow("エクスプローラー: 置くときの音量", volumes)

        self._explorer_double_click = QComboBox(self)
        # 選択肢はパネルと同じ表から作る ここで書き直すと、名前を変えたときに設定画面だけ古く残る
        for key, name in DOUBLE_CLICK_ACTIONS.items():
            self._explorer_double_click.addItem(name, key)
        self._explorer_double_click.setCurrentIndex(
            max(0, self._explorer_double_click.findData(preferences.explorer_double_click))
        )
        self._explorer_double_click.setToolTip(
            "エクスプローラーの中身の行をダブルクリックしたときの動き タイムラインへ置くのは"
            "ドラッグと〔タイムラインへ〕でもできる"
        )
        form.addRow("エクスプローラー: ダブルクリック", self._explorer_double_click)

        # 表示とアイコンの幅はパネルのボタンとスライダーでも選べ、選んだ物を覚える
        # ここにも出すのは、好みの設定を 1 か所で見渡せるようにするため
        self._explorer_view = QComboBox(self)
        for key, name in ((VIEW_LIST, "一覧（列のある表）"), (VIEW_ICONS, "アイコン（見本の絵）")):
            self._explorer_view.addItem(name, key)
        self._explorer_view.setCurrentIndex(
            max(0, self._explorer_view.findData(preferences.explorer_view))
        )
        self._explorer_view.setToolTip(
            "エクスプローラーの中身の出し方 パネルの〔一覧〕〔アイコン〕と同じ"
        )
        form.addRow("エクスプローラー: 表示", self._explorer_view)
        self._explorer_icon_size = QSpinBox(self)
        self._explorer_icon_size.setRange(*ICON_SIZE_RANGE)
        self._explorer_icon_size.setSingleStep(16)
        self._explorer_icon_size.setSuffix(" px")
        self._explorer_icon_size.setValue(preferences.explorer_icon_size)
        self._explorer_icon_size.setToolTip("アイコン表示の絵の幅 パネルのスライダーと同じ")
        form.addRow("エクスプローラー: アイコンの幅", self._explorer_icon_size)

    def _add_seam_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """ジャンプカットのつなぎ目（#332）の既定 溶かすか寄るか・どれだけの長さかは人と作品で違う
        AI が値を言わなければこれを使う 道具の引数で 1 回ごとに変えることもできる
        """
        self._seam_video = QComboBox(self)
        for video in SEAM_VIDEOS:
            self._seam_video.addItem(SEAM_VIDEO_NAMES[video], video)
        self._seam_video.setCurrentIndex(max(0, self._seam_video.findData(preferences.seam_video)))
        self._seam_video.setToolTip(
            "AI アシスタントが無音を詰めたつなぎ目（ジャンプカット）を目立たなくするときの"
            "映像の処理"
            " クロスフェードは前の絵から後ろの絵へ短く溶かす 寄りは後ろのクリップを 1 本おきに"
            "少し拡大して、跳びをカメラを替えたように見せる（画面の端が少し欠ける）"
        )
        form.addRow("つなぎ目: 映像の処理", self._seam_video)

        def spin(bounds: tuple[int, int], value: int, suffix: str, step: int) -> QSpinBox:
            box = QSpinBox(self)
            box.setRange(*bounds)
            box.setSingleStep(step)
            box.setSuffix(suffix)
            box.setValue(value)
            return box

        self._seam_crossfade = spin(
            SEAM_CROSSFADE_MS_RANGE, preferences.seam_crossfade_ms, " ms", 10
        )
        self._seam_crossfade.setToolTip(
            "つなぎ目で溶かす長さ 100 ms は 30 fps で 3 フレーム"
            " 長いと止めた前の絵が残って二重に見える"
        )
        form.addRow("つなぎ目: クロスフェードの長さ", self._seam_crossfade)
        self._seam_zoom = spin(SEAM_ZOOM_PERCENT_RANGE, preferences.seam_zoom_percent, " %", 1)
        self._seam_zoom.setToolTip(
            "1 本おきに寄るときの拡大率 大きいほど跳びが隠れるが、"
            "画面の端（焼き込んだ字幕や頭の上）が欠ける"
        )
        form.addRow("つなぎ目: 寄る量", self._seam_zoom)
        self._seam_audio = spin(SEAM_AUDIO_FADE_MS_RANGE, preferences.seam_audio_fade_ms, " ms", 5)
        self._seam_audio.setToolTip(
            "つなぎ目の前後の音に入れる短いフェード 波形が途中で切れて鳴る「プツッ」を消す"
            " 長いと話の頭と終わりが小さく聞こえる 0 で音は触らない"
        )
        form.addRow("つなぎ目: 音のフェード", self._seam_audio)

    def _add_narration_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """ナレーションの生成（#335）の既定 どのエンジンをどこで動かすか・どの声が好きかは
        人と機械で違う（2026-10-20 利用者の決定 エンジンの場所と既定の声はここに出す）
        """
        self._narration_url = QLineEdit(preferences.narration_engine_url, self)
        self._narration_url.setToolTip(
            "AI アシスタントがナレーションの声を作るエンジンの場所 本人が入れて起動した"
            f" VOICEVOX（{DEFAULT_ENGINE_URL}）か AivisSpeech（{AIVIS_ENGINE_URL}）"
            " 自分の機械の中（127.0.0.1 などのループバックの番地か localhost）だけを受け付け、"
            "台本の文を外へは送らない"
        )
        form.addRow("ナレーション: エンジンの場所", self._narration_url)

        self._narration_voice = QComboBox(self)
        self._narration_voice.addItem("エンジンの一覧の最初の声", AUTO_VOICE)
        if preferences.narration_voice != AUTO_VOICE:
            # エンジンが動いていなくても、選んだ声を名前で見せる（OK で黙って最初の声へ戻さない）
            name = preferences.narration_voice_name or f"ID {preferences.narration_voice}"
            self._narration_voice.addItem(name, preferences.narration_voice)
            self._narration_voice.setCurrentIndex(1)
        self._narration_voice.setToolTip(
            "AI がナレーションに使う声 〔声の一覧を読む〕でエンジンの声を並べてから選ぶ"
            " 声ごとに規約が違う（企業での利用や非商用だけの声がある）ので〔規約を見る〕で確かめる"
        )
        read = QPushButton("声の一覧を読む", self)
        read.setToolTip("上の場所のエンジンから声の一覧を読む エンジンを起動しておく")
        read.clicked.connect(self._read_voices)
        terms = QPushButton("規約を見る", self)
        terms.setToolTip("選んだ声の規約の文を、エンジンが返したまま見せる")
        terms.clicked.connect(self._show_voice_terms)
        voice_row = QHBoxLayout()
        voice_row.addWidget(self._narration_voice, 1)
        voice_row.addWidget(read)
        voice_row.addWidget(terms)
        form.addRow("ナレーション: 既定の声", voice_row)
        self._narration_status = QLabel("", self)
        self._narration_status.setWordWrap(True)
        form.addRow("", self._narration_status)
        #: 読んだ声の一覧 規約を見るときに声の持ち主を探す
        self._narration_catalog: Catalog | None = None
        #: エンジンへの問い合わせを裏で進める係 返事を止めたエンジンで設定の窓を固めない
        self._voice_fetch = VoiceFetch(self)
        # 場所を変えたら読んだ一覧を捨てる 残すと〔規約を見る〕が前のエンジンの声の持ち主の ID を
        # 新しいエンジンへ渡し、断られるか別のエンジンの規約と表記を見せる
        self._narration_url.textChanged.connect(self._forget_narration_catalog)

        def spin(bounds: tuple[int, int], value: int) -> QSpinBox:
            box = QSpinBox(self)
            box.setRange(*bounds)
            box.setSingleStep(5)
            box.setSuffix(" %")
            box.setValue(value)
            return box

        self._narration_speed = spin(SPEED_PERCENT_RANGE, preferences.narration_speed_percent)
        self._narration_speed.setToolTip("ナレーションの話す速さ 100% はエンジンの既定の速さ")
        form.addRow("ナレーション: 話す速さ", self._narration_speed)
        self._narration_volume = spin(VOLUME_PERCENT_RANGE, preferences.narration_volume_percent)
        self._narration_volume.setToolTip(
            "ナレーションを作るときの声の大きさ 置いた後はクリップの音量の欄でも変えられる"
        )
        form.addRow("ナレーション: 声の大きさ", self._narration_volume)
        self._narration_ai_picks = QCheckBox("AI がナレーションの声を選んでよい", self)
        self._narration_ai_picks.setChecked(preferences.narration_ai_picks_voice)
        self._narration_ai_picks.setToolTip(
            "切ると、AI は上の既定の声だけを使う（頼んでも別の声にしない） 入れておいても、"
            "どの声で作るかは毎回の確かめの窓に出る"
        )
        form.addRow(self._narration_ai_picks)
        self._narration_subtitles = QCheckBox("作ったナレーションに台本から字幕を付ける", self)
        self._narration_subtitles.setChecked(preferences.narration_subtitles)
        self._narration_subtitles.setToolTip(
            "台本の文ごとに字幕を区切り、作った声の長さに合わせて付ける（字幕パネルに出る）"
            " AI が作るときもこれに従う 〔ナレーションを作る…〕の窓ではその 1 回だけ変えられる"
        )
        form.addRow(self._narration_subtitles)

    def _forget_narration_catalog(self, _text: str = "") -> None:
        """場所を変えたら、読んだ一覧と選んでいた声を捨てる

        声の ID はエンジンごとに振り方が違い、別のエンジンでは同じ ID が別の声になる 残すと、
        場所だけ替えて OK を押した人の既定の声が、知らない声になる 一覧の最初の声へ戻し、
        新しい一覧から選び直してもらう
        """
        self._narration_catalog = None
        box = self._narration_voice
        if box.count() != 1 or box.currentData() != AUTO_VOICE:
            box.clear()
            box.addItem("エンジンの一覧の最初の声", AUTO_VOICE)
            self._narration_status.setText(
                "エンジンの場所を変えたので、既定の声を一覧の最初の声に戻した"
                " 〔声の一覧を読む〕で選び直す"
            )

    def _recheck_encoders(self, _checked: bool = False) -> None:
        """覚えているエンコーダの答えを捨てて、裏で確かめ直す（#464）"""
        if not self._encoder_recheck.start(self._encoder_status.setText):
            self._encoder_status.setText("前の確かめ直しがまだ終わっていません")
            return
        self._encoder_status.setText("エンコーダを確かめています…")

    def _read_voices(self, _checked: bool = False) -> None:
        """エンジンの声を並べる 人が押したときだけ、自分の機械の中のエンジンへつなぐ

        窓は出さず、断りは欄の下に書く 止まった機械で窓を出すと、押すたびに閉じる手間が増える
        読むのは裏のスレッド（:class:`~sashimono.ui.voice_fetch.VoiceFetch`） エンジンが返事を
        止めても設定の窓は固まらない
        """
        self._ask_engine(terms=False)

    def _show_voice_terms(self, _checked: bool = False) -> None:
        """選んだ声の規約とエンジンの規約を、エンジンが返した文のまま見せる

        アプリは中身を判断しない 一覧をまだ読んでいなければ、一緒に読む
        """
        self._ask_engine(terms=True)

    def _ask_engine(self, *, terms: bool) -> None:
        url = self._narration_url.text()
        voice = int(self._narration_voice.currentData())
        known = self._narration_catalog if terms else None
        try:
            work = fetch_voices(url, known, voice if terms else None)
        except EngineError as exc:
            self._narration_status.setText(str(exc))
            return
        asked = voice if terms else None
        if self._voice_fetch.start(work, lambda fetched: self._fetched(url, asked, fetched)):
            self._narration_status.setText("エンジンに問い合わせています…")
        else:
            # 前の問い合わせが終わるまで新しく始めない 黙っていると、押したことが効いたように
            # 見え、前の答えが捨てられた後にもう 1 度押すことになる
            self._narration_status.setText(BUSY_TEXT)

    def _fetched(self, url: str, asked: int | None, fetched: Fetched) -> None:
        """読み終えた（画面のスレッド） 待つ間に場所を変えていたら、前の場所の答えは捨てる"""
        if self._narration_url.text() != url:
            self._narration_status.setText("エンジンの場所を変えたので、前の場所の答えは使わない")
            return
        if fetched.catalog is None:
            self._narration_status.setText(fetched.error)
            return
        if fetched.catalog is not self._narration_catalog:
            self._fill_voices(fetched.catalog)
        if asked is not None:
            # 規約の文は問い合わせた声の物 待つ間に欄を変えても、問い合わせた声で持ち主を探す
            # 今の欄で探すと、後から選んだ声の名前と表記の下に前の声の規約を出す
            found = fetched.catalog.find(asked)
            if found is None:
                self._narration_status.setText("選んだ声がエンジンの一覧にありません")
                return
            QMessageBox.information(
                self, "声の規約", terms_text(fetched.catalog, *found, fetched.policy or "")
            )

    def _fill_voices(self, catalog: Catalog) -> None:
        self._narration_catalog = catalog
        current = int(self._narration_voice.currentData())
        box = self._narration_voice
        box.clear()
        box.addItem("エンジンの一覧の最初の声", AUTO_VOICE)
        for speaker in catalog.speakers:
            for style in speaker.styles:
                box.addItem(f"{speaker.name}（{style.name}）", style.id)
        index = box.findData(current)
        if index < 0:
            # 今の声がこのエンジンに無い 黙って最初の声へ替えず、無いことを見せて残す
            box.addItem(f"ID {current}（このエンジンに無い声）", current)
            index = box.count() - 1
        box.setCurrentIndex(index)
        voices = sum(len(speaker.styles) for speaker in catalog.speakers)
        self._narration_status.setText(
            f"{catalog.engine_name or catalog.brand} の声を {voices} 個読んだ"
            f" 表記は「{catalog.brand}:声の名前」の形で、書き出しのときに知らせる"
        )

    def _narration_url_value(self) -> str:
        """欄のエンジンの場所 受け付けられない場所なら開いたときの値を残す

        受け付けられない場所は :meth:`accept` が窓を開いたまま断る
        """
        try:
            return check_engine_url(self._narration_url.text())
        except ValueError:
            return self._given.narration_engine_url

    def _add_auto_fix_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """色と雑音を自動で直す（#336）ときの既定 どこまで直してよいかは人と素材で違う
        AI が値を言わなければこれを使う 道具の引数で 1 回ごとに変えることもできる
        """
        self._auto_color_strength = QSpinBox(self)
        self._auto_color_strength.setRange(*AUTO_COLOR_STRENGTH_RANGE)
        self._auto_color_strength.setSingleStep(10)
        self._auto_color_strength.setSuffix(" %")
        self._auto_color_strength.setValue(preferences.auto_color_strength)
        self._auto_color_strength.setToolTip(
            "AI アシスタントがクリップの色を自動で整える（明るさ・白のつり合い・クリップ同士の"
            "色合わせ）ときの強さ 100 % で測ったとおりに直す 夕焼けの赤みや夜の暗さのように、"
            "わざとそう撮った絵まで平らにしたくなければ小さくする 付けた補正は設定パネルの"
            "「拡張色調補正」で後から直せる"
        )
        form.addRow("色を自動で整える強さ", self._auto_color_strength)
        self._denoise_reduction = QSpinBox(self)
        self._denoise_reduction.setRange(*AUTO_REDUCTION_DB_RANGE)
        self._denoise_reduction.setSuffix(" dB")
        self._denoise_reduction.setValue(preferences.denoise_reduction_db)
        self._denoise_reduction.setToolTip(
            "AI アシスタントが音のノイズ（空調・機械の音・マイクのサー）を自動で減らすときに"
            "下げる量 6 dB で雑音がおよそ半分、12 dB で 4 分の 1、20 dB で 10 分の 1"
            " 大きくすると声の小さい所まで削れて、水の中で話すような音になる 付けた"
            "「ノイズ除去」は設定パネルで後から直せる"
        )
        form.addRow("ノイズを減らす量", self._denoise_reduction)

    def _add_reframe_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """縦動画への作り替え（#334）の既定 どの縦の大きさで出すか・枠を止めるか追うかは人と
        作品で違う AI が値を言わなければこれを使う 道具の引数で 1 回ごとに変えることもできる
        """
        self._reframe_size = QComboBox(self)
        for size in REFRAME_SIZES:
            self._reframe_size.addItem(REFRAME_SIZE_NAMES[size], size)
        self._reframe_size.setCurrentIndex(
            max(0, self._reframe_size.findData(preferences.reframe_size))
        )
        self._reframe_size.setToolTip(
            "AI アシスタントが横の作品を縦の作品に作り替えるときの大きさ 背景の動画は前の画面に"
            "置いた枠の中を拡げて映すので、作る大きさが大きいほど拡げる倍率が上がり、絵が粗くなる"
        )
        form.addRow("縦動画への作り替え: 大きさ", self._reframe_size)
        self._reframe_follow = QComboBox(self)
        for follow in REFRAME_FOLLOWS:
            self._reframe_follow.addItem(REFRAME_FOLLOW_NAMES[follow], follow)
        self._reframe_follow.setCurrentIndex(
            max(0, self._reframe_follow.findData(preferences.reframe_follow))
        )
        self._reframe_follow.setToolTip(
            "枠を場面ごとに止めるか、被写体を追って動かすか 止めると三脚で撮ったように落ち着くが、"
            "大きく動く人は枠から外れる 追うと外れにくいが、手持ちのカメラのように動き続ける"
            " 被写体は動きと肌色から見積もる（画面の解析の部品が入っていれば顔の位置も使う"
            " 部品が無いと顔は見分けず、肌色に近い壁や床にも寄る）"
        )
        form.addRow("縦動画への作り替え: 枠の動かし方", self._reframe_follow)
        self._reframe_smooth = QSpinBox(self)
        self._reframe_smooth.setRange(*REFRAME_SMOOTH_MS_RANGE)
        self._reframe_smooth.setSingleStep(100)
        self._reframe_smooth.setSuffix(" ms")
        self._reframe_smooth.setValue(preferences.reframe_smooth_ms)
        self._reframe_smooth.setToolTip(
            "被写体を追うときにならす長さ 長いほどゆっくり動いて落ち着き、短いほど被写体に"
            "ぴったり付くが手振りで揺れる 止める場面には効かない"
        )
        form.addRow("縦動画への作り替え: 追うときのならし", self._reframe_smooth)
        self._reframe_faces = QCheckBox("顔の位置も手がかりにする", self)
        self._reframe_faces.setChecked(preferences.reframe_faces)
        self._reframe_faces.setToolTip(
            "画面の解析の部品（〔画面の解析の部品…〕）が入っているとき、被写体の見積もりに顔の"
            "位置も使う 肌色に近い絵や壁へ枠が寄りにくくなる 顔は場面ごとに数枚だけ調べる"
            f"（1 枚の時間は {MEASURED_SCREEN_SAMPLE}） 獣のアバターなど顔として拾わない絵もある"
            " 部品が無ければ切っているのと同じく動きと肌色だけで見積もる"
        )
        form.addRow("縦動画への作り替え: 顔", self._reframe_faces)

    def _add_sent_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """送る前の確かめの細かさと、送った物の記録（#425）"""
        self._send_each_call = QCheckBox("送る前の確かめを、道具を使うたびに出す", self)
        self._send_each_call.setChecked(preferences.ai_send_ask_each_call)
        self._send_each_call.setToolTip(
            "切ってあると、種類ごとにアプリを閉じるまで 1 回だけ尋ねる"
            "（「アプリを閉じるまで送る」）"
            " 入れると、AI が字幕や絵を読むたびに中身の下見を出して尋ねる（「今回は送る」）"
            " 細かく確かめられるが、絵を何枚も見る作業では何度も尋ねられる"
            " 「尋ねずに送る」にした物は、どちらでも尋ねない"
        )
        form.addRow(self._send_each_call)
        self._send_log_box = QCheckBox(
            "AI へ送った物の記録を残す（日時・道具・種類・件数だけ）", self
        )
        self._send_log_box.setChecked(preferences.ai_send_log)
        self._send_log_box.setToolTip(
            f"AI が {DESTINATION} へ送るたびに、いつ・どの道具で・何を何件送ったかをこの機械に残す"
            f" 中身（字幕の文・絵・場所）は残さない 残すのは {KEEP_DAYS} 日まで"
            " 最後に送った物の中身は、アプリを閉じるまで下の「送った物を見る」で確かめられる"
        )
        form.addRow(self._send_log_box)
        if self._send_log is not None:
            show = QPushButton("送った物を見る…", self)
            show.setToolTip("最後に送った物の下見と、送った物の記録を見る 記録はここで消せる")
            show.clicked.connect(self._show_sent)
            form.addRow("AI へ送った物", show)

    def _show_sent(self) -> None:
        """「送った物を見る…」の窓を開く"""
        from sashimono.ui.chat.sent_record import SentRecordDialog

        if self._send_log is None:
            return
        dialog = SentRecordDialog(self._send_log, self)
        dialog.exec()
        dialog.deleteLater()

    def _add_limit_rows(self, form: QFormLayout, preferences: Preferences) -> None:
        """AI が使う量の上限（#344） どこまで使ってよいかは契約と懐で人ごとに違う

        トークンは万の単位で選ばせる 1 の単位では桁が多すぎて、上下の矢印で動かせない
        0 は上限なし（欄には「上限なし」と出す）
        """

        def spin(bounds: tuple[int, int], value: int, suffix: str, step: int) -> QSpinBox:
            box = QSpinBox(self)
            box.setRange(*bounds)
            box.setSingleStep(step)
            box.setSuffix(suffix)
            box.setSpecialValueText("上限なし")
            box.setValue(value)
            return box

        man = (AI_TOKEN_LIMITS[0] // TOKENS_PER_STEP, AI_TOKEN_LIMITS[1] // TOKENS_PER_STEP)
        self._limit_turn_tokens = spin(
            man, preferences.ai_limit_turn_tokens // TOKENS_PER_STEP, " 万トークン", 10
        )
        self._limit_turn_tokens.setToolTip(
            "1 回の指示で AI が使ってよいトークン（入力 + 出力 + キャッシュの書き込み"
            " 値段が 1/10 のキャッシュの読み込みは数えない） 道具を 20 回ほど使う指示で"
            " 10 万〜20 万 同じ道具を繰り返して止まらなくなった指示を止める"
        )
        form.addRow("AI の上限: 1 回の指示のトークン", self._limit_turn_tokens)
        self._limit_turn_images = spin(AI_IMAGE_LIMITS, preferences.ai_limit_turn_images, " 枚", 5)
        self._limit_turn_images.setToolTip(
            "1 回の指示で AI に送ってよい絵（プレビュー・コマを並べた 1 枚）の枚数"
            " 絵は 1 枚で数百〜3000 トークンほど使う 越える 1 枚は描く前に止める"
        )
        form.addRow("AI の上限: 1 回の指示で送る絵", self._limit_turn_images)
        self._limit_turn_minutes = spin(
            AI_MINUTE_LIMITS, preferences.ai_limit_turn_minutes, " 分", 5
        )
        self._limit_turn_minutes.setToolTip(
            "1 回の指示に取りかかってからの時間 次の道具を使う前に確かめる"
            "（書き出しを待っている間は止めない）"
        )
        form.addRow("AI の上限: 1 回の指示の時間", self._limit_turn_minutes)
        self._limit_day_tokens = spin(
            man, preferences.ai_limit_day_tokens // TOKENS_PER_STEP, " 万トークン", 100
        )
        self._limit_day_tokens.setToolTip(
            "1 日（0 時から）に AI が使ってよいトークン ほかの窓で使った分も足す"
            " 数えた量はこの機械の設定の置き場（ai_usage.json）にだけ残し、外へは送らない"
        )
        form.addRow("AI の上限: 1 日のトークン", self._limit_day_tokens)
        self._limit_day_images = spin(AI_IMAGE_LIMITS, preferences.ai_limit_day_images, " 枚", 10)
        self._limit_day_images.setToolTip("1 日（0 時から）に AI へ送ってよい絵の枚数")
        form.addRow("AI の上限: 1 日に送る絵", self._limit_day_images)
        self._limit_action = QComboBox(self)
        for action in LimitAction:
            self._limit_action.addItem(action.label, action.value)
        self._limit_action.setCurrentIndex(
            max(0, self._limit_action.findData(preferences.ai_limit_action))
        )
        self._limit_action.setToolTip(
            "上限に当たったとき、AI は次の道具を使わずに止まる 尋ねるなら〔続ける〕で上限を"
            "同じ量だけ広げて続けられる（1 日の上限はその日のうち） 返事が無いまま 10 分"
            "たつと止める 尋ねずに止めるときは、止めた訳を会話の欄に書く"
        )
        form.addRow("AI の上限に当たったとき", self._limit_action)
        self._image_edge = QComboBox(self)
        for edge in IMAGE_EDGES:
            label = f"{edge} 画素" + ("（既定）" if edge == max(IMAGE_EDGES) else "")
            self._image_edge.addItem(label, edge)
        self._select(self._image_edge, preferences.ai_image_edge)
        self._image_edge.setToolTip(
            "AI に見せる絵 1 枚の長い辺の上限 絵の費用は画素の数でほぼ決まる"
            "（1568 x 880 でおよそ 1800 トークン 1024 x 576 で 800 トークン） 小さくすると"
            "費用が減る代わりに、コマを並べた 1 枚の升が小さくなり、細かい所を見落としやすい"
        )
        form.addRow("AI に見せる絵の大きさ（長い辺）", self._image_edge)

    def _send_value(self, kind: Outbound) -> str:
        return str(self._ai_sends[kind].currentData())

    def accept(self) -> None:
        """書けない置き場や、バックアップを消す減らし方は、閉じる前に確かめる

        断られたら窓を開いたままにして、選び直せるようにする
        """
        try:
            check_engine_url(self._narration_url.text())
        except ValueError as exc:
            # 外の場所を黙って前の値へ戻すと、直したつもりの人が気付かない 窓を開いたまま知らせる
            QMessageBox.warning(self, "設定", f"ナレーションのエンジンの場所: {exc}")
            return
        approved: list[TrimItem] = []
        if not confirm_backup_changes(self, self._backups.before, self.preferences(), approved):
            return
        self.approved_trim = approved
        super().accept()
