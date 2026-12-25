"""AI 層が編集ソフトに求めること

AI の操作は最終的に UI と同じ :class:`~sashimono.core.commands.Document` を通る
ただし AI 層はウィジェットを知らないでいたいので、必要な操作だけをここに列挙して
おき、:class:`~sashimono.ui.main_window.MainWindow` がそれを満たす

この分離のおかげで、テストではウィジェットを一切作らずに、偽のホストへ差し替えて
ツールの挙動を確かめられる
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Protocol

from sashimono.ai.sheet import SheetLayout
from sashimono.ai.sound_graph import SoundGraph
from sashimono.compat.aviutl.catalog import ScriptEntry
from sashimono.compat.aviutl.report import (
    NO_RECORDS,
    CompatibilityReport,
    ReportRecords,
    is_field_lua_record,
    summary_of,
)
from sashimono.compat.catalog import TemplateEntry
from sashimono.compat.subtitle_looks import LookRules, SavedLooks
from sashimono.core.clipboard import ClipboardContent
from sashimono.core.commands import Command, Document, ParamPath
from sashimono.core.direction_recipes import DirectionTaste
from sashimono.core.emphasis import EmphasisStyle
from sashimono.core.i18n import Filled, tr_filled, tr_later
from sashimono.core.io.atomic import Expected
from sashimono.core.material_library import MaterialLibrary
from sashimono.core.mixing import DuckShape
from sashimono.core.model import ClipId, MediaId, MediaItem, Project, SceneId, SegmentId
from sashimono.core.reframe import ReframeStyle
from sashimono.core.seams import SeamStyle
from sashimono.core.search import SceneNote
from sashimono.core.subtitle_timing import SubtitleTiming
from sashimono.core.timebase import FrameRate
from sashimono.engine.audio.voicevox import NarrationSettings
from sashimono.engine.audio.waveform import Waveform
from sashimono.engine.cache import SceneState, ScreenState
from sashimono.engine.cache.thumbnails import Filmstrip
from sashimono.engine.checks import CheckRequest, CheckState
from sashimono.engine.encode import DEFAULT_AUDIO_KBPS, BitrateChoice
from sashimono.engine.vision import ScreenKind

__all__ = [
    "EXPORT_RUNNING",
    "EXPORT_STATES",
    "FAILURE_LIMIT",
    "UNSAVED_REFUSAL",
    "CompatReport",
    "EditorHost",
    "ExportRequest",
    "PackageRequest",
    "SheetCanvas",
    "ToolError",
    "ViewState",
    "hidden_reason",
    "reason_of",
    "remember_failure",
    "shown_failure",
]

#: 保存していない変更があるのに作品を閉じようとした AI の開く・新規を断る文（#349）
#: 2026-10-20 利用者の決定 黙って捨てず、保存するか人が窓で決めるかを案内する
UNSAVED_REFUSAL = tr_later(
    "保存していない変更があるので、今の作品を閉じません 先に save_project で保存するか、"
    "人が〔開く…〕〔新規〕の窓で決めてください"
)

#: 書き出しの様子（:meth:`EditorHost.export_status` の ``state``）
#: 走っている間は「書いている」「置いている」 終わった後は残りのどれか
EXPORT_RUNNING = ("rendering", "placing")
EXPORT_STATES = ("idle", *EXPORT_RUNNING, "done", "failed", "cancelled")


@dataclass(frozen=True, slots=True)
class ExportRequest:
    """AI が頼んだ書き出し 選べる物は画面の書き出しの窓と同じ"""

    #: 確かめ済みの書き出し先（リンクを辿った後の場所）
    path: Path
    #: 書き出すシーン ``None`` ならメイン
    scene_id: SceneId | None
    #: ``all`` か ``work_area``（:data:`~sashimono.engine.encode.RANGE_ALL` など）
    range_choice: str
    #: 映像のコーデック ``None`` なら自動（使えなければ次の候補へ落ちる）
    codec: str | None
    #: 映像のビットレート（Mbps） ``match_bitrate`` なら上限
    bitrate_mbps: int
    #: 許したときの書き出し先の身元（無ければ無かったこと） 置く直前に照らし、名前が現れたり
    #: 中身が変わったりしていれば置かずに断る（#327）
    expect: Expected
    #: 置いた素材に合わせた値を、書き出すスレッドで求めるか（#414） 素材のファイルの大きさを
    #: 読むので、許す前の画面のスレッドで求めると、応えないネットワークの共有で画面が固まる
    match_bitrate: bool = False
    #: 音声だけの形式（MP3・M4A）の音質（kbps #527） 形式は ``path`` の拡張子で決まる
    audio_kbps: int = DEFAULT_AUDIO_KBPS


@dataclass(frozen=True, slots=True)
class PackageRequest:
    """AI が頼んだ持ち出し用パッケージの書き出し（#423） 選べる物は画面の窓と同じ"""

    #: 確かめ済みの書き出し先（リンクを辿った後の場所）
    path: Path
    #: 素材をまるごと入れる（偽なら使っている範囲だけ）
    whole: bool
    #: 使う範囲の前後に足す余裕（秒）
    margin: Fraction
    #: 撮った場所などの付け足しの情報を残す
    keep_metadata: bool
    #: 許したときの書き出し先の身元（:attr:`ExportRequest.expect` と同じ）
    expect: Expected
    #: 編集用の大きな形式を H.264 にし直す（#446 画面の窓と同じく既定は偽）
    reencode: bool = False


