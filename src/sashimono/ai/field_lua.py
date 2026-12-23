"""AI の道具が作品の欄の Lua（``lua_script``）の本文を置くのを断る（#594）

欄の Lua は合成した画面の画素を読めるコードで、作品と同じく描くたびに走る AI に作品の
編集を許しただけで、取り込んだファイルも無いまま AI が本文を書いて置けると、映像を AI へ送るのを
許していない人の所でも、別の素材の画素を使う処理を作品に入れられる

断るのは、道具の 1 回の編集で、作品の中に無かった本文が現れたとき 置き方（``add_effect``・
``set_param``・プリセット・貼り付け・読み込み）を道具ごとに見分けず、当てる前の作品と試しに
当てた作品の本文を比べて根で閉じる 空の本文は何も走らせないので比べない
人が置いた本文でも、欄の Lua が新しく走る所が増える編集（別のクリップ・トラックへ写す・貼る、
切ってあった物を入れる）は断る 同じ本文を別の素材の上で走らせれば、新しい本文と同じく別の画素を
読める 同じクリップのまま動かす・長さを変える・割る・切るのは、走る相手が変わらないので通す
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
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sashimono.ai.host import EditorHost, ToolError
from sashimono.core.commands import Command, InScene
from sashimono.core.i18n import tr_later
from sashimono.core.io.atomic import held_for_update, write_atomic
from sashimono.core.model import Effect, Project, SceneId, TrackId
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


@dataclass(frozen=True, slots=True)
class _Run:
    """欄の Lua が走る所 1 つ（有効な本文 1 つと、それを持つ物）"""

    #: 場面の中なら場面 本編は ``None``
    scene: SceneId | None
    #: 持つ物の種類（``clip``・``after``・``stroke``・``track``）
    kind: str
    #: 持つ物の ID（縁取りの層はクリップと層の組）
    owner: str
    track: TrackId
    #: クリップの置き場（始まりと終わりのフレーム） トラックは ``None``
    span: tuple[int, int] | None
    source: str

    @property
    def key(self) -> tuple[SceneId | None, str, str, str]:
        return self.scene, self.kind, self.owner, self.source

    def within(self, other: _Run) -> bool:
        """``other`` を割った片か

        同じ場面・同じトラックで、同じ本文を持つ同じ種類の物の置き場の中に収まる
        """
        if (self.scene, self.kind, self.track, self.source) != (
            other.scene,
            other.kind,
            other.track,
            other.source,
        ):
            return False
        if self.span is None or other.span is None:
            return False
        return other.span[0] <= self.span[0] and self.span[1] <= other.span[1]


def _running(
    effects: Iterable[Effect],
    scene: SceneId | None,
    kind: str,
    owner: str,
    track: TrackId,
    span: tuple[int, int] | None,
) -> Iterator[_Run]:
    for effect in effects:
        if not effect.enabled or effect.kind != SCRIPT_CONTROL_KIND:
            continue
        source = effect.params.get(SCRIPT_SOURCE, "")
        if isinstance(source, str) and source.strip():
            yield _Run(scene, kind, owner, track, span, source)


def _runs(project: Project) -> Iterator[_Run]:
    """作品の中で欄の Lua が走る所すべて 切ってある物（エフェクトと縁取りの層）は数えない"""
    timelines = (
        (None, project.timeline),
        *((scene.id, scene.timeline) for scene in project.scenes),
    )
    for scene, timeline in timelines:
        for track in timeline.tracks:
            yield from _running(track.effects, scene, "track", str(track.id), track.id, None)
            for clip in track.clips:
                span = (clip.timeline_start, clip.timeline_start + clip.duration)
                owner = str(clip.id)
                yield from _running(clip.effects, scene, "clip", owner, track.id, span)
                yield from _running(clip.after_effects, scene, "after", owner, track.id, span)
                if clip.source is None:
                    continue
                for stroke in clip.source.strokes:
                    if stroke.enabled:
                        yield from _running(
                            stroke.effects, scene, "stroke", f"{owner}/{stroke.id}", track.id, span
                        )


def new_runs(before: Project, after: Project) -> list[_Run]:
    """``after`` で欄の Lua が新しく走る所 本文が前から作品にあっても、走る相手が増えれば入る

    線は「同じ物（クリップ・トラック・縁取りの層）が同じ本文を持ち続けるか」で引く 同じクリップを
    動かす・長さを変える・別のトラックへ移すのは、走る相手が同じなので入れない 写す・貼る・別の物へ
    移す・切ってあった物を入れるのは入る 割った片（同じトラックで元の置き場に収まる物）は、元の
    クリップが走っていたフレームの中なので入れない 入れると、欄の Lua を持つ作品でカットの道具が
    何もできなくなる
    """
    earlier = list(_runs(before))
    left = Counter(run.key for run in earlier)
    found: list[_Run] = []
    for run in _runs(after):
        if left[run.key] > 0:
            left[run.key] -= 1
            continue
        if any(run.within(old) for old in earlier):
            continue
        found.append(run)
    return found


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
        started = {run.source for run in new_runs(project, tried)}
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
