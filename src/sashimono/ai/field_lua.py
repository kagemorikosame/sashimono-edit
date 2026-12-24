"""AI の道具が作品の欄の Lua（``lua_script``）の本文を置くのを断る（#594）

欄の Lua は合成した画面の画素を読めるコードで、作品と同じく描くたびに走る AI に作品の
編集を許しただけで、取り込んだファイルも無いまま AI が本文を書いて置けると、映像を AI へ送るのを
許していない人の所でも、別の素材の画素を使う処理を作品に入れられる

断るのは、道具の 1 回の編集で、作品の中に無かった本文が現れたとき 置き方（``add_effect``・
``set_param``・プリセット・貼り付け・読み込み）を道具ごとに見分けず、当てる前の作品と試しに
当てた作品の本文を比べて根で閉じる 空の本文は何も走らせないので比べない
人が置いた本文でも、欄の Lua が新しく走る所が増える編集（別のクリップ・トラックへ写す・貼る、
切ってあった物を入れる、同じ列にもう 1 つ足す、無効のクリップを有効にする、映らないトラックを
映す、場面をもう 1 度置く）は断る 同じ本文を別の素材の上で走らせれば、新しい本文と同じく別の
画素を読める 走る所は描く側が実際に走らせる所だけを、描く側と同じ判定で数える（:func:`_run_counts`）
AI の取り消し・やり直しも、戻る先の作品を同じ判定に通す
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
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from sashimono.ai.host import EditorHost, ToolError
from sashimono.core.commands import Command, Document, InScene, noting_pieces
from sashimono.core.i18n import tr_later
from sashimono.core.io.atomic import held_for_update, write_atomic
from sashimono.core.model import Clip, ClipId, Effect, Project, SceneId, Timeline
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


#: 走る所の鍵 （入れたタイムライン（本編は ``None``）, クリップ, 列, 本文,
#: 列の中で同じ本文の何個目か）
#: クリップは割った片を割った元へ戻した ID 同じ列に同じ本文の欄をもう 1 つ足す・入れるのも
#: 新しい鍵になる 描く側は列を順に走らせるので、2 つ目は別の段の絵と値の上でもう 1 度走る
_RunKey = tuple[SceneId | None, ClipId, str, str, int]


@dataclass(slots=True)
class _Local:
    """1 本のタイムラインの中だけを見た走る所（入れ子のシーンの中は見ない）"""

    #: 欄の Lua が走る所
    keys: set[_RunKey]
    #: 描くシーンのクリップが置く場面と、置くクリップ（割った元へ戻した ID）
    placements: dict[SceneId, set[ClipId]]


def _lists(clip: Clip) -> Iterator[tuple[str, tuple[Effect, ...]]]:
    """描く側がこのクリップで走らせる効果の列 描く側と同じ判定で選ぶ

    クリップの列は描くクリップすべて 後の場面の列は場面切り替えのクリップだけ
    （:attr:`Clip.is_transition` 描く側は ``_draw_transition`` だけが読む） トラックの列と
    縁取りの層の列は描く側が欄の Lua を走らせない（トラックの列は読まず、層は層に掛けられる
    種類だけを掛ける :func:`~sashimono.effects.strokes.takes_stroke_effect`）ので入れない
    入れると、走らない欄の Lua のミュートを外すだけの編集を断る
    """
    yield "clip", clip.effects
    if clip.is_transition:
        yield "after", clip.after_effects


def _scan(
    project: Project,
    scene: SceneId | None,
    timeline: Timeline,
    canonical: Callable[[ClipId], ClipId],
) -> _Local:
    """1 本のタイムラインの走る所 描く側（``_compose_timeline``）と同じく、映るトラック
    （:meth:`Timeline.active_picture_tracks`）の描くクリップ（:meth:`Project.draws_clip`）だけ
    """
    local = _Local(set(), {})
    for track in timeline.active_picture_tracks():
        for clip in track.clips:
            if not project.draws_clip(track, clip):
                continue
            owner = canonical(clip.id)
            for name, effects in _lists(clip):
                seen: Counter[str] = Counter()
                for effect in effects:
                    if not effect.enabled or effect.kind != SCRIPT_CONTROL_KIND:
                        continue
                    source = effect.params.get(SCRIPT_SOURCE, "")
                    if isinstance(source, str) and source.strip():
                        local.keys.add((scene, owner, name, source, seen[source]))
                        seen[source] += 1
            if clip.scene_id is not None:
                local.placements.setdefault(clip.scene_id, set()).add(owner)
    return local


def _run_counts(
    project: Project, canonical: Callable[[ClipId], ClipId] = lambda clip: clip
) -> Counter[_RunKey]:
    """作品の中で欄の Lua が走る所ごとの、描く側がそこを走らせる道の数

    根は本編と、開いて見られる場面（場面を開くと、その場面を根にして深さ 0 から描く）
    シーンのクリップは置いたタイムラインの深さが :data:`MAX_SCENE_DEPTH` より浅いときだけ
    中を描く（描く側の ``_draw_scene`` と同じ値と同じ数え方） 循環はこの深さで止まる
    同じ場面を何度置いても中を展開し直さない タイムラインごとに 1 度だけ見て
    （:func:`_scan`）、置いた数を深さごとに掛け合わせる 欄の Lua に届かない場面へは降りない
    打ち切らないので、見ていない所を通す事は無い
    """
    timelines: dict[SceneId | None, Timeline] = {None: project.timeline}
    timelines.update((scene.id, scene.timeline) for scene in project.scenes)
    scans = {key: _scan(project, key, timeline, canonical) for key, timeline in timelines.items()}
    # 欄の Lua に届く場面 自分の中にあるか、置いた場面が届くか（置き方の向きを逆に辿る）
    reaching = {key for key, local in scans.items() if local.keys and key is not None}
    changed = True
    while changed:
        changed = False
        for key, local in scans.items():
            if key is not None and key not in reaching and reaching & local.placements.keys():
                reaching.add(key)
                changed = True
    counts: Counter[_RunKey] = Counter()
    layer: Counter[SceneId | None] = Counter(timelines.keys())
    for depth in range(MAX_SCENE_DEPTH + 1):
        following: Counter[SceneId | None] = Counter()
        for key, ways in layer.items():
            local = scans[key]
            for run in local.keys:
                counts[run] += ways
            if depth >= MAX_SCENE_DEPTH:
                continue
            for scene, owners in local.placements.items():
                if scene in reaching and scene in scans:
                    following[scene] += ways * len(owners)
        layer = following
        if not layer:
            break
    return counts


def new_runs(before: Project, after: Project, pieces: Mapping[ClipId, ClipId]) -> set[str]:
    """``after`` で欄の Lua が新しく走る所の本文 本文が前から作品にあっても、走る所か
    走る道の数が増えれば入る

    線は「同じ物（クリップ）の同じ列が、同じ有効な本文を同じ数だけ、描かれる所で持ち続けるか」で
    引く 同じクリップを動かす・長さを変える・別のトラックへ移す・切る・ミュートするのは入れない
    写す・貼る・別の物へ移す・切ってあった物を入れる・同じ列にもう 1 つ足す・無効のクリップを
    有効にする・映らないトラックを映す・場面をもう 1 度置くのは入る

    割った片は ``pieces``（割る命令が作った片と元 :func:`~sashimono.core.commands.noting_pieces`）
    で割った元の ID へ戻して比べる（前と後の両方 前の作品にも前の編集で割った片がある）
    割った片は元のクリップが走っていたフレームの続きで、断ると
    欄の Lua を持つ作品でカットや挿入の道具が使えない 置き場で見分けると、挿入貼り付けで元の
    置き場へ入った写しまで片に見える（PR #649 の 19 回目のレビュー）
    """

    def canonical(clip: ClipId) -> ClipId:
        seen: set[ClipId] = set()
        while clip in pieces and clip not in seen:
            seen.add(clip)
            clip = pieces[clip]
        return clip

    earlier = _run_counts(before, canonical)
    return {key[3] for key, ways in _run_counts(after, canonical).items() if ways > earlier[key]}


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
        lineage = _lineage(self._host.document)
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
        started = new_runs(project, tried, {**lineage, **pieces})
        if (placed or started) and not self._host.allows_field_lua:
            raise ToolError(self._host.field_lua_refusal)
        # 本当に当てる所でも割った片を覚える 試しに当てた片とは ID が違う（挿入は当てるたびに
        # 新しい ID を振る） 覚えないと、割った段を AI がやり直すとき片が新しい所に見える
        with noting_pieces() as real:
            self._host.apply_commands(commands, label)
        lineage.update(real)
        if placed or started:
            # 当てられた後にだけ残す 当てる所で断られた本文は作品に入っていない
            record_field_lua(_step_name(self._host, label), placed | started)

    def undo(self) -> None:
        """AI の取り消しも、戻した後の作品を当てる前と同じ判定に通す（PR #649 の 20 回目のレビュー）

        通さないと、許していない時でも、AI が欄の Lua を切った段や、前に許して置いた段を
        取り消すだけで、欄が再び有効になり本文が戻る
        """
        document = self._host.document
        self._restoring(document.undo_target, document.undo_label, self._host.undo)

    def redo(self) -> None:
        """AI のやり直しも同じ判定に通す（:meth:`undo` と同じ訳）"""
        document = self._host.document
        self._restoring(document.redo_target, document.redo_label, self._host.redo)

    def _restoring(
        self, target: Project | None, label: str | None, step: Callable[[], None]
    ) -> None:
        # 戻した後に見るのでは遅い 画面は戻した所で作品をプレビューへ渡し、欄の Lua が走る
        project = self._host.document.project
        if target is None or target is project:
            step()
            return
        placed = field_lua_sources(target) - field_lua_sources(project)
        started = new_runs(project, target, _lineage(self._host.document))
        if (placed or started) and not self._host.allows_field_lua:
            raise ToolError(self._host.field_lua_refusal)
        step()
        if placed or started:
            record_field_lua(label or "", placed | started)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


#: 作品ごとに、AI の道具が当てた編集で割った片と割った元（:func:`noting_pieces`）
#: 取り消し・やり直しで戻る作品の片を、割った元へ戻して比べるのに使う ID は振り直さないので
#: 作品を開いている間は持ち続けてよい 作品（:class:`Document`）が消えれば一緒に消える
_LINEAGES: WeakKeyDictionary[Document, dict[ClipId, ClipId]] = WeakKeyDictionary()


def _lineage(document: Document) -> dict[ClipId, ClipId]:
    found = _LINEAGES.get(document)
    if found is None:
        found = _LINEAGES[document] = {}
    return found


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
