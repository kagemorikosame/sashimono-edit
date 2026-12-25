"""プリセットとエイリアスの見本の絵（#277）

見本は保存した中身から置いて描く 前は名前だけのメニューで、当ててから見た目を確かめていた
"""

from __future__ import annotations

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from sashimono.core.commands.fixed import with_fixed_items
from sashimono.core.io.aliases import Alias
from sashimono.core.io.presets import Preset
from sashimono.core.model import AnimatedValue, Clip, Effect
from sashimono.effects import registry
from sashimono.effects.sources import TEXT
from sashimono.engine.render.look_preview import (
    SAMPLE_TEXT,
    LookPicture,
    LookRenderer,
    LookWorker,
    crop_to_content,
    sample_project,
)
from tests.waiting import GUARD_SECONDS, wait_until


def _clip(text: str = "見出し", duration: int = 60) -> Clip:
    return with_fixed_items(
        Clip(timeline_start=0, duration=duration, source=TEXT.create(text=text)), picture=True
    )


class TestSampleProject:
    def test_an_effect_only_preset_is_shown_on_sample_text(self) -> None:
        # 文字を持たないプリセット（前の版の物・エフェクトだけの物）は、見本の文字に当てる
        # 何も無い所へ当てると、グローだけのプリセットの見本が空になる
        preset = Preset(name="光", effects=(Effect(kind="glow"),))
        project, frame = sample_project(preset)
        ((clip,),) = [track.clips for track in project.timeline.tracks if track.clips]
        assert clip.source is not None
        assert clip.source.params["text"] == SAMPLE_TEXT
        assert [e.kind for e in clip.effects if not e.fixed] == ["glow"]
        assert frame == clip.duration // 2

    def test_a_preset_shows_its_own_text_and_position(self) -> None:
        # 見本は当て方の設定に関係なく、保存した見た目そのもの（文字も位置も）
        source = TEXT.create(text="保存した文字", pos_x=AnimatedValue(300.0))
        clip = with_fixed_items(Clip(timeline_start=0, duration=90, source=source), picture=True)
        project, frame = sample_project(Preset.capture("見出し", clip))
        drawn = next(track.clips[0] for track in project.timeline.tracks if track.clips)
        assert drawn.source is not None
        assert drawn.source.params["text"] == "保存した文字"
        assert drawn.source.params["pos_x"] == AnimatedValue(300.0)
        assert frame == 45

    def test_an_alias_is_placed_as_it_is(self) -> None:
        # エイリアスの文字や長さを見本の側で差し替えると、棚の見本が置いたときの見た目と違って見える
        alias = Alias.of("テロップ", _clip("置く文字", duration=40))
        project, frame = sample_project(alias)
        drawn = next(track.clips[0] for track in project.timeline.tracks if track.clips)
        assert drawn.source == alias.clip.source
        assert frame == 20


class TestCrop:
    def test_nothing_visible_keeps_the_whole_frame(self) -> None:
        # 何も見えない見本を空と知らせないと、棚のヒントに「見本のコマに見える物がない」が出ず、
        # 透明な見本が壊れて見える
        image = np.zeros((1080, 1920, 4), dtype=np.uint8)
        cropped, empty = crop_to_content(image)
        assert empty
        assert cropped.shape == image.shape

    def test_a_small_mark_is_not_blown_up_to_the_whole_tile(self) -> None:
        # 字幕のような小さな物を見本いっぱいに広げると、実際の大きさの感じが分からない
        image = np.zeros((1080, 1920, 4), dtype=np.uint8)
        image[900:920, 950:970] = 255
        cropped, empty = crop_to_content(image)
        assert not empty
        height, width = cropped.shape[:2]
        assert width >= 1920 // 3
        assert width / height == pytest.approx(16 / 9, abs=0.02)
        # 切り出しの中に物が入っている
        assert cropped[:, :, 3].max() == 255

    def test_the_crop_stays_inside_the_frame(self) -> None:
        # 切り出しが画面の外へはみ出すと、端に置いたロゴの見本が欠けたり空になったりする
        image = np.zeros((1080, 1920, 4), dtype=np.uint8)
        image[0:10, 1900:1920] = 255
        cropped, _ = crop_to_content(image)
        assert cropped[:, :, 3].max() == 255
        assert cropped.shape[0] <= 1080 and cropped.shape[1] <= 1920


class TestSimple:
    def test_text_is_drawn_without_a_gpu(self) -> None:
        # GPU が使えない機械で文字が描けないと、プリセットとエイリアスの棚の見本が全部空になる
        picture = LookRenderer(gpu=False).render(Preset.capture("見出し", _clip()))
        assert picture.simple
        assert not picture.empty
        assert picture.image[:, :, 3].max() > 0


