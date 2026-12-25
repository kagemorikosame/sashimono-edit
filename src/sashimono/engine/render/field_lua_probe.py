"""AI へ返す作品の欄の Lua の記録を、1 枚描き直して取る（PR #649 の 32 回目）

アプリの互換の記録（:data:`~sashimono.compat.aviutl.report.global_report`）は溜めた物で、
どのシーン・どの作品の中身・どのフレームで出たかを持たない 配布スクリプトのランタイムは
前のフレームの値を持ち越すので、先のフレームの画素から作った物が後のフレームで記録に出る
溜めた記録を後から絞っても、この持ち越しと中身の違いは見分けられない

ここでは描き手を新しく作り（欄の Lua と配布スクリプトのランタイムも新しい）、1 枚だけ描いて、
その 1 回で出た記録だけを返す 描き手は閉じて捨てるので、画面の描き手と覚えは変わらない

残像などで別の時刻を描く間に出た記録は外し、件数だけを残す（PR #649 の 35 回目）
描き直しでは DLL のモジュールと汎用プラグインを読まない（PR #649 の 34 回目） 読んだランタイムは
Windows では手放せず、診断を読むたびに溜まる 読まずにおいた物は記録に印を残す

今のシーンの再生ヘッドのコマに欄の Lua を持つクリップが無ければ描かない（PR #649 の 36 回目）
描き直しは画面のスレッドで 1 枚分の重さが掛かり、欄の Lua の無い作品では返す物が無い 同じ
作品・シーン・コマ・台本の版で続けて読む時は、前の描き直しの結果を使い回す（:class:`FieldLuaProbes`）
"""

from __future__ import annotations

import logging
from pathlib import Path

from sashimono.compat.aviutl.report import (
    FIELD_LUA_PROBE_ASIDE,
    FIELD_LUA_PROBE_SKIPPED_DLL,
    NO_RECORDS,
    ReportRecords,
    capturing,
    field_lua_origin,
    is_field_lua_record,
)
from sashimono.compat.aviutl.snapshot import probing, run_epoch
from sashimono.core.model import Project
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND
from sashimono.engine.gpu import GLScope
from sashimono.engine.render.renderer import FrameRenderer

__all__ = ["FieldLuaProbes", "field_lua_records", "has_field_lua_at"]

_log = logging.getLogger(__name__)


def has_field_lua_at(project: Project, frame: int) -> bool:
    """``project`` の今のタイムラインの ``frame`` に、作品の欄の Lua を描きうるクリップがあるか

    欄の Lua を積んだクリップ（場面切り替えの後の場面の列も）か、別のシーンを描くクリップ
    （中のシーンまでは辿らず、描いて確かめる）が、そのコマに掛かっていれば真
    残像などで前のコマを描いても、そこで出た記録は返さないので、今のコマに掛かる物だけを見る
    """
    for track in project.timeline.tracks:
        for clip in track.clips:
            if not clip.timeline_start <= frame < clip.timeline_end:
                continue
            if clip.scene_id is not None:
                return True
            effects = (*clip.effects, *clip.after_effects)
            if any(effect.kind == SCRIPT_CONTROL_KIND for effect in effects):
                return True
    return False


def field_lua_records(
    project: Project, frame: int, *, context: GLScope | None = None
) -> ReportRecords | None:
    """``project`` の ``frame`` を新しい描き手で描き、その 1 回で出た互換の記録

    ``project`` は人が見ているシーンを差し込んだ物（画面の ``view_project``）を渡す
    描き直せないときは ``None`` 見つからない素材がある（読めない所が空になり、人が見ている
    絵と違う）か、描く途中で落ちた（何が出なかったか分からない）とき
    そのコマに欄の Lua が無ければ描かずに空の記録を返す（:func:`has_field_lua_at`）
    ``context`` は試験が渡す GL の場 渡さなければ描き手が自分で作る
    """
    if not has_field_lua_at(project, frame):
        return NO_RECORDS
    if any(not item.packed and not Path(item.path).is_file() for item in project.media):
        return None
    try:
        # 記録は新しい器へ集め、プレビューの記録（書き出しの照らしの基準）には何も書かない
        with capturing() as received, probing() as skipped:
            renderer = FrameRenderer(project, context=context)
            try:
                renderer.render(frame)
            finally:
                renderer.close()
    except Exception:
        _log.warning("欄の Lua の記録を取る描き直しに失敗した", exc_info=True)
        return None
    now = received.now
    with field_lua_origin():
        # DLL を読まずに描いた事を、欄の Lua の記録として添える AI はこの記録だけを受け取るので、
        # 添えないと DLL を走らせた画面と同じ絵の記録として読む 添えるのは再生ヘッドのコマで
        # 読まずにおいた物だけ 別の時刻だけで読まなかった名前は、そのコマの絵には要らない
        for name in skipped.now:
            now.note_missing(FIELD_LUA_PROBE_SKIPPED_DLL.format(name=name))
        # 残像などで別の時刻を描く間に出た記録は返さない 前のコマで欄の Lua が読んだ画素から
        # 作れるので、再生ヘッドのコマの物として渡すと違う絵の診断になる 外した事は件数だけ残す
        aside = _field_lua_count(received.aside.records())
        aside += sum(1 for name in skipped.aside if name not in skipped.now)
        if aside:
            now.note_missing(FIELD_LUA_PROBE_ASIDE, aside)
    return now.records()


def _field_lua_count(records: ReportRecords) -> int:
    """``records`` のうち作品の欄の Lua の記録の件数"""
    missing, controls, failures = records
    counted = sum(count for text, count in (*missing, *controls) if is_field_lua_record(text))
    return counted + sum(1 for script, _ in failures if is_field_lua_record(script))


class FieldLuaProbes:
    """描き直した結果を 1 つだけ覚え、同じ物を続けて読む時に使い回す（PR #649 の 36 回目）

    AI は互換性レポートを続けて読むことがあり、そのたびに画面のスレッドで 1 枚描くと重い作品で
    手が止まる 鍵は作品（``source`` 編集のたびに別の物になるので、同じ物かで見る 中身を比べると
    大きな作品で比べるだけで重い）・シーン・コマ・台本の版（:func:`run_epoch` 台本を読み直すと
    変わる） 描けなかった時（``None``）は覚えない 見つからない素材は作品を変えずに戻りうる
    """

    def __init__(self) -> None:
        self._source: object = None
        self._key: tuple[object, int, int] | None = None
        self._records: ReportRecords = NO_RECORDS

    def records(
        self,
        project: Project,
        frame: int,
        *,
        source: object,
        scene: object,
        context: GLScope | None = None,
    ) -> ReportRecords | None:
        """``project`` の ``frame`` の記録（:func:`field_lua_records`） 前と同じなら覚えた物"""
        key = (scene, frame, run_epoch())
        if self._key is not None and self._source is source and self._key == key:
            return self._records
        records = field_lua_records(project, frame, context=context)
        if records is None:
            self._source, self._key = None, None
        else:
            self._source, self._key, self._records = source, key, records
        return records