@dataclass(frozen=True, slots=True)
class ViewState:
    """人が画面で見ている物のうち、作品の中に無い物（表示・再生・パネルの選択 #352）

    作品の中身（クリップ・選択したクリップ・再生ヘッド）は :attr:`EditorHost.project` などで読む
    ここは表示だけの状態で、AI はこれを読んで「人が今どこを見ているか」に合わせる 名前や場所は
    持たない（ID と数だけ） 持たせると、名前と場所を断った人の所で伏せる表を通す口が要る
    """

    #: タイムラインに見えているフレームの範囲 ``[頭, 終わり)``
    visible_frames: tuple[int, int]
    #: タイムラインの 1 フレームの幅（画素） 拡大・縮小で変わる
    pixels_per_frame: float
    #: 再生しているか
    playing: bool
    #: グラフエディタのパネルを出しているか
    graph_shown: bool
    #: グラフエディタが出している値 選んでいなければ ``None``
    graph_path: ParamPath | None
    #: 素材一覧で選んでいる素材
    pool_media: MediaId | None
    #: 字幕パネルが出している素材と音声ストリームの番号（``None`` なら 1 本目）
    subtitle_media: MediaId | None
    subtitle_stream: int | None
    #: 字幕パネルで選んでいる行
    subtitle_rows: tuple[SegmentId, ...]
    #: 人が書き出しの窓で始めた書き出しの進み具合（0〜1） 走っていなければ ``None``
    #: AI が始めた書き出しは :meth:`EditorHost.export_status` で読む
    person_export: float | None


@dataclass(frozen=True, slots=True)
class CompatReport:
    """互換性レポート（〔互換〕→〔互換性レポート…〕と同じ中身 #352）の写し

    本人のアプリが覚えた記録で、作品の中身ではない スクリプトの置き場の場所と、失敗の文に
    混ざる場所（OS の文言）を持ちうる 読む道具は名前と場所とアプリの設定を送ると書く
    """

    summary: str
    #: 呼ばれた未実装の API の名前と回数 多い順
    missing: tuple[tuple[str, int], ...]
    #: 解釈できなかった制御文字と回数 多い順
    controls: tuple[tuple[str, int], ...]
    #: 実行や読み込みに失敗したスクリプトと、その文
    failures: tuple[tuple[str, str], ...]
    #: 読み込み済みのスクリプトの数
    scripts: int
    #: スクリプトを探しに行くフォルダ
    folders: tuple[str, ...]

    @classmethod
    def of(
        cls, report: CompatibilityReport, *, scripts: int, folders: tuple[str, ...]
    ) -> CompatReport:
        """記録の今の写し 窓と同じく多い順に並べる 写すのは、描く裏のスレッドが数え続けるため"""
        missing, controls, failures = report.records()
        return cls(report.summary(), missing, controls, failures, scripts, folders)

    def with_field_lua(self, records: ReportRecords | None) -> CompatReport:
        """作品の欄の Lua の記録を ``records`` の物（描き直した 1 枚の記録）に替えた写し

        ``None`` なら欄の Lua の記録を 1 件も持たない（描き直せなかった） 欄の Lua でない記録は
        アプリの記録のまま 要約は替えた後の数で作り直す 替える前の要約を残すと、外した行の
        種類の数がそこから読める
        """
        fresh_missing, fresh_controls, fresh_failures = (
            records if records is not None else NO_RECORDS
        )
        missing = _merged(self.missing, fresh_missing)
        controls = _merged(self.controls, fresh_controls)
        failures = tuple(row for row in self.failures if not is_field_lua_record(row[0])) + tuple(
            row for row in fresh_failures if is_field_lua_record(row[0])
        )
        summary = summary_of(len(missing), len(controls), len(failures))
        return CompatReport(summary, missing, controls, failures, self.scripts, self.folders)


def _merged(
    kept: tuple[tuple[str, int], ...], fresh: tuple[tuple[str, int], ...]
) -> tuple[tuple[str, int], ...]:
    """欄の Lua でない ``kept`` の行と、欄の Lua の ``fresh`` の行を多い順に並べる"""
    rows = [row for row in kept if not is_field_lua_record(row[0])]
    rows += [row for row in fresh if is_field_lua_record(row[0])]
    return tuple(sorted(rows, key=lambda row: -row[1]))


class ToolError(RuntimeError):
    """ツールの実行に失敗した

    この例外の文面はそのまま Claude へ返る 「どうすれば直るか」が分かる書き方を
    すること Claude は次の手をこの文面だけで決める

    文面は ``tr_later`` か ``fill_later`` の印を付けて日本語のまま渡す AI へは日本語で返し、
    人の画面に出す所（:func:`shown_failure` と ``tr_error``）でだけ訳す（#583）
    """


def reason_of(error: BaseException) -> str:
    """例外の理由を、印の付いた形のまま取り出す 包み直す ToolError へ渡す

    ``str(error)`` は ``fill_later`` の形を落とし、文字だけにする ``KeyError`` は今までどおり
    ``str`` の形（引用符付き）で返す AI へ返す文を変えない
    """
    if not isinstance(error, KeyError) and len(error.args) == 1 and isinstance(error.args[0], str):
        return error.args[0]
    return str(error)


def hidden_reason(error: BaseException, hide: Callable[[str], str]) -> str:
    """断りの理由の名前と場所を伏せる 伏せた後も、訳せる形（Filled）をできるだけ保つ

    形の値を 1 つずつ伏せて組み直し、文全体を伏せた物と同じになれば形のまま返す 値の外
    （形の文の中）に名前が混ざっていれば、伏せた文字だけを返す 伏せる前の値を形に残すと、
    人の画面へ出す訳から伏せた名前が戻る（PR #615 のレビュー）
    ``hide`` は文字を伏せる手（名前と場所の表で伏せる・字幕の文を伏せる）
    """
    reason = reason_of(error)
    hidden = hide(str(error))
    if hidden == str(error):
        return reason
    again = _hidden_form(reason, hide)
    return again if isinstance(again, str) and str(again) == hidden else hidden