def test_stopping_drops_the_queue_instead_of_drawing_it_all(
    qt_application: QApplication,
) -> None:
    # 止まれの合図を列の末尾に入れるだけだと、数百件頼んだ後に設定を変える・閉じると、
    # 残りを全部描き終えるまで画面のスレッドが止まった 時間ではなく描いた数で見る
    # 1 枚目を描いた所で走り係を止めておき、列を空にし終えてから放す 放っておくと、
    # 1 枚目の知らせから stop を呼ぶまでの間に遅い機械（macOS の CI）で 30 枚を越えて描き、
    # 捨てる作りが正しくても落ちた（#635） 止めておけば描けるのは止める前の 1 枚だけで、
    # 列を捨て損ねたときだけ 2 枚目以降が描かれる
    import threading

    from PySide6.QtCore import Qt

    worker = LookWorker(gpu=False)
    drawn: list[str] = []
    release = threading.Event()
    signalled = threading.Event()
    requests = worker._requests

    class Watched:
        """止まれの合図（None）が列へ入ったことを知らせる列

        列の長さで見ると、残りが 1 つのとき合図か捨て損ねた最後の頼みかを見分けられず、
        捨て終える前に放して 2 枚目を描かせうる 合図を入れた時点なら、捨てる作りは
        もう列を空にし終えている
        """

        def put(self, request: object) -> None:
            requests.put(request)  # type: ignore[arg-type]
            if request is None:
                signalled.set()

        def get(self) -> object:
            return requests.get()

        def get_nowait(self) -> object:
            return requests.get_nowait()

    worker._requests = Watched()  # type: ignore[assignment]

    def hold(key: str, _result: object) -> None:
        drawn.append(key)
        # 知らせは走り係のスレッドで直に届く（DirectConnection） ここで待てば次の頼みを取らない
        release.wait(GUARD_SECONDS)

    worker.drawn.connect(hold, Qt.ConnectionType.DirectConnection)
    worker.start()
    preset = Preset.capture("見出し", _clip())
    for number in range(300):
        worker.submit(str(number), preset)
    stopper = threading.Thread(target=worker.stop)
    try:
        # 1 枚目が描けるまでの時間は機械の速さで変わる 秒で区切らず、描けた知らせを待つ（#405）
        wait_until(lambda: bool(drawn), "1 枚目の見本", pause=0.001)
        # stop は走り係の終わりを待つので、止めてある間は別のスレッドから呼ぶ
        stopper.start()
        # 合図が入ってから放す 捨てずに合図を末尾へ足すだけの崩れでも合図は入るので、
        # そこで放して残りを描かせ、描いた数で落とす
        assert signalled.wait(GUARD_SECONDS), "stop が止まれの合図を入れない"
    finally:
        release.set()
        # 途中で落ちても走り係を残さない 残すと後の試験の間も描き続け、終わりに Qt が落ちる
        if stopper.ident is None:
            worker.stop()
        else:
            stopper.join(GUARD_SECONDS)
    qt_application.processEvents()
    assert drawn == ["0"]


def test_the_rain_limit_reaches_the_renderer(monkeypatch: pytest.MonkeyPatch) -> None:
    # 渡さないと、棚の見本だけが雨を書き出しと同じ回数に分けて描き、プレビューの設定が効かない
    from sashimono.engine.render import renderer as renderer_module

    seen: list[object] = []

    class Renderer:
        def __init__(self, _project: object, **options: object) -> None:
            seen.append(options.get("rain_passes"))

        def set_project(self, _project: object) -> None:
            pass

        def render(self, _frame: int, *, transparent: bool) -> np.ndarray:
            return np.zeros((1080, 1920, 4), dtype=np.uint8)

        def close(self) -> None:
            pass

    monkeypatch.setattr(renderer_module, "FrameRenderer", Renderer)
    look = LookRenderer(gpu=True, rain_passes=2)
    look.render(Preset.capture("見出し", _clip()))
    look.close()
    assert seen == [2]


@pytest.mark.usefixtures("gpu")
def test_closing_the_renderer_hands_the_lua_back() -> None:
    # 返さないと、配布物の DLL を読んだランタイム（手放せない）が描画係の数だけ積み上がる
    # 書き出し 20 回で 5.9GB 増えた
    from sashimono.engine.render.renderer import FrameRenderer

    project, _ = sample_project(Preset.capture("見出し", _clip()))
    renderer = FrameRenderer(project)
    closed: list[bool] = []

    class Stage:
        def close(self) -> None:
            closed.append(True)

    renderer._scripts = Stage()  # type: ignore[assignment]
    renderer.close()
    assert closed == [True]


@pytest.mark.usefixtures("gpu")
class TestGpu:
    def test_effects_reach_the_picture(self) -> None:
        # 簡易の描き方ではグローが出ない GPU の見本はグローの分だけ見える所が広がる
        glow = registry.require("glow").create()
        plain = Preset.capture("素", _clip())
        glowing = Preset.capture("光", _clip(), category="ユーザー")
        glowing = Preset(
            name="光",
            source=glowing.source,
            effects=(glow,),
            fixed=glowing.fixed,
            span=glowing.span,
        )
        renderer = LookRenderer(gpu=True)
        try:
            without = renderer.render(plain)
            with_glow = renderer.render(glowing)
        finally:
            renderer.close()
        assert not without.simple and not with_glow.simple
        visible = (without.image[:, :, 3] > 8).sum() / without.image[:, :, 3].size
        visible_glow = (with_glow.image[:, :, 3] > 8).sum() / with_glow.image[:, :, 3].size
        assert visible_glow > visible

    def test_the_backdrop_is_left_transparent(self) -> None:
        # 黒を焼き込むと、明るい地や市松で見たときに黒い四角が出る
        renderer = LookRenderer(gpu=True)
        try:
            picture = renderer.render(Preset.capture("見出し", _clip()))
        finally:
            renderer.close()
        assert picture.image[0, 0, 3] == 0

    def test_the_worker_draws_off_the_screen_thread(self, qt_application: QApplication) -> None:
        # 別のスレッドで GPU の見本が描けないと、棚を開いても見本が届かないか、
        # エフェクトの無い簡易の絵だけが並ぶ
        worker = LookWorker(gpu=True)
        received: list[tuple[str, object]] = []
        worker.drawn.connect(lambda key, result: received.append((key, result)))
        worker.start()
        try:
            worker.submit("a", Preset.capture("見出し", _clip()))
            # 描ける時間は機械の速さで変わる 秒で区切らず、届くのを待つ（#405）
            wait_until(
                lambda: bool(received),
                "見本の絵",
                step=qt_application.processEvents,
                pause=0.01,
            )
        finally:
            worker.stop()
        ((key, result),) = received
        assert key == "a"
        assert isinstance(result, LookPicture)
        assert not result.simple
