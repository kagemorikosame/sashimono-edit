"""外の AI（``--mcp`` の子）からの問いに答える、アプリの側の受け口（#559 #560）

名前付きパイプ（:mod:`sashimono.external.pipe`）で届いた 1 通を、契約
（:mod:`sashimono.ai.contract`）の名前で呼ぶ 操作を動かすのはブリッジ
（:class:`ExternalBridge` :class:`~sashimono.ai.bridge.EditorBridge` の外の AI 用）で、
アプリの中の AI と同じく編集画面のスレッドで順に動く ここで操作を直に呼ばない 呼ぶと
送る前の同意（#342）・許可の窓・画面のスレッドの順番を飛ばす

出すのは次の 2 つ（:func:`exposed` 一覧と名前での呼び出しの両方をこれで絞る）

- 作品を読むだけの 13 個（:data:`~sashimono.ai.operations.QUIET_READS` #504 の 1 段目と
  メモの一覧 #691）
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
import unicodedata
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import Any, cast

from sashimono import __version__
from sashimono.ai.bridge import WAIT_SLICE, Approval, EditorBridge, describe_call
from sashimono.ai.contract import (
    Continue,
    Invoke,
    Operation,
    OperationSpec,
    Registry,
    Reply,
    Status,
    read_only,
)
from sashimono.ai.host import EditorHost, ToolError, reason_of
from sashimono.ai.operations import QUIET_READS, REGISTRY, Pending
from sashimono.ai.remote_clients import ClientBook, Refusal, clean_name
from sashimono.ai.send_log import SendLog
from sashimono.ai.server import result_content
from sashimono.core.commands import Command, InScene, SetSource
from sashimono.core.commands.history import Author
from sashimono.core.i18n import Filled, fill_later, tr_later
from sashimono.core.model import ClipId, GeneratedSource, Project, SceneId, Timeline
from sashimono.core.model_scope import ModelScope, inside
from sashimono.effects.sources import MODEL_KIND
from sashimono.engine.package.plan import file_paths
from sashimono.engine.shapes3d import model_dependencies
from sashimono.external.limits import DEFAULT_WAIT_SECONDS, WAIT_CHOICES
from sashimono.external.pipe import (
    UNSUPPORTED_MESSAGE,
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
    "checked_place",
    "exposed",
    "history_label",
    "label_prefix",
    "mcp_tool",
    "outside_reason",
    "tool_annotations",
    "undoable_edit",
    "visible_text",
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
        # タイムラインのメモ（#691）
        "add_notes",
        "update_note",
        "delete_notes",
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
        "add_camera_control",
        "add_random_props",
        "add_model_file",
        "add_scenery",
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
    # モデルファイルは描くときに中身を読む 範囲の外のファイルを外の AI が指せないようにする
    "add_model_file": ("file",),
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
#: 縁取りの層を足す ``add_stroke`` は前からの縁を 1 つ目の層へ直すので入れない ``add_keyframe`` も
#: 同じフレームの点を打ち直すと前の点（と曲線）を置き換えるので入れない
#: （PR #568 の CodeRabbit の指摘）
ADDITIVE_EDITS = frozenset(
    {
        "add_markers",
        "add_notes",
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
        "add_camera_control",
        "add_random_props",
        "add_model_file",
        "add_scenery",
        "add_custom_object",
        "add_effect",
        "duplicate_clips",
    }
)

#: 同じ引数で 2 度呼んでも、作品が 1 度目の後と変わらない編集（MCP の ``idempotentHint`` #561）
#: 値を決める物だけ 今の値から上げ下げする物（``set_volume`` の ``gain_db``・``set_speed``）や、
#: 切り替える物（``switch_layer_mode``）は入れない 取り消しの段は呼ぶたびに 1 つ積む
IDEMPOTENT_EDITS = frozenset(
    {
        "update_marker",
        "update_note",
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


def visible_text(text: str) -> str:
    """窓に出す文字の、改行と制御の文字（向きを変える文字も）を ``\\n`` ``\\u202e`` の形にする

    外の AI が書いた値をそのまま窓へ出すと、改行で偽の行を足したり、向きを変える文字で
    見た目の並びを入れ替えたりして、許すかの判断を誤らせられる 消さずに見える形にするのは、
    値に何が入っていたかを本人が読めるようにするため
    """
    out: list[str] = []
    for character in text:
        category = unicodedata.category(character)
        # 行と段落の区切り（U+2028 U+2029）も、Qt は改行として出す 先頭が C の分類だけを
        # 逃がすと、これで偽の行を作れる（PR #566 の CodeRabbit の指摘）
        if category[0] != "C" and category not in ("Zl", "Zp"):
            out.append(character)
        elif character == "\n":
            out.append("\\n")
        elif character == "\t":
            out.append("\\t")
        elif character == "\r":
            out.append("\\r")
        else:
            out.append(f"\\u{ord(character):04x}")
    return "".join(out)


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


def call_as(
    caller: Caller,
    name: str,
    arguments: object,
    invoke: Invoke,
    *,
    registry: Registry = REGISTRY,
    exposed: Callable[[Operation], bool] = EXPOSED,
) -> Reply:
    """外の受け口からの 1 回の呼び出しを、出し所を立てて契約どおりに呼ぶ

    名前付きパイプ（:class:`RemoteService`）と HTTP の API（#507 :mod:`sashimono.http_api`）が
    同じ道を通る 出し所を立てずに呼ぶと、ブリッジは名乗りと締め切りと切れた合図を読めず、
    許可の窓に出し所が出ないまま、相手が諦めた後も待ち続ける
    """
    token = _CALLER.set(caller)
    try:
        return registry.call(name, arguments, invoke, exposed)
    finally:
        _CALLER.reset(token)


def history_label(caller: Caller, steps: Iterable[str]) -> str:
    """外から行った編集の取り消しの名前 道具が付けた名前の頭に、どの接続から来たかを付ける

    「動き: 対象」の形は崩さない（取り消しと履歴の道具は「: 」の後を伏せて AI へ送る #342）
    段の中の小さな段の名前に付いた頭（:meth:`Document.labelled`）は外してから並べる
    """
    prefix = label_prefix(caller)
    named = [_without_head(step, prefix) for step in steps if step]
    body = _joined(named) if named else tr_later("編集")
    # 名前は日本語のまま持ち、出す所で頭と名前の両方を訳す（#583） 文字でつなぐと形が落ちる
    return fill_later("{head}{label}", head=prefix, label=body)


def label_prefix(caller: Caller) -> str:
    """外から行った編集の取り消しの名前の頭 名乗りは本人や外の AI が付けた名前なので訳さない

    名乗りの無い接続はアプリが付けた「名乗り無し」なので、頭ごと訳す 名乗りと同じく
    {name} で埋めると、英語の画面で頭だけ英語になり、名乗りの所に日本語が残る（PR #614 のレビュー）
    """
    if not caller.name:
        return tr_later("〔外の AI 名乗り無し〕")
    return fill_later("〔外の AI {name}〕", name=caller.name)


def _without_head(step: str, prefix: str) -> str:
    """小さな段の名前から :meth:`Document.labelled` の付けた頭を外す 訳せる形は保つ"""
    if (
        isinstance(step, Filled)
        and step.template == "{head}{label}"
        and step.values.get("head") == prefix
    ):
        inner = step.values.get("label")
        if isinstance(inner, str):
            return inner
    return step.removeprefix(prefix)


def _joined(names: list[str]) -> str:
    """名前を「・」でつなぐ 1 つずつ訳せるよう、文字ではなく入れ子の形でつなぐ"""
    body = names[-1]
    for name in reversed(names[:-1]):
        body = fill_later("{label}・{more}", label=name, more=body)
    return body


# --- 読んでよい場所 ---


def _scope(host: EditorHost) -> ModelScope:
    """外の AI に使わせてよい場所（作品のフォルダと、素材ライブラリの登録とその分類）

    描く側も同じ値（画面が :func:`~sashimono.core.model_scope.set_scope_source` で渡す）で
    外の AI が置いたモデルの MTL と絵を決めるので、決まりは :class:`ModelScope` 1 つにまとめる
    """
    library = host.material_library
    return ModelScope.of(
        host.project_path,
        ((folder.path, folder.category) for folder in library.folders),
        library.ai_categories,
    )


def _readable(host: EditorHost, resolved: Path) -> bool:
    """解いた場所を外の AI が使ってよいか 作品のフォルダの中か、AI に使わせる分類の登録フォルダの中

    登録フォルダは入れ子にできるので、いちばん深い登録の分類で決める（:class:`ModelScope`）
    """
    return _scope(host).allows(resolved)


_inside = inside


def outside_reason(host: EditorHost, raw: object) -> str:
    """外の AI が渡した場所が、使ってよい範囲の外なら断りの文 範囲の中なら空

    範囲は作品のフォルダ（保存した作品の .sme の隣）と、エクスプローラーに登録したフォルダの
    うち AI に使わせる分類の物（#520） 外の AI が選べる場所をアプリが代わりに開くと、外の AI が
    自分では読めない（読ませないよう本人が絞った）ファイルを、アプリを通して読めてしまう
    リンクは辿った先で見る 途中の ``..`` も解いてから比べる ``:`` は代わりの流れ（ADS）を
    指せるので、ドライブの後ろにあれば断る
    相対の場所は断る 道具は渡された文字をアプリのカレントディレクトリから開くので、作品の
    フォルダから解いて確かめても、開くのは別のファイルになりうる（PR #566 の Codex の指摘）
    """
    if not isinstance(raw, str) or not raw.strip():
        # 形の誤りは道具が直し方を書いて断る
        return ""
    try:
        checked_place(host, raw)
    except ToolError as exc:
        return str(exc)
    return ""


def checked_place(host: EditorHost, raw: str) -> Path:
    """外の AI が渡した場所を確かめ、解いた絶対の場所を返す 範囲の外なら :class:`ToolError`

    道具へは返した場所を渡す 渡された文字のまま開かせると、確かめた後にリンクを差し替えられた
    ときや、場所の書き方の解き方が道具と違うときに、確かめた物と別のファイルを開く
    """
    text = raw.strip()
    refusal = ToolError(
        "外の AI からは、作品のフォルダとエクスプローラーに登録したフォルダ（AI に使わせる分類）"
        f"の外のファイルは使えません: {text} 本人に、そのフォルダへ置くか登録してもらってください"
    )
    if ":" in text[2:] or text.startswith(("\\\\?\\", "\\\\.\\")):
        raise refusal
    path = Path(text)
    if not path.is_absolute():
        raise ToolError(
            fill_later(
                "外の AI からは、ファイルの場所をドライブから書いた絶対の場所で渡してくだ"
                "さい: {text}",
                text=text,
            )
        )
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        raise refusal from None
    if _readable(host, resolved):
        return resolved
    raise refusal


def _pinned_arguments(
    host: EditorHost, operation: Operation, arguments: dict[str, Any]
) -> dict[str, Any]:
    """場所を受け取る引数を確かめ、解いた絶対の場所に置き換えた引数を返す 外なら断る

    文字でない値（形の誤り）はそのまま渡し、道具に直し方を書いて断らせる
    """
    pinned = dict(arguments)
    if operation.name == "relink_media":
        # 外からは、残りの見つからない素材を自動で探して付け替えない（search_others を偽にする）
        # 探す候補は付け替え先のフォルダから作った場所で、道具は開く口（probe）を通さずに直に開く
        # 範囲の外の候補も開く前に止められない（PR #566 の Codex の指摘） 残りは 1 つずつ
        # 場所を渡してもらえば、それぞれ範囲で確かめて付け替えられる
        pinned["search_others"] = False
    for key in PATH_ARGUMENTS.get(operation.name, ()):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            pinned[key] = str(checked_place(host, value))
        elif isinstance(value, list):
            pinned[key] = [
                str(checked_place(host, item)) if isinstance(item, str) and item.strip() else item
                for item in value
            ]
    return pinned


class _OutsidePlace(Exception):  # noqa: N818  断りの文を運ぶだけ ToolError にすると道具に握られる
    """外の編集の道具が、範囲の外のファイルを開こうとした

    :class:`ToolError` を受け継がない 道具には開けない素材を飛ばして続ける物
    （``_probe_quietly``）があり、ToolError だと握られて、範囲の外の場所を何度でも試せる
    """


class _GuardedHost:
    """外の編集の道具に渡すホスト 素材を開く口（``probe``）だけ、開く前に範囲を見る

    ほかは元のホストへそのまま渡す（:class:`EditorHost` は Protocol で、型で見分ける所は無い）
    中に別のファイルの場所を持つ物（AviUtl の ``.exo``）は、道具が中の場所を自分の順で解いて
    開くので、引数の確かめだけでは、開く物を前もって全部は見られない（PR #566 の Codex の指摘）
    """

    def __init__(self, host: EditorHost) -> None:
        self._host = host
        #: 外の AI が置いた・変えたモデルの、範囲の外なので開かなかった MTL と絵（解いた場所）
        #: 呼び出しの結果に添えて返す（#654 の CodeRabbit の講評）
        self.withheld: list[Path] = []

    def probe(self, path: Path) -> object:
        try:
            # 開くのはこの場所そのもの 相対なら作業中のフォルダから開くので、そこから解いて見る
            resolved = checked_place(self._host, str(Path(path).absolute()))
        except ToolError as exc:
            raise _OutsidePlace(str(exc)) from None
        # 確かめて解いた場所を開く 渡された書き方のまま開くと、確かめた後にリンクを差し替え
        # られたとき、確かめた物と別のファイルを開く（PR #566 の CodeRabbit の指摘）
        return self._host.probe(resolved)

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """当てる前に、試しに当てた作品が新しく指すファイルを範囲で見る 外なら当てない

        当ててから見るのでは遅い 編集画面は当てた所で作品をプレビューの先読みへ渡し、先読みが
        エフェクトの画像の欄（画像合成の ``image_file`` など）を読み始める 後で戻しても、始まった
        読み取りは止められない（PR #566 の Codex の指摘） 道具が作る命令は作品を写して返すだけで
        何も読まないので、試しに当てても何も開かない
        試しに当てられない（命令が弾く）ときは見ずに渡す 本当に当てる所が同じ訳で断る
        """
        project = self._host.document.project
        before = _references(project)
        scene = self._host.active_scene
        tried = _tried(project, commands, scene)
        if tried is not None:
            # 新しく指すファイル（モデルの OBJ も）は、何かを開く前に範囲で見る 先にモデルの中を
            # 調べると、断る編集でも範囲の外の OBJ を読んでしまう（#654 の CodeRabbit の講評）
            for place in sorted(_references(tried) - before):
                reason = outside_reason(self._host, place)
                if reason:
                    raise _OutsidePlace(reason)
            marking = _marking(project, tried, scene)
            if marking:
                # 外の AI が置いた・ファイルを変えたモデルには印を付け、描く時も OBJ と MTL と絵を
                # 外の AI に使わせてよい場所の中の物だけ読ませる 描く時に読むので、ここで範囲を
                # 見るだけでは、後から OBJ を書き換えて範囲の外を指させられる（#654 の CodeRabbit の
                # 講評） 当てる前に足すので、先読みが範囲の外を読み始めることも無い
                commands = [*commands, *marking]
                scope = _scope(self._host)
                for command in marking:
                    inner = command.command if isinstance(command, InScene) else command
                    assert isinstance(inner, SetSource)
                    file = inner.source.params.get("file") if inner.source else None
                    if isinstance(file, str) and file:
                        # 描く時と同じ決まり（:func:`authorize_model_file`）で、描く時に開かない物
                        self.withheld.extend(model_dependencies(Path(file), scope))
        self._host.apply_commands(commands, label)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


def _tried(project: Project, commands: list[Command], scene: SceneId | None) -> Project | None:
    """命令を試しに当てた作品 命令が弾けば ``None``

    道具が作る命令は作品を写して返すだけで何も読まない
    """
    try:
        for command in commands:
            # 編集画面と同じく、開いているシーンの中で当てる（包まないと別の所へ当たる）
            if scene is not None and not isinstance(command, InScene):
                command = InScene(scene, command)
            project = command.apply(project)
    except (ValueError, KeyError):
        return None
    return project


def _models(project: Project) -> dict[tuple[SceneId | None, ClipId], GeneratedSource]:
    """作品のモデルファイルのクリップ（本編と場面のすべて）と、その生成物

    鍵は（置いた場面 本編は ``None``, クリップ）の組 クリップの番号だけで集めると、本編と場面に
    同じ番号のクリップがある作品で片方がもう片方を上書きし、見張りが片方の印を付け損ねる
    （#654 の CodeRabbit）
    """
    found: dict[tuple[SceneId | None, ClipId], GeneratedSource] = {}
    timelines: list[tuple[SceneId | None, Timeline]] = [(None, project.timeline)]
    timelines.extend((scene.id, scene.timeline) for scene in project.scenes)
    for owner, timeline in timelines:
        for track in timeline.tracks:
            for clip in track.clips:
                if clip.source is not None and clip.source.kind == MODEL_KIND:
                    found[(owner, clip.id)] = clip.source
    return found


def _model_lists(
    project: Project,
) -> dict[tuple[SceneId | None, ClipId], list[GeneratedSource]]:
    """:func:`_models` と同じ鍵で、同じ番号のモデルのクリップをすべて並べた物"""
    found: dict[tuple[SceneId | None, ClipId], list[GeneratedSource]] = {}
    timelines: list[tuple[SceneId | None, Timeline]] = [(None, project.timeline)]
    timelines.extend((scene.id, scene.timeline) for scene in project.scenes)
    for owner, timeline in timelines:
        for track in timeline.tracks:
            for clip in track.clips:
                if clip.source is not None and clip.source.kind == MODEL_KIND:
                    found.setdefault((owner, clip.id), []).append(clip.source)
    return found


def _refuse_twins(before: Project, after: Project) -> None:
    """同じタイムラインに同じ番号のモデルのクリップがあり、外の編集でその中身が変わったら断る

    番号で当てる命令（:class:`SetSource`）は見つけた最初の 1 本だけを変える 同じ番号が 2 本
    あると、印を付けるのはどちらか 1 本で、もう 1 本の外の AI が置いたモデルが印の無いまま
    残る（#654 の CodeRabbit） 正しい作品では番号は重ならないので、壊れた作品の時だけ断る
    """
    earlier = _model_lists(before)
    for key, sources in _model_lists(after).items():
        if len(sources) > 1 and sources != earlier.get(key):
            raise _OutsidePlace(
                tr_later("番号の重なるモデルファイルがある作品は、外の AI から変えられません")
            )


def _marking(before: Project, after: Project, scene: SceneId | None) -> list[Command]:
    """外の編集で新しく置いた・ファイルを変えた・印を外したモデルへ、外の AI が置いた印を付ける命令

    場面の中の物はその場面で当てる 開いている場面の外の本編の物は断る（開いている場面の中で
    当てると本編へ届かない）
    """
    _refuse_twins(before, after)
    earlier = _models(before)
    commands: list[Command] = []
    for (owner, clip_id), source in _models(after).items():
        if source.params.get("outside_ai") is True:
            continue
        old = earlier.get((owner, clip_id))
        if (
            old is not None
            and old.params.get("file") == source.params.get("file")
            and old.params.get("outside_ai") is not True
        ):
            # 外の編集の前から印の無い物（本人が置いた物）はそのまま
            continue
        command = SetSource(clip_id, source.with_param("outside_ai", True))
        if owner is not None:
            commands.append(InScene(owner, command))
        elif scene is None:
            commands.append(command)
        else:
            raise _OutsidePlace(
                tr_later("外の AI からは、開いていない本編のモデルファイルは変えられません")
            )
    return commands


def _check_inner_places(host: EditorHost, operation: Operation, arguments: dict[str, Any]) -> None:
    """中に別のファイルの場所を持つ物を読ませる道具で、中の場所を読む前に確かめる 外なら断る

    今は AviUtl のオブジェクト（``import_objects``） 書かれた素材の場所のうち、ドライブから書いた
    物と、オブジェクトのフォルダから解いた物を範囲で見る 開く前の確かめで止めるので、範囲の外の
    素材は在るかも調べない 解き方の残り（作業中のフォルダや名前だけで探す所）は、開く口
    （:class:`_GuardedHost`）が開く直前に見る
    テンプレート（``.ymmt``）は外へ場所を受け取る道具が無い（棚から id で選ぶ）ので、ここへは来ない
    """
    if operation.name != "import_objects":
        return
    raw = arguments.get("path")
    if not isinstance(raw, str):
        return
    from sashimono.compat.aviutl.exo import ExoParseError
    from sashimono.compat.looks import aviutl_file_media

    source = Path(raw)
    try:
        # .aup2 は場所の変数を解いた後の場所を見る 解く前の %Figure% のままでは範囲を見られない
        written_places = aviutl_file_media(source)
    except (ExoParseError, OSError, ValueError):
        # 読めない物は道具が直し方を書いて断る
        return
    for written in written_places:
        parts = PureWindowsPath(written)
        place = (
            str(Path(written))
            if parts.drive or parts.root
            else str(source.parent.joinpath(*parts.parts))
        )
        try:
            checked_place(host, place)
        except ToolError:
            raise ToolError(
                fill_later(
                    "オブジェクトのファイルが、作品のフォルダとエクスプローラーに登録した"
                    "フォルダの外の素材を指しているので、読み込みません: {written}",
                    written=written,
                )
            ) from None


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
    #: アプリの中の AI を待ち終えた時の作品と取り消しの履歴 許可と送ってよいかを待つ間に、
    #: 別の編集（自動で承認にした別の外の頼みなど）が作品を変えたら、許した時と違う作品を
    #: 編集することになるので断る 差し替えの回数は段を積んでも変わらない（PR #566 の CodeRabbit）
    basis: tuple[object, tuple[str, ...], object] | None = None


_STATE: ContextVar[_Call | None] = ContextVar("external_call", default=None)

GONE_REFUSAL = tr_later("外の AI との接続が切れたので、編集していません")
REOPENED_REFUSAL = tr_later(
    "待つ間に別の作品が開かれた（か新しい作品を作った）ので、編集していません"
    " 今の作品を読み直してから頼み直してください"
)
CHANGED_REFUSAL = tr_later(
    "待つ間に作品が変わった（別の編集か取り消しが入った）ので、編集していません"
    " 今の作品を読み直してから頼み直してください"
)
SCENE_CHANGED_REFUSAL = tr_later(
    "待つ間に開いているシーンが切り替わったので、編集していません"
    " 今開いているシーンを読み直してから頼み直してください"
)
INSIDE_STARTED_REFUSAL = tr_later(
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
                # 待ち終えた所の作品と履歴を覚える アプリの中の AI を待つ前に覚えると、待った
                # 結果（その AI の編集）で必ず断ることになる
                # 開いているシーンも覚える 待つ間に切り替わると、許した所と別のシーンへ入る
                basis = self.call(
                    lambda: (document.project, document.history_labels, self._host.active_scene)
                )
                assert isinstance(basis, tuple)
                state = replace(state, basis=basis)
                _STATE.set(state)
            return super().invoke(operation, arguments)
        finally:
            _STATE.reset(token)

    def _wait_inside(self, state: _Call) -> None:
        """アプリの中の AI が応え終えるのを待つ 待ち切れなければ断る（作品は変えない）

        締め切りは手が空いたかより先に見て、空いた後にももう 1 度見る 締め切りの後に空いた
        頼みを通すと、自動で承認のときは窓も出ずに、外の AI が諦めた後に作品が変わる
        （PR #566 の CodeRabbit の指摘）
        """
        while True:
            if state.caller.gone.is_set():
                raise ToolError(GONE_REFUSAL)
            if self._cancel.is_set():
                raise ToolError(tr_later("中断されました"))
            remaining = state.deadline - time.monotonic()
            if remaining <= 0:
                raise ToolError(
                    fill_later(
                        "アプリの中の AI アシスタントが作業中です "
                        "{seconds}待っても終わらなかったので、編集していません "
                        "終わってから頼み直してください",
                        seconds=_seconds(state.seconds),
                    )
                )
            if self.order.wait_idle(min(WAIT_SLICE, remaining)) and (
                time.monotonic() < state.deadline
            ):
                return

    def _origin(self) -> tuple[str, float | None]:
        state = _STATE.get()
        if state is None:
            return "", None
        return state.caller.label, state.deadline

    def _gone(self) -> threading.Event | None:
        state = _STATE.get()
        return state.caller.gone if state is not None else None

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
        # 窓に出す値は改行と制御の文字を見える形にする 外の AI が値に改行を入れると、本物の
        # 引数の前後に偽の行（「作品: 別の作品」など）を作り、本人の判断を誤らせる（PR #566）
        shown = {
            key: visible_text(value) if isinstance(value, str) else value
            for key, value in arguments.items()
        }
        approval = Approval(
            tool=operation.name,
            summary=f"作品: {visible_text(str(name))}\n{describe_call(operation, shown)}",
            arguments=arguments,
            source=caller.label,
            deadline=state.deadline if state is not None else None,
            gone=caller.gone,
        )
        if self._wait_for(approval):
            return True
        reason = approval.reason or "ユーザーが許可しませんでした"
        raise ToolError(fill_later("{reason} 作品は変えていません", reason=reason))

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
        basis = state.basis
        if basis is not None and (
            document.project is not basis[0] or document.history_labels != basis[1]
        ):
            raise ToolError(CHANGED_REFUSAL)
        if basis is not None and host.active_scene != basis[2]:
            # 許した時と別のシーンが開いている そのまま動かすと、許した所と別のシーンへ入る
            # （PR #566 の CodeRabbit の指摘）
            raise ToolError(SCENE_CHANGED_REFUSAL)
        if document.in_checkpoint:
            # 待つ間にアプリの中の AI へ指示が送られたか、本人がドラッグなどで段を開いている
            # その段の中で動かすと、外の編集がその段の取り消しに混ざり、出し所の名前も付かない
            raise ToolError(INSIDE_STARTED_REFUSAL)
        # 確かめた場所を、そのまま道具へ渡す（文字のまま渡すと、道具は別の基準で開く）
        arguments = _pinned_arguments(host, operation, arguments)
        # 中に別のファイルの場所を持つ物（AviUtl のオブジェクト）は、中の場所も読む前に確かめる
        _check_inner_places(host, operation, arguments)
        # 道具が素材を開く口（probe）も範囲で見張る 中の場所の書き方を道具が解く順は確かめと
        # 違いうるので、開く直前に開く場所そのもので見る 棚から置く物は見ない（本人が入れた物）
        tool_host = host if operation.name in SHELF_EDITS else _GuardedHost(host)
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
                try:
                    # 場所の確かめの間に切れていれば、編集を始めずに断る（段ごと戻す）
                    if state.caller.gone.is_set():
                        raise ToolError(GONE_REFUSAL)
                    result = operation.start(cast(EditorHost, tool_host), arguments)
                    if isinstance(tool_host, _GuardedHost) and tool_host.withheld:
                        # 範囲の外なので開かなかったモデルの MTL と絵を、外の AI へ記録として返す
                        # 黙って灰色や白で描くと、材質が付かない訳が分からない
                        unread = [str(place) for place in dict.fromkeys(tool_host.withheld)]
                        if isinstance(result, dict):
                            result = {**result, "unread_model_files": unread}
                except _OutsidePlace as exc:
                    # 開く前に止めた 段ごと戻して断る（素材を 1 つ落として続けると、外の AI は
                    # 範囲の外の場所を何度でも試せる）
                    raise ToolError(reason_of(exc)) from None
                if isinstance(result, Continue | Pending):
                    # 続きを待つ道具は 1 つの段に包めない 出す物から外してあるので、ここへ
                    # 来たら作りの誤り 段ごと戻して断る
                    raise ToolError(
                        fill_later(
                            "{name} は続きを待つ道具なので、外からは使えません", name=operation.name
                        )
                    )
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
        戻した手は捨てる（:meth:`Document.discarding`） やり直しに積むと、本人が Ctrl+Y を
        押すだけで断った編集が確かめを通らずに戻り、メニューもその名前を出す
        """
        document = self._host.document
        with document.discarding():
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
        # 相手が切れた合図 パイプが無い（試験が直に呼ぶ）ときも作る 接続を切った（許しを取り消した・
        # 設定を切った）ときは帳面もこれを立て、待っている編集を止める（PR #568 の指摘）
        gone = connection_closed() or threading.Event()
        session = params.get("session")
        refusal = self._clients.admit(session, gone, started + self._clients.wait_seconds)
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
        reply = call_as(
            Caller.from_params(params, gone, started),
            name,
            params.get("arguments", {}),
            self._invoke,
            registry=self._registry,
            exposed=self._exposed,
        )
        if gone.is_set() and reply.ok:
            # 読み終えた後に接続を切られた（許しを取り消した・設定を切った） 切った接続へ作品の
            # 中身を返さない 編集はブリッジが動かす前に同じ合図で断っている
            return reply_ok(
                {
                    "content": [{"type": "text", "text": CUT_REFUSAL}],
                    "isError": True,
                    "status": str(Status.REFUSED),
                }
            )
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


CUT_REFUSAL = (
    "Sashimono Edit がこの接続を切りました（許しを取り消したか、設定を切りました） 結果は返しません"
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
            return UNSUPPORTED_MESSAGE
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