def _hidden_form(value: object, hide: Callable[[str], str]) -> object:
    """``value`` の名前と場所を伏せる 入れ子の Filled は形のまま 1 つずつ伏せて組み直す

    中の Filled を文字にすると、外の形は訳せても中の文（変わった理由など）が日本語に残る
    組み直せない形は文字のまま伏せる（呼ぶ側が文全体と照らして、合わなければ文字で返す）
    """
    if isinstance(value, Filled):
        values = {name: _hidden_form(inner, hide) for name, inner in value.values.items()}
        try:
            return Filled(value.template, values)
        except (KeyError, IndexError, ValueError, TypeError):
            return hide(str(value))
    if isinstance(value, str | Path):
        return hide(str(value))
    return value


#: 道具が断った文の控え 新しい物を後ろに持つ AI の窓は、AI が受け取った結果の文（Claude Code
#: から文字だけで届く）を、ここに残した印の付いた形と照らして訳す 数が要るのは、1 つの指示の
#: 中で道具が並んで断ることがあるため 上限が無いと、長い会話で断った文が溜まり続ける
#: 窓が結果を出すのは断った直後なので、上限を超えて追い出されるのは、窓が 512 件より遅れたときだけ
_FAILURES: deque[str] = deque(maxlen=512)
#: 控えの出し入れの鍵 道具は別のスレッドで並んで断るので、窓が走査している間に足されると
#: 走査が RuntimeError で止まる（PR #615 の Codex の指摘）
_FAILURES_LOCK = threading.Lock()

#: AI の窓に出す断りの文の長さの上限 AI の結果を 1 行に畳む所（``ai/session.py`` の
#: ``_summarize``）と同じ 訳すと英語の方が長くなるので、訳した後でもう一度切る
FAILURE_LIMIT = 160


def remember_failure(message: str) -> None:
    """道具が断った文を控える（:func:`shown_failure` が照らす） どのスレッドからでも呼べる"""
    if message:
        with _FAILURES_LOCK:
            _FAILURES.append(message)


def shown_failure(detail: str) -> str:
    """AI の窓に出す、道具が断った文 控えた文と照らして今の言語で返す

    ``detail`` は AI の結果を 1 行に畳み、長ければ「…」で切った文 控えた文を同じように畳んで
    比べる 当たらなければ表にそのまま当たるか見て、無ければ ``detail`` のまま

    切られた文の頭に当たる控えが中身の違う 2 つ以上あれば訳さない どちらの断りか分からず、
    別の断りの文（別の場所の名前を含む）を出してしまう（PR #615 のレビュー）
    """
    with _FAILURES_LOCK:
        saved = list(_FAILURES)
    # 切られたと見るのは、畳む所の上限の長さで「…」で終わる文だけ 短い文の末尾の「…」まで
    # 切られた印と見ると、届いていない値（別の ID）を持つ控えを選ぶ（PR #615 のレビュー）
    cut = len(detail) == FAILURE_LIMIT and detail.endswith("…")
    found: str | None = None
    for message in reversed(saved):
        flat = " ".join(str(message).split())
        if detail == flat:
            found = message
            break
        if cut and len(flat) > FAILURE_LIMIT and flat[: FAILURE_LIMIT - 1] == detail[:-1]:
            if found is not None and str(found) != str(message):
                return detail
            found = message
    if found is None:
        # 控えから押し出された断りも、表にそのまま当たれば訳す 訳した文も 1 行の長さに収める
        direct = " ".join(tr_filled(detail).split())
        if direct == detail:
            return detail
        return direct if len(direct) <= FAILURE_LIMIT else direct[: FAILURE_LIMIT - 1] + "…"
    shown = " ".join(tr_filled(found).split())
    if shown == " ".join(str(found).split()):
        return detail
    return shown if len(shown) <= FAILURE_LIMIT else shown[: FAILURE_LIMIT - 1] + "…"


class SheetCanvas(Protocol):
    """コマを並べて描く 1 枚（:meth:`EditorHost.start_sheet`）

    1 コマずつ描かせるのは、間で編集画面へ手を返すため（:class:`~sashimono.ai.operations.Continue`）
    まとめて描くと、大きい作品で何十コマも描く間、画面が止まる
    """

    def draw(self, index: int, frame: int, label: str) -> None:
        """``index`` 番目の升へ ``frame`` を描き、真下の帯へ ``label`` を書く"""
        ...

    def png(self) -> bytes:
        """描き終えた 1 枚を PNG にする"""
        ...


