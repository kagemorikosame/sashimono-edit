"""グループ制御が受け持つ範囲を、タイムラインの上で見せる（利用者の要望）

グループ制御は自分では描かず、手前の対象レイヤー数ぶんのトラックの物を動かす どこまでが
受け持ちなのかが見えないと、対象レイヤー数を変えても何が動くようになったのか分からない
受け持つトラックの、グループ制御の時間の幅へ薄い色を敷き、グループ制御の頭から受け持つ
トラックの端まで括弧を引く 対象レイヤー数が 0（手前のすべて）なら並びの端まで伸びる

色はグループ制御のクリップと同じ紫（フィルタと同じ 自分の絵を持たない物の色）
選んでいるグループ制御の物は濃くする 常に出すのは、選んでいないグループ制御の受け持ちが
見えないと、ほかのクリップを動かしたときに急に動きが変わる理由が分からないため

カメラ制御（#592）も同じく下のトラックを受け持つので同じ形で出す 違うのは、手前にもう 1 つ
カメラ制御があるとそこで受け持ちが切れる所で、切れ目はカメラ制御の頭の時刻で決める
（時間の途中で手前のカメラ制御が始まる並びでは、頭の時刻の受け持ちを出す）
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QPainter, QPen

from sashimono.core.model import (
    Clip,
    ClipId,
    PictureWalk,
    Timeline,
    Track,
    TrackId,
    camera_reaches,
    group_reaches,
    moved_by,
)
from sashimono.engine.shapes3d import stands_in_3d
from sashimono.ui.theme import Colors, Metrics
from sashimono.ui.timeline.layout import TimelineLayout
from sashimono.ui.timeline.painter import clips_in_range

__all__ = ["GroupReach", "draw_group_reach", "group_reach"]


@dataclass(frozen=True, slots=True)
class GroupReach:
    """1 本のグループ制御かカメラ制御の受け持ち（画面の座標）"""

    group: ClipId
    #: 受け持つトラックごとの、グループ制御の時間の幅の矩形
    areas: tuple[QRect, ...]
    #: 括弧の横の位置（グループ制御の頭）と、縦の範囲（グループ制御のトラックから受け持ちの端まで）
    bracket_x: int
    bracket_top: int
    bracket_bottom: int


def group_reach(
    layout: TimelineLayout, timeline: Timeline, width: int, height: int
) -> list[GroupReach]:
    """見えている所にあるグループ制御とカメラ制御の受け持ち"""
    bands = layout.bands(timeline)
    by_track = {band.track.id: band for band in bands}
    order = timeline.picture_tracks()
    start, end = layout.visible_range(width)
    # 対象から外した物が 1 つも見えていなければ、トラックの帯をそのまま敷く 外した物を探すのに
    # 描くたびに全部のクリップを引き直さない
    excluded = any(
        not clip.group_target for track in order for clip in clips_in_range(track, start, end)
    )
    movers = _Movers(order)
    found: list[GroupReach] = []
    for band in bands:
        for clip in clips_in_range(band.track, start, end):
            if not clip.enabled or not clip.controls_others:
                continue
            left = int(max(layout.frame_to_x(clip.timeline_start), Metrics.TRACK_HEADER_WIDTH))
            right = int(min(layout.frame_to_x(clip.timeline_end), width))
            if right <= left:
                continue
            targets = [
                by_track[track.id]
                for track in order
                if track.id in by_track
                and (
                    _shot(order, band.track.id, clip.timeline_start, track)
                    if clip.is_camera
                    else group_reaches(order, band.track.id, clip, track.id)
                )
            ]
            if not targets:
                continue
            areas = tuple(
                QRect(low, target.top, high - low, target.height)
                for target in targets
                for low, high in (
                    _moved_parts(layout, movers, clip, target.track, (left, right), (start, end))
                    if excluded and clip.is_group
                    else ((left, right),)
                )
            )
            top = min(band.top, *(target.top for target in targets))
            bottom = max(band.bottom, *(target.bottom for target in targets))
            found.append(
                GroupReach(
                    group=clip.id,
                    areas=areas,
                    bracket_x=left,
                    bracket_top=max(top, Metrics.RULER_HEIGHT),
                    bracket_bottom=min(bottom, height),
                )
            )
    return found


class _Movers:
    """トラックと時刻ごとの、その絵を動かすグループ制御 1 回の描き直しの間だけ覚える

    グループ制御と受け持つトラックの組ごとに段をたどり直すと、入れ子の多い作品でトラックの本数の
    何乗も掛かる 作品が変わると答えも変わるので、描き直しをまたいでは持たない
    """

    def __init__(self, order: Sequence[Track]) -> None:
        self._order = order
        self._walks: dict[int, PictureWalk] = {}
        self._found: dict[tuple[TrackId, int], frozenset[ClipId]] = {}

    def of(self, track: Track, frame: int) -> frozenset[ClipId]:
        key = (track.id, frame)
        found = self._found.get(key)
        if found is None:
            walk = self._walks.get(frame)
            if walk is None:
                walk = PictureWalk(self._order, self._order, frame, stands=stands_in_3d)
                self._walks[frame] = walk
            found = moved_by(walk.stages(track.id))
            self._found[key] = found
        return found


def _moved_parts(
    layout: TimelineLayout,
    movers: _Movers,
    group: Clip,
    track: Track,
    span: tuple[int, int],
    visible: tuple[int, int],
) -> list[tuple[int, int]]:
    """``span``（画面の横の範囲）のうち、対象から外した物の幅を除いた所

    外した物の上まで色を敷くと、動かない物が受け持ちに見える 内のグループ制御を外した時は、その
    受け持つ物も除く まとめた 1 枚の絵を介して動く物は残す（描く側と同じ段でたどる
    :class:`_Movers`） 受け持ちはクリップの頭の時刻で決める
    見るのは ``visible``（画面に出ているフレーム）に掛かる物だけ 再生ヘッドが動くたびに
    呼ばれるので、グループ制御の全部の時間を見ると、長い作品で描き直しが止まる
    """
    left, right = span
    parts: list[tuple[int, int]] = []
    first, last = max(group.timeline_start, visible[0]), min(group.timeline_end, visible[1])
    for clip in clips_in_range(track, first, last):
        if not clip.overlaps(group.timeline_start, group.timeline_end):
            # 端で接するだけの物
            continue
        at = max(clip.timeline_start, group.timeline_start)
        if not clip.enabled or clip.is_filter or clip.is_transition:
            # 下の絵へ掛ける物は動かす相手ではないが、外した物でもない ほかの行と同じ色のまま
            continue
        if group.id in movers.of(track, at):
            continue
        low = max(int(layout.frame_to_x(clip.timeline_start)), left)
        high = min(int(layout.frame_to_x(clip.timeline_end)), right)
        if high <= low:
            continue
        if low > left:
            parts.append((left, low))
        left = high
    if right > left:
        parts.append((left, right))
    return parts


def _shot(order: Sequence[Track], camera_track: TrackId, frame: int, track: Track) -> bool:
    """カメラ制御が ``track`` を撮るか 手前のカメラ制御そのもの（範囲を切る側）は撮らない"""
    other = track.clip_at(frame)
    if other is not None and other.is_camera:
        return False
    return camera_reaches(order, camera_track, frame, track.id)


def draw_group_reach(
    painter: QPainter,
    layout: TimelineLayout,
    timeline: Timeline,
    size: tuple[int, int],
    selected: frozenset[ClipId] | set[ClipId],
) -> None:
    """受け持ちの薄い色と括弧を描く 選んでいるグループ制御の物は濃く"""
    width, height = size
    for reach in group_reach(layout, timeline, width, height):
        chosen = reach.group in selected
        tint = QColor(Colors.FILTER_CLIP_BORDER)
        tint.setAlpha(60 if chosen else 26)
        for area in reach.areas:
            painter.fillRect(area, tint)
        line = QColor(Colors.FILTER_CLIP_BORDER)
        line.setAlpha(255 if chosen else 150)
        painter.save()
        painter.setPen(QPen(line, 3 if chosen else 2))
        x = reach.bracket_x + 1
        painter.drawLine(x, reach.bracket_top + 2, x, reach.bracket_bottom - 2)
        painter.drawLine(x, reach.bracket_top + 2, x + 6, reach.bracket_top + 2)
        painter.drawLine(x, reach.bracket_bottom - 2, x + 6, reach.bracket_bottom - 2)
        painter.restore()
