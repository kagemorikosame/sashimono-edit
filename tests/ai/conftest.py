"""AI 層のテスト用のホスト

:class:`~sashimono.ai.host.EditorHost` を満たす偽物を用意する ウィジェットを一切
作らずにツールの挙動を確かめられるのは、AI 層が Qt を知らない作りにしてあるため
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from sashimono.ai.bridge import EditorBridge
from sashimono.ai.budget import DEFAULT_IMAGE_EDGE
from sashimono.ai.field_lua import REFUSED_BY_PREFERENCE
from sashimono.ai.host import (
    EXPORT_RUNNING,
    UNSAVED_REFUSAL,
    CompatReport,
    ExportRequest,
    PackageRequest,
    ToolError,
    ViewState,
)
from sashimono.ai.outbound import ASKED, SendChoice
from sashimono.ai.sheet import SheetLayout
from sashimono.ai.sound_graph import SoundGraph
from sashimono.compat.aviutl.catalog import ScriptEntry
from sashimono.compat.aviutl.report import CompatibilityReport, current_target
from sashimono.compat.catalog import TemplateEntry
from sashimono.compat.subtitle_looks import LookRules, SavedLooks, saved_looks
from sashimono.core.clipboard import ClipboardContent
from sashimono.core.commands import STILLS_FOLDER, AddClip, Author, Command, Document, InScene
from sashimono.core.direction_recipes import DirectionTaste
from sashimono.core.emphasis import EmphasisStyle
from sashimono.core.io.atomic import Expected, write_atomic_bytes
from sashimono.core.io.library import Library
from sashimono.core.io.serialize import ProjectFileError, load_project, save_project
from sashimono.core.io.subtitles import save_subtitles
from sashimono.core.material_library import MaterialLibrary
from sashimono.core.mixing import DuckShape
from sashimono.core.model import (
    ClipId,
    MediaId,
    MediaItem,
    Project,
    ProjectSettings,
    SceneId,
    Track,
    TrackKind,
    Transcript,
)
from sashimono.core.reframe import ReframeStyle
from sashimono.core.seams import SeamStyle
from sashimono.core.search import SceneNote
from sashimono.core.subtitle_timing import SubtitleTiming
from sashimono.core.timebase import FrameRate
from sashimono.effects.denoise import DEFAULT_REDUCTION_DB
from sashimono.engine.audio.voicevox import NARRATION_FOLDER, NarrationSettings
from sashimono.engine.audio.waveform import Waveform
from sashimono.engine.auto_color import DEFAULT_AUTO_COLOR_STRENGTH
from sashimono.engine.cache import SceneState, ScreenState
from sashimono.engine.cache.thumbnails import Filmstrip
from sashimono.engine.checks import CheckRequest, CheckState
from sashimono.engine.checks.profile import SoundProfile
from sashimono.engine.checks.report import assemble
from sashimono.engine.encode import BitrateChoice
from sashimono.engine.vision import ScreenKind
from tests.conftest import make_clip

RATE_30 = FrameRate(30)
#: 誰も待ち受けていないエンジンの場所（9 番は discard で、ふつうは閉じている）
#: 偽のホストの既定はここへ向け、試験が本物の VOICEVOX へつながらないようにする
CLOSED_ENGINE_URL = "http://127.0.0.1:9"


class FakeSheet:
    """コマを並べる 1 枚のふり 描いた升・フレーム・字を順に覚える"""

    def __init__(self, layout: SheetLayout) -> None:
        self.layout = layout
        self.drawn: list[tuple[int, int, str]] = []
        self.finished = False

    def draw(self, index: int, frame: int, label: str) -> None:
        self.drawn.append((index, frame, label))

    def png(self) -> bytes:
        self.finished = True
        return b"\x89PNG\r\n\x1a\n" + f"sheet{len(self.drawn)}".encode()


class FakeHost:
    """編集ソフトのふりをする"""

    def __init__(self, project: Project) -> None:
        self._document = Document(project)
        #: 保存した（か開いた・作った）時の作品 is_modified はこれと比べる
        self.saved_project = project
        self.frame = 0
        self.selection: tuple[ClipId, ...] = ()
        self.scene: SceneId | None = None
        self.stopped = 0
        self.rendered: list[tuple[int, int]] = []
        #: コマを並べた 1 枚（contact_sheet・preview_range） 用意した順
        self.sheets: list[FakeSheet] = []
        #: 素材の中の絵を並べた 1 枚（場面の説明 #326） （素材, 1 枚） 用意した順
        self.media_sheets: list[tuple[MediaId, FakeSheet]] = []
        #: 覚えた場面の説明 本物と同じく素材のファイル（場所）で引く 素材の ID では引かない
        self.notes: dict[Path, tuple[SceneNote, ...]] = {}
        self.analyzed: list[MediaId] = []
        self.probed: list[Path] = []
        self.stub_waveform: Waveform | None = None
        self.probe_result: MediaItem | None = None
        self.transcription = "起こしは走っていません"
        #: 起こしが走っているふり
        self.transcribing_now = False
        #: 待った秒 ``transcription_waiter`` の関数が呼ばれた順
        self.transcription_waits: list[float] = []
        #: 本人の設定の「詰めるとき重ねの層も動かす」 既定は設定と同じく動かす
        self.ripple_layers = True
        #: 本人の設定の「AI が作品の欄の Lua を書くのを許す」 既定は設定と同じく許さない
        self.field_lua = False
        self.transcribed_stream: int | None = None
        self.transcribed_words_only = False
        #: 起こしに渡した値（#469） 起こしていなければ None 断る試験が「起こし始めてから断った」
        #: を見分けられるよう、既定の値ではなく None で始める
        self.transcribed_model: str | None = None
        self.transcribed_word_timestamps: bool | None = None
        self.transcribed_timing: SubtitleTiming | None = None
        #: 本人の設定の AI の起こしのモデルと語の時刻（#469） 試験ごとに替え、省いた引数が
        #: 設定に従うかを見る 本物の設定を読むと試験が利用者の機械の設定で変わる
        self.transcribe_model = "large-v3"
        self.words = True
        #: 話者の分離（#323）を頼まれた素材・音声・人数 断らせたいときは理由を入れる
        self.separated: tuple[MediaId, int | None, int | None] | None = None
        self.speakers_refusal = ""
        #: 本人の設定の「動画の映像と音声」 既定は設定と同じく分ける
        self.split_audio = True
        #: 本人の設定の「新しい字幕を自動で折り返す」の幅（%） 既定は設定と同じく 90
        self.wrap_share = 90
        #: 完成物の検査（#337） 本人の設定の音量の基準と、頼まれた検査・試験が入れる様子
        self.loudness = -14.0
        #: 音量をそろえるときに山をリミッターで抑えるか（#414 本人の設定の既定は入り）
        self.limiter = True
        #: そのとき抑えてよい山の量（#494 本人の設定の既定）
        self.depth = 12.0
        #: 字幕の時刻の合わせ方（#426 本人の設定の既定）
        self.timing = SubtitleTiming()
        #: 書き出しのビットレートの決め方（#414） 試験の素材の大きさに左右されないよう決め打ち
        self.bitrate = BitrateChoice(auto=False)
        #: ダッキング（#329）の本人の設定 既定は設定と同じ
        self.duck = DuckShape()
        #: 強調の動き（#331）の本人の設定 既定は設定と同じ
        self.emphasis = EmphasisStyle()
        self.taste = DirectionTaste()
        #: エクスプローラーの登録（#522） 既定は本人の設定と同じく何も登録していない
        self.material = MaterialLibrary()
        #: ジャンプカットのつなぎ目（#332）の本人の設定 既定は設定と同じ
        self.seams = SeamStyle()
        #: ナレーション（#335）の本人の設定 エンジンの場所は誰も待ち受けていない番号へ向ける
        #: 既定の 50021 のままだと、VOICEVOX を起動している開発の機械で本物へつながる
        self.narration = NarrationSettings(url=CLOSED_ENGINE_URL)
        #: 書いたナレーションの WAV（場所と中身）
        self.narrations: list[tuple[Path, bytes]] = []
        #: 色と雑音の自動補正（#336）の本人の設定 既定は設定と同じ
        self.color_strength = DEFAULT_AUTO_COLOR_STRENGTH
        self.noise_reduction = int(DEFAULT_REDUCTION_DB)
        #: 素材ごとのサムネイルのシート 試験が入れる 無ければまだ用意できていない
        self.filmstrips: dict[MediaId, Filmstrip] = {}
        #: 映像の流れを名指しして引かれたときのシート（素材, 流れ）
        self.stream_strips: dict[tuple[MediaId, int | None], Filmstrip] = {}
        #: 音声ごとの波形 試験が入れる 無ければ stub_waveform
        self.waveforms: dict[tuple[MediaId, int | None], Waveform] = {}
        #: 縦動画への作り替え（#334）の本人の設定 既定は設定と同じ
        self.reframing = ReframeStyle()
        #: 画面の解析の部品（#324）が入っているか 既定は CI と同じく入っていない
        self.vision_ready = False
        #: AI に見せる絵の長い辺の上限（#344）の本人の設定 既定は設定と同じ
        self.image_edge = DEFAULT_IMAGE_EDGE
        self.check_requests: list[CheckRequest] = []
        self.check: CheckState = CheckState()
        #: 待つ関数が呼ばれた秒と、待った結果
        self.check_waits: list[float] = []
        self.check_ready = True
        #: 検査の直しの回数の上限（#339） 既定は設定と同じ 3
        self.fix_limit = 3
        #: 混ぜた音の推移（#322） 入れておくと、頼まれた検査がこの推移で調べ終えた様子になる
        #: 入れなければ今までどおり、何も調べていない走っている様子から始まる
        self.heard: SoundProfile | None = None
        #: 描いた音量のグラフ（#338） 頼まれた順
        self.graphs: list[SoundGraph] = []
        #: 場面の解析（#321） 試験が素材ごとの様子を入れる 無ければ頼んでいない様子
        self.scene_states: dict[MediaId, SceneState] = {}
        self.scene_requests: list[MediaId] = []
        #: 待つ関数が呼ばれた記録（素材, 秒） と、待った結果を決める関数
        self.scene_waits: list[tuple[MediaId, float]] = []
        self.scene_ready: Callable[[MediaId], bool] = lambda _media: True
        #: 画面の中身（#324） 試験が（素材, 種類）ごとの様子を入れる 無ければ頼んでいない様子
        self.screen_states: dict[tuple[MediaId, ScreenKind], ScreenState] = {}
        self.screen_requests: list[tuple[MediaId, ScreenKind]] = []
        self.screen_waits: list[tuple[MediaId, ScreenKind, float]] = []
        #: 待った結果を決める関数 待つ間に様子を変えて、待った後の続きを試せる
        self.screen_ready: Callable[[MediaId, ScreenKind], bool] = lambda _media, _kind: True
        #: 作品（.sme）の場所 既定はまだ保存していない作品
        self.saved_at: Path | None = None
        #: 書き出しの窓で前に選んだフォルダ 既定はまだ書き出していない
        self.exported_to: Path | None = None
        #: アプリ自身の設定 get_app_settings が写しを返すかを見るため、そのまま持つ
        self.settings: dict[str, object] = {
            "preferences": {"theme": "dark", "update_check": True},
            "shortcuts": {"編集/分割": "S"},
        }
        #: 保存した場所（write_project を呼ばれた順）
        self.written: list[Path] = []
        #: 静止画に頼まれたフレーム
        self.snapshots: list[int] = []
        #: 頼まれた書き出し 偽物なので書き出しそのものは走らせない
        self.exports: list[ExportRequest] = []
        self.export_state: dict[str, object] = {"state": "idle", "progress": 0.0, "path": None}
        #: 書き出しの終わりを待った（export_waiter の関数を呼んだ）スレッド
        self.export_waits: list[int] = []
        #: 頼まれた持ち出し用パッケージの書き出しと展開（#423） 偽物なので中身は走らせない
        self.package_exports: list[PackageRequest] = []
        self.package_opens: list[Path] = []
        self.package_state: dict[str, object] = {
            "kind": None,
            "state": "idle",
            "progress": 0.0,
            "path": None,
            "message": "",
        }

        #: アプリが作品の外で覚えている名前（本物は字幕起こしの記録・前に開いた作品の場所など）
        self.remembered: list[str] = []
        #: 保存したプリセットとエイリアス 置き場は試験ごとの一時フォルダ（conftest が向ける）
        self.library = Library()
        #: 本人の設定の着せ方 既定は設定と同じ
        self.rules = LookRules()
        #: テンプレートの棚（#328） 既定は空 本人の AviUtl2 の置き場は読まない
        self.shelf: list[TemplateEntry] = []
        #: タイムラインのコピーした中身（#349） 人の Ctrl+C と同じ置き場のふり
        self.copied: ClipboardContent | None = None
        #: 本人の設定の挿入貼り付けの押し出し方 既定は設定と同じく全トラック
        self.insert_all_tracks = True
        #: スクリプトの置き場（#349） 既定は空 本人の AviUtl の置き場は読まない
        self.scripts: list[ScriptEntry] = []
        self.reloads = 0
        #: 配置のテンプレート（#349） 頼まれた（クリップ, 寄せ先）と、返す命令
        self.alignments: list[tuple[ClipId, str]] = []
        self.aligned: list[Command] | None = None
        #: OS のクリップボードへ置いた静止画のフレームと文字（#349）
        self.copied_frames: list[int] = []
        self.copied_texts: list[str] = []
        #: 人が見ている表示（#352） 試験が入れる 既定は何も選んでいない、頭の 10 秒が見えている画面
        self.screen = ViewState(
            visible_frames=(0, 300),
            pixels_per_frame=2.0,
            playing=False,
            graph_shown=False,
            graph_path=None,
            pool_media=None,
            subtitle_media=None,
            subtitle_stream=None,
            subtitle_rows=(),
            person_export=None,
        )
        #: 互換性レポート（#352） 試験が入れる 既定は記録の無いレポート
        self.compat = CompatReport.of(CompatibilityReport(), scripts=0, folders=())
        #: 置けば、画面と同じく読む時にこの記録から写す（フレームで絞るのを試す）
        self.compat_records: CompatibilityReport | None = None

    @property
    def saved_looks(self) -> SavedLooks:
        return saved_looks(self.library)

    @property
    def template_shelf(self) -> tuple[TemplateEntry, ...]:
        return tuple(self.shelf)

    @property
    def look_rules(self) -> LookRules:
        return self.rules

    @property
    def splits_media(self) -> bool:
        return self.split_audio

    @property
    def ripple_follows_layers(self) -> bool:
        return self.ripple_layers

    @property
    def allows_field_lua(self) -> bool:
        return self.field_lua

    @property
    def field_lua_refusal(self) -> str:
        return REFUSED_BY_PREFERENCE

    @property
    def subtitle_wrap_share(self) -> int:
        return self.wrap_share

    @property
    def document(self) -> Document:
        return self._document

    @property
    def project(self) -> Project:
        project = self._document.project
        scene = project.find_scene(self.scene) if self.scene is not None else None
        return project if scene is None else replace(project, timeline=scene.timeline)

    @property
    def active_scene(self) -> SceneId | None:
        return self.scene

    def set_active_scene(self, scene_id: SceneId | None) -> None:
        self.scene = scene_id

    @property
    def playhead(self) -> int:
        return self.frame

    def seek(self, frame: int) -> None:
        self.frame = frame

    @property
    def selected_clip(self) -> ClipId | None:
        return self.selection[-1] if self.selection else None

    def select_clip(self, clip_id: ClipId | None) -> None:
        self.selection = (clip_id,) if clip_id is not None else ()

    @property
    def selected_clips(self) -> tuple[ClipId, ...]:
        return self.selection

    def select_clips(self, clip_ids: list[ClipId]) -> None:
        self.selection = tuple(clip_ids)

    def copy_snapshot_image(self, frame: int) -> int:
        # 絵は描かない（偽物） 本物と同じく終わりを指せば最後のフレームを描いたことにする
        drawn = max(0, min(frame, self.project.duration - 1))
        self.copied_frames.append(drawn)
        return drawn

    def copy_text(self, text: str) -> None:
        self.copied_texts.append(text)

    def reload_scripts(self) -> int:
        self.reloads += 1
        return len(self.scripts)

    @property
    def custom_objects(self) -> tuple[ScriptEntry, ...]:
        return tuple(self.scripts)

    def alignment_commands(self, clip_id: ClipId, anchor: str) -> list[Command] | None:
        # 偽物は描かないので枠を持たない 試験が寄せた後の命令（か None）を入れる
        self.alignments.append((clip_id, anchor))
        return self.aligned

    @property
    def is_modified(self) -> bool:
        # 本物と同じく同一性で比べる 保存した（か開いた・作った）時の作品のままか
        return self._document.project is not self.saved_project

    def open_project_file(self, path: Path) -> None:
        # 本物と同じく、保存していなければ断り、AI の指示の段を開いたまま差し替える
        if self.is_modified:
            raise ToolError(UNSAVED_REFUSAL)
        try:
            project = load_project(path)
        except ProjectFileError as exc:
            raise ToolError(f"開けませんでした: {exc}") from exc
        self._document.reset(project, within_checkpoint=self._document.in_checkpoint)
        self.saved_at = path
        self.saved_project = project
        self.scene = None

    def start_new_project(
        self, *, resolution: tuple[int, int] | None, frame_rate: FrameRate | None
    ) -> None:
        if self.is_modified:
            raise ToolError(UNSAVED_REFUSAL)
        settings = ProjectSettings()
        if resolution is not None:
            settings = replace(settings, width=resolution[0], height=resolution[1])
        if frame_rate is not None:
            settings = replace(settings, frame_rate=frame_rate)
        created = Project.create(settings)
        self._document.reset(created, within_checkpoint=self._document.in_checkpoint)
        self.saved_at = None
        self.saved_project = created
        self.scene = None

    @property
    def clipboard(self) -> ClipboardContent | None:
        return self.copied

    def set_clipboard(self, content: ClipboardContent) -> None:
        self.copied = content

    @property
    def insert_paste_all_tracks(self) -> bool:
        return self.insert_all_tracks

    def apply_commands(self, commands: list[Command], label: str) -> None:
        if not commands:
            return
        try:
            # 編集画面と同じく AI の印を付ける 付けないと、AI の段を人の段と数えて取り消しを断る
            with self._document.checkpoint(label, by=Author.AI):
                for command in commands:
                    if self.scene is not None and not isinstance(command, InScene):
                        command = InScene(self.scene, command)
                    self._document.execute(command)
        except (ValueError, KeyError) as exc:
            raise ToolError(str(exc)) from exc

    def undo(self) -> None:
        self._document.undo()

    def redo(self) -> None:
        self._document.redo()

    def stop_playback(self) -> None:
        self.stopped += 1

    def render_png(self, frame: int, *, width: int) -> bytes:
        self.rendered.append((frame, width))
        # PNG の識別子だけ本物にしておく 中身は誰も見ない
        return b"\x89PNG\r\n\x1a\n" + f"{frame}".encode()

    def start_sheet(self, layout: SheetLayout) -> FakeSheet:
        sheet = FakeSheet(layout)
        self.sheets.append(sheet)
        return sheet

    def start_media_sheet(self, media: MediaItem, layout: SheetLayout) -> FakeSheet:
        sheet = FakeSheet(layout)
        self.media_sheets.append((media.id, sheet))
        return sheet

    def scene_notes(self, media: MediaItem) -> tuple[SceneNote, ...]:
        return self.notes.get(media.path, ())

    def remember_scene_notes(self, media: MediaItem, notes: tuple[SceneNote, ...]) -> None:
        self.notes[media.path] = notes

    def draw_sound_graph(self, graph: SoundGraph) -> bytes:
        self.graphs.append(graph)
        return b"\x89PNG\r\n\x1a\n" + f"graph{len(self.graphs)}".encode()

    def probe(self, path: Path) -> MediaItem:
        self.probed.append(path)
        if self.probe_result is None:
            raise ToolError(f"読み込めません: {path}")
        return replace(self.probe_result, path=path)

    def analyze(self, media: MediaItem) -> None:
        self.analyzed.append(media.id)

    def waveform(self, media: MediaItem, stream: int | None = None) -> Waveform | None:
        return self.waveforms.get((media.id, stream), self.stub_waveform)

    def filmstrip(self, media: MediaItem, stream: int | None = None) -> Filmstrip | None:
        # 流れを名指しした物を先に引く 無ければ素材の物（1 本目の映像）
        return self.stream_strips.get((media.id, stream), self.filmstrips.get(media.id))

    @property
    def auto_color_strength(self) -> int:
        return self.color_strength

    @property
    def denoise_reduction(self) -> int:
        return self.noise_reduction

    @property
    def loudness_target(self) -> float:
        return self.loudness

    @property
    def ai_transcribe_model(self) -> str:
        return self.transcribe_model

    @property
    def word_timestamps(self) -> bool:
        return self.words

    @property
    def subtitle_timing(self) -> SubtitleTiming:
        return self.timing

    @property
    def loudness_depth(self) -> float:
        return self.depth

    @property
    def loudness_limiter(self) -> bool:
        return self.limiter

    @property
    def export_bitrate(self) -> BitrateChoice:
        return self.bitrate

    @property
    def fix_rounds(self) -> int:
        return self.fix_limit

    @property
    def duck_shape(self) -> DuckShape:
        return self.duck

    @property
    def emphasis_style(self) -> EmphasisStyle:
        return self.emphasis

    @property
    def direction_taste(self) -> DirectionTaste:
        return self.taste

    @property
    def material_library(self) -> MaterialLibrary:
        return self.material

    @property
    def seam_style(self) -> SeamStyle:
        return self.seams

    @property
    def narration_settings(self) -> NarrationSettings:
        return self.narration

    def make_still_folder(self) -> Path:
        # 本物（MainWindow）と同じく、作品のフォルダの下の stills だけを作る（#525）
        if self.saved_at is None:
            raise ToolError("作品をまだ保存していないので、静止画を書く場所がありません")
        folder = self.saved_at.parent / STILLS_FOLDER
        folder.mkdir(exist_ok=True)
        return folder

    @property
    def still_frames(self) -> int:
        return 90

    def make_narration_folder(self) -> Path:
        # 本物（MainWindow）と同じく、作品のフォルダの下の narration だけを作る
        if self.saved_at is None:
            raise ToolError("作品をまだ保存していないので、ナレーションを書く場所がありません")
        folder = self.saved_at.parent / NARRATION_FOLDER
        folder.mkdir(exist_ok=True)
        return folder

    def write_narration(self, path: Path, data: bytes, *, expect: Expected) -> None:
        # 本物と同じ書き方（書いてから名前を付け、許した後に現れた名前は潰さない）
        write_atomic_bytes(path, data, expect=expect)
        self.narrations.append((path, data))

    @property
    def reframe_style(self) -> ReframeStyle:
        return self.reframing

    def request_check(self, request: CheckRequest) -> None:
        self.check_requests.append(request)
        if self.check.request != request:
            # 本物と同じく、新しい頼みは何も調べていない走っている様子から始まる
            empty = assemble(
                [],
                start=request.start,
                end=max(request.end, request.start + 1),
                analyzed=request.start,
                fps=30.0,
                complete=False,
                limits=request.limits,
                index=None,
                loudness=None,
                peak=None,
                length_seconds=None,
            )
            self.check = CheckState(request=request, report=empty, running=True)
            if self.heard is not None:
                # 推移を入れた試験は、調べ終えた様子にする 書き出した動画は推移の長さを
                # 動画の長さにする
                end = (
                    request.end
                    if request.project is not None
                    else max(1, round(self.heard.ticks * 3))
                )
                done = assemble(
                    [],
                    start=request.start,
                    end=end,
                    analyzed=end,
                    fps=30.0,
                    complete=True,
                    limits=request.limits,
                    index=None,
                    loudness=self.heard.integrated(),
                    peak=float(self.heard.peak.max()) if self.heard.ticks else None,
                    length_seconds=(end - request.start) / 30.0,
                    sound=self.heard,
                )
                self.check = CheckState(request=request, report=done, running=False)

    def check_state(self) -> CheckState:
        return self.check

    def check_waiter(self) -> Callable[[float], bool]:
        def wait(seconds: float) -> bool:
            self.check_waits.append(seconds)
            return self.check_ready

        return wait

    def request_scenes(self, media: MediaItem) -> None:
        self.scene_requests.append(media.id)

    def scene_state(self, media: MediaItem) -> SceneState:
        return self.scene_states.get(media.id, SceneState(None, running=False))

    def scene_waiter(self, media_id: MediaId) -> Callable[[float], bool]:
        def wait(seconds: float) -> bool:
            self.scene_waits.append((media_id, seconds))
            return self.scene_ready(media_id)

        return wait

    def request_screen(self, media: MediaItem, kind: ScreenKind) -> None:
        self.screen_requests.append((media.id, kind))

    def screen_state(self, media: MediaItem, kind: ScreenKind) -> ScreenState:
        return self.screen_states.get((media.id, kind), ScreenState(None, running=False))

    def screen_waiter(self, media_id: MediaId, kind: ScreenKind) -> Callable[[float], bool]:
        def wait(seconds: float) -> bool:
            self.screen_waits.append((media_id, kind, seconds))
            return self.screen_ready(media_id, kind)

        return wait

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
        self.transcription = f"{model} で開始"
        #: 起こすように頼まれた音声ストリームの番号
        self.transcribed_stream = audio_stream
        self.transcribed_words_only = words_only
        #: 起こすように頼まれたモデル・語の時刻・時刻の合わせ方（#469） 返事の method だけを
        #: 見ると、文言は合っていても違う方式で起こしたことを見逃す
        self.transcribed_model = model
        self.transcribed_word_timestamps = word_timestamps
        self.transcribed_timing = timing
        return f"{media_id} の起こしを始めました"

    def transcription_status(self) -> str:
        return self.transcription

    @property
    def transcribing(self) -> bool:
        return self.transcribing_now

    def transcription_waiter(self) -> Callable[[float], bool]:
        def wait(seconds: float) -> bool:
            self.transcription_waits.append(seconds)
            return not self.transcribing_now

        return wait

    def start_speaker_separation(
        self, media_id: MediaId, *, audio_stream: int | None = None, speakers: int | None = None
    ) -> str:
        if self.speakers_refusal:
            raise RuntimeError(self.speakers_refusal)
        #: 分けるように頼まれた素材・音声ストリームの番号・人数
        self.separated = (media_id, audio_stream, speakers)
        return f"{media_id} の話者の分離を始めました"

    @property
    def project_path(self) -> Path | None:
        return self.saved_at

    @property
    def export_folder(self) -> Path | None:
        return self.exported_to

    def write_project(self, path: Path, *, adopt: bool, expect: Expected) -> str:
        # 画面の〔保存〕と同じく、作品のファイルの書き方（書いてから置き換える）で書く
        save_project(self._document.project, path, expect=expect)
        self.saved_project = self._document.project
        self.written.append(path)
        if adopt:
            self.saved_at = path
        return ""

    def write_subtitles(
        self, path: Path, *, frame_range: tuple[int, int] | None, expect: Expected
    ) -> Path:
        # 画面の字幕の書き出しと同じ処理で書く
        written = save_subtitles(self.project, path, frame_range=frame_range, expect=expect)
        self.written.append(written)
        return written

    def write_snapshot(self, path: Path, frame: int, *, expect: Expected) -> int:
        # 絵は描かない（偽物） 書いた場所と頼まれたフレームだけ残す
        write_atomic_bytes(path, b"\x89PNG\r\n\x1a\n" + f"{frame}".encode(), expect=expect)
        self.written.append(path)
        self.snapshots.append(frame)
        return frame

    def start_export(self, request: ExportRequest) -> None:
        if self.export_state["state"] in EXPORT_RUNNING:
            raise ToolError("書き出しがもう走っています")
        self.exports.append(request)
        self.export_state = {"state": "rendering", "progress": 0.0, "path": str(request.path)}

    def export_status(self) -> dict[str, object]:
        return dict(self.export_state)

    def export_waiter(self) -> Callable[[float], bool]:
        def wait(seconds: float) -> bool:
            # 呼ばれたスレッドを残す 待つのが AI のスレッドかを試験が見る
            self.export_waits.append(threading.get_ident())
            deadline = time.monotonic() + seconds
            while self.export_state["state"] in EXPORT_RUNNING:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.005)
            return True

        return wait

    def cancel_export(self) -> bool:
        if self.export_state["state"] != "rendering":
            return False
        self.export_state = {**self.export_state, "state": "cancelled"}
        return True

    def start_package_export(self, request: PackageRequest) -> None:
        if self.package_state["state"] == "working":
            raise ToolError("持ち出し用パッケージの書き出しか展開がもう走っています")
        self.package_exports.append(request)
        self.package_state = {
            "kind": "export",
            "state": "working",
            "progress": 0.0,
            "path": str(request.path),
            "message": "",
        }

    def start_package_open(self, path: Path) -> None:
        if self.is_modified:
            raise ToolError(UNSAVED_REFUSAL)
        if self.package_state["state"] == "working":
            raise ToolError("持ち出し用パッケージの書き出しか展開がもう走っています")
        self.package_opens.append(path)
        self.package_state = {
            "kind": "open",
            "state": "working",
            "progress": 0.0,
            "path": str(path),
            "message": "",
        }

    def package_status(self) -> dict[str, object]:
        return dict(self.package_state)

    def package_waiter(self) -> Callable[[float], bool]:
        def wait(seconds: float) -> bool:
            deadline = time.monotonic() + seconds
            while self.package_state["state"] == "working":
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.005)
            return True

        return wait

    def view_state(self) -> ViewState:
        return self.screen

    def compat_report(self, frame: int | None = None) -> CompatReport:
        if self.compat_records is None:
            return self.compat
        return CompatReport.of(
            self.compat_records,
            scripts=self.compat.scripts,
            folders=self.compat.folders,
            target=None if frame is None else current_target(frame),
        )

    def app_settings(self) -> dict[str, object]:
        return self.settings

    def remembered_names(self) -> tuple[str, ...]:
        return tuple(self.remembered)


def allow_sending(bridge: EditorBridge) -> EditorBridge:
    """外へ送る物（#342）をすべて「尋ねずに送る」にしたブリッジ

    包み方や待ち合わせを見る試験で、送る前の確かめに答える役を置かずに済ませる
    確かめそのものは tests/ai/test_outbound.py が見る
    """
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    return bridge


def make_loaded(video_media: MediaItem, transcript: Transcript) -> Project:
    """10 秒の素材を 1 本置き、字幕を付けたプロジェクトを組む

    fixture ではなく関数にしてあるのは、別のフォルダのテストからも使うため
    conftest の fixture は、そのフォルダの下からしか見えない
    """
    with_transcript = video_media.with_transcript(transcript)
    base = Project.create(ProjectSettings(frame_rate=RATE_30), media=(with_transcript,))
    track = Track(kind=TrackKind.VIDEO, name="V1")
    base = base.with_timeline(replace(base.timeline, tracks=(track,)))
    return AddClip(track.id, make_clip(0, 300, with_transcript)).apply(base)
