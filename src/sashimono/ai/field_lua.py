"""AI の道具が作品の欄の Lua（``lua_script``）の本文を置くのを断る（#594）

欄の Lua は合成した画面の画素を読めるコードで、作品と同じく描くたびに走る AI に作品の
編集を許しただけで、取り込んだファイルも無いまま AI が本文を書いて置けると、映像を AI へ送るのを
許していない人の所でも、別の素材の画素を使う処理を作品に入れられる

断るのは、道具の 1 回の編集で、作品の中に無かった本文が現れたとき 置き方（``add_effect``・
``set_param``・プリセット・貼り付け・読み込み）を道具ごとに見分けず、当てる前の作品と試しに
当てた作品の本文を比べて根で閉じる 空の本文は何も走らせないので比べない
人が置いた本文でも、欄の Lua が新しく走る所が増える編集（別のクリップ・トラックへ写す・貼る、
切ってあった物を入れる、無効のクリップを有効にする、映らないトラックを映す）は断る 同じ本文を
別の素材の上で走らせれば、新しい本文と同じく別の画素を読める 走る所は描く側と同じ判定で数える
同じクリップのまま動かす・長さを変える・割る・切るのは、走る相手が変わらないので通す
（線の引き方は :func:`new_runs`） 本文を置くのは人が設定パネルで行う

AI に Lua を書かせたい人もいるので、許すかは受け口ごとに切り替えられる
（:attr:`EditorHost.allows_field_lua`） 画面の AI と外の AI（MCP・HTTP）は本人の設定
（既定は許さない）、CLI は打った人が付ける ``--allow-field-lua`` 許したときも、置いた・
書き換えた本文は日時と一緒に設定の置き場の :data:`FIELD_LUA_RECORD_FILE` に残す
後で作品の欄の Lua を誰が書いたかを確かめられるように
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from sashimono.ai.host import EditorHost, ToolError
from sashimono.core.commands import Command, InScene, noting_pieces
from sashimono.core.i18n import tr_later
from sashimono.core.io.atomic import held_for_update, write_atomic
from sashimono.core.model import ClipId, Effect, Project, SceneId, Timeline
from sashimono.core.projection import MAX_SCENE_DEPTH
from sashimono.core.userdirs import config_root
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE

__all__ = [
    "FIELD_LUA_RECORD_FILE",
    "REFUSED_BY_PREFERENCE",
    "REFUSED_WITHOUT_FLAG",
    "FieldLuaGuard",
    "field_lua_records",
    "field_lua_sources",
    "guarded",
    "record_field_lua",
]

#: 画面の AI と外の AI へ返す断り 許し方は本人の設定 AI が読んで本人へ伝えられるように
#: 項目の名前まで書く
REFUSED_BY_PREFERENCE = tr_later(
    "欄の Lua（lua_script）の本文を置く・書き換える・別のクリップへ写す・切ってある物を入れるのは"
    " AI からはできません 画面の画素を読めるコードなので、人が設定パネルで行ってください"
    " AI に任せるときは、本人が 表示 → 設定… の「AI が作品の欄の Lua を書くのを許す」を入れます"
)
#: CLI へ返す断り CLI は設定を見ないので、付ける引数を案内する
REFUSED_WITHOUT_FLAG = tr_later(
    "欄の Lua（lua_script）の本文を置く・書き換える・別のクリップへ写す・切ってある物を入れるのは"
    " --allow-field-lua を付けたときだけできます 画面の画素を読めるコードなので、走らせてよい"
    "本文かを確かめてから付けて打ち直してください"
)

#: 許したときに置いた本文の記録 置き場は設定と同じ（:func:`config_root`） 消せる控えの置き場に
#: 置くと、片付けで誰が書いたかの記録まで消える
FIELD_LUA_RECORD_FILE = "ai_field_lua.json"
#: 記録の件数の上限 AI に Lua を任せる人の所で、ファイルが膨らみ続けないように
KEEP_RECORDS = 500
#: 1 つの本文で残す文字の上限 本文はふつう数十行 長い物は頭だけ残し、全体はハッシュで見分ける
KEEP_CHARS = 20_000


def _effects(project: Project) -> Iterator[Effect]:
    """作品の中のエフェクトすべて（本編と場面 トラック・クリップ・後の場面・縁取りの層）"""
    for timeline in (project.timeline, *(scene.timeline for scene in project.scenes)):
        for track in timeline.tracks:
            yield from track.effects
            for clip in track.clips:
                yield from clip.effects
                yield from clip.after_effects
                if clip.source is not None:
                    for stroke in clip.source.strokes:
                        yield from stroke.effects


def field_lua_sources(project: Project) -> set[str]:
    """作品の中の欄の Lua の本文（空でない物）"""
    found: set[str] = set()
    for effect in _effects(project):
        if effect.kind != SCRIPT_CONTROL_KIND:
            continue
        source = effect.params.get(SCRIPT_SOURCE, "")
        if isinstance(source, str) and source.strip():
            found.add(source)
    return found


#: 走る所の鍵 （作品の根, 入れ子のシーンのクリップと持つ物の ID の並び, 持つ物の種類, 本文）
#: 根は本編（``None``）か、開いて見られる場面（場面だけを開くとその場面が根になって描かれる）
_RunKey = tuple[SceneId | None, tuple[str, ...], str, str]


def _running(effects: Iterable[Effect]) -> Iterator[str]:
    """有効な欄の Lua の本文（空でない物）"""
    for effect in effects:
        if not effect.enabled or effect.kind != SCRIPT_CONTROL_KIND:
            continue
        source = effect.params.get(SCRIPT_SOURCE, "")
        if isinstance(source, str) and source.strip():
            yield source


def _timeline_runs(
    project: Project,
    timeline: Timeline,
    root: SceneId | None,
    path: tuple[str, ...],
    scenes: frozenset[SceneId],
    canonical: Callable[[ClipId], ClipId],
) -> Iterator[_RunKey]:
    # 描く側（:meth:`Renderer._compose_timeline`）と同じく、映るトラックの描くクリップだけを
    # 見る 描かない物まで数えると、表示に戻す・有効にする編集が新しく走る所に見えない
    for track in timeline.active_picture_tracks():
        for source in _running(track.effects):
            yield root, (*path, f"track:{track.id}"), "track", source
        for clip in track.clips:
            if not project.draws_clip(track, clip):
                continue
            here = (*path, str(canonical(clip.id)))
            for source in _running(clip.effects):
                yield root, here, "clip", source
            for source in _running(clip.after_effects):
                yield root, here, "after", source
            if clip.source is not None:
                for stroke in clip.source.strokes:
                    if stroke.enabled:
                        for source in _running(stroke.effects):
                            yield root, (*here, f"stroke:{stroke.id}"), "stroke", source
            if (
                clip.scene_id is not None
                and clip.scene_id not in scenes
                and len(scenes) < MAX_SCENE_DEPTH
                and (inner := project.find_scene(clip.scene_id)) is not None
            ):
                # 入れ子のシーンの中の欄の Lua は、置いたシーンのクリップの上で走る 同じ場面を
                # 別のクリップで置けば、別の素材の上で走る所が増える
                yield from _timeline_runs(
                    project, inner.timeline, root, here, scenes | {clip.scene_id}, canonical
                )


def _runs(
    project: Project, canonical: Callable[[ClipId], ClipId] = lambda clip: clip
) -> set[_RunKey]:
    """作品の中で欄の Lua が走る所すべて

    描く側と同じ判定（:meth:`Project.draws_clip` と :meth:`Timeline.active_picture_tracks`）で
    数える 切ってある物（エフェクト・縁取りの層・無効のクリップ）と映らないトラック（ミュート・
    ほかのソロ）の欄の Lua は走らないので入れない ``canonical`` は割った片を割った元の ID へ
    戻す（:func:`new_runs`）
    """
    found: set[_RunKey] = set()
    found.update(_timeline_runs(project, project.timeline, None, (), frozenset(), canonical))
    for scene in project.scenes:
        found.update(
            _timeline_runs(project, scene.timeline, scene.id, (), frozenset({scene.id}), canonical)
        )
    return found


def new_runs(before: Project, after: Project, pieces: Mapping[ClipId, ClipId]) -> set[str]:
    """``after`` で欄の Lua が新しく走る所の本文 本文が前から作品にあっても、走る所が増えれば入る

    線は「同じ物（クリップ・トラック・縁取りの層）が同じ有効な本文を、描かれる所で持ち続けるか」で
    引く 同じクリップを動かす・長さを変える・別のトラックへ移す・切る・ミュートするのは、走る所が
    増えないので入れない 写す・貼る・別の物へ移す・切ってあった物を入れる・無効のクリップを有効に
    する・映らないトラックを映すのは入る

    割った片は ``pieces``（割る命令が作った片と元 :func:`~sashimono.core.commands.noting_pieces`）
    で割った元の ID へ戻して比べる 割った片は元のクリップが走っていたフレームの続きで、断ると
    欄の Lua を持つ作品でカットや挿入の道具が使えない 置き場で見分けると、挿入貼り付けで元の
    置き場へ入った写しまで片に見える（PR #649 の 19 回目のレビュー）
    """

    def canonical(clip: ClipId) -> ClipId:
        seen: set[ClipId] = set()
        while clip in pieces and clip not in seen:
            seen.add(clip)
            clip = pieces[clip]
        return clip

    return {key[3] for key in _runs(after, canonical) - _runs(before)}


def _step_name(host: EditorHost, label: str) -> str:
    """当てた編集の取り消しの名前 履歴が付けた頭（〔外の AI …〕）ごと記録に残す

    道具が渡す名前だけでは、画面の AI・外の AI のどの接続が置いたかが記録から分からない
    指示の段の中なら、その中で積んだ最後の小さな段の名前を使う
    """
    document = host.document
    steps = document.steps_in_checkpoint
    if document.in_checkpoint and steps:
        return steps[-1]
    return document.undo_label or label


class FieldLuaGuard:
    """AI の道具に渡すホスト 編集を当てる前に、欄の Lua の新しい本文が現れないかを見る

    ほかは元のホストへそのまま渡す（:class:`EditorHost` は Protocol で、型で見分ける所は無い）
    """

    def __init__(self, host: EditorHost) -> None:
        self._host = host

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """試しに当てた作品に、当てる前に無かった欄の Lua の本文があれば当てずに断る

        受け口が許していれば（:attr:`EditorHost.allows_field_lua`）当てて、本文を記録に残す

        試しに当てられない（命令が弾く）ときは見ずに渡す 本当に当てる所が同じ訳で断る
        """
        project = self._host.document.project
        scene = self._host.active_scene
        tried = project
        try:
            with noting_pieces() as pieces:
                for command in commands:
                    # 編集画面と同じく、開いているシーンの中で当てる（包まないと別の所へ当たる）
                    if scene is not None and not isinstance(command, InScene):
                        command = InScene(scene, command)
                    tried = command.apply(tried)
        except (ValueError, KeyError):
            self._host.apply_commands(commands, label)
            return
        placed = field_lua_sources(tried) - field_lua_sources(project)
        # 本文の一致だけで通すと、人が置いた本文を別のクリップへ写す・切ってあった物を入れるだけで、
        # 別の素材の上で画素を読ませられる（PR #649 の 18 回目のレビュー）
        started = new_runs(project, tried, pieces)
        if (placed or started) and not self._host.allows_field_lua:
            raise ToolError(self._host.field_lua_refusal)
        self._host.apply_commands(commands, label)
        if placed or started:
            # 当てられた後にだけ残す 当てる所で断られた本文は作品に入っていない
            record_field_lua(_step_name(self._host, label), placed | started)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


def guarded(host: EditorHost) -> EditorHost:
    """``host`` を :class:`FieldLuaGuard` で包む 包んだ物は包み直さない"""
    if isinstance(host, FieldLuaGuard):
        return host
    wrapped: Any = FieldLuaGuard(host)
    return wrapped  # type: ignore[no-any-return]


def _record_path() -> Path:
    return config_root() / FIELD_LUA_RECORD_FILE


def _read_records(path: Path) -> list[dict[str, Any]]:
    """記録を全部読む 壊れた物は落とし、読めなければ空"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        # 深すぎる入れ子は RecursionError で来る 漏らすと、当てた後の記録で道具が失敗を返し、
        # ファイルが残る間は本文を置くたびに同じ失敗が続く
        return []
    raw = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def record_field_lua(label: str, sources: Iterable[str], *, path: Path | None = None) -> bool:
    """許して置いた欄の Lua の本文を記録に足す 足せたか

    書けなくても編集は止めない（AI へ送った物の記録と同じ考え方） 当てた後に止めると、作品は
    変わったのに道具は失敗と返し、AI が同じ編集を繰り返す
    """
    target = path if path is not None else _record_path()
    entry = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "label": str(label),
        "bodies": [
            {
                "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                "chars": len(source),
                "text": source[:KEEP_CHARS],
            }
            for source in sorted(sources)
        ],
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # 読んで足して書き戻すまでを錠で守る 2 つの窓（画面と CLI）が同時に足すと片方が消える
        with held_for_update(target.with_name(target.name + ".lock")):
            entries = [*_read_records(target), entry][-KEEP_RECORDS:]
            write_atomic(target, json.dumps({"entries": entries}, ensure_ascii=False, indent=1))
    except OSError:
        return False
    return True


def field_lua_records(*, path: Path | None = None) -> list[dict[str, Any]]:
    """残っている記録 古い順"""
    return _read_records(path if path is not None else _record_path())
