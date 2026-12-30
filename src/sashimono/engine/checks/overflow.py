"""字幕（テキストのクリップ）が画面からはみ出す所を拾う（#337）

絵の画素からは、どの字が切れたのかが分からない（字が画面の外にあれば絵に出ないので）
プレビューの外枠と同じ計算（:func:`~sashimono.engine.render.placement.placed_outline`）で、
見えている字の範囲が画面のどこへ来るかを求め、画面（と余白）の外へ出る分を測る

1 本のクリップを全部のコマで測ると、長い字幕の多い作品で遅い 頭と終わりのコマと、
その間を :data:`SAMPLE_SECONDS` ごとに測る 位置が動く字幕でも 0.5 秒より短い間だけ
はみ出すことは少なく、はみ出す字幕はたいてい置いた位置か長さのせいで、どのコマでも同じ
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction

from sashimono.core.model import Clip, PictureWalk, Project, Timeline, Track
from sashimono.core.projection import MAX_SCENE_DEPTH
from sashimono.core.timebase import seconds_to_frame
from sashimono.engine.checks.scan import TEXT_OVERFLOW, CheckLimits, Run
from sashimono.engine.render.placement import canvas_map, placed_outline, walk_of
from sashimono.engine.render.plane_map import PlaneMap
from sashimono.engine.render.renderer import FrameRenderer

__all__ = ["SAMPLE_SECONDS", "OverflowScan"]

#: 1 本の字幕を測る間（秒）
SAMPLE_SECONDS = 0.5
#: はみ出しとみなす長さ（合成の画素） 外枠の計算の端数で、ちょうど端に届く字を拾わない
_SLACK = 0.5
#: 動く字幕とみなす、測った所の間の位置の違い（合成の画素） 流れるテロップのように、
#: わざと画面の外から入ってくる物は、はみ出しても直す物ではないことが多い
_MOVING = 2.0
#: 返事に載せる字の長さ 長い字幕を丸ごと載せると、一覧が字で埋まる
_TEXT_EXCERPT = 24


@dataclass(slots=True)
class _Seen:
    """1 本の字幕で見たはみ出し"""

    clip: Clip
    #: 字幕を描く、置いたシーンのクリップ（外から順） 今のタイムラインの字幕なら空
    scenes: tuple[str, ...] = ()
    first: int | None = None
    last: int = 0
    #: 一番大きなはみ出し（画面の画素）
    worst: float = 0.0
    sides: set[str] = field(default_factory=set)
    #: 画面の端の外へ出た（余白の中だけなら偽）
    beyond: bool = False
    #: 見えている割合の一番小さい値（0〜1）
    visible: float = 1.0
    boxes: list[tuple[float, float, float, float]] = field(default_factory=list)


def _is_text(clip: Clip) -> bool:
    return clip.source is not None and clip.source.kind == "text" and clip.enabled


def _text_of(clip: Clip) -> str:
    source = clip.source
    if source is None:
        return ""
    value = source.params.get("text", "")
    text = " ".join(str(getattr(value, "static", value)).split())
    return text if len(text) <= _TEXT_EXCERPT else text[: _TEXT_EXCERPT - 1] + "…"


class OverflowScan:
    """字幕のはみ出しを、測るコマが来るたびに測る

    レンダラは検査の走り係の物を借りる（同じスレッドでだけ使う） 絵を作るのは CPU で、
    同じ設定の字幕なら描いたときに覚えた絵を使う
    """

    def __init__(self, project: Project, start: int, end: int, limits: CheckLimits) -> None:
        self._project = project
        self._limits = limits
        self._seen: dict[str, _Seen] = {}
        #: 測るコマ → そのコマで測る字幕と、置いたシーン（中の字幕はそのコマで探す）
        self._plan: dict[int, list[tuple[Track, Clip]]] = {}
        #: 測っている 1 コマの間だけ使い回す、段を答える係 （タイムライン, 中の時刻, 深さ）ごと
        self._walks: dict[tuple[int, int, int], PictureWalk] = {}
        step = max(1, round(float(project.rate.fps) * SAMPLE_SECONDS))
        timeline = project.timeline
        for track in timeline.active_picture_tracks():
            for clip in track.clips:
                if not clip.enabled or not project.draws_picture(track, clip):
                    continue
                if not (_is_text(clip) or self._holds_text(clip, 0)):
                    continue
                first = max(start, clip.timeline_start)
                last = min(end, clip.timeline_end) - 1
                if last < first:
                    continue
                frames = set(range(first, last + 1, step))
                frames.add(last)
                if clip.scene_id is not None:
                    # 中の字幕の頭と終わりが出るコマも測る 0.5 秒おきだけでは、中で短く出る
                    # 字幕が測る時刻の間に収まり、一度も測らない
                    frames |= {mark for mark in self._scene_marks(clip, 0) if first <= mark <= last}
                for frame in frames:
                    self._plan.setdefault(frame, []).append((track, clip))

    def _holds_text(self, clip: Clip, depth: int) -> bool:
        """置いたシーンの中（入れ子も）に字幕があるか 無いシーンは測るコマに入れない"""
        if clip.scene_id is None or depth >= MAX_SCENE_DEPTH:
            return False
        scene = self._project.find_scene(clip.scene_id)
        if scene is None:
            return False
        return any(
            _is_text(inner) or self._holds_text(inner, depth + 1)
            for track in scene.timeline.active_picture_tracks()
            for inner in track.clips
        )

    def _scene_marks(self, clip: Clip, depth: int) -> set[int]:
        """置いたシーン ``clip`` の中の字幕（入れ子も）の頭と終わりが出る、外側のコマ

        中のコマを外側へ写すのは :meth:`Clip.picture_time` の逆（素材の頭 ``source_in`` と
        速さ）で、端数の丸めで 1 コマずれうるので前後の 1 コマも足す 余分に測ったコマでは
        中の字幕が出ていないだけで、間違った結果にはならない
        """
        if clip.scene_id is None or depth >= MAX_SCENE_DEPTH:
            return set()
        scene = self._project.find_scene(clip.scene_id)
        if scene is None:
            return set()
        inner: set[int] = set()
        for track in scene.timeline.active_picture_tracks():
            for item in track.clips:
                if _is_text(item):
                    inner |= {item.timeline_start, item.timeline_end - 1}
                elif item.scene_id is not None:
                    inner |= self._scene_marks(item, depth + 1)
        rate = self._project.rate
        speed = clip.speed if clip.speed else Fraction(1)
        marks: set[int] = set()
        for frame in inner:
            local = (frame * rate.frame_duration - clip.source_in) / speed / rate.frame_duration
            for near in (math.floor(local) - 1, math.floor(local), math.ceil(local) + 1):
                if 0 <= near < clip.duration:
                    marks.add(clip.timeline_start + near)
        return marks

    @property
    def frames(self) -> frozenset[int]:
        """測るコマ"""
        return frozenset(self._plan)

    def measure(self, renderer: FrameRenderer, frame: int, canvas: tuple[int, int]) -> None:
        """``frame`` で測る字幕を測る ``canvas`` はレンダラの合成の大きさ"""
        # 係は時刻で替わる 前のコマの分を残すと、長い作品で測った時刻の数だけ溜まる
        self._walks.clear()
        for track, clip in self._plan.get(frame, ()):
            self._measure(
                renderer,
                self._project.timeline,
                track,
                clip,
                frame,
                frame,
                canvas,
                PlaneMap.identity(),
                (),
                0,
            )

    def _walk(self, timeline: Timeline, local: int, depth: int) -> PictureWalk:
        """``timeline`` の ``local`` のコマの係 字幕ごとに作ると、同じ分け方を字幕の数だけ繰り返す

        覚えるのはタイムラインの中の分け方だけ 置いたシーンの配置（``place``）は含まないので、同じ
        シーンを 2 か所に置いても、それぞれの所で測れる（#679 の審査）
        """
        # タイムラインは作品が持ち続けるので、測る間に番号が別の物へ使い回されることは無い
        key = (id(timeline), local, depth)
        walk = self._walks.get(key)
        if walk is None:
            walk = walk_of(self._project, timeline, local, depth=depth)
            self._walks[key] = walk
        return walk

    def _measure(
        self,
        renderer: FrameRenderer,
        timeline: Timeline,
        track: Track,
        clip: Clip,
        local: int,
        frame: int,
        canvas: tuple[int, int],
        place: PlaneMap,
        scenes: tuple[str, ...],
        depth: int,
    ) -> None:
        """``timeline`` の ``local`` のコマに描く ``clip`` を測る ``place`` は外側の配置

        置いたシーンは、中の時刻へ直して中の字幕を探す 中の字幕の位置は、シーンの絵を
        外側のクリップの配置（位置・大きさ・回転・グループ制御）で動かした所で測る
        レンダラと同じく、シーンは画面と同じ大きさの絵に描いてから 1 本のクリップとして置く
        """
        stages = self._walk(timeline, local, depth).stages(track.id)
        if not stages:
            return
        if clip.scene_id is not None:
            scene = self._project.find_scene(clip.scene_id)
            # まとめた絵の中に置いたシーンは、まとめた段の数だけ深い所で描く
            drawn_at = depth + len(stages) - 1
            if scene is None or drawn_at >= MAX_SCENE_DEPTH:
                return
            inside = canvas_map(self._project, stages, local, canvas)
            if inside is None:
                return
            inner_frame = seconds_to_frame(
                clip.picture_time(local - clip.timeline_start, self._project.rate),
                self._project.rate,
            )

            outer = inside.then(place)
            for inner_track in scene.timeline.active_picture_tracks():
                inner = inner_track.clip_at(inner_frame)
                if inner is None or not inner.enabled:
                    continue
                if not self._project.draws_picture(inner_track, inner):
                    continue
                if _is_text(inner) or inner.scene_id is not None:
                    self._measure(
                        renderer,
                        scene.timeline,
                        inner_track,
                        inner,
                        inner_frame,
                        frame,
                        canvas,
                        outer,
                        (*scenes, str(clip.id)),
                        drawn_at + 1,
                    )
            return
        extent = renderer.content_extent(clip, local)
        if extent is None:
            return
        outline = placed_outline(self._project, clip, stages, local, canvas=canvas, extent=extent)
        if outline is None:
            return
        # カメラの後ろへ回った隅は画面の無限遠へ伸び、はみ出しの量を決められない
        points = [at for point in outline.corners if (at := place.apply(point)) is not None]
        if len(points) < len(outline.corners):
            return
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        self._note(clip, frame, (min(xs), min(ys), max(xs), max(ys)), canvas, scenes)

    def _note(
        self,
        clip: Clip,
        frame: int,
        box: tuple[float, float, float, float],
        canvas: tuple[int, int],
        scenes: tuple[str, ...] = (),
    ) -> None:
        width, height = canvas
        left, top, right, bottom = box
        margin_x = width * self._limits.safe_margin
        margin_y = height * self._limits.safe_margin
        # 画面の Y は下が正（合成の画素） 上へはみ出すと top が小さくなる
        overs = {
            "左": margin_x - left,
            "右": right - (width - margin_x),
            "上": margin_y - top,
            "下": bottom - (height - margin_y),
        }
        beyond = max(-left, right - width, -top, bottom - height) > _SLACK
        sides = {side for side, amount in overs.items() if amount > _SLACK}
        # 同じシーンを 2 か所に置けば、中の同じ字幕も 2 か所に出る 置いた所ごとに分けて数える
        seen = self._seen.setdefault("/".join((*scenes, str(clip.id))), _Seen(clip, scenes))
        seen.boxes.append(box)
        if not sides:
            return
        # 合成の画素を画面（プロジェクトの解像度）の画素へ戻して返す 画質を落として測っても、
        # 人が設定の欄で直す値と同じ尺度で読めるように
        scale = self._project.settings.width / max(width, 1)
        area = max((right - left) * (bottom - top), 1e-9)
        inside_w = max(0.0, min(right, width) - max(left, 0.0))
        inside_h = max(0.0, min(bottom, height) - max(top, 0.0))
        if seen.first is None:
            seen.first = frame
        seen.last = max(seen.last, frame)
        seen.worst = max(seen.worst, max(overs.values()) * scale)
        seen.sides |= sides
        seen.beyond = seen.beyond or beyond
        seen.visible = min(seen.visible, inside_w * inside_h / area)

    def runs(self) -> list[Run]:
        found: list[Run] = []
        for seen in self._seen.values():
            if seen.first is None:
                continue
            values: dict[str, float | int | str | bool] = {}
            if seen.scenes:
                # 字幕を直すには、そのシーンを開く（set_active_scene） 外側の配置で切れているなら
                # 置いたシーンのクリップを動かす どちらでも直せるよう、置いた所も添える
                values["in_scene_clip"] = seen.scenes[0]
            spread = max(
                (
                    max(abs(a[i] - b[i]) for i in range(4))
                    for a, b in zip(seen.boxes, seen.boxes[1:], strict=False)
                ),
                default=0.0,
            )
            found.append(
                Run(
                    TEXT_OVERFLOW,
                    seen.first,
                    seen.last + 1,
                    {
                        "overflow_px": math.ceil(seen.worst),
                        "sides": "・".join(side for side in "左右上下" if side in seen.sides),
                        "visible_percent": round(seen.visible * 100.0, 1),
                        "beyond_screen": seen.beyond,
                        "moving": spread > _MOVING,
                        "text": _text_of(seen.clip),
                        **values,
                    },
                    clip_ids=(str(seen.clip.id),),
                )
            )
        return found
