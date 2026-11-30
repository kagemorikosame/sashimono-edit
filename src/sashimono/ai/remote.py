"""外の AI（``--mcp`` の子）からの問いに答える、アプリの側の受け口（#559 #560）

名前付きパイプ（:mod:`sashimono.external.pipe`）で届いた 1 通を、契約
（:mod:`sashimono.ai.contract`）の名前で呼ぶ 操作を動かすのはブリッジ
（:class:`ExternalBridge` :class:`~sashimono.ai.bridge.EditorBridge` の外の AI 用）で、
アプリの中の AI と同じく編集画面のスレッドで順に動く ここで操作を直に呼ばない 呼ぶと
送る前の同意（#342）・許可の窓・画面のスレッドの順番を飛ばす

出すのは次の 2 つ（:func:`exposed` 一覧と名前での呼び出しの両方をこれで絞る）

- 作品を読むだけの 12 個（:data:`~sashimono.ai.operations.QUIET_READS` #504 の 1 段目）
  区分が読み取りでも、人と分け合う物（コピーの置き場・選択・再生位置・計画）を書き換える操作
  （``copy_clips``・``select_clips``・``seek`` など）と人に尋ねる操作は出さない（#562）
- 取り消せる編集（#560 :data:`EDITS`） 印（``writes`` が有り、``irreversible``・``asks``・
  ``asks_first`` が無い）だけでは決めず、1 つずつ確かめた名前を挙げる 印では取り消せる編集でも
  出さない物は :data:`HELD_BACK` に訳を書く 道具を足したら、どちらかに入れないと試験が落ちる

出さない操作は一覧に載せず、名前を知っていても知らない名前と同じ文で断る（:meth:`Registry.call`）

外からの編集は、アプリの画面に許可の窓を出し（設定「外の AI の変更を自動で承認する」が入なら
出さない）、許されたときだけ ``Command`` 経由で行う 取り消し 1 回で戻り、取り消しの名前の頭に
どの接続から来たか（外の AI の名乗り）を書く（:func:`history_label`）

結果の形はアプリの中の MCP と同じ物を使う（:func:`~sashimono.ai.server.result_content`）
受け口ごとに作ると、絵の渡し方や長すぎる結果の断り方が食い違う
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from sashimono import __version__
from sashimono.ai.bridge import WAIT_SLICE, Approval, EditorBridge, describe_call
from sashimono.ai.contract import (
    Continue,
    Invoke,
    Operation,
    OperationSpec,
    Registry,
    Status,
    read_only,
)
from sashimono.ai.host import EditorHost, ToolError
from sashimono.ai.operations import QUIET_READS, REGISTRY, Pending
from sashimono.ai.remote_clients import ClientBook, Refusal, clean_name
from sashimono.ai.send_log import SendLog
from sashimono.ai.server import result_content
from sashimono.core.commands.history import Author
from sashimono.core.model import Project
from sashimono.engine.package.plan import file_paths
from sashimono.external.limits import DEFAULT_WAIT_SECONDS, WAIT_CHOICES
from sashimono.external.pipe import (
    PipeError,
    PipeServer,
    connection_closed,
    reply_error,
    reply_ok,
    supported,
)

__all__ = [
    "ADDITIVE_EDITS",
    "DEFAULT_WAIT_SECONDS",
    "EDITS",
    "EXPOSED",
    "HELD_BACK",
    "IDEMPOTENT_EDITS",
    "PATH_ARGUMENTS",
    "SHELF_EDITS",
    "WAIT_CHOICES",
    "Caller",
    "EditOrder",
    "ExternalBridge",
    "RemoteAccess",
    "RemoteService",
    "exposed",
    "history_label",
    "label_prefix",
    "mcp_tool",
    "outside_reason",
    "tool_annotations",
    "undoable_edit",
]

#: アプリの名前 ``hello`` の答えに入れる（外の AI の記録で、どのアプリに繋がったかが分かる）
APP_NAME = "Sashimono Edit"

#: 外の AI に出す取り消せる編集（#560） どれも人の画面の操作と同じコマンドを積み、
#: 取り消し 1 回で戻る 編集の後に置いた物を選ぶ・開いたシーンを替えるのは画面の操作と同じで、
#: 本人が許した編集の一部として出す（読み取りの道具が黙って選択を変えるのとは違う）
EDITS = frozenset(
    {
        # 目印
        "add_markers",
        "update_marker",
        "delete_markers",
        # 素材（場所を受け取る物は :data:`PATH_ARGUMENTS` の範囲で確かめる）
        "import_media",
        "relink_media",
        "place_media",
        "remove_media",
        "set_media_defaults",
        "import_objects",
        "place_sound",
        # トラックとシーン
        "add_track",
        "set_track_state",
        "remove_track",
        "rename_track",
        "move_track",
        "set_track_height",
        "add_scene",
        "place_scene",
        "rename_scene",
        "remove_scene",
        # 作品の設定
        "set_resolution",
        "set_project_settings",
        "set_work_area",
        "switch_layer_mode",
        # クリップを置く・動かす・消す
        "add_text",
        "add_shape",
        "add_transition",
        "add_filter",
        "add_group_control",
        "add_custom_object",
        "split_clip",
        "trim_clip",
        "move_clip",
        "delete_clip",
        "group_clips",
        "move_clips",
        "delete_clips",
        "cut_range",
        "duplicate_clips",
        "freeze_frame",
        "align_clip",
        "use_standard_layout",
        "set_clip_property",
        "set_speed",
        "set_volume",
        # エフェクトと縁取りとキーフレーム
        "add_effect",
        "remove_effect",
        "move_effect",
        "set_effect_enabled",
        "add_stroke",
        "remove_stroke",
        "move_stroke",
        "set_stroke_enabled",
        "set_param",
        "add_keyframe",
        "remove_keyframe",
        "clear_keyframes",
        "emphasize",
        # 字幕（起こした後の直し）
        "split_subtitle",
        "merge_subtitles",
        "delete_subtitle",
        "retime_subtitles",
        "set_subtitle_text",
        "replace_subtitle_text",
        "clean_subtitles",
        "place_subtitles",
        "rename_speaker",
        "set_subtitle_speaker",
        # 棚（本人が保存したプリセット・エイリアス・テンプレート）
        "apply_preset",
        "place_alias",
        "place_template",
        "apply_template",
        # 詰める・音と色
        "jet_cut",
        "cut_fillers",
        "smooth_cuts",
        "duck_audio",
        "auto_color",
        "reduce_noise",
    }
)

#: 印では取り消せる編集だが、外へは出さない物と訳（#560）
HELD_BACK: dict[str, str] = {
    "undo": (
        "人の履歴を辿る 外の AI が足した編集だけでなく、本人やアプリの中の AI の編集まで戻す"
        " 取り消しは本人が画面の〔元に戻す〕で行う"
    ),
    "redo": "人の履歴を辿る（undo と同じ） 本人が画面の〔やり直す〕で行う",
    "cancel_export": "本人が始めた書き出しを止める 作品は変えず、取り消しでも戻らない",
    "cut_clips": "人と分け合うコピーの置き場を書き換える（copy_clips を出さないのと同じ #562）",
    "paste_clips": (
        "人と分け合うコピーの置き場から貼る 本人が別の用で写した物を外の AI が使う"
        "（写す copy_clips も出していない）"
    ),
    "transcribe": (
        "裏で起こし始め、字幕は呼び出しが終わった後に入る 許可した呼び出しの外で作品が変わり、"
        "取り消しの名前に出し所も付かない 起こすのに外の AI の時間切れより長くかかる"
    ),
    "separate_speakers": "裏で分け始め、話者は呼び出しの後に付く（transcribe と同じ）",
    "reframe": (
        "場面と顔の解析を待つ（Pending） 待つ間に外の AI が時間切れで諦め、諦めた後に作品が変わる"
    ),
    "normalize_loudness": "音の解析を待つ（reframe と同じ）",
}

#: 外からの編集で、ファイルの場所を受け取る引数 動かす前に範囲（:func:`outside_reason`）を見る
#: 動かしてから断ると、範囲の外のファイルを開いて中を読んだ後になる（無いかどうかも答えてしまう）
PATH_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "import_media": ("paths",),
    "relink_media": ("path",),
    "import_objects": ("path",),
}

#: 本人が保存した棚から置く編集 置いた物が指すファイルは本人が棚に入れた物で、外の AI が
#: 選んだ場所ではないので、作品が新しく指すファイルの範囲を見ない 見ると、作品のフォルダの
#: 外の素材を使うテンプレートが外からは置けなくなる
SHELF_EDITS = frozenset({"apply_preset", "place_alias", "place_template", "apply_template"})


def undoable_edit(operation: Operation) -> bool:
    """印の上で取り消せる編集か（作品を変え、取り消せない操作でも質問でも問いを挟む物でもない）

    動かす前に問う道具（``asks_first`` グループを解く #428）は外す 問いはアプリの中の会話の欄に
    しか出せず、「解いてよいか」の重さを許可の窓で代わりに伝えられない
    """
    return (
        operation.writes
        and not operation.irreversible
        and not operation.asks
        and operation.asks_first is None
    )


def exposed(operation: Operation) -> bool:
    """外の AI に出す操作か 一覧と名前での呼び出しの両方をこれで絞る

    名前だけで決めず印も合わせて見る 挙げた名前の操作を後から取り消せない操作に変えても、
    外へ黙って出ないように
    """
    if read_only(operation):
        return operation.name in QUIET_READS
    return undoable_edit(operation) and operation.name in EDITS


#: 外の AI に出す操作 片方だけで絞ると、一覧に無い操作を名前で呼べる
EXPOSED: Callable[[Operation], bool] = exposed


#: 作品に足すだけで、前からある物を書き換えも消しもしない編集（MCP の ``destructiveHint`` が偽）
#: #561 足した物は〔元に戻す〕で消える 道具の説明を 1 つずつ読んで決めた ほかの編集は、
#: 取り消せても前からある物を動かす・消す・置き換えるので、壊しうる印（真）を付ける
#: 縁取りの層を足す ``add_stroke`` は前からの縁を 1 つ目の層へ直すので入れない
ADDITIVE_EDITS = frozenset(
    {
        "add_markers",
        "import_media",
        "place_media",
        "place_sound",
        "place_scene",
        "place_alias",
        "add_track",
        "add_scene",
        "add_text",
        "add_shape",
        "add_transition",
        "add_filter",
        "add_group_control",
        "add_custom_object",
        "add_effect",
        "add_keyframe",
        "duplicate_clips",
    }
)

#: 同じ引数で 2 度呼んでも、作品が 1 度目の後と変わらない編集（MCP の ``idempotentHint`` #561）
#: 値を決める物だけ 今の値から上げ下げする物（``set_volume`` の ``gain_db``・``set_speed``）や、
#: 切り替える物（``switch_layer_mode``）は入れない 取り消しの段は呼ぶたびに 1 つ積む
IDEMPOTENT_EDITS = frozenset(
    {
        "update_marker",
        "set_track_state",
        "rename_track",
        "set_track_height",
        "rename_scene",
        "set_resolution",
        "set_project_settings",
        "set_work_area",
        "set_effect_enabled",
        "set_stroke_enabled",
        "set_subtitle_text",
        "set_subtitle_speaker",
        "rename_speaker",
    }
)


def tool_annotations(spec: OperationSpec) -> dict[str, bool]:
    """MCP の道具の印（``annotations``） 外の AI はこれを見て、自分の側で確かめるかを決める

    Codex は ``readOnlyHint`` が真でない道具を、Codex の側でも確かめる（``codex exec`` の既定では
    確かめられずに断る #560 で分かった） 読み取りに真を付け忘れると、作品を読むだけで止まる
    ``openWorldHint`` は偽 道具が触るのは起動中のアプリの作品だけで、ネットや外の物には触れない
    ``destructiveHint`` は読み取りでも偽を書く 書かないと既定は真で、真を見て読み取りでも
    確かめる外の AI がある（MCP の仕様は既定を真としている）
    """
    if not spec.writes:
        return {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        }
    return {
        "readOnlyHint": False,
        "destructiveHint": spec.name not in ADDITIVE_EDITS,
        "idempotentHint": spec.name in IDEMPOTENT_EDITS,
        "openWorldHint": False,
    }


def mcp_tool(spec: OperationSpec) -> dict[str, Any]:
    """MCP の ``tools/list`` の 1 本 スキーマは書き換えずに渡す（契約の約束）"""
    return {
        "name": spec.name,
        "description": spec.description,
        "inputSchema": spec.input_schema,
        "annotations": tool_annotations(spec),
    }


# --- 呼び出しの出し所 ---


@dataclass(frozen=True, slots=True)
class Caller:
    """外の AI の呼び出し 1 回の出し所"""

    #: 外の AI の名乗り（``clientInfo`` の名前） 無ければ空
    name: str = ""
    version: str = ""
    #: ``--mcp`` の子のプロセスの番号 同じ AI を 2 つ繋いだときの見分けに使う
    pid: int | None = None
    #: 相手が切れたら立つ（パイプの受け口が立てる） 立ったら待つのをやめ、編集しない
    gone: threading.Event = field(default_factory=threading.Event)
    #: 呼び出しを受けた時刻（``time.monotonic`` の値） 接続を許すかの窓（#561）で待った分も、
    #: 待つ長さの中に数える 窓ごとに数え直すと、合わせて外の AI の時間切れを越える
    started: float | None = None

    @classmethod
    def from_params(
        cls, params: object, gone: threading.Event | None, started: float | None = None
    ) -> Caller:
        client = params.get("client") if isinstance(params, dict) else None
        if not isinstance(client, dict):
            client = {}
        pid = client.get("pid")
        return cls(
            name=clean_name(client.get("name")),
            version=clean_name(client.get("version")),
            pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
            gone=gone if gone is not None else threading.Event(),
            started=started,
        )

    @property
    def short(self) -> str:
        """取り消しの名前に書く名乗り"""
        return self.name or "名乗り無し"

    @property
    def label(self) -> str:
        """窓に書く出し所 名乗りと版と、子のプロセスの番号"""
        parts = [self.short]
        if self.version:
            parts.append(self.version)
        if self.pid is not None:
            parts.append(f"プロセス {self.pid}")
        return " ".join(parts)


#: いま受けている外の呼び出しの出し所 :class:`RemoteService` が立て、ブリッジが読む
_CALLER: ContextVar[Caller | None] = ContextVar("external_caller", default=None)


def history_label(caller: Caller, steps: Iterable[str]) -> str:
    """外から行った編集の取り消しの名前 道具が付けた名前の頭に、どの接続から来たかを付ける

    「動き: 対象」の形は崩さない（取り消しと履歴の道具は「: 」の後を伏せて AI へ送る #342）
    段の中の小さな段の名前に付いた頭（:meth:`Document.labelled`）は外してから並べる
    """
    prefix = label_prefix(caller)
    named = [step.removeprefix(prefix) for step in steps if step]
    body = named[0] if len(named) == 1 else "・".join(named) or "編集"
    return prefix + body


def label_prefix(caller: Caller) -> str:
    """外から行った編集の取り消しの名前の頭"""
    return f"〔外の AI {caller.short}〕"


# --- 読んでよい場所 ---


def _readable_roots(host: EditorHost) -> list[Path]:
    """外の AI が渡した場所で使ってよいフォルダ 作品のフォルダと、AI に使わせる分類の登録フォルダ"""
    roots: list[Path] = []
    project_path = host.project_path
    if project_path is not None:
        roots.append(project_path.parent)
    roots.extend(Path(folder.path) for folder in host.material_library.ai_folders)
    resolved: list[Path] = []
    for root in roots:
        try:
            resolved.append(root.resolve())
        except OSError:
            continue
    return resolved


def _inside(path: Path, root: Path) -> bool:
    child = os.path.normcase(str(path))
    parent = os.path.normcase(str(root))
    if child == parent:
        return True
    return child.startswith(parent if parent.endswith(os.sep) else parent + os.sep)


def outside_reason(host: EditorHost, raw: object) -> str:
    """外の AI が渡した場所が、使ってよい範囲の外なら断りの文 範囲の中なら空

    範囲は作品のフォルダ（保存した作品の .sme の隣）と、エクスプローラーに登録したフォルダの
    うち AI に使わせる分類の物（#520） 外の AI が選べる場所をアプリが代わりに開くと、外の AI が
    自分では読めない（読ませないよう本人が絞った）ファイルを、アプリを通して読めてしまう
    リンクは辿った先で見る 途中の ``..`` も解いてから比べる ``:`` は代わりの流れ（ADS）を
    指せるので、ドライブの後ろにあれば断る
    """
    if not isinstance(raw, str) or not raw.strip():
        # 形の誤りは道具が直し方を書いて断る
        return ""
    text = raw.strip()
    refusal = (
        "外の AI からは、作品のフォルダとエクスプローラーに登録したフォルダ（AI に使わせる分類）"
        f"の外のファイルは使えません: {text} 本人に、そのフォルダへ置くか登録してもらってください"
    )
    if ":" in text[2:] or text.startswith(("\\\\?\\", "\\\\.\\")):
        return refusal
    path = Path(text)
    if not path.is_absolute():
        project_path = host.project_path
        if project_path is None:
            return refusal
        path = project_path.parent / path
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return refusal
    if any(_inside(resolved, root) for root in _readable_roots(host)):
        return ""
    return refusal


def _given_places(operation: Operation, arguments: dict[str, Any]) -> list[object]:
    places: list[object] = []
    for key in PATH_ARGUMENTS.get(operation.name, ()):
        value = arguments.get(key)
        if isinstance(value, list):
            places.extend(value)
        elif value is not None:
            places.append(value)
    return places


def _references(project: Project) -> set[str]:
    """作品が指すファイル（素材と、エフェクトが読む画像などの欄） 比べるための形"""
    found = {os.path.normcase(str(item.path)) for item in project.media}
    found.update(os.path.normcase(value) for value in file_paths(project))
    return found


# --- 順番 ---


class EditOrder:
    """アプリの中の AI と外の AI の編集の順番（#560）

    アプリの中の AI が指示に応えている間は、外の編集を始めずに待たせる（先に動いている方が
    終わるまで待つ #560 の決め） 断ると外の AI が何度も頼み直す 待ち切れなければ、外の AI の
    時間切れより前に断る 外の編集は 1 回が画面のスレッドの 1 件で終わり、許可の窓は本人の
    操作を止める（モーダル）ので、外の編集の途中にアプリの中の指示が割り込むことは無い
    窓を出している間に始まった指示は、動かす直前の確かめ（段が開いているか）で断る
    """

    def __init__(self) -> None:
        self._idle = threading.Event()
        self._idle.set()

    def set_inside_working(self, working: bool) -> None:
        """アプリの中の AI が指示に応えているかを当てる 画面のスレッドから呼ぶ"""
        if working:
            self._idle.clear()
        else:
            self._idle.set()

    @property
    def inside_working(self) -> bool:
        return not self._idle.is_set()

    def wait_idle(self, seconds: float) -> bool:
        """アプリの中の AI が応え終えるまで、長くて ``seconds`` 待つ 終えていれば真"""
        return self._idle.wait(max(0.0, seconds))


# --- 外の AI のブリッジ ---


@dataclass(frozen=True, slots=True)
class _Call:
    """外の呼び出し 1 回の、待つ締め切りと、受けた時の作品"""

    caller: Caller
    #: ``time.monotonic`` の値 許可・送ってよいか・アプリの中の AI を待つのは全部ここまで
    deadline: float
    seconds: float
    #: 受けた時の作品の差し替えの回数（:attr:`Document.generation`） 編集だけが持つ
    generation: int | None = None


_STATE: ContextVar[_Call | None] = ContextVar("external_call", default=None)

GONE_REFUSAL = "外の AI との接続が切れたので、編集していません"
REOPENED_REFUSAL = (
    "待つ間に別の作品が開かれた（か新しい作品を作った）ので、編集していません"
    " 今の作品を読み直してから頼み直してください"
)
INSIDE_STARTED_REFUSAL = (
    "アプリの中で別の編集（アプリの中の AI アシスタントの指示か、本人の操作）の途中だったので、"
    "編集していません 終わってから頼み直してください"
)


class ExternalBridge(EditorBridge):
    """外の AI の呼び出しを運ぶブリッジ アプリの中の AI のブリッジとは分ける（#559）

    アプリの中の AI と違う所（#560）

    - 確かめの窓（許可・送ってよいか）に出し所（外の AI の名乗り）と締め切りを渡す
    - 待つのは :attr:`wait_seconds` まで 外の AI の時間切れより前に断る 相手が切れたら
      すぐ断る 待つ長さは 1 回の呼び出しで 1 つ（送ってよいかと許可とアプリの中の AI を
      待つ分の合計） 窓ごとに伸ばすと、2 つの窓で外の AI の時間切れを越える
    - 「変更を自動で承認」はアプリの中の AI と別の値（:attr:`auto_approve` 設定
      「外の AI の変更を自動で承認する」） 「以降は確認しない」「この指示の間は許可」は無い
    - 編集は 1 つの段に包み、出し所を付けた名前で積む（:func:`history_label`） 動かす直前に、
      相手が切れていないか・別の作品を開いていないか・アプリの中の AI が段を開いていないか・
      渡された場所が範囲の中かを、画面のスレッドで確かめる
    """

    def __init__(
        self,
        host: EditorHost,
        *,
        send_log: SendLog | None = None,
        order: EditOrder | None = None,
    ) -> None:
        super().__init__(host, send_log=send_log)
        self.order = order if order is not None else EditOrder()
        #: 1 回の呼び出しで人の返事とアプリの中の AI を待つ長さ（秒 設定）
        self.wait_seconds: float = float(DEFAULT_WAIT_SECONDS)

    def invoke(self, operation: Operation, arguments: dict[str, Any]) -> object:
        caller = _CALLER.get() or Caller()
        seconds = self.wait_seconds
        start = caller.started if caller.started is not None else time.monotonic()
        state = _Call(caller, start + seconds, seconds)
        token = _STATE.set(state)
        try:
            if operation.writes:
                document = self._host.document
                generation = self.call(lambda: document.generation)
                assert isinstance(generation, int)
                state = _Call(caller, state.deadline, seconds, generation)
                _STATE.set(state)
                self._wait_inside(state)
            return super().invoke(operation, arguments)
        finally:
            _STATE.reset(token)

    def _wait_inside(self, state: _Call) -> None:
        """アプリの中の AI が応え終えるのを待つ 待ち切れなければ断る（作品は変えない）"""
        while not self.order.wait_idle(min(WAIT_SLICE, state.deadline - time.monotonic())):
            if state.caller.gone.is_set():
                raise ToolError(GONE_REFUSAL)
            if self._cancel.is_set():
                raise ToolError("中断されました")
            if time.monotonic() >= state.deadline:
                raise ToolError(
                    f"アプリの中の AI アシスタントが作業中です {_seconds(state.seconds)}待っても"
                    "終わらなかったので、編集していません 終わってから頼み直してください"
                )

    def _origin(self) -> tuple[str, float | None]:
        state = _STATE.get()
        if state is None:
            return "", None
        return state.caller.label, state.deadline

    def _await_answer(self, done: threading.Event, seconds: float, unanswered: str) -> str:
        state = _STATE.get()
        if state is None:
            return super()._await_answer(done, seconds, unanswered)
        while True:
            remaining = state.deadline - time.monotonic()
            if done.wait(min(WAIT_SLICE, max(0.0, remaining))):
                return ""
            if state.caller.gone.is_set():
                return "外の AI との接続が切れました"
            if self._cancel.is_set():
                return "中断されました"
            if remaining <= 0:
                return (
                    f"{_seconds(state.seconds)}待っても返事がありませんでした"
                    "（表示 → 設定… の「外の AI の頼みを待つ長さ」）"
                )

    def _approved(self, operation: Operation, arguments: dict[str, Any]) -> bool:
        """外からの編集の許可 自動で承認でなければ窓を出す 断った訳はそのまま外の AI へ返す"""
        if self.auto_approve:
            return True
        state = _STATE.get()
        caller = state.caller if state is not None else Caller()
        document = self._host.document
        name = self.call(lambda: document.project.name)
        approval = Approval(
            tool=operation.name,
            summary=f"作品: {name}\n{describe_call(operation, arguments)}",
            arguments=arguments,
            source=caller.label,
            deadline=state.deadline if state is not None else None,
        )
        if self._wait_for(approval):
            return True
        reason = approval.reason or "ユーザーが許可しませんでした"
        raise ToolError(f"{reason} 作品は変えていません")

    def _execute(
        self,
        operation: Operation,
        arguments: dict[str, Any],
        body: Callable[[], object] | None = None,
    ) -> object:
        state = _STATE.get()
        if operation.writes and body is None and state is not None:
            body = partial(self._edit, operation, arguments, state)
        return super()._execute(operation, arguments, body)

    def _edit(self, operation: Operation, arguments: dict[str, Any], state: _Call) -> object:
        """外からの編集の本体 画面のスレッドで、確かめてから 1 つの段に包んで動かす"""
        host = self._host
        document = host.document
        if state.caller.gone.is_set():
            raise ToolError(GONE_REFUSAL)
        if state.generation is not None and document.generation != state.generation:
            raise ToolError(REOPENED_REFUSAL)
        if document.in_checkpoint:
            # 待つ間にアプリの中の AI へ指示が送られたか、本人がドラッグなどで段を開いている
            # その段の中で動かすと、外の編集がその段の取り消しに混ざり、出し所の名前も付かない
            raise ToolError(INSIDE_STARTED_REFUSAL)
        for place in _given_places(operation, arguments):
            reason = outside_reason(host, place)
            if reason:
                raise ToolError(reason)
        start = document.project
        before = _references(start)
        # 段の中の小さな段にも出し所を付ける 道具の途中で画面が読む取り消しのメニューは、
        # 段の中の小さな段の名前を出すので、外の段の名前だけ替えても出し所が出ない
        # 印は外の AI（Author.EXTERNAL） アプリの中の AI の印だと、アプリの中の AI の取り消しが
        # 頼まれていない外の編集まで戻す 道具が編集画面の口で開く AI の段も同じ印にそろえる
        with (
            document.labelled(label_prefix(state.caller), by=Author.EXTERNAL),
            document.checkpoint(history_label(state.caller, ()), by=Author.EXTERNAL),
        ):
            try:
                result = operation.start(host, arguments)
                if isinstance(result, Continue | Pending):
                    # 続きを待つ道具は 1 つの段に包めない 出す物から外してあるので、ここへ
                    # 来たら作りの誤り 段ごと戻して断る
                    raise ToolError(f"{operation.name} は続きを待つ道具なので、外からは使えません")
                if operation.name not in SHELF_EDITS:
                    for place in sorted(_references(document.project) - before):
                        reason = outside_reason(host, place)
                        if reason:
                            raise ToolError(reason)
                document.rename_checkpoint(
                    history_label(state.caller, document.steps_in_checkpoint)
                )
            except BaseException:
                self._roll_back(start)
                raise
        return result

    def _roll_back(self, start: Project) -> None:
        """段の中で当てた物を、本人の〔元に戻す〕と同じ口で戻す

        段が断られると文書は始めの形へ戻るが、画面（タイムライン・メニューの名前）は文書の
        変わり目を自分では拾わない ホストの口で戻せば画面も今の形に合う
        """
        document = self._host.document
        while document.project is not start and document.steps_in_checkpoint:
            self._host.undo()


def _seconds(value: float) -> str:
    """待った長さの書き方（「45 秒」「3 分」）"""
    whole = round(value)
    if whole >= 60 and whole % 60 == 0:
        return f"{whole // 60} 分"
    return f"{whole} 秒"


# --- 受け口 ---


class RemoteService:
    """1 通の要求に答える パイプのスレッドから呼ばれる（編集画面のスレッドではない）"""

    def __init__(
        self,
        invoke: Invoke,
        *,
        clients: ClientBook,
        registry: Registry = REGISTRY,
        exposed: Callable[[Operation], bool] = EXPOSED,
    ) -> None:
        self._invoke = invoke
        #: 接続の札と許し（#561） 札の無い・許していない接続からは道具を呼ばせない
        self._clients = clients
        self._registry = registry
        self._exposed = exposed

    def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "hello":
            session = self._clients.hello(params.get("client"))
            if isinstance(session, Refusal):
                return reply_error(session.kind, session.message)
            return reply_ok({"app": APP_NAME, "version": __version__, "session": session.token})
        if method == "attach":
            # 接続の間ずっと答えない 子はこの 1 本が閉じたら、アプリの側から切られたと見る
            closed = self._clients.attach(params.get("session"), connection_closed())
            return reply_error(closed.kind, closed.message)
        if method == "tools/list":
            # 一覧は許す前でも返す 道具の名前と説明だけで、作品の中身は入らない 外の AI は
            # 起動の頭で一覧を読むので、ここで尋ねると起動の待ちが切れて繋がらない
            return reply_ok(
                {"tools": [mcp_tool(spec) for spec in self._registry.specs(self._exposed)]}
            )
        if method == "tools/call":
            return self._call(params)
        return reply_error("method", f"知らない問いです: {method}")

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            return reply_error("invalid", "道具の name を文字で送ってください")
        started = time.monotonic()
        gone = connection_closed()
        refusal = self._clients.admit(
            params.get("session"), gone, started + self._clients.wait_seconds
        )
        if refusal is not None:
            if refusal.kind == "session":
                # 子は名乗り直して 1 度だけ呼び直す
                return reply_error(refusal.kind, refusal.message)
            return reply_ok(
                {
                    "content": [{"type": "text", "text": refusal.message}],
                    "isError": True,
                    "status": str(Status.REFUSED),
                }
            )
        # 出し所（名乗りと、相手が切れた合図）を呼び出しの文脈に立てる ブリッジが窓と
        # 取り消しの名前に書き、切れたら待つのをやめる
        token = _CALLER.set(Caller.from_params(params, gone, started))
        try:
            reply = self._registry.call(
                name, params.get("arguments", {}), self._invoke, self._exposed
            )
        finally:
            _CALLER.reset(token)
        if reply.status is Status.UNKNOWN:
            return reply_error("unknown", reply.message)
        if not reply.ok:
            # 断りの文は直し方を書いてある AI がそれを読んで呼び直せるよう、道具の失敗として返す
            return reply_ok(
                {
                    "content": [{"type": "text", "text": reply.message}],
                    "isError": True,
                    "status": str(reply.status),
                }
            )
        content = result_content(reply.value)
        return reply_ok(
            {
                "content": content["content"],
                "isError": bool(content.get("is_error")),
                "status": str(reply.status),
            }
        )


class RemoteAccess:
    """設定「外の AI からの接続を受け付ける」の入切に合わせて、パイプを開け閉めする

    切のときはパイプを作らない（名前も見えない） 外の AI からは、アプリが起動していないのと
    同じに見える
    """

    def __init__(
        self,
        handle: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        name: str | None = None,
    ) -> None:
        self._handle = handle
        self._name = name
        self._server: PipeServer | None = None
        #: 設定で入れているか（開けたかどうかに依らない）
        self._wanted = False

    @property
    def listening(self) -> bool:
        server = self._server
        return server is not None and server.running

    def set_handle(self, handle: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """次に開くときから使う答え方 開いている間に受けた接続は、受けた時の物で答える"""
        self._handle = handle

    @property
    def waiting_to_open(self) -> bool:
        """入れたのに、前の接続が残っていて開けずにいる 画面が時々 :meth:`retry` を呼ぶ"""
        return self._wanted and not self.listening

    def retry(self) -> bool:
        """開けずにいた受け口をもう 1 度開いてみる 開けたら真"""
        return self._wanted and not self.set_enabled(True)

    def set_enabled(self, enabled: bool) -> str:
        """入切を当てる 開けなかったときは訳の文を返す（開けたか切ったなら空）

        開けなかったときも入れたことは覚え、:attr:`waiting_to_open` を立てる 前の接続が終われば
        :meth:`retry` で開ける 覚えないと、設定は入なのに受け口が無いまま残る
        """
        self._wanted = enabled
        if not enabled:
            self.close()
            return ""
        if self.listening:
            return ""
        if self._server is not None and self._server.stopping:
            # 前の受け口がまだ閉じ終えていない 開けたとは返さない（次に設定を当てたときにまた試す）
            return "前の受け口を閉じている途中です 少し待ってから設定を入れ直してください"
        if not supported():
            return "外の AI からの接続は、今は Windows だけで使えます"
        try:
            # 受け口は作り直さず使い回す 前に切った時の接続が残っていれば、それが終わるまで
            # 開かずに訳を返す（別の物にすると、残った接続を見分けられない）
            if self._server is None:
                self._server = PipeServer(self._handle, name=self._name)
            self._server.start(self._handle)
        except PipeError as exc:
            return str(exc)
        return ""

    def close(self) -> None:
        """受け付けをやめる 画面のスレッドから呼ぶので、答えを作っている接続は待たない"""
        if self._server is not None:
            self._server.stop()
