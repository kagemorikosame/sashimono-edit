"""AI へ返す作品の欄の Lua の記録を、1 枚描き直して取る（PR #649 の 32 回目）

アプリの互換の記録（:data:`~sashimono.compat.aviutl.report.global_report`）は溜めた物で、
どのシーン・どの作品の中身・どのフレームで出たかを持たない 配布スクリプトのランタイムは
前のフレームの値を持ち越すので、先のフレームの画素から作った物が後のフレームで記録に出る
溜めた記録を後から絞っても、この持ち越しと中身の違いは見分けられない

ここでは描き手を新しく作り（欄の Lua と配布スクリプトのランタイムも新しい）、1 枚だけ描いて、
その 1 回で出た記録だけを返す 描き手は閉じて捨てるので、画面の描き手と覚えは変わらない
"""

from __future__ import annotations

import logging
from pathlib import Path

from sashimono.compat.aviutl.report import ReportRecords, capturing
from sashimono.compat.aviutl.snapshot import probing
from sashimono.core.model import Project
from sashimono.engine.gpu import GLScope
from sashimono.engine.render.renderer import FrameRenderer

__all__ = ["field_lua_records"]

_log = logging.getLogger(__name__)


def field_lua_records(
    project: Project, frame: int, *, context: GLScope | None = None
) -> ReportRecords | None:
    """``project`` の ``frame`` を新しい描き手で描き、その 1 回で出た互換の記録

    ``project`` は人が見ているシーンを差し込んだ物（画面の ``view_project``）を渡す
    描き直せないときは ``None`` 見つからない素材がある（読めない所が空になり、人が見ている
    絵と違う）か、描く途中で落ちた（何が出なかったか分からない）とき
    ``context`` は試験が渡す GL の場 渡さなければ描き手が自分で作る
    """
    if any(not item.packed and not Path(item.path).is_file() for item in project.media):
        return None
    try:
        # 記録は新しい器へ集め、プレビューの記録（書き出しの照らしの基準）には何も書かない
        with capturing() as received, probing():
            renderer = FrameRenderer(project, context=context)
            try:
                renderer.render(frame)
            finally:
                renderer.close()
    except Exception:
        _log.warning("欄の Lua の記録を取る描き直しに失敗した", exc_info=True)
        return None
    return received.records()