class EditorHost(Protocol):
    """AI からの操作を受け付ける編集ソフト側の窓口

    ここのメソッドは**すべて UI スレッドで呼ばれる**（:mod:`sashimono.ai.bridge` が
    そう仕向ける） 実装側でスレッドを気にする必要はない
    """

    @property
    def document(self) -> Document:
        """編集中のプロジェクトと履歴"""
        ...

    @property
    def project(self) -> Project:
        """いま編集しているタイムラインを ``timeline`` に差し込んだプロジェクト

        シーンを開いていれば、そのシーンのタイムラインが入っている 読み取りは
        すべてこれを見る（画面と同じものを AI も見るため）
        """
        ...

    @property
    def active_scene(self) -> SceneId | None:
        """開いているシーン メインなら ``None``"""
        ...

    def set_active_scene(self, scene_id: SceneId | None) -> None:
        """編集するシーンを切り替える 以後のコマンドはそのシーンの中で実行される"""
        ...

    @property
    def playhead(self) -> int: ...

    def seek(self, frame: int) -> None: ...

    @property
    def selected_clip(self) -> ClipId | None: ...

    def select_clip(self, clip_id: ClipId | None) -> None: ...

    @property
    def selected_clips(self) -> tuple[ClipId, ...]:
        """選んでいるクリップすべて 最後が :attr:`selected_clip`"""
        ...

    def select_clips(self, clip_ids: list[ClipId]) -> None:
        """選択を丸ごと入れ替える 空なら選択を解く"""
        ...

    def copy_snapshot_image(self, frame: int) -> int:
        """``frame`` を画面の〔静止画をコピー〕と同じ描き方で OS のクリップボードへ置く（#349）

        描いたフレームを返す（終わりを指していれば最後のフレーム） 作品は変えない
        絵はアプリの外へ出るので、道具は映像の絵を送ると書き、送る前の同意（#342）に乗せる
        """
        ...

    def copy_text(self, text: str) -> None:
        """文字を OS のクリップボードへ置く（字幕パネルの〔文字をコピー〕と同じ #349）"""
        ...

    def reload_scripts(self) -> int:
        """置き場の AviUtl スクリプトを読み直し、読み込んだ本数を返す

        画面の〔スクリプトを読み直す〕と同じ（#349）

        作品も本人の設定も変えない 置き場へ足したスクリプトを、アプリを開き直さずに使えるようにする
        """
        ...

    @property
    def custom_objects(self) -> tuple[ScriptEntry, ...]:
        """置けるカスタムオブジェクト（``.obj`` ``.obj2`` #349） 読むだけ

        タイムラインの〔追加〕→〔カスタムオブジェクト〕と同じ一覧 名前は本人の置き場の持ち物
        なので、返す道具はアプリの設定を送ると書く
        """
        ...

    def alignment_commands(self, clip_id: ClipId, anchor: str) -> list[Command] | None:
        """クリップを画面の ``anchor`` へ寄せる命令（設定パネルの配置のテンプレート #349）

        枠は今のコマで描いた物から取る 再生位置に映っていない・ロックしている物は ``None``
        命令を作るだけで実行しない（AI の印で :meth:`apply_commands` へ渡す）
        """
        ...

    @property
    def is_modified(self) -> bool:
        """保存してから変えたか AI の開く・新規（#349）は、変えていれば今の作品を閉じない"""
        ...

    def open_project_file(self, path: Path) -> None:
        """作品（``.sme``）を開いて今の作品と差し替える（AI の開く #349） 画面の〔開く…〕と同じ処理

        ``path`` は確かめ済みの場所 窓は出さない 保存していない変更がある・読めない・別の窓で
        開いているときは :class:`ToolError` AI の指示の段を開いていれば、その指示の残りの
        編集は断る（:attr:`~sashimono.core.commands.Document.replaced_in_checkpoint`）
        """
        ...

    def start_new_project(
        self, *, resolution: tuple[int, int] | None, frame_rate: FrameRate | None
    ) -> None:
        """新しい作品へ差し替える（AI の新規 #349） 省いた値は本人の「新しい作品」の設定

        保存していない変更があれば :class:`ToolError` 指示の残りの編集は開くと同じく断る
        """
        ...

    @property
    def clipboard(self) -> ClipboardContent | None:
        """タイムラインのコピーした中身 無ければ ``None``

        人の Ctrl+C・Ctrl+X と同じ置き場（#349）
        """
        ...

    def set_clipboard(self, content: ClipboardContent) -> None:
        """AI のコピー・切り取りの中身を置く 人の Ctrl+V でも同じ物が貼れること

        作品の中身の写しを置くだけで、アプリ自身の設定は変えない（読むだけの決定 #350 の外）
        """
        ...

    @property
    def insert_paste_all_tracks(self) -> bool:
        """挿入貼り付けで全トラックを押し出すか
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.insert_paste`）

        AI の挿入貼り付けも人の Ctrl+Shift+V と同じ押し出し方にする 食い違うと、頼み方で
        ほかのトラックの字幕や音が貼った所の後ろでずれたりずれなかったりする
        """
        ...

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """コマンドをまとめて実行する 失敗したら :class:`ToolError` を投げること

        シーンを開いていれば、そのシーンの中で実行すること（``InScene`` で包む）

        まとめるのは、1 つの指示による編集を 1 回の Undo で戻せるようにするため
        """
        ...

    def undo(self) -> None:
        """人の〔元に戻す〕と同じく 1 段戻し、画面を今の形に合わせる（#333）

        文書（:attr:`document`）を直に戻すと、タイムラインとメニューの名前が前の形のまま残る
        """
        ...

    def redo(self) -> None:
        """人の〔やり直す〕と同じく 1 段やり直し、画面を今の形に合わせる（#333）"""
        ...

    def stop_playback(self) -> None:
        """再生を止める フレームを描く前に呼ぶ"""
        ...

    def render_png(self, frame: int, *, width: int) -> bytes:
        """そのフレームを合成して PNG で返す"""
        ...

    def start_sheet(self, layout: SheetLayout) -> SheetCanvas:
        """コマを並べる 1 枚を用意する（コンタクトシートと範囲のコマ #320）

        描くのは用意した時点のプロジェクト（開いているシーン） 描く間に編集が入っても、
        1 枚の中で前後の升が別の版の絵にならないように
        """
        ...

    def start_media_sheet(self, media: MediaItem, layout: SheetLayout) -> SheetCanvas:
        """素材 1 本の中の絵を並べる 1 枚を用意する（場面の説明 #326）

        タイムラインに置いていない素材の場面も見られるように、素材だけを頭から置いた作品
        （:func:`~sashimono.core.commands.insert.media_alone`）を描く 升の ``frame`` は
        素材の頭から数えた、作品の fps のフレーム 作品にもアプリの設定にも触らない
        """
        ...

    def scene_notes(self, media: MediaItem) -> tuple[SceneNote, ...]:
        """覚えた場面の説明（#326） 素材の解析と同じ置き場（``engine/cache``）から読む"""
        ...

    def remember_scene_notes(self, media: MediaItem, notes: tuple[SceneNote, ...]) -> None:
        """素材の場面の説明を丸ごと置き換えて覚える（#326） 空なら忘れる

        作品の外の控え（``engine/cache``）に書く 作品は変えないので取り消しの段も積まない
        控えは消しても絵を見せ直せば作れる物で、アプリ自身の設定でもない
        """
        ...

    def draw_sound_graph(self, graph: SoundGraph) -> bytes:
        """音量の推移のグラフを PNG にする（#338） 描く物はすべて ``graph`` が持つ

        作品にもアプリの設定にも触らない 描くのが編集画面なのは、字を描くのに Qt が要るため
        """
        ...

    def probe(self, path: Path) -> MediaItem:
        """素材を読み、メディアプールに入れられる形にする"""
        ...

    @property
    def ripple_follows_layers(self) -> bool:
        """詰めて消すとき別のトラックの重ねの層も動かすか
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.ripple_layers`）"""
        ...

    @property
    def allows_field_lua(self) -> bool:
        """道具が作品の欄の Lua（``lua_script``）の本文を置く・書き換えるのを許すか（#594）

        画面は本人の設定（:attr:`~sashimono.ui.workspace.Preferences.ai_field_lua` 既定は切）、
        CLI は打った人が ``--allow-field-lua`` を付けたときだけ 許しても、置いた本文は
        :mod:`sashimono.ai.field_lua` の記録に残る
        """
        ...

    @property
    def field_lua_refusal(self) -> str:
        """許さないときの断りの文（``tr_later`` の印付き） 許し方を受け口ごとに案内する

        画面は設定の項目、CLI は引数 同じ文にすると、CLI を打つ人が設定画面を探し回る
        """
        ...

    @property
    def splits_media(self) -> bool:
        """動画の映像と音声を別のトラックへ分けて置くか 音声が何本もあれば音ごとに分ける
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.media_split`）

        AI が置いた素材も画面から置いた素材と同じ置き方にする 食い違うと、同じ動画でも
        頼み方によってレイヤーの数が変わる
        """
        ...

    @property
    def subtitle_wrap_share(self) -> int:
        """既定の見た目で焼き込む字幕を折り返す幅（画面の幅の % 0 は折り返さない #249）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.subtitle_wrap_share`）

        画面の〔焼き込み〕と同じにする 頼み方で字幕が折り返したり切れたりしないように
        """
        ...

    @property
    def saved_looks(self) -> SavedLooks:
        """保存したプリセットと自作のエイリアスの写し（タイムラインの〔追加〕と同じ置き場）

        字幕を置く道具が、見た目を名前で選ぶのに使う（#308） 置き場そのものは渡さない
        本人の持ち物の名前の変更や削除まで、AI の手の届く所に出さないため（読むだけ #354）
        """
        ...

    @property
    def template_shelf(self) -> tuple[TemplateEntry, ...]:
        """テンプレートの棚（AviUtl のエイリアス・YMM4 のアイテムテンプレート #328） 読むだけ

        タイムラインの〔追加〕→〔エイリアス〕と互換の〔テンプレート…〕と同じ一覧 AI はここから
        選んで置く・着せる 中身はまだ読まない（選ばれた 1 本だけを読む 全部を読むと、数百本の
        棚で道具が返るまで待たされる）
        """
        ...

    @property
    def look_rules(self) -> LookRules:
        """見た目を着せる決まり（本人のプリセットの当て方と、棚の着せ替えの設定）

        画面の〔焼き込み〕・設定パネルの〔プリセット…〕・棚の〔選択中のクリップに適用〕と同じに
        する 頼み方で同じプリセットや棚の当たり方が変わらないように
        """
        ...

    def analyze(self, media: MediaItem) -> None:
        """波形とサムネイルの用意を予約する"""
        ...

    def waveform(self, media: MediaItem, stream: int | None = None) -> Waveform | None:
        """用意できていれば波形を返す 無ければ ``None`` ``stream`` は音声（省けば 1 本目）"""
        ...

    def filmstrip(self, media: MediaItem, stream: int | None = None) -> Filmstrip | None:
        """用意できていればサムネイルのシート（タイムラインに並ぶ絵）を返す 無ければ ``None``
        ``stream`` は映像の流れ（省けば 1 本目） クリップが映す流れの絵で測る

        色を測る道具（``auto_color`` #336）が読む 素材を読み直すと、4K の素材で道具が返るまで
        画面が止まる 取り込みのときに裏で作ってある物を使う
        """
        ...

    @property
    def auto_color_strength(self) -> int:
        """色を自動で整える（#336）ときの既定の強さ（%）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.auto_color_strength`）

        わざとそう撮った色や暗さまで直してよいかは人と作品で違う AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def denoise_reduction(self) -> int:
        """音のノイズを自動で減らす（#336）ときの既定の下げる量（dB）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.denoise_reduction_db`）

        雑音をどこまで消したいか・声の質の変わり方をどこまで許すかは人と素材で違う
        AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def loudness_target(self) -> float:
        """完成物の検査で比べる音量の基準（LUFS）の既定（#337）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.check_loudness_target`）

        配信か放送かで答えが違う（-14 と -23 では 9 LU 違う） AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def ai_transcribe_model(self) -> str:
        """AI が字幕を起こすとき、モデルを指示されなければ使うモデル（#469）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.ai_transcribe_model`）

        道具の側に決め打ちすると、GPU の無い PC で下書きだけ欲しい人も、毎回 AI に「turbo で」と
        頼むしかない 窓の選択と分けるのは、窓は人がその場で選ぶので AI の既定に引きずられないため
        """
        ...

    @property
    def word_timestamps(self) -> bool:
        """字幕起こしで語の時刻も取るか（#420）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.word_timestamps`）

        AI が引数で渡さなければこれを使う（#469） 窓と同じ設定を読むのは、同じ人が窓と AI の
        どちらで起こしても語の時刻の有無がそろうため 分けると、AI で起こした字幕だけ語の境目で
        切れないことに気付けない
        """
        ...

    @property
    def subtitle_timing(self) -> SubtitleTiming:
        """起こした字幕の時刻の合わせ方（#426）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.subtitle_timing`）

        仕上がりの検査（#414）が字幕の時刻のずれを、本人のずらしを足した所と比べるのに使う
        """
        ...

    @property
    def loudness_depth(self) -> float:
        """音量をそろえるときにリミッターで抑えてよい山の量（dB #494）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.loudness_depth`）
        """
        ...

    @property
    def loudness_limiter(self) -> bool:
        """音量をそろえるとき、届かなければ山をリミッターで抑えるか（#414）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.loudness_limiter`）

        山の立ち上がりを残したい作品もある AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def export_bitrate(self) -> BitrateChoice:
        """書き出しのビットレートの既定の決め方（#414）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.export_bitrate`）

        画面の書き出しの窓と同じ物 AI が ``bitrate_mbps`` を渡さなければこれで決める
        """
        ...

    @property
    def fix_rounds(self) -> int:
        """検査で見つけた問題を AI が直して調べ直す回数の上限（#339 0 は調べるだけ）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.ai_fix_rounds`）

        どこまで AI に任せるかは人で違う 数えて止めるのはアプリ（:mod:`sashimono.ai.fixes`）
        で、AI は引数で上限を変えられない 変えられると、止まらない繰り返しを AI が自分で許せる
        """
        ...

    @property
    def duck_shape(self) -> DuckShape:
        """BGM を話している間だけ下げる（ダッキング #329）ときの既定の下げ幅と速さ
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.duck_shape`）

        どれだけ下げたいか・どれだけ速く戻したいかは人と作品で違う AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def emphasis_style(self) -> EmphasisStyle:
        """強調の動き（#331）の既定の強さ・動き切る長さ・動き方
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.emphasis_style`）

        どれだけ寄るか・どれだけ速く動くかは人と作品で違う AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def direction_taste(self) -> DirectionTaste:
        """演出を付ける（#478）ときのジャンルと強さ
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.direction_taste`）

        どれだけ演出を付けるかは人と作品で違う 頼みの文で言われなければこれを使う
        """
        ...

    @property
    def material_library(self) -> MaterialLibrary:
        """エクスプローラーに登録したフォルダと、AI が使ってよい分類・BGM を自動で付けてよいか
        （#520 #522 本人の設定 :attr:`~sashimono.ui.workspace.Preferences.explorer_folders` など）
        と、測った長さと大きさの控え

        読むだけ 登録も分類の選び方も人だけが変える（アプリ自身の設定 #350 の決定）
        """
        ...

    @property
    def seam_style(self) -> SeamStyle:
        """ジャンプカットのつなぎ目（#332）の既定の処理（映像の処理・長さ・音のフェード）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.seam_style`）

        溶かすか寄るか・どれだけの長さかは人と作品で違う AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def narration_settings(self) -> NarrationSettings:
        """ナレーションの生成（#335）の本人の設定（エンジンの場所・既定の声・速さ・音量・
        AI が声を選んでよいか :attr:`~sashimono.ui.workspace.Preferences.narration_settings`）

        どのエンジンをどこで動かすか・どの声が好きかは人と機械で違う 読むだけ
        """
        ...

    @property
    def reframe_style(self) -> ReframeStyle:
        """縦動画への作り替え（#334）の既定の大きさ・枠の動かし方・ならす長さ
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.reframe_style`）

        どの縦の大きさで出すか・枠を止めるか追うかは人と作品で違う AI が引数で渡さなければこれを使う
        """
        ...

    @property
    def vision_ready(self) -> bool:
        """画面の解析の部品（#324 onnxruntime と顔の検出のモデル）が入っているか

        縦への作り替え（#407）は、入っているときだけ顔の位置を頼む 入っていない機械で頼むと、
        素材ごとに「部品が無い」失敗を積むだけになる
        """
        ...

    @property
    def image_edge(self) -> int:
        """AI に見せる絵 1 枚の長い辺の上限（画素 #344）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.ai_image_edge`）

        絵の費用は画素の数でほぼ決まる どこまで払ってよいかは人で違う 絵を返す道具は、
        AI が大きい絵を頼んでもこれに収まるよう縮める
        """
        ...

    def request_check(self, request: CheckRequest) -> None:
        """完成物の検査を裏で始める（#337） 同じ頼みが走っているか終わっていれば何もしない

        止めた物・失敗した物は、同じ頼みでも調べ直す
        """
        ...

    def check_state(self) -> CheckState:
        """完成物の検査の今 拾った所までの結果と、走っているか・失敗の理由"""
        ...

    def check_waiter(self) -> Callable[[float], bool]:
        """今の検査が終わるまで、最長で引数の秒だけ待つ関数 終わっていれば真を返す

        返す関数は**AI のスレッドから呼ばれる**（:class:`~sashimono.ai.operations.Pending`）
        画面のスレッドで待つと、待つ間は画面が固まる
        """
        ...

    def request_scenes(self, media: MediaItem) -> None:
        """場面の解析を頼む（#321） 読み終えた物・走っている物があれば何もしない

        本人の設定で取り込み時の解析を切っていても、AI が頼んだ素材は読む
        """
        ...

    def scene_state(self, media: MediaItem) -> SceneState:
        """場面の解析の今 読み終えた並びか、読んだ所までの写しと、走っているか・失敗の理由

        頼みはしない 失敗の理由を読む前に頼み直すと、理由が消えて「途中」と答えてしまう
        """
        ...

    def scene_waiter(self, media_id: MediaId) -> Callable[[float], bool]:
        """場面の解析が終わるまで、最長で引数の秒だけ待つ関数 終わっていれば真を返す

        返す関数は**AI のスレッドから呼ばれる**（:class:`~sashimono.ai.operations.Pending`）
        画面のスレッドで待つと、待つ間は画面が固まる
        """
        ...

    def request_screen(self, media: MediaItem, kind: ScreenKind) -> None:
        """画面の中身（文字か顔の位置 #324）を調べるよう頼む 調べ終えた物・調べている物が
        あれば何もしない 失敗した物（部品が無かった）は頼み直す

        頼むのは本人のキャッシュへの解析だけで、読み込みのときに調べるかの設定
        （``Preferences.screen_analysis``）は変えない
        """
        ...

    def screen_state(self, media: MediaItem, kind: ScreenKind) -> ScreenState:
        """画面の中身を調べた様子 調べ終えた結果か、調べた所までの写しと、失敗の理由

        頼みはしない（:meth:`scene_state` と同じ 失敗の理由を読む前に頼み直すと理由が消える）
        """
        ...

    def screen_waiter(self, media_id: MediaId, kind: ScreenKind) -> Callable[[float], bool]:
        """画面の中身を調べ終えるまで、最長で引数の秒だけ待つ関数 終わっていれば真を返す

        返す関数は**AI のスレッドから呼ばれる**（:meth:`scene_waiter` と同じ）
        """
        ...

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
        """起こしを始める 戻り値は画面に出す短い文言

        ``audio_stream`` は起こす音声ストリームの番号 ``None`` なら 1 本目
        ``words_only`` は語の時刻だけを今の字幕へ足す（#420 文言と話者は変えない）
        ``word_timestamps`` と ``timing`` は道具が本人の設定と引数から決めた値（#469）
        省けるようにしないのは、ここで設定へ戻すと AI が「寄せないで」と頼まれた呼び出しでも
        黙って設定の側で起こすから
        """
        ...

    def transcription_status(self) -> str:
        """走っている起こし（と話者の分離）の様子"""
        ...

    @property
    def transcribing(self) -> bool:
        """起こしか話者の分離が走っているか・順番を待っているか（#413）"""
        ...

    def transcription_waiter(self) -> Callable[[float], bool]:
        """走っている起こしと話者の分離が片付くまで、最長で引数の秒だけ待つ関数

        片付いていれば真を返す 返す関数は**AI のスレッドから呼ばれる**
        （:meth:`scene_waiter` と同じ）
        """
        ...

    def start_speaker_separation(
        self, media_id: MediaId, *, audio_stream: int | None = None, speakers: int | None = None
    ) -> str:
        """話者の分離を始める（#323） 戻り値は画面に出す短い文言 起こしと同じ列で順に走る

        終わった物はその素材と音声の今の字幕へ話者を付ける 様子は :meth:`transcription_status`
        ``speakers`` は話す人の数 ``None`` なら自動 部品が無い・字幕が無いと ``RuntimeError``
        """
        ...

    @property
    def project_path(self) -> Path | None:
        """開いている作品（``.sme``）の場所 保存していなければ ``None``

        AI が書ける場所（:func:`~sashimono.ai.safety.writable_path`）はこのフォルダが基準
        """
        ...

    @property
    def export_folder(self) -> Path | None:
        """書き出しの窓で前に選んだフォルダ 一度も書き出していなければ ``None``
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.export_folder`）

        人が窓で選んで書き出した所なので、AI もそこへは書ける（2026-10-14 利用者の決定）
        """
        ...

    def write_project(self, path: Path, *, adopt: bool, expect: Expected) -> str:
        """作品を ``path`` へ保存する（B1 #327） 画面の〔保存〕と同じ控え・書き方を通す

        ``path`` は確かめ済みの場所（:func:`~sashimono.ai.safety.pinned_place` の中で呼ぶ）
        ``adopt`` が真なら、以後の作品の場所を ``path`` にする（名前を付けて保存）
        ``expect`` は許したときの ``path`` の身元 書いて名前を付ける所で照らし、その間に名前が
        現れたり中身が変わったりしていれば、置かずに断る（字幕と静止画の書く口も同じ）
        窓は出さない 断るときは :class:`ToolError` 戻り値は知らせに添える言葉（無ければ空）
        """
        ...

    def write_subtitles(
        self, path: Path, *, frame_range: tuple[int, int] | None, expect: Expected
    ) -> Path:
        """タイムラインの字幕を ``path`` へ書く（#327） 画面の字幕の書き出しと同じ形式と処理

        相手は開いているタイムライン（字幕パネルが見ている物と同じ） ``frame_range`` を
        渡すと、その範囲だけを頭を 0 にずらして書く ``path`` は確かめ済みの場所
        （:func:`~sashimono.ai.safety.pinned_place` の中で呼ぶ）
        """
        ...

    def write_snapshot(self, path: Path, frame: int, *, expect: Expected) -> int:
        """``frame`` を画面の〔静止画を保存〕と同じ描き方で PNG にして書く（#327）

        描いたフレームを返す（終わりを指していれば最後のフレーム） ``path`` は確かめ済みの場所
        書けなければ :class:`ToolError`
        """
        ...

    def make_still_folder(self) -> Path:
        """作品のフォルダの下の ``stills`` を用意して返す（#525） 有ればそのまま返す

        ナレーションと同じく、作るのは決まった名前の 1 つだけ AI が名前を選べるフォルダを作る
        口にしない 作れなければ :class:`ToolError` 書く場所の確かめは呼んだ側が
        :func:`~sashimono.ai.safety.pinned_place` で行う
        """
        ...

    @property
    def still_frames(self) -> int:
        """素材にした静止画をタイムラインへ置く長さ（フレーム #525）
        （本人の設定 :attr:`~sashimono.ui.workspace.Preferences.still_seconds` を作品のフレームへ）
        """
        ...

    def make_narration_folder(self) -> Path:
        """作品のフォルダの下の ``narration`` を用意して返す（#335） 有ればそのまま返す

        作るのは決まった名前の 1 つだけ（2026-10-20 利用者の決定 WAV は作品のフォルダの
        ``narration\\`` へ書く） AI が名前を選べるフォルダを作る口にしない 作品をまだ保存して
        いない・同じ名前のファイルがあるなど作れなければ :class:`ToolError`
        書く場所の確かめは呼んだ側が :func:`~sashimono.ai.safety.pinned_place` で行う
        """
        ...

    def write_narration(self, path: Path, data: bytes, *, expect: Expected) -> None:
        """作ったナレーションの WAV を ``path`` へ書く（#335） 書いてから名前を付ける書き方で置く

        ``path`` は確かめ済みの場所（:func:`~sashimono.ai.safety.pinned_place` の中で呼ぶ）
        ``expect`` は許したときの身元 新しい名前に書くので、その間に同じ名前が現れていれば
        置かずに断る 書けなければ :class:`ToolError`
        """
        ...

    def start_export(self, request: ExportRequest) -> None:
        """書き出しを裏で始める（B1 #327） 画面の書き出しの窓と同じ設定の作り方と処理を通す

        すぐ戻る 進み具合は :meth:`export_status`、止めるのは :meth:`cancel_export`
        すでに走っていれば :class:`ToolError`
        """
        ...

    def export_status(self) -> dict[str, object]:
        """AI が始めた書き出しの様子 ``state`` は :data:`EXPORT_STATES` のどれか"""
        ...

    def export_waiter(self) -> Callable[[float], bool]:
        """書き出しが終わるまで、最長で引数の秒だけ待つ関数 走っていなければ真を返す

        :meth:`scene_waiter` と同じく、返す関数は**AI のスレッドから呼ばれる**
        （:class:`~sashimono.ai.operations.Pending`） 画面のスレッドで待つと画面が固まる
        """
        ...

    def cancel_export(self) -> bool:
        """走っている書き出しを止める 止めるよう頼めたら真"""
        ...

    def start_package_export(self, request: PackageRequest) -> None:
        """持ち出し用パッケージ（#423）の書き出しを裏で始める 画面の〔持ち出し用に書き出す…〕と
        同じ処理を通す すぐ戻る 様子は :meth:`package_status` すでに走っていれば :class:`ToolError`
        """
        ...

    def start_package_open(self, path: Path) -> None:
        """持ち出し用パッケージを展開し、終わったら作品へ差し替える（画面の〔持ち出し用パッケージを
        開く…〕と同じ） すぐ戻る 保存していない変更があれば :data:`UNSAVED_REFUSAL` で断る
        """
        ...

    def package_status(self) -> dict[str, object]:
        """パッケージの書き出しか展開の様子 ``state`` は ``idle``・``working``・``done``・
        ``failed``・``cancelled`` のどれか ``message`` に入れなかった物・足りない物の一覧が入る
        """
        ...

    def package_waiter(self) -> Callable[[float], bool]:
        """パッケージの書き出しか展開が終わるまで、最長で引数の秒だけ待つ関数
        （:meth:`export_waiter` と同じく AI のスレッドから呼ばれる）
        """
        ...

    def remembered_names(self) -> tuple[str, ...]:
        """アプリが作品の外で覚えている名前と場所（#342） 読むだけ

        AI の道具の結果に混ざりうる物を全部返すこと 字幕起こしの記録に残った素材の名前、
        前に開いた作品の場所、設定に入った置き場など 名前と場所を送らないと決めた人の所で、
        ブリッジがこれを伏せ字の表（:func:`~sashimono.ai.outbound.file_secrets`）へ入れる
        作品の外に名前を覚える所を足したら、ここからも返す 返さないと、別の作品を開いた後に
        その名前が伏せずに送られる（``tests/ui/test_remembered_names.py`` が見張る）
        """
        ...

    def view_state(self) -> ViewState:
        """人が画面で見ている表示の状態（見えている範囲・再生・パネルの選択・書き出し #352）

        読むだけ 変える口は置かない（拡大や再生を AI に出すかは #298 の決めること）
        """
        ...

    def compat_report(self) -> CompatReport:
        """互換性レポートの写し（#352） 読むだけ 記録を消す・読み直すのは人の窓だけ"""
        ...

    def field_lua_records(self, frame: int) -> ReportRecords | None:
        """今のシーンの ``frame`` を新しい描き手で 1 枚描き直し、その 1 回で出た互換の記録

        持ち越しの無い新しいランタイム（欄の Lua と配布スクリプトの両方）で描く 画面の描き手と
        その覚えは使わず、変えない 描き直せない（見つからない素材がある・描けずに落ちた）なら
        ``None`` AI へ欄の Lua の記録を返すときに使う（PR #649 の 32 回目） アプリの記録は
        シーン・作品の中身・フレームを区別せずに溜まり、持ち越した値から後で出た物も混ざるので、
        送ってよいと確かめた絵と同じ物から出た記録とは言えない
        """
        ...

    def app_settings(self) -> dict[str, object]:
        """アプリ自身の設定（好み・ショートカット・画面配置・版・ヘルプ）の写し

        AI は読むだけ（2026-10-14 利用者の決定） 変える口はこの窓口に置かない 置くと、
        ショートカットや更新の設定を AI が黙って変えられ、人が気付かないまま次の起動から
        動きが変わる 返すのは写しで、受け取った側が書き換えても元は変わらないこと
        """
        ...
