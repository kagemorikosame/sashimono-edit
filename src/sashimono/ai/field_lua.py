"""AI の道具が作品の欄の Lua（``lua_script``）の本文を置くのを断る（#594）

欄の Lua は合成した画面の画素を読めるコードで、作品と同じく描くたびに走る AI に作品の
編集を許しただけで、取り込んだファイルも無いまま AI が本文を書いて置けると、映像を AI へ送るのを
許していない人の所でも、別の素材の画素を使う処理を作品に入れられる

断るのは、道具の 1 回の編集で、作品の中に無かった本文が現れたとき 置き方（``add_effect``・
``set_param``・プリセット・貼り付け・読み込み）を道具ごとに見分けず、当てる前の作品と試しに
当てた作品の本文を比べて根で閉じる 作品の中に既にある本文（人が書いた物）を写す・動かす・
切り替えるのは前のとおり 空の本文は何も走らせないので比べない
本文を置くのは人が設定パネルで行う（人が置いた本文が、AI が写せる承認済みの本文になる）
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from sashimono.ai.host import EditorHost, ToolError
from sashimono.core.commands import Command, InScene
from sashimono.core.i18n import tr_later
from sashimono.core.model import Effect, Project
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE

__all__ = ["FieldLuaGuard", "field_lua_sources", "guarded"]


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


class FieldLuaGuard:
    """AI の道具に渡すホスト 編集を当てる前に、欄の Lua の新しい本文が現れないかを見る

    ほかは元のホストへそのまま渡す（:class:`EditorHost` は Protocol で、型で見分ける所は無い）
    """

    def __init__(self, host: EditorHost) -> None:
        self._host = host

    def apply_commands(self, commands: list[Command], label: str) -> None:
        """試しに当てた作品に、当てる前に無かった欄の Lua の本文があれば当てずに断る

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
        if field_lua_sources(tried) - field_lua_sources(project):
            raise ToolError(
                tr_later(
                    "欄の Lua（lua_script）の本文は AI からは置けません"
                    " 画面の画素を読めるコードなので、本文は人が設定パネルで書いてください"
                )
            )
        self._host.apply_commands(commands, label)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


def guarded(host: EditorHost) -> EditorHost:
    """``host`` を :class:`FieldLuaGuard` で包む 包んだ物は包み直さない"""
    if isinstance(host, FieldLuaGuard):
        return host
    wrapped: Any = FieldLuaGuard(host)
    return wrapped  # type: ignore[no-any-return]
