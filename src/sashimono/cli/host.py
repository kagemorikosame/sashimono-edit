"""画面を出さずに操作を受ける編集ソフトの窓口（#505）

:class:`~sashimono.ai.host.EditorHost` を、編集画面（``MainWindow``）を作らずに満たす
操作（:mod:`sashimono.ai.operations`）は窓口しか見ないので、画面と同じ操作を同じ決まりで動かせる

本人の設定は読まない 読む値はすべて :class:`~sashimono.ui.workspace.Preferences` の既定
（知らない人の画面と同じ） 本人の設定を読むと、同じコマンドでも機械ごとに結果が変わり、
端末やバッチで定型の編集を再現できなくなる（#505 の目標） 変えたい値は CLI の引数で渡す

絵を描く・裏で解析する・人に尋ねる・外へ出す窓口は持たない 呼ばれたら :class:`ToolError` で
「CLI では使えない」と断る 偽の値（空の絵・解析中）を返すと、操作が「少し待ってください」と
答え、待っても終わらない
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

import av

from sashimono.ai.field_lua import REFUSED_WITHOUT_FLAG
from sashimono.ai.host import CompatReport, ToolError, ViewState, reason_of
from sashimono.ai.sheet import SheetLayout
from sashimono.ai.sound_graph import SoundGraph
from sashimono.compat.aviutl.catalog import ScriptEntry
from sashimono.compat.aviutl.report import NO_RECORDS, CompatibilityReport, ReportRecords
from sashimono.compat.catalog import TemplateEntry
from sashimono.compat.subtitle_looks import LookRules, SavedLooks
from sashimono.core.clipboard import ClipboardContent
from sashimono.core.commands import Author, Command, Document, InScene
from sashimono.core.direction_recipes import DirectionTaste
from sashimono.core.emphasis import EmphasisStyle
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.io.atomic import Expected
from sashimono.core.material_library import MaterialLibrary
from sashimono.core.mixing import DuckShape
from sashimono.core.model import (
    ClipId,
    MediaId,
    MediaItem,
    Project,
    ProjectSettings,
    SceneId,
)
from sashimono.core.model_scope import ModelScope, set_scope_source
from sashimono.core.reframe import ReframeStyle
from sashimono.core.seams import SeamStyle
from sashimono.core.search import SceneNote
from sashimono.core.subtitle_timing import SubtitleTiming
from sashimono.core.timebase import FrameRate
from sashimono.engine.audio.mixer import history_seconds
from sashimono.engine.audio.voicevox import NarrationSettings
from sashimono.engine.audio.waveform import Waveform, WaveformDecodeError, analyze_waveform
from sashimono.engine.cache import SceneState, ScreenState
from sashimono.engine.cache.analyzer import waveform_stream
from sashimono.engine.cache.store import CacheStore
from sashimono.engine.cache.thumbnails import Filmstrip
from sashimono.engine.cache.waveform_cache import load_waveform, save_waveform, waveform_key
from sashimono.engine.checks import CheckRequest, CheckState
from sashimono.engine.decode import ProbeError, forget_probe, probe_media
from sashimono.engine.encode import BitrateChoice
from sashimono.engine.vision import ScreenKind
from sashimono.ui.workspace import Preferences

__all__ = ["HEADLESS_REFUSAL", "HeadlessHost", "blank_project"]

#: 画面が要る窓口を呼ばれたときの断りの文の頭 試験と受け口はこの頭で見分ける
HEADLESS_REFUSAL = tr_later("CLI では使えません（画面が要ります）")


def blank_project(preferences: Preferences) -> Project:
    """画面の起動直後の空の作品と同じ物（``MainWindow._blank_project``）

    置き方の方式と編集の方針は「新しい作品」の設定の既定 モデルの既定（分ける）のまま作ると、
    CLI で作った作品だけ画面で作った作品とトラックの組み方が違う
    """
    settings = ProjectSettings(layer_mode=preferences.new_project_layers)
    return replace(Project.create(settings), style_guide=preferences.new_project_style_guide)


def _headless(what: str) -> NoReturn:
    raise ToolError(fill_later("{label}: {name}", label=HEADLESS_REFUSAL, name=what))


class HeadlessHost:
    """画面を作らない窓口 1 つの作品を、1 回のコマンドの間だけ持つ

    ``cache`` は素材の波形の控えの置き場 省けば画面と同じ置き場で、画面で一度読んだ素材は
    読み直さない（試験は一時の置き場を渡す）
    """

    def __init__(
        self,
        project: Project,
        *,
        path: Path | None = None,
        preferences: Preferences | None = None,
        cache: CacheStore | None = None,
        allow_field_lua: bool = False,
    ) -> None:
        self._preferences = preferences if preferences is not None else Preferences()
        #: 打った人が ``--allow-field-lua`` を付けたか 画面の設定（``ai_field_lua``）は見ない
        #: CLI は人が打つ事も多く、設定を入れた機械では、引数の JSON に紛れた本文まで黙って通る
        self._allow_field_lua = allow_field_lua
        self._document = Document(project, sound_history=history_seconds)
        #: 開いた（か作った）ときの作品 変えたかはこれと同一性で比べる（画面と同じ）
        self._saved = project
        self._path = path
        self._scene: SceneId | None = None
        self._playhead = 0
        self._selection: tuple[ClipId, ...] = ()
        self._clipboard: ClipboardContent | None = None
        self._cache = cache if cache is not None else CacheStore()
        #: 読んだ波形（素材, 音の番号） 1 回のコマンドの中で同じ素材を 2 度読まない
        self._waveforms: dict[tuple[MediaId, int | None], Waveform] = {}
        # 外の AI が置いたモデルの MTL と絵を、描く時（絵を見る道具）も作品のフォルダの中の物だけ
        # 読ませる 素材ライブラリは画面と違って持たない（:attr:`material_library` が空）ので、
        # 作品のフォルダだけ 置かないと、何も読めず灰色になる
        set_scope_source(lambda: ModelScope.of(self._path, (), ()))

    # --- 作品と履歴 ---

    @property
    def document(self) -> Document:
        return self._document

    @property
    def project(self) -> Project:
        project = self._document.project
        scene = project.find_scene(self._scene) if self._scene is not None else None
        return project if scene is None else replace(project, timeline=scene.timeline)

    @property
    def active_scene(self) -> SceneId | None:
        return self._scene

    def set_active_scene(self, scene_id: SceneId | None) -> None:
        self._scene = scene_id

    @property
    def is_modified(self) -> bool:
        return self._document.project is not self._saved

    def mark_saved(self, path: Path) -> None:
        """書けた後に呼ぶ 以後の作品の場所を ``path`` にする"""
        self._saved = self._document.project
        self._path = path

    @property
    def project_path(self) -> Path | None:
        return self._path

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """画面の AI の道具と同じく 1 回の取り消しにまとめ、失敗は :class:`ToolError` にする

        印は人（:attr:`Author.PERSON`） CLI の 1 回は打った人の操作で、AI の指示ではない
        AI の印を付けると、AI の取り消しの決まり（人の段を戻さない #333）の数え方が食い違う
        """
        if not commands:
            return
        try:
            with self._document.checkpoint(label, by=Author.PERSON):
                for command in commands:
                    if self._scene is not None and not isinstance(command, InScene):
                        command = InScene(self._scene, command)
                    self._document.execute(command)
        except (ValueError, KeyError) as exc:
            raise ToolError(reason_of(exc)) from exc

    def undo(self) -> None:
        self._document.undo()

    def redo(self) -> None:
        self._document.redo()

    def open_project_file(self, path: Path) -> None:
        del path
        # 開くのは CLI の引数で渡す 操作で差し替えると、書く先と読んだ作品が食い違う
        _headless("作品を開くのはコマンドの引数で渡してください")

    def start_new_project(
        self, *, resolution: tuple[int, int] | None, frame_rate: FrameRate | None
    ) -> None:
        """画面の新規（``MainWindow.start_new_project``）と同じ初めの値で作る"""
        blank = blank_project(self._preferences)
        settings = blank.settings
        if resolution is not None:
            settings = replace(settings, width=resolution[0], height=resolution[1])
        if frame_rate is not None:
            settings = replace(settings, frame_rate=frame_rate)
        created = replace(Project.create(settings), style_guide=blank.style_guide)
        self._document.reset(created, within_checkpoint=self._document.in_checkpoint)
        self._saved = created
        self._path = None
        self._scene = None

    # --- 再生位置と選択（コマンドの間だけ持つ） ---

    @property
    def playhead(self) -> int:
        return self._playhead

    def seek(self, frame: int) -> None:
        self._playhead = max(0, frame)

    @property
    def selected_clip(self) -> ClipId | None:
        return self._selection[-1] if self._selection else None

    def select_clip(self, clip_id: ClipId | None) -> None:
        self._selection = (clip_id,) if clip_id is not None else ()

    @property
    def selected_clips(self) -> tuple[ClipId, ...]:
        return self._selection

    def select_clips(self, clip_ids: list[ClipId]) -> None:
        self._selection = tuple(clip_ids)

    @property
    def clipboard(self) -> ClipboardContent | None:
        return self._clipboard

    def set_clipboard(self, content: ClipboardContent) -> None:
        self._clipboard = content

    def stop_playback(self) -> None:
        """再生していないので何もしない"""

    # --- 素材 ---

    def probe(self, path: Path) -> MediaItem:
        """画面の読み込みと同じ調べ方 本人の置き場に覚えた素材の既定（#524）は写さない

        写すと、同じ素材でも機械ごとに置いたときの音量や位置が変わる
        """
        forget_probe(path)
        try:
            return probe_media(path)
        except ProbeError as exc:
            raise ToolError(reason_of(exc)) from exc

    def analyze(self, media: MediaItem) -> None:
        """裏の解析は立てない 要る物は :meth:`waveform` が呼ばれたときにその場で読む"""
        del media

    def waveform(self, media: MediaItem, stream: int | None = None) -> Waveform | None:
        """波形をその場で読む 画面と違ってここで待ってよい（描き直す画面が無い）

        画面と同じ控えの鍵で引き、読んだ物は控えへ書く ``None`` は返さない（返すと操作が
        「解析がまだ終わっていません 少し待ってください」と答え、CLI では待っても終わらない）
        """
        key_stream = waveform_stream(media, stream)
        held = self._waveforms.get((media.id, key_stream))
        if held is not None:
            return held
        if not media.has_audio:
            raise ToolError(fill_later("{name} には音がありません", name=media.name))
        if not Path(media.path).is_file():
            raise ToolError(fill_later("素材のファイルが見つかりません: {path}", path=media.path))
        settings = self._document.project.settings
        key = waveform_key(media.path, settings.sample_rate, settings.channels, stream=key_stream)
        waveform = load_waveform(self._cache, key)
        if waveform is None:
            try:
                waveform = analyze_waveform(
                    media.path,
                    sample_rate=settings.sample_rate,
                    channels=settings.channels,
                    stream_index=key_stream,
                )
            except (OSError, ProbeError, WaveformDecodeError, av.error.FFmpegError) as exc:
                # 開けない（ProbeError 取り込んだ後に壊れた・差し替わった）と、途中から読めない
                # （WaveformDecodeError 読めない所を無音として切らない）も断りで返す
                # 拾わないと終了コード 1（不具合）で落ち、壊れた波形は控えにも残る
                raise ToolError(
                    fill_later("{name} の音を読めません: {exc}", name=media.name, exc=exc)
                ) from exc
            if waveform is None:
                raise ToolError(fill_later("{name} の音を読めません", name=media.name))
            # 控えは無くても結果は同じ 控えが書けないだけで編集を止めない
            with contextlib.suppress(OSError):
                save_waveform(self._cache, key, waveform)
        self._waveforms[(media.id, key_stream)] = waveform
        return waveform

    def filmstrip(self, media: MediaItem, stream: int | None = None) -> Filmstrip | None:
        del media, stream
        _headless("素材の絵の解析")

    def scene_notes(self, media: MediaItem) -> tuple[SceneNote, ...]:
        del media
        return ()

    def remember_scene_notes(self, media: MediaItem, notes: tuple[SceneNote, ...]) -> None:
        del media, notes
        _headless("場面の説明を覚える")

    def request_scenes(self, media: MediaItem) -> None:
        del media
        _headless("場面の解析")

    def scene_state(self, media: MediaItem) -> SceneState:
        del media
        _headless("場面の解析")

    def scene_waiter(self, media_id: MediaId) -> Callable[[float], bool]:
        del media_id
        _headless("場面の解析")

    def request_screen(self, media: MediaItem, kind: ScreenKind) -> None:
        del media, kind
        _headless("画面の中身の解析")

    def screen_state(self, media: MediaItem, kind: ScreenKind) -> ScreenState:
        del media, kind
        _headless("画面の中身の解析")

    def screen_waiter(self, media_id: MediaId, kind: ScreenKind) -> Callable[[float], bool]:
        del media_id, kind
        _headless("画面の中身の解析")

    # --- 本人の設定の代わりの既定（画面の MainWindow と同じ式） ---

    @property
    def ripple_follows_layers(self) -> bool:
        return self._preferences.ripple_layers

    @property
    def allows_field_lua(self) -> bool:
        return self._allow_field_lua

    @property
    def field_lua_refusal(self) -> str:
        return REFUSED_WITHOUT_FLAG

    @property
    def splits_media(self) -> bool:
        return self._preferences.splits_media

    @property
    def insert_paste_all_tracks(self) -> bool:
        return self._preferences.inserts_on_all_tracks

    @property
    def subtitle_wrap_share(self) -> int:
        return self._preferences.subtitle_wrap_share

    @property
    def saved_looks(self) -> SavedLooks:
        # 本人の保存したプリセットとエイリアスは読まない（機械ごとに結果が変わる）
        return SavedLooks()

    @property
    def template_shelf(self) -> tuple[TemplateEntry, ...]:
        return ()

    @property
    def look_rules(self) -> LookRules:
        return self._preferences.look_rules

    @property
    def custom_objects(self) -> tuple[ScriptEntry, ...]:
        return ()

    @property
    def auto_color_strength(self) -> int:
        return self._preferences.auto_color_strength

    @property
    def denoise_reduction(self) -> int:
        return self._preferences.denoise_reduction_db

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

    @property
    def material_library(self) -> MaterialLibrary:
        # 登録したフォルダは本人の持ち物 何も登録していない画面と同じにする
        return MaterialLibrary()

    @property
    def seam_style(self) -> SeamStyle:
        return self._preferences.seam_style

    @property
    def narration_settings(self) -> NarrationSettings:
        return self._preferences.narration_settings

    @property
    def reframe_style(self) -> ReframeStyle:
        return self._preferences.reframe_style

    @property
    def vision_ready(self) -> bool:
        # 画面の解析は使わない 真にすると、縦への作り替えが顔の位置を頼んで断られる
        return False

    @property
    def image_edge(self) -> int:
        return self._preferences.ai_image_edge

    @property
    def still_frames(self) -> int:
        rate = self._document.project.rate
        return max(1, round(self._preferences.still_seconds * rate.num / rate.den))

    @property
    def export_folder(self) -> Path | None:
        return None

    def app_settings(self) -> dict[str, object]:
        # 本人の設定は読まないので、写す物は無い 読んだふりの値を返すと AI が設定と取り違える
        return {}

    def remembered_names(self) -> tuple[str, ...]:
        return ()

    def view_state(self) -> ViewState:
        """画面が無いので何も見ていない 選択と再生位置はコマンドの間だけの物"""
        return ViewState(
            visible_frames=(0, max(1, self.project.duration)),
            pixels_per_frame=1.0,
            playing=False,
            graph_shown=False,
            graph_path=None,
            pool_media=None,
            subtitle_media=None,
            subtitle_stream=None,
            subtitle_rows=(),
            person_export=None,
        )

    def compat_report(self) -> CompatReport:
        return CompatReport.of(CompatibilityReport(), scripts=0, folders=())

    def field_lua_records(self, frame: int) -> ReportRecords | None:
        # 窓の無い CLI は互換の記録を溜めない（:meth:`compat_report` も空） 描き直しても送る
        # 相手の記録が無いので、描かずに空を返す
        del frame
        return NO_RECORDS

    # --- 画面か裏の仕事が要る物 ---

    def copy_snapshot_image(self, frame: int) -> int:
        del frame
        _headless("OS のクリップボードへ絵を置く")

    def copy_text(self, text: str) -> None:
        del text
        _headless("OS のクリップボードへ文字を置く")

    def reload_scripts(self) -> int:
        _headless("スクリプトの読み直し")

    def alignment_commands(self, clip_id: ClipId, anchor: str) -> list[Command] | None:
        del clip_id, anchor
        _headless("描いた枠で寄せる")

    def render_png(self, frame: int, *, width: int) -> bytes:
        del frame, width
        _headless("フレームを描く")

    def start_sheet(self, layout: SheetLayout) -> NoReturn:
        del layout
        _headless("コマを並べて描く")

    def start_media_sheet(self, media: MediaItem, layout: SheetLayout) -> NoReturn:
        del media, layout
        _headless("素材の絵を並べて描く")

    def draw_sound_graph(self, graph: SoundGraph) -> bytes:
        del graph
        _headless("音量のグラフを描く")

    def request_check(self, request: CheckRequest) -> None:
        del request
        _headless("完成物の検査")

    def check_state(self) -> CheckState:
        _headless("完成物の検査")

    def check_waiter(self) -> Callable[[float], bool]:
        _headless("完成物の検査")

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
        del media_id, model, audio_stream, words_only, word_timestamps, timing
        _headless("字幕起こし")

    def transcription_status(self) -> str:
        return "起こしは走っていません"

    @property
    def transcribing(self) -> bool:
        return False

    def transcription_waiter(self) -> Callable[[float], bool]:
        return lambda _seconds: True

    def start_speaker_separation(
        self, media_id: MediaId, *, audio_stream: int | None = None, speakers: int | None = None
    ) -> str:
        del media_id, audio_stream, speakers
        _headless("話者の分離")

    def write_project(self, path: Path, *, adopt: bool, expect: Expected) -> str:
        del path, adopt, expect
        # 書くのは CLI の save と --output だけ 操作から書かせると、上書きの断りを通らない
        _headless("保存はコマンドの save か --output で行ってください")

    def write_subtitles(
        self, path: Path, *, frame_range: tuple[int, int] | None, expect: Expected
    ) -> Path:
        del path, frame_range, expect
        _headless("字幕の書き出し")

    def write_snapshot(self, path: Path, frame: int, *, expect: Expected) -> int:
        del path, frame, expect
        _headless("静止画の書き出し")

    def make_still_folder(self) -> Path:
        _headless("静止画のフォルダを作る")

    def make_narration_folder(self) -> Path:
        _headless("ナレーションのフォルダを作る")

    def write_narration(self, path: Path, data: bytes, *, expect: Expected) -> None:
        del path, data, expect
        _headless("ナレーションの書き出し")

    def start_export(self, request: object) -> None:
        del request
        # 動画の書き出しは #506 で CLI に足す
        _headless("動画の書き出し")

    def export_status(self) -> dict[str, object]:
        return {"state": "idle", "progress": 0.0, "path": None}

    def export_waiter(self) -> Callable[[float], bool]:
        return lambda _seconds: True

    def cancel_export(self) -> bool:
        return False

    def start_package_export(self, request: object) -> None:
        del request
        _headless("持ち出し用パッケージの書き出し")

    def start_package_open(self, path: Path) -> None:
        del path
        _headless("持ち出し用パッケージを開く")

    def package_status(self) -> dict[str, object]:
        return {"kind": None, "state": "idle", "progress": 0.0, "path": None, "message": ""}

    def package_waiter(self) -> Callable[[float], bool]:
        return lambda _seconds: True
