"""先読みを別のスレッドで描く（Issue #56 の 3）

壊れ方はどれも絵にしか出ず、しかも当たったコマだけに出るので目では気付きにくい

- 共有したテクスチャを描き終える前に渡す 画面に描きかけの絵や、前のコマが出る
- 編集の後に、古いプロジェクトで描いた絵を渡す 直したのに直っていない絵が残る
- 走り係のデコーダを画面の側からも触る 同じデコーダを 2 スレッドが進めて絵が飛ぶ
- 止めるときに走り係を待たない デコーダと GL の資源を掴んだままスレッドが消える
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar

import numpy as np
import pytest
from OpenGL import GL
from PySide6.QtCore import QCoreApplication

from sashimono.core.commands import (
    AddClip,
    AddMedia,
    AddScene,
    AddTrack,
    InScene,
    insert_scene,
    new_scene,
)
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    GeneratedSource,
    Keyframe,
    MediaId,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.engine.decode import VideoDecoder, probe_media
from sashimono.engine.gpu import Framebuffer, OffscreenGLContext
from sashimono.engine.render import FULL_QUALITY, FrameRenderer, Invalidation
from sashimono.engine.render import background as background_module
from sashimono.engine.render.background import WAIT_FOR_WORKER_S, BackgroundPrefetch, _Worker
from sashimono.engine.render.prefetch import PreviewCache
from sashimono.ui.preview import SLOW_FRAME_MS
from tests.media_fixtures import make_sample
from tests.platform_skips import SLOW, assert_same_picture, require_hardware_gl, same_picture
from tests.waiting import GUARD_SECONDS, wait_until

pytestmark = pytest.mark.usefixtures("gpu")

SIZE = 64
SETTINGS = ProjectSettings(width=SIZE, height=SIZE, frame_rate=FrameRate(30))
VIEWPORT = (0, 0, SIZE, SIZE)
FRAME_BYTES = SIZE * SIZE * 4


@pytest.fixture
def screen_context() -> Iterator[OffscreenGLContext]:
    """画面の側のコンテキストの代わり 走り係はこれと共有する"""
    context = OffscreenGLContext()
    yield context
    context.release()


def _gray_project(level: float = 0.5, frames: int = 40) -> Project:
    """コマごとに薄さが変わる中間色 どのコマの絵かを画素で見分けるため"""
    track = Track(TrackKind.VIDEO, "V1")
    project = AddTrack(track).apply(Project.create(SETTINGS))
    source = GeneratedSource(
        kind="shape", params={"shape": "background", "color": (level, level, level, 1.0)}
    )
    fading = AnimatedValue(
        keyframes=(Keyframe(frame=0, value=1.0), Keyframe(frame=frames - 1, value=0.1))
    )
    clip = Clip(timeline_start=0, duration=frames, source=source, opacity=fading)
    return AddClip(track.id, clip).apply(project)


def _start(
    project: Project,
    share: OffscreenGLContext,
    frames: int,
    *,
    playhead: int = 0,
    on_failed: Callable[[object, str], None] | None = None,
    on_ended: Callable[[object, str], None] | None = None,
) -> BackgroundPrefetch:
    return BackgroundPrefetch(
        project,
        share=share.context,
        quality=FULL_QUALITY,
        proxies=None,
        decode_threads=1,
        budget_bytes=FRAME_BYTES * frames,
        playhead=playhead,
        on_failed=on_failed,
        on_ended=on_ended,
    )


def _wait_until(condition: Callable[[], bool]) -> None:
    """走り係からの合図は画面のスレッドのイベントループで届くので、回しながら待つ

    上限は止まったままの崩れを見つけるためだけ（:data:`~tests.waiting.GUARD_SECONDS`）
    10 秒のように区切ると、混んだ機械で中身が正しくても落ちる
    """
    wait_until(condition, "走り係の仕事", step=QCoreApplication.processEvents)


_T = TypeVar("_T")


class _WatchedChange(threading.Condition):
    """画面の側が走り係を待ち始めたことと、待つ上限を知らせる（貯めた絵の一覧の ``changed``）

    待ち始めたことを出来事で受け取れば、走り係を「画面の側が待っている間に描き終える」所へ
    確かに置ける 時間で並べると、混んだ機械では待つ前に描き終えたり、待ちの上限を越えたりする
    """

    def __init__(self, lock: threading.Lock, waiting: threading.Event) -> None:
        super().__init__(lock)
        self.waiting = waiting
        self.timeouts: list[float | None] = []

    def wait_for(self, predicate: Callable[[], _T], timeout: float | None = None) -> _T:
        self.timeouts.append(timeout)
        self.waiting.set()
        return super().wait_for(predicate, timeout)


def _watch_waiting(background: BackgroundPrefetch, waiting: threading.Event) -> _WatchedChange:
    """``background`` の一覧の ``changed`` を見張る物に替える 同じ鍵を使うので中身は同じ"""
    shelf = background._shelf
    watched = _WatchedChange(shelf.lock, waiting)
    with shelf.lock:
        shelf.changed = watched
    return watched


def _read(surface: Framebuffer) -> np.ndarray:
    GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, surface.handle)
    GL.glPixelStorei(GL.GL_PACK_ALIGNMENT, 1)
    raw = GL.glReadPixels(0, 0, surface.width, surface.height, GL.GL_RGBA, GL.GL_UNSIGNED_BYTE)
    image = np.frombuffer(raw, dtype=np.uint8).reshape(surface.height, surface.width, 4)
    return np.ascontiguousarray(image)


class _Screen:
    """画面の側 自分のレンダラと、出す先の描画先を持つ"""

    def __init__(self, project: Project, context: OffscreenGLContext) -> None:
        self.context = context
        self.renderer = FrameRenderer(project, context=context)
        with context:
            self.target = Framebuffer(SIZE, SIZE, internal_format=GL.GL_RGBA8)

    def direct(self, frame: int, project: Project | None = None) -> np.ndarray:
        """その場で描いた絵"""
        with self.context:
            if project is not None:
                self.renderer.set_project(project)
            self.renderer.compose(frame)
            self.renderer.compositor.present(self.target.handle, VIEWPORT)
            return _read(self.target)

    def shown(self, background: BackgroundPrefetch, frame: int) -> np.ndarray | None:
        """走り係が貯めた絵を出したもの 貯まっていなければ ``None``"""
        with self.context:
            if not background.show(frame, self.renderer.compositor, self.target.handle, VIEWPORT):
                return None
            return _read(self.target)

    def close(self) -> None:
        with self.context:
            self.target.release()
        self.renderer.close()


@pytest.fixture
def screen(screen_context: OffscreenGLContext) -> Iterator[_Screen]:
    made = _Screen(_gray_project(), screen_context)
    yield made
    made.close()


class TestWhatItHandsOver:
    def test_the_frames_match_a_direct_render(
        self, screen_context: OffscreenGLContext, screen: _Screen
    ) -> None:
        """貯めた絵を出すと、その場で描いた絵と画素まで同じ

        共有したテクスチャは、書いた側が描き終える前に読むと中身が保証されない
        走り係が ``glFinish`` を省くと、描きかけの絵や空の絵が出る
        """
        background = _start(_gray_project(), screen_context, 8)
        try:
            _wait_until(lambda: background.cached == frozenset(range(8)))
            first = screen.shown(background, 0)
            later = screen.shown(background, 5)
        finally:
            background.close()
        assert first is not None and later is not None
        assert_same_picture(first, screen.direct(0))
        assert_same_picture(later, screen.direct(5))
        # 取り違えたら気付けるように、2 つのコマは別の絵であることも押さえる
        assert not np.array_equal(first, later)

    def test_an_edit_never_hands_over_an_old_frame(
        self, screen_context: OffscreenGLContext, screen: _Screen
    ) -> None:
        """編集したその場から、出せる絵はどれも直した後の絵 古い絵は 1 枚も出さない

        走り係が頼みを受け取るのを待ってから外すと、その間の描き直しで直す前の絵が出る
        貯めた絵が空かは見ない 走り係は直した後の絵をすぐ描いて載せるので、空かどうかは
        走り係の進み具合で変わり、混んだ CI で揺れた（PR #565 の CodeRabbit の指摘）
        """
        background = _start(_gray_project(0.5), screen_context, 4)
        try:
            _wait_until(lambda: len(background.cached) == 4)
            edited = _gray_project(0.8)
            expected = {frame: screen.direct(frame, edited) for frame in range(4)}
            background.set_project(edited, Invalidation.all())
            # 直した直後 出せる物があれば、どれも直した後の絵
            for frame in range(4):
                early = screen.shown(background, frame)
                assert early is None or same_picture(early, expected[frame]), frame
            _wait_until(lambda: len(background.cached) == 4)
            # 貯め直した後 4 枚とも直した後の絵
            later = {frame: screen.shown(background, frame) for frame in range(4)}
        finally:
            background.close()
        for frame, shown in later.items():
            assert shown is not None and same_picture(shown, expected[frame]), frame

    def test_a_frame_drawn_across_an_edit_is_not_handed_over(
        self,
        screen_context: OffscreenGLContext,
        screen: _Screen,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """描いている最中に編集が入ったら、その絵は渡さない

        走り係は古いプロジェクトで描き始めている そのまま載せると、編集で外した
        はずのコマに、直す前の絵が戻ってくる
        """
        started = threading.Event()
        resume = threading.Event()
        original = FrameRenderer.compose

        def held(renderer: FrameRenderer, frame: int, **options: Any) -> None:
            if threading.current_thread() is not threading.main_thread() and not resume.is_set():
                started.set()
                resume.wait(GUARD_SECONDS)
            original(renderer, frame, **options)

        # 描き終えて載せるかどうか決めた直後で走り係を止める 止めないと、次に受け取る
        # 編集の頼みがすぐに古い絵を外すので、古い絵が出ている間を見逃す
        published = threading.Event()
        proceed = threading.Event()
        original_publish = _Worker._publish

        def paused(worker: _Worker, frame: int, cache: PreviewCache) -> None:
            original_publish(worker, frame, cache)
            if not published.is_set():
                published.set()
                proceed.wait(GUARD_SECONDS)

        monkeypatch.setattr(FrameRenderer, "compose", held)
        monkeypatch.setattr(_Worker, "_publish", paused)
        background = _start(_gray_project(0.5), screen_context, 1)
        try:
            assert started.wait(GUARD_SECONDS)
            edited = _gray_project(0.8)
            background.set_project(edited, Invalidation.all())
            resume.set()
            assert published.wait(GUARD_SECONDS)
            stale = screen.shown(background, 0)
            proceed.set()
            _wait_until(lambda: background.cached == frozenset({0}))
            shown = screen.shown(background, 0)
        finally:
            resume.set()
            proceed.set()
            background.close()
        assert stale is None, "編集の前に描いた絵を渡している"
        assert shown is not None
        assert_same_picture(shown, screen.direct(0, edited))


class TestWaitingForTheWorker:
    def test_a_frame_the_worker_is_about_to_finish_is_waited_for(
        self,
        screen_context: OffscreenGLContext,
        screen: _Screen,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """走り係がすぐ描き終えるコマは待って受け取る

        待たずに画面の側でも描くと、同じコマを 2 つのスレッドで描いて取り合う
        走り係は描き終えた後、画面の側が待ち始めるまで載せずにおく 時間（描く前に 0.05 秒
        眠る）で並べると、混んだ機械では描き終わりが待ちの上限（0.2 秒）を越え、待つ作りでも
        落ちた（#646 #649 #652） 待ちの上限は、ここでは止まったままの崩れを見る長さにする
        上限で諦めることは :meth:`test_a_slow_worker_is_not_waited_for_past_the_frame_budget` が見る
        """
        require_hardware_gl(SLOW)
        started = threading.Event()
        waiting = threading.Event()
        original = FrameRenderer.compose

        def finishing(renderer: FrameRenderer, frame: int, **options: Any) -> None:
            if threading.current_thread() is threading.main_thread():
                original(renderer, frame, **options)
                return
            started.set()
            original(renderer, frame, **options)
            # 描き終えた 載せるのは画面の側が待ち始めてから（待たない作りなら、ここで止まった
            # まま画面の側が諦め、試験の終わりに ``waiting`` を立てて放す）
            waiting.wait(GUARD_SECONDS)

        monkeypatch.setattr(FrameRenderer, "compose", finishing)
        monkeypatch.setattr(background_module, "WAIT_FOR_WORKER_S", GUARD_SECONDS)
        background = _start(_gray_project(), screen_context, 1)
        watched = _watch_waiting(background, waiting)
        try:
            assert started.wait(GUARD_SECONDS)
            shown = screen.shown(background, 0)
        finally:
            waiting.set()
            background.close()
        assert shown is not None, "描き終わる直前のコマを待たずに諦めた"
        assert watched.timeouts, "走り係が描いている最中のコマを待たなかった"

    def test_a_slow_worker_is_not_waited_for_past_the_frame_budget(
        self,
        screen_context: OffscreenGLContext,
        screen: _Screen,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """走り係がなかなか描き終えないなら、上限で諦めて画面の側で描く

        待つ間は画面のスレッドが止まり、クリックもキーも受け付けない 上限が
        長いと、走り係が固まったときに操作がその間ずっと止まる
        上限は待つ所へ渡した値で見る 掛かった時間の上で見ると、混んだ機械ではスレッドが
        起きるのが遅れて越え、正しい作りでも落ちる 待ったことは時間の下で見る（混むと
        延びるだけで縮まない）
        """
        started = threading.Event()
        resume = threading.Event()
        original = FrameRenderer.compose

        def stuck(renderer: FrameRenderer, frame: int, **options: Any) -> None:
            if threading.current_thread() is not threading.main_thread() and not resume.is_set():
                started.set()
                resume.wait(GUARD_SECONDS)
            original(renderer, frame, **options)

        monkeypatch.setattr(FrameRenderer, "compose", stuck)
        background = _start(_gray_project(), screen_context, 1)
        watched = _watch_waiting(background, threading.Event())
        try:
            assert started.wait(GUARD_SECONDS)
            began = time.perf_counter()
            shown = screen.shown(background, 0)
            waited = time.perf_counter() - began
        finally:
            resume.set()
            background.close()
        assert shown is None, "描けていないコマを出したことになっている"
        assert watched.timeouts == [WAIT_FOR_WORKER_S], "走り係を上限なしか別の上限で待った"
        # 上限は先読みをやめる目安の 1 コマ（画面の側）に収める 越えると、固まった走り係を
        # 待つ間に、先読みを切ったときより長く操作が止まる
        assert WAIT_FOR_WORKER_S * 1000 <= SLOW_FRAME_MS
        assert waited >= WAIT_FOR_WORKER_S * 0.9, "走り係を待たずに諦めた"


class TestWhoTouchesTheDecoders:
    def test_each_decoder_stays_on_one_thread(
        self,
        screen_context: OffscreenGLContext,
        media_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """画面の側と走り係が同じ素材を読んでも、同じデコーダは触らない

        同じデコーダを 2 スレッドから進めると、読み位置が食い違って絵が飛ぶ（PR #98）
        レンダラごとに自分のデコーダを開くので、1 つのデコーダは 1 つのスレッドだけが触る
        """
        project = _video_project(media_dir, "background.mp4")
        guard = threading.Lock()
        threads: dict[int, set[int]] = {}
        busy: set[int] = set()
        overlapped: list[int] = []
        original = VideoDecoder.frame_at

        def watched(decoder: VideoDecoder, when: object) -> object:
            key = id(decoder)
            with guard:
                if key in busy:
                    overlapped.append(key)
                busy.add(key)
                threads.setdefault(key, set()).add(threading.get_ident())
            try:
                return original(decoder, when)  # type: ignore[arg-type]
            finally:
                with guard:
                    busy.discard(key)

        monkeypatch.setattr(VideoDecoder, "frame_at", watched)
        drawn = _Screen(project, screen_context)
        background = _start(project, screen_context, 30)
        try:
            # 画面の側も同じ素材を同時に描く 貯まっていないコマをその場で描くのと同じ
            for frame in range(30):
                drawn.direct(frame)
            _wait_until(lambda: len(background.cached) == 30)
        finally:
            background.close()
            drawn.close()
        assert overlapped == [], "同じデコーダを 2 つのスレッドが同時に進めた"
        assert threads, "デコーダを 1 度も通っていない（見張りが外れている）"
        assert all(len(ids) == 1 for ids in threads.values()), "1 つのデコーダを 2 スレッドが触った"
        assert len({next(iter(ids)) for ids in threads.values()}) == 2, (
            "画面の側と走り係の両方が読んでいない"
        )


def _video_project(media_dir: Path, name: str) -> Project:
    sample = make_sample(media_dir, name, width=64, height=64, audio=False)
    media = probe_media(sample.path)
    track = Track(TrackKind.VIDEO, "V1")
    project = AddMedia(media).apply(Project.create(SETTINGS))
    project = AddTrack(track).apply(project)
    return AddClip(track.id, Clip(timeline_start=0, duration=40, media_id=media.id)).apply(project)


def _nested_video_project(media_dir: Path, name: str, *, at_frame: int) -> Project:
    """素材を入れたシーンを ``at_frame`` から置いたプロジェクト

    外と中の時刻をずらす そろっていると、外のフレームのまま中の素材を頼む
    誤りでも、たまたま同じ時刻になって気付けない
    """
    sample = make_sample(media_dir, name, width=64, height=64, audio=False)
    media = probe_media(sample.path)
    project = AddMedia(media).apply(Project.create(SETTINGS))
    scene = new_scene(project, "中")
    project = AddScene(scene).apply(project)
    track = Track(TrackKind.VIDEO, "S1")
    project = InScene(scene.id, AddTrack(track)).apply(project)
    project = InScene(
        scene.id, AddClip(track.id, Clip(timeline_start=0, duration=40, media_id=media.id))
    ).apply(project)
    for command in insert_scene(project, scene.id, at_frame=at_frame, duration=40):
        project = command.apply(project)
    return project


class TestPriming:
    """再生を始めたときに、貯めた所の端を画面の側のデコーダで裏から読ませる"""

    def test_a_nested_scene_is_primed_at_its_own_time(
        self,
        screen_context: OffscreenGLContext,
        media_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """入れ子のシーンの中の素材も、シーンの中の時刻で裏から読ませる

        一番外のトラックだけを見ると、シーンの中の素材は端を越えた所で画面の
        スレッドが鍵フレームから読み直し、再生がそこで引っかかる 中の時刻を
        外の時刻のまま頼んでも、描くときに時刻が合わずに読み直しになる
        """
        project = _nested_video_project(media_dir, "prime-nested.mp4", at_frame=10)
        calls: list[threading.Thread] = []
        original = VideoDecoder.frame_at

        def recorded(decoder: VideoDecoder, when: object) -> object:
            calls.append(threading.current_thread())
            return original(decoder, when)  # type: ignore[arg-type]

        renderer = FrameRenderer(project, context=screen_context, decode_threads=2)
        try:
            with screen_context:
                renderer.compose(10)
            monkeypatch.setattr(VideoDecoder, "frame_at", recorded)
            renderer.prime(35)
            with screen_context:
                renderer.compose(35)
        finally:
            renderer.close()
        assert calls, "シーンの中の素材を読んでいない"
        assert all(thread is not threading.main_thread() for thread in calls), (
            "シーンの中の素材を、描くときに画面のスレッドで読み直している"
        )

    def test_the_primed_frame_is_decoded_off_the_screen_thread(
        self,
        screen_context: OffscreenGLContext,
        media_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """頼んだコマは裏で読まれ、描くときは受け取るだけ

        画面のスレッドで読み直すなら、頼んだ意味が無い（端で引っかかる所がそのまま残る）
        """
        project = _video_project(media_dir, "prime.mp4")
        calls: list[tuple[threading.Thread, object]] = []
        original = VideoDecoder.frame_at

        def recorded(decoder: VideoDecoder, when: object) -> object:
            calls.append((threading.current_thread(), when))
            return original(decoder, when)  # type: ignore[arg-type]

        renderer = FrameRenderer(project, context=screen_context, decode_threads=2)
        try:
            with screen_context:
                renderer.compose(0)
            monkeypatch.setattr(VideoDecoder, "frame_at", recorded)
            renderer.prime(30)
            with screen_context:
                renderer.compose(30)
        finally:
            renderer.close()
        assert calls, "頼んだコマを読んでいない"
        assert all(thread is not threading.main_thread() for thread, _ in calls), (
            "頼んだコマを、描くときに画面のスレッドで読み直している"
        )

    def test_nothing_runs_when_parallel_decoding_is_off(
        self,
        screen_context: OffscreenGLContext,
        media_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """並列デコードを 1 本にした人には、描く所のほかでデコードを走らせない"""
        project = _video_project(media_dir, "prime-off.mp4")
        calls: list[object] = []
        monkeypatch.setattr(VideoDecoder, "frame_at", lambda decoder, when: calls.append(when))
        renderer = FrameRenderer(project, context=screen_context, decode_threads=1)
        try:
            renderer.prime(30)
        finally:
            renderer.close()
        assert calls == []


class TestLifecycle:
    def test_closing_stops_the_thread_and_frees_the_frames(
        self, screen_context: OffscreenGLContext
    ) -> None:
        """閉じたらスレッドが終わり、貯めた絵の GPU のメモリも返る

        返さないと、プロジェクトを開き直すたびに 1GB ずつ掴んだまま増える
        """
        background = _start(_gray_project(), screen_context, 4)
        _wait_until(lambda: len(background.cached) == 4)
        with background._shelf.lock:
            textures = [surface.color for surface in background._shelf.frames.values()]
        background.close()
        assert not background.running
        assert background.cached == frozenset()
        with screen_context:
            assert not any(GL.glIsTexture(texture) for texture in textures), (
                "閉じた後もテクスチャが残っている"
            )
        # 2 度閉じても落ちない 窓を閉じる道と設定を切る道の両方から呼ばれる
        background.close()

    def test_closing_waits_for_the_frame_in_progress(
        self, screen_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """描いている最中に閉じても、描き終えてから走り係のスレッドで片付ける

        待たずに戻ると、画面の側がコンテキストを捨てた後に走り係が GL を触る
        レンダラを画面のスレッドで閉じると、走り係のデコーダを別のスレッドから触る
        待ったかは、閉じ終えた時に描き終わりの印が立っているかで見る 掛かった時間で見ると、
        混んだ機械では閉じ始めるのが遅れ、描きかけの残りが短くなって正しい作りでも落ちる
        描きかけを放すのは、閉じる所が走り係の終わりを待ち始めた（``QThread.wait`` を呼んだ）時
        決まった時間で放すと、閉じ始めるのが遅れた時に先に描き終わり、待たない作りでも通る
        """
        started = threading.Event()
        resume = threading.Event()
        finished = threading.Event()
        joining = threading.Event()
        original_wait = _Worker.wait
        closed_on: list[threading.Thread] = []
        original_compose = FrameRenderer.compose
        original_close = FrameRenderer.close

        def slow(renderer: FrameRenderer, frame: int, **options: Any) -> None:
            started.set()
            # 閉じる頼みを出した後に放す 放す前に閉じ終えていれば、待たずに戻った
            resume.wait(GUARD_SECONDS)
            original_compose(renderer, frame)
            finished.set()

        def recorded(renderer: FrameRenderer) -> None:
            closed_on.append(threading.current_thread())
            original_close(renderer)

        def joined(worker: _Worker, *args: Any) -> bool:
            joining.set()
            return bool(original_wait(worker, *args))

        def release_when_joining() -> None:
            if joining.wait(GUARD_SECONDS):
                resume.set()

        monkeypatch.setattr(FrameRenderer, "compose", slow)
        monkeypatch.setattr(FrameRenderer, "close", recorded)
        monkeypatch.setattr(_Worker, "wait", joined)
        background = _start(_gray_project(), screen_context, 4)
        assert started.wait(GUARD_SECONDS)
        # 閉じる所が走り係を待ち始めたら、別のスレッドから放す 待っていれば、放すまで戻らない
        releaser = threading.Thread(target=release_when_joining)
        releaser.start()
        try:
            background.close()
            hooked = joining.is_set()
            closed_before_release = not resume.is_set()
        finally:
            joining.set()
            resume.set()
            releaser.join()
        assert hooked and not closed_before_release, "描いている最中の走り係を待たずに戻った"
        assert finished.is_set(), "描いている最中の走り係を待たずに戻った"
        assert not background.running
        assert len(closed_on) == 1
        assert closed_on[0] is not threading.main_thread(), "レンダラを画面のスレッドで閉じた"


class TestWhenItRuns:
    def test_pausing_stops_new_frames(self, screen_context: OffscreenGLContext) -> None:
        """再生中は止める 出す側と同じ GPU を奪い合うと、いま出すコマが遅れる"""
        background = _start(_gray_project(), screen_context, 4)
        try:
            _wait_until(lambda: background.cached == frozenset(range(4)))
            background.set_paused(True)
            background.set_playhead(20)
            time.sleep(0.3)
            QCoreApplication.processEvents()
            assert background.cached == frozenset(range(4)), "止めたのに描き続けている"
            background.set_paused(False)
            _wait_until(lambda: background.cached == frozenset(range(20, 24)))
        finally:
            background.close()

    def test_a_smaller_budget_gives_frames_back(self, screen_context: OffscreenGLContext) -> None:
        # 減らしたのに掴んだままだと、ほかの作業のために減らした意味が無い
        background = _start(_gray_project(), screen_context, 6)
        try:
            _wait_until(lambda: len(background.cached) == 6)
            background.set_budget(FRAME_BYTES * 2, 0)
            _wait_until(lambda: background.cached == frozenset({0, 1}))
        finally:
            background.close()

    def test_proxies_dropped_before_a_failure_still_reach_the_screen(
        self, screen_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """描けなかったコマの途中で捨てた控えも、画面の側へ渡す（#127 のレビュー）

        渡さないと、壊れた控えを作り直す頼みが出ず、画面の側は同じ控えを使い続ける
        """
        dropped = MediaId("broken-proxy")

        def failing(renderer: FrameRenderer, frame: int, **options: Any) -> None:
            if threading.current_thread() is threading.main_thread():
                return
            renderer._discarded.add(dropped)
            raise RuntimeError("控えが壊れていた")

        monkeypatch.setattr(FrameRenderer, "compose", failing)
        reasons: list[str] = []
        background = _start(
            _gray_project(),
            screen_context,
            2,
            on_failed=lambda _, reason: reasons.append(reason),
        )
        try:
            _wait_until(lambda: bool(reasons))
            assert background.take_discarded() == {dropped}
        finally:
            background.close()

    @pytest.mark.parametrize("which", ["failed", "ended"])
    def test_a_worker_that_fails_at_once_is_still_heard(
        self, screen_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch, which: str
    ) -> None:
        """作り終える前に失敗した走り係の合図も届く

        合図を作った後につなぐと、先に出た合図は消える macOS の CI で 600 秒待って落ちた
        アプリでは、止まった走り係を待ち続けて先読みが戻らない
        """

        def failing(*_: Any, **__: Any) -> None:
            raise RuntimeError("描けない")

        # 1 コマ描けないだけなら「失敗」、レンダラを作れなければ「止まった」
        if which == "failed":
            monkeypatch.setattr(FrameRenderer, "compose", failing)
        else:
            monkeypatch.setattr(background_module, "FrameRenderer", failing)
        told = threading.Event()
        start = _Worker.start

        def started(worker: _Worker, *args: Any) -> None:
            # 走り係が合図を出し終えるまで、作る側を先へ進めない
            emit = getattr(worker, f"_{which}")

            def emitted(reason: str) -> None:
                emit(reason)
                told.set()

            setattr(worker, f"_{which}", emitted)
            start(worker, *args)
            assert told.wait(GUARD_SECONDS)

        monkeypatch.setattr(_Worker, "start", started)
        reasons: list[str] = []

        def heard(_: object, reason: str) -> None:
            reasons.append(reason)

        background = (
            _start(_gray_project(), screen_context, 2, on_failed=heard)
            if which == "failed"
            else _start(_gray_project(), screen_context, 2, on_ended=heard)
        )
        try:
            _wait_until(lambda: bool(reasons))
            assert "描けない" in reasons[0]
        finally:
            background.close()

    def test_a_failure_is_reported_and_tried_again_after_a_change(
        self, screen_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """描けなかったら伝えて止まり、次に何か変わったらまた試す

        黙って止まると先読みが効かない理由が分からない 失敗したまま回り続けると、
        同じ所で失敗し続けて CPU を食う
        """
        original = FrameRenderer.compose
        failures = [RuntimeError("デコーダが開けない")]

        def once(renderer: FrameRenderer, frame: int, **options: Any) -> None:
            if failures and threading.current_thread() is not threading.main_thread():
                raise failures.pop()
            original(renderer, frame, **options)

        monkeypatch.setattr(FrameRenderer, "compose", once)
        reasons: list[str] = []
        background = _start(
            _gray_project(),
            screen_context,
            2,
            on_failed=lambda _, reason: reasons.append(reason),
        )
        try:
            _wait_until(lambda: bool(reasons))
            assert "デコーダが開けない" in reasons[0]
            time.sleep(0.1)
            assert background.cached == frozenset(), "失敗した後も描き続けている"
            background.set_playhead(0)
            _wait_until(lambda: background.cached == frozenset({0, 1}))
        finally:
            background.close()
