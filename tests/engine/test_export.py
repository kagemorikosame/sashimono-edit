"""書き出し

実際にファイルを作って、読み直せることまで確かめる 書き出しは最後の工程なので、
ここが壊れていると編集作業がまるごと無駄になる
"""

from __future__ import annotations

import threading
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import av.codec.codec
import av.error
import av.video.codeccontext
import av.video.stream
import numpy as np
import pytest
from av.video.reformatter import ColorPrimaries, ColorRange, ColorTrc

from sashimono.core.commands import AddClip, AddTrack, Document, insert_media
from sashimono.core.model import (
    AnimatedValue,
    Blending,
    Clip,
    GeneratedSource,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.engine import encoders
from sashimono.engine.decode import VideoDecoder, probe_media
from sashimono.engine.encode import (
    COLOR_OPTIONS,
    MAX_PIPELINE_DEPTH,
    ExportError,
    ExportSettings,
    available_video_codecs,
    export_project,
    exporter,
)
from sashimono.engine.encoders import usable
from tests.color_bars import (
    AVCOL_SPC_BT709,
    BT709_YUV,
    COLORS,
    assert_close,
    bars,
    rgb_at_bars,
    yuv_at_bars,
)
from tests.encoder_probe_jobs import broken_driver_job
from tests.media_fixtures import SampleMedia, make_sample
from tests.platform_skips import same_picture

# 書き出しは内部で GL コンテキストを作って合成する GPU の無い環境では
# 作れても使えないので、失敗ではなく飛ばす
pytestmark = pytest.mark.usefixtures("gpu")


@pytest.fixture
def ready_project(sample_av: SampleMedia) -> Project:
    """映像 + 音声を 1 本置いた 320x240 / 30fps のプロジェクト"""
    document = Document(
        Project.create(ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)))
    )
    for command in insert_media(document.project, probe_media(sample_av.path)):
        document.execute(command)
    return document.project


@pytest.fixture
def silent_project(sample_long: SampleMedia) -> Project:
    """映像のみのプロジェクト 音声ストリームを作らない経路の確認用"""
    document = Document(
        Project.create(ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)))
    )
    for command in insert_media(document.project, probe_media(sample_long.path)):
        document.execute(command)
    return document.project


@pytest.fixture
def forget_probes(probe_here: None) -> None:
    """開けるかの答えを、試験の前後で忘れる 確かめはこのプロセスの中で行う

    答えはプロセスの中で覚えている 残すと、偽の答えが後の試験へ漏れて、
    本物の NVENC が「開けない」扱いになる 差し替えた偽のエンコーダは子のプロセスに届かない
    """


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch, forget_probes: None) -> list[str]:
    """開けない QSV を真似る 試しに開いたコーデックの名前を順に記録する

    この開発機と同じく、QSV は FFmpeg に入っているが ``avcodec_open2`` が 22 を返す
    ほかのコーデックは本物を開く
    """
    calls: list[str] = []
    real = encoders.probe_encoder

    def fake(name: str) -> None:
        calls.append(name)
        if name == "h264_qsv":
            raise av.error.ArgumentError(22, "Invalid argument")
        real(name)

    monkeypatch.setattr(encoders, "probe_encoder", fake)
    monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", ("h264_qsv", "libx264"))
    return calls


@pytest.fixture
def breaks_mid_way(monkeypatch: pytest.MonkeyPatch, forget_probes: None) -> list[str]:
    """3 コマ目で書けなくなる偽のエンコーダ（mpeg4 を使う）を、候補の先頭に置く

    GPU の駆動が書き出しの途中で断るのを真似る 開けるのは本物なので、2 コマ目までは
    実際に書いてから落ちる 返す一覧には書き出しの知らせ（notice）を入れる
    """

    class Breaking:
        """どのコマも断るストリーム エンコーダの失敗と同じ FFmpeg の例外を投げる"""

        def __init__(self, video: av.video.stream.VideoStream) -> None:
            self.codec_context = video.codec_context

        def encode(self, _frame: object) -> list[av.Packet[Any]]:
            raise av.error.ExternalError(-542398533, "偽の駆動の失敗")

    # 途中で断らせる mpeg4 と、落ちる先の libx264 の両方で本物が書ける機械でだけ確かめる
    # 書けない機械で落とすと、落ちた理由が「次の候補へ移らない」に見える
    for name in ("mpeg4", "libx264"):
        if not usable(name):
            pytest.skip(f"{name} で書けない")
    real = getattr(exporter, "_encode_frame", None)
    written = {"count": 0}

    def fake(video: av.video.stream.VideoStream, frame: object) -> list[av.Packet[Any]]:
        assert real is not None
        target: object = video
        if video.codec_context.name == "mpeg4" and frame is not None:
            written["count"] += 1
            if written["count"] >= 3:
                target = Breaking(video)
        packets: list[av.Packet[Any]] = real(target, frame)
        return packets

    monkeypatch.setattr(encoders, "probe_encoder", lambda name: None)
    monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", ("mpeg4", "libx264"))
    # 直す前の書き出しにはこの口が無い 無ければ差し込まずに mpeg4 のまま書き上がり、試験が落ちる
    monkeypatch.setattr(exporter, "_encode_frame", fake, raising=False)
    return []


def _encoder_of(path: Path) -> str:
    """書き出したファイルを作ったエンコーダ x264 はビットストリームに名前を残す"""
    return "libx264" if b"x264 - core" in path.read_bytes() else "libx264 以外"


class TestCodecs:
    def test_a_codec_that_does_not_open_is_not_offered(self, probed: list[str]) -> None:
        """入っているだけの QSV を候補に出さない（#67）

        出すと先頭に来て既定のコーデックになり、Intel の GPU が無い機械では
        書き出しを押した途端に失敗する
        """
        assert available_video_codecs() == ["libx264"]

    def test_each_codec_is_tried_only_once(self, probed: list[str]) -> None:
        """開けるかは 1 度だけ試して覚える

        毎回試すと、書き出しの画面を開くたびに NVENC を開く 100 ms 待たされる
        """
        available_video_codecs()
        available_video_codecs()
        assert probed == ["h264_qsv", "libx264"]

    def test_a_small_probe_does_not_drop_a_working_nvenc(self, forget_probes: None) -> None:
        """試しに開く大きさが小さすぎて、使える NVENC まで外すことがない

        NVENC は 64x64 を断る 試す大きさをそこまで縮めると、GPU で書き出せる機械でも
        CPU の libx264 しか選べなくなる
        """
        # 入っていても GPU が無ければ開けない それは環境の都合なので、
        # 書き出しでよく使う 1080p で開けると確かめてから比べる
        try:
            context = av.CodecContext.create("h264_nvenc", "w")
            assert isinstance(context, av.video.codeccontext.VideoCodecContext)
            context.width, context.height = 1920, 1080
            context.pix_fmt = "yuv420p"
            context.time_base = Fraction(1, 30)
            context.open()
        except (av.codec.codec.UnknownCodecError, av.error.FFmpegError) as exc:
            pytest.skip(f"h264_nvenc を 1080p で開けない: {exc}")
        assert "h264_nvenc" in available_video_codecs()

    def test_at_least_one_codec_is_available(self) -> None:
        # 書き出しの画面でコーデックの選択肢が空になり、どの作品も動画にできない
        assert available_video_codecs(), "書き出せるコーデックが 1 つも無い"

    def test_preference_order_is_respected(self) -> None:
        # GPU コーデックが使えるなら先に来る CPU より圧倒的に速い
        codecs = available_video_codecs()
        if "h264_nvenc" in codecs and "libx264" in codecs:
            assert codecs.index("h264_nvenc") < codecs.index("libx264")


class TestExport:
    @pytest.mark.parametrize("codec", ["libx264", "h264_nvenc", "h264_amf"])
    def test_produces_a_playable_file(
        self, codec: str, ready_project: Project, tmp_path: Path
    ) -> None:
        # 書き出した mp4 が開けない・音が入らない・大きさやコマの速さが設定と違う、のどれかになる
        if codec not in available_video_codecs():
            pytest.skip(f"{codec} が使えない")

        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, video_codec=codec))

        assert output.exists()
        assert output.stat().st_size > 0

        item = probe_media(output)
        assert item.has_video
        assert item.has_audio, "音声トラックがあるのに無音のファイルになっている"
        stream = item.video_streams[0]
        assert (stream.width, stream.height) == (320, 240)
        assert stream.frame_rate == FrameRate(30)

    def test_a_script_change_during_export_draws_the_first_scripts(
        self, monkeypatch: pytest.MonkeyPatch, ready_project: Project, tmp_path: Path
    ) -> None:
        # 壊れると、書き出しの途中で作品が使う台本が書き換わった所から新しい本文で描き、
        # 前と後の台本で描いたコマが混ざる 始めに取った写しで描けば、終わりに比べて断らなくても
        # 最初の本文のまま書き上がる
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime

        used = _with_script(ready_project, monkeypatch, "obj.draw()\n")
        _swap_scripts_while_drawing(monkeypatch, "obj.alpha = 0.5\nobj.draw()\n")
        ran: list[str] = []
        original = LuaScriptRuntime.run

        def spy(self: LuaScriptRuntime, source: str, *args: Any, **kwargs: Any) -> Any:
            ran.append(source)
            return original(self, source, *args, **kwargs)

        monkeypatch.setattr(LuaScriptRuntime, "run", spy)
        output = tmp_path / "out.mp4"
        export_project(used, ExportSettings(path=output, frame_range=(0, 3)))
        assert output.exists()
        assert len(ran) >= 2
        assert {source.strip() for source in ran} == {"obj.draw()"}

    def test_a_script_changed_after_the_preview_is_refused_at_the_start(
        self, monkeypatch: pytest.MonkeyPatch, ready_project: Project, tmp_path: Path
    ) -> None:
        # 壊れると、プレビューで確かめた後に台本が入れ替わっても、確かめていない絵を書き出す
        # 比べるのは始めの 1 回だけで、GL を作る前に断る
        from sashimono.compat.aviutl.catalog import script_catalog
        from sashimono.compat.aviutl.snapshot import note_run

        used = _with_script(ready_project, monkeypatch, "obj.draw()\n")
        entry = script_catalog().get(_SCRIPT_KIND)
        assert entry is not None
        note_run(_SCRIPT_KIND, entry)
        script_catalog().add_text(_SCRIPT_KIND, "obj.alpha = 0.5\nobj.draw()\n")
        made: list[object] = []
        monkeypatch.setattr(exporter, "OffscreenGLContext", lambda *_args: made.append(1))
        output = tmp_path / "out.mp4"
        with pytest.raises(exporter.ExportError, match="プレビューで確かめた後"):
            export_project(used, ExportSettings(path=output, frame_range=(0, 3)))
        assert not output.exists()
        assert made == []

    def test_a_changed_script_drawn_while_exporting_stops_the_export(
        self, monkeypatch: pytest.MonkeyPatch, ready_project: Project, tmp_path: Path
    ) -> None:
        # 壊れると、始めに数えなかった所（切り替えの前の場面・残像）でプレビューの後に書き換わった
        # 台本を描いても、そのまま書き上げる 描く側が走らせる所で断り、中止の文にしない
        from sashimono.compat.aviutl.catalog import script_catalog
        from sashimono.compat.aviutl.snapshot import note_run, take_snapshot

        used = _with_script(ready_project, monkeypatch, "obj.draw()\n")
        entry = script_catalog().get(_SCRIPT_KIND)
        assert entry is not None
        note_run(_SCRIPT_KIND, entry)
        script_catalog().add_text(_SCRIPT_KIND, "obj.alpha = 0.5\nobj.draw()\n")
        # 始めに比べる所を通った写し（範囲で数えた台本には入っていなかった時と同じ）
        snapshot = take_snapshot([_SCRIPT_KIND])
        output = tmp_path / "out.mp4"
        with pytest.raises(exporter.ExportError, match="プレビューで確かめた後"):
            exporter.write_export(
                used, ExportSettings(path=output, frame_range=(0, 3)), scripts=snapshot
            )
        assert snapshot.differed == _SCRIPT_KIND
        assert not output.exists()

    def test_a_script_change_does_not_stop_a_project_without_scripts(
        self, monkeypatch: pytest.MonkeyPatch, ready_project: Project, tmp_path: Path
    ) -> None:
        # 台本を使わない作品まで一覧全体の変わった回数で比べると、別の作業で一覧を読み直した
        # だけで、符号化を終えた書き出しを断ってやり直させる
        _with_script(ready_project, monkeypatch, "obj.draw()\n")
        _swap_scripts_while_drawing(monkeypatch, "obj.alpha = 0.5\nobj.draw()\n")
        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, frame_range=(0, 3)))
        assert output.exists()

    def test_the_first_read_of_the_scripts_is_not_a_change(
        self, monkeypatch: pytest.MonkeyPatch, ready_project: Project, tmp_path: Path
    ) -> None:
        # 一覧をまだ読んでいないプロセスでは、描く途中で初めて読むと数が変わる 何も変えて
        # いないのに「台本が変わった」と断ると、道具から直に呼んだ初めの書き出しが通らない
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.engine.render import FrameRenderer

        # 台本を使う場面を描くと、描く側がそこで初めて一覧を読む（renderer の script_catalog）
        # 素材の場面には台本が無いので、描く入口で同じ読み込みを起こす
        class Reading(FrameRenderer):
            def render(self, frame: int, *args: Any, **kwargs: Any) -> Any:
                catalog_module.script_catalog()
                return super().render(frame, *args, **kwargs)

            def compose(self, frame: int, *args: Any, **kwargs: Any) -> Any:
                catalog_module.script_catalog()
                return super().compose(frame, *args, **kwargs)

        monkeypatch.setattr(catalog_module, "_catalog", None)
        monkeypatch.setattr(exporter, "FrameRenderer", Reading)
        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, frame_range=(0, 3)))
        assert output.exists()

    def test_a_failed_read_of_the_scripts_leaves_no_gl_behind(
        self, monkeypatch: pytest.MonkeyPatch, ready_project: Project, tmp_path: Path
    ) -> None:
        # 一覧の読み込みは GL や描く係を作るより前 後で読んで落ちると、作った GL と描く係を
        # 片付けずに抜け、書き出しを繰り返すたびに GL の資源が溜まる
        made: list[object] = []

        from sashimono.engine.gpu import OffscreenGLContext

        class Recording(OffscreenGLContext):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                made.append(self)
                super().__init__(*args, **kwargs)

        def broken() -> None:
            raise RuntimeError("一覧を読めない")

        monkeypatch.setattr(exporter, "OffscreenGLContext", Recording)
        from sashimono.compat.aviutl import snapshot

        monkeypatch.setattr(snapshot, "script_catalog", broken)
        with pytest.raises(RuntimeError, match="一覧を読めない"):
            export_project(ready_project, ExportSettings(path=tmp_path / "out.mp4"))
        assert made == []

    def test_the_default_codec_skips_a_qsv_that_does_not_open(
        self, probed: list[str], ready_project: Project, tmp_path: Path
    ) -> None:
        """コーデックを指定しない書き出しは、開けない QSV を飛ばして libx264 で通る（#67）"""
        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, frame_range=(0, 3)))
        assert _encoder_of(output) == "libx264"

    def test_falls_back_when_the_real_size_is_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
        forget_probes: None,
        ready_project: Project,
        tmp_path: Path,
    ) -> None:
        """試しには開けても実際の設定で断られたら、次の候補で書き出す

        NVENC の H.264 は幅 4096 を超える画を開けない 試しに開けたからと 1 つに決めると、
        8K の作品は libx264 なら書けるのに失敗する ここでは yuv420p を受け付けない png を
        「試しには開けた」ことにして同じ状況を作る
        """
        monkeypatch.setattr(encoders, "probe_encoder", lambda name: None)
        monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", ("png", "libx264"))
        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, frame_range=(0, 3)))
        assert _encoder_of(output) == "libx264"
        with av.open(str(output)) as container:
            frames = sum(1 for _ in container.decode(video=0))
        # やり直しの前に音やコマを進めていたら、頭が欠けたり音がずれたりする
        assert frames == 3

    def test_a_driver_that_kills_the_probe_leaves_a_cpu_export(
        self,
        monkeypatch: pytest.MonkeyPatch,
        ready_project: Project,
        tmp_path: Path,
    ) -> None:
        """確かめで子がプロセスごと落ちても、書き出しは CPU で終わり、理由を知らせる（#464）

        確かめを親でしていた頃は、駆動が壊れた機械で書き出しを押すとアプリごと落ちた
        知らせが無いと、GPU で書いたつもりの人が遅さの原因を探せない
        """
        if not usable("libx264"):
            pytest.skip("libx264 で書けない")
        encoders.forget_probes()
        monkeypatch.setattr(encoders, "_probe_job", broken_driver_job)
        monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", ("crash_nvenc", "libx264"))
        notices: list[str] = []
        output = tmp_path / "out.mp4"
        try:
            export_project(
                ready_project,
                ExportSettings(path=output, frame_range=(0, 3)),
                notice=notices.append,
            )
        finally:
            encoders.forget_probes()
        assert _encoder_of(output) == "libx264"
        assert len(notices) == 1
        assert "crash_nvenc" in notices[0]
        assert "再起動" in notices[0]

    def test_falls_back_when_the_stream_cannot_be_added(
        self,
        monkeypatch: pytest.MonkeyPatch,
        forget_probes: None,
        ready_project: Project,
        tmp_path: Path,
    ) -> None:
        """開く前の add_stream で断られても、次の候補で書き出す

        入っていない名前やコンテナが受けないコーデックは、開くより前にここで断られる
        拾わないと、指定なしの書き出しでも libx264 まで落ちずに失敗する
        """
        monkeypatch.setattr(encoders, "probe_encoder", lambda name: None)
        monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", ("no_such_encoder", "libx264"))
        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, frame_range=(0, 3)))
        assert _encoder_of(output) == "libx264"

    def test_falls_back_when_the_encoder_fails_mid_way(
        self,
        breaks_mid_way: list[str],
        ready_project: Project,
        tmp_path: Path,
    ) -> None:
        """開けたエンコーダが途中で書けなくなっても、次の候補で最初から書き上げる（#365）

        GPU の駆動はまれに書き出しの途中で断る 落ちないと、libx264 なら書ける作品でも
        書き出しが失敗し、利用者は何度押しても書き出せない 何で書いたかも知らせる
        """
        output = tmp_path / "out.mp4"
        export_project(
            ready_project,
            ExportSettings(path=output, frame_range=(0, 6)),
            notice=breaks_mid_way.append,
        )
        assert _encoder_of(output) == "libx264"
        with av.open(str(output)) as container:
            frames = sum(1 for _ in container.decode(video=0))
            has_audio = bool(container.streams.audio)
        # 1 本目の途中から続けると頭が欠ける 最初から書き直していれば 6 コマそろう
        assert frames == 6
        assert has_audio
        assert len(breaks_mid_way) == 1
        assert "mpeg4" in breaks_mid_way[0] and "libx264" in breaks_mid_way[0]

    def test_the_progress_does_not_go_back_when_it_starts_again(
        self,
        breaks_mid_way: list[str],
        ready_project: Project,
        tmp_path: Path,
    ) -> None:
        """次の候補で書き直しても、進み具合は戻らずに最後まで進む（#365）

        戻ると、書き出しの窓のバーや AI の export_status が 30% から 1% へ下がり、
        利用者は壊れたのか最初からやり直しになったのか分からない
        """
        seen: list[float] = []
        export_project(
            ready_project,
            ExportSettings(path=tmp_path / "out.mp4", frame_range=(0, 6)),
            progress=seen.append,
            notice=breaks_mid_way.append,
        )
        assert seen == sorted(seen), f"進み具合が戻った: {seen}"
        assert seen[-1] == pytest.approx(1.0)
        # 書き直しの間も動き続ける 止めたままにすると、固まったように見える
        assert len(set(seen)) > 6

    def test_a_chosen_codec_that_fails_mid_way_is_an_export_error(
        self,
        breaks_mid_way: list[str],
        ready_project: Project,
        tmp_path: Path,
    ) -> None:
        """名指ししたコーデックが途中で書けなくなったら、替えずに断って書きかけを消す

        黙って別のコーデックに変えると、選んだ物で書けたと思い込ませる 書きかけが残ると、
        途中で切れた動画を完成品と取り違える
        """
        output = tmp_path / "out.mp4"
        settings = ExportSettings(path=output, video_codec="mpeg4", frame_range=(0, 6))
        with pytest.raises(ExportError, match="mpeg4"):
            export_project(ready_project, settings, notice=breaks_mid_way.append)
        assert not output.exists()
        assert breaks_mid_way == []

    def test_a_chosen_codec_that_does_not_open_is_an_export_error(
        self, ready_project: Project, tmp_path: Path
    ) -> None:
        """名指ししたコーデックが開けなければ、勝手に変えずに ExportError で断る

        FFmpeg の例外のまま投げると、書き出しの画面が理由を出せず「予期しない失敗」になる
        黙って別のコーデックに変えると、選んだ物で書けたと思い込ませる
        """
        output = tmp_path / "out.mp4"
        settings = ExportSettings(path=output, video_codec="png", frame_range=(0, 3))
        with pytest.raises(ExportError, match="png"):
            export_project(ready_project, settings)
        assert not output.exists()

    def test_frame_count_matches_the_timeline(self, ready_project: Project, tmp_path: Path) -> None:
        # 書き出した動画のコマ数がタイムラインと合わないと、終わりが欠けるか余計なコマが付く
        output = tmp_path / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, video_codec="libx264"))

        with av.open(str(output)) as container:
            frames = sum(1 for _ in container.decode(video=0))
        assert frames == ready_project.duration

    def test_video_only_project(self, silent_project: Project, tmp_path: Path) -> None:
        # 音を鳴らすクリップが無いのに音声の道を作ると、書き出しの窓や AI の書き出しで出した
        # 動画に黙った音声トラックが付き、絵だけの動画にならない
        output = tmp_path / "silent.mp4"
        export_project(silent_project, ExportSettings(path=output, video_codec="libx264"))

        item = probe_media(output)
        assert item.has_video
        assert not item.has_audio

    def test_frame_range(self, ready_project: Project, tmp_path: Path) -> None:
        # 範囲を決めて書き出しても作品全体や違う長さが出ると、切り出したい場面だけを動画にできない
        output = tmp_path / "range.mp4"
        export_project(
            ready_project,
            ExportSettings(path=output, video_codec="libx264", frame_range=(10, 25)),
        )
        with av.open(str(output)) as container:
            frames = sum(1 for _ in container.decode(video=0))
        assert frames == 15

    def test_reports_progress(self, ready_project: Project, tmp_path: Path) -> None:
        # 進み具合が動かない・戻る・100% に届かないまま終わると、
        # 書き出しが止まったのか終わったのか分からない
        seen: list[float] = []
        export_project(
            ready_project,
            ExportSettings(path=tmp_path / "p.mp4", video_codec="libx264"),
            progress=seen.append,
        )
        assert seen
        assert seen[-1] == pytest.approx(1.0)
        assert seen == sorted(seen)

    def test_cancel_leaves_no_file(self, ready_project: Project, tmp_path: Path) -> None:
        # 中途半端なファイルが残ると、書き出せたのかどうか分からなくなる
        output = tmp_path / "cancelled.mp4"
        stop = threading.Event()

        def should_cancel() -> bool:
            stop.set()
            return True

        with pytest.raises(ExportError, match="中止"):
            export_project(
                ready_project,
                ExportSettings(path=output, video_codec="libx264"),
                should_cancel=should_cancel,
            )
        assert not output.exists()

    def test_failure_leaves_no_file(self, ready_project: Project, tmp_path: Path) -> None:
        # 失敗したのに壊れた mp4 が残ると、出来上がったと思って開いても再生できない
        output = tmp_path / "broken.mp4"
        with pytest.raises(Exception):  # noqa: B017 - コーデック側の例外種別は問わない
            export_project(
                ready_project,
                ExportSettings(path=output, video_codec="存在しないコーデック"),
            )
        assert not output.exists()

    def test_empty_timeline_is_refused(self, tmp_path: Path) -> None:
        # 画面と AI の道具は手前で空を断るが、ここを直に呼んで空のまま進むと 1 枚も描かずに
        # 成功として出力先を返し、そのファイルは出来ていない
        empty = Project.create(ProjectSettings(width=320, height=240))
        with pytest.raises(ExportError, match="範囲が空"):
            export_project(empty, ExportSettings(path=tmp_path / "empty.mp4"))

    def test_creates_missing_directories(self, ready_project: Project, tmp_path: Path) -> None:
        # 保存先にまだ無いフォルダを指定すると、フォルダを手で作らない限り書き出せない
        output = tmp_path / "深い" / "階層" / "out.mp4"
        export_project(ready_project, ExportSettings(path=output, video_codec="libx264"))
        assert output.exists()


def _decoded(path: Path) -> list[np.ndarray]:
    """書き出したファイルのフレームを全部読む"""
    with av.open(str(path)) as container:
        return [frame.to_ndarray(format="rgb24") for frame in container.decode(video=0)]


def _export_both(project: Project, serial: Path, pipelined: Path) -> None:
    """同じ範囲を、1 枚ずつと重ねた場合の 2 通りで書き出す"""
    for path, depth in ((serial, 0), (pipelined, 3)):
        export_project(
            project,
            ExportSettings(
                path=path, video_codec="libx264", frame_range=(0, 8), pipeline_depth=depth
            ),
        )


class TestPipeline:
    """合成と書き込みを重ねても、出来上がる物が変わらないこと（#56）"""

    def test_the_pipeline_makes_the_same_frames(
        self, ready_project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 速くするために絵が変わったら本末転倒 順番も内容も 1 枚ずつのときと同じでなければならない
        serial = tmp_path / "serial.mp4"
        pipelined = tmp_path / "pipelined.mp4"
        # Linux の CI で時々 0 枚目が違った原因は、x264 の AVX-512 の道が、使い終えたメモリの中身
        # しだいで違う中身を書くことだった（#642 #665 encoders.X264_WITHOUT_AVX512） 描いた絵と
        # 色の変換の後の絵はいつも同じだった ほかの原因でまた違ったら、色の変換が GPU と CPU の
        # どちらの道だったかから切り分ける
        on_gpu: list[bool] = []
        original = exporter._FrameSource.__init__

        def remembering(self: exporter._FrameSource, *args: Any, **kwargs: Any) -> None:
            original(self, *args, **kwargs)
            on_gpu.append(self.on_gpu)

        monkeypatch.setattr(exporter._FrameSource, "__init__", remembering)
        _export_both(ready_project, serial, pipelined)

        left, right = _decoded(serial), _decoded(pipelined)
        assert len(left) == len(right) == 8
        for number, (a, b) in enumerate(zip(left, right, strict=True)):
            if same_picture(a, b):
                continue
            gap = np.abs(a.astype(np.int16) - b.astype(np.int16))
            pytest.fail(
                f"{number} 枚目の絵が違う 違う画素 {int(np.count_nonzero(gap.max(axis=2)))} 個 "
                f"最大の差 {int(gap.max())} 色の変換が GPU か（1 枚ずつ・重ねて） {on_gpu}"
            )

    def test_the_pipeline_keeps_the_audio(self, ready_project: Project, tmp_path: Path) -> None:
        # 音声も同じスレッドで流す 片側だけ別スレッドにすると多重化の順序が崩れ、
        # 音の無いファイルや再生できないファイルができる
        serial = tmp_path / "serial.mp4"
        pipelined = tmp_path / "pipelined.mp4"
        _export_both(ready_project, serial, pipelined)

        def samples(path: Path) -> int:
            with av.open(str(path)) as container:
                return sum(frame.samples for frame in container.decode(audio=0))

        assert samples(pipelined) == samples(serial) > 0

    def test_a_failure_in_the_writer_surfaces(
        self, ready_project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 別スレッドの失敗を握り潰すと、途中までしか書けていないファイルが
        # 「書き出せた」として残る
        output = tmp_path / "broken.mp4"
        original = exporter._FrameWriter.write
        calls = [0]

        def failing(
            self: exporter._FrameWriter, index: int, frame_number: int, image: np.ndarray
        ) -> None:
            calls[0] += 1
            if calls[0] == 3:
                raise RuntimeError("書き込みで失敗した")
            original(self, index, frame_number, image)

        monkeypatch.setattr(exporter._FrameWriter, "write", failing)
        with pytest.raises(RuntimeError, match="書き込みで失敗した"):
            export_project(
                ready_project,
                ExportSettings(path=output, video_codec="libx264", pipeline_depth=2),
            )
        assert not output.exists()

    def test_a_failure_in_the_writer_does_not_hang(
        self, ready_project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 失敗した後に受け取りをやめると、合成の側がキューで止まって書き出しが固まる
        def failing(
            self: exporter._FrameWriter, index: int, frame_number: int, image: np.ndarray
        ) -> None:
            raise RuntimeError("書き込みで失敗した")

        monkeypatch.setattr(exporter._FrameWriter, "write", failing)
        finished = threading.Event()

        def run() -> None:
            with pytest.raises(RuntimeError):
                export_project(
                    ready_project,
                    ExportSettings(
                        path=tmp_path / "hang.mp4", video_codec="libx264", pipeline_depth=1
                    ),
                )
            finished.set()

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        assert finished.wait(120), "書き込みが失敗した後、書き出しが戻ってこない"

    @pytest.mark.parametrize("depth", [-1, MAX_PIPELINE_DEPTH + 1, 2.5])
    def test_an_out_of_range_depth_is_refused(
        self, ready_project: Project, tmp_path: Path, depth: float
    ) -> None:
        # 黙って通すと、大きい値で合成済みの絵を抱えすぎてメモリを使い切る
        # 負の値は「重ねない」と同じに丸められ、頼んだ設定と実際が食い違う
        # 2.5 のような値は範囲だけ見ると通り、席やキューの数として奥まで流れる
        output = tmp_path / "depth.mp4"
        with pytest.raises(ExportError, match="先読みの深さ"):
            export_project(
                ready_project,
                ExportSettings(
                    path=output,
                    video_codec="libx264",
                    # 型の宣言は int なので mypy は通さない ここで試すのは、
                    # 型検査を通さずに呼ぶ側（設定ファイルや別の言語からの呼び出し）
                    pipeline_depth=depth,  # type: ignore[arg-type]
                ),
            )
        assert not output.exists()

    def test_cancelling_while_the_last_frames_drain_is_a_failure(
        self, ready_project: Project, tmp_path: Path
    ) -> None:
        # 最後の 1 枚を渡した後、書き込みが終わるまでの間にも中止は押せる
        # そこを見ないと「書き出しました」と出てファイルも残る
        output = tmp_path / "late.mp4"
        stop = threading.Event()
        frames = 6

        def should_cancel() -> bool:
            # 全部渡し終えた後にだけ真を返す 合成の途中では止めない
            return stop.is_set()

        original = exporter._WritePipeline.close

        def closing(self: exporter._WritePipeline, *, reraise: bool = True) -> None:
            stop.set()
            original(self, reraise=reraise)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(exporter._WritePipeline, "close", closing)
            with pytest.raises(ExportError, match="中止"):
                export_project(
                    ready_project,
                    ExportSettings(
                        path=output,
                        video_codec="libx264",
                        frame_range=(0, frames),
                        pipeline_depth=2,
                    ),
                    should_cancel=should_cancel,
                )
        assert not output.exists()

    def test_progress_counts_written_frames(self, ready_project: Project, tmp_path: Path) -> None:
        # 合成した枚数で数えると、深さのぶんだけ先に 100% になり、
        # そこから実際の書き込みを待つ
        seen: list[float] = []
        export_project(
            ready_project,
            ExportSettings(
                path=tmp_path / "p.mp4",
                video_codec="libx264",
                frame_range=(0, 8),
                pipeline_depth=3,
            ),
            progress=seen.append,
        )
        assert len(seen) == 8
        assert seen == sorted(seen)
        assert seen[-1] == pytest.approx(1.0)


class TestRoundTrip:
    def test_exported_file_can_be_edited_again(
        self, ready_project: Project, tmp_path: Path
    ) -> None:
        # 書き出したものを読み込み直せること 中間ファイルとして使う経路
        output = tmp_path / "again.mp4"
        export_project(ready_project, ExportSettings(path=output, video_codec="libx264"))

        reimported = probe_media(output)
        document = Document(Project.create(ProjectSettings(width=320, height=240)))
        for command in insert_media(document.project, reimported):
            document.execute(command)

        assert document.project.duration > 0
        assert len(list(document.project.timeline.video_tracks())) == 1
        assert len(list(document.project.timeline.audio_tracks())) == 1

    def test_audio_survives(self, media_dir: Path, tmp_path: Path) -> None:
        # 音が無音になっていないこと 書き出し経路で最も見落としやすい
        loud = make_sample(media_dir, "loud.mp4", duration=1.5, tone_hz=440)
        document = Document(
            Project.create(ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)))
        )
        for command in insert_media(document.project, probe_media(loud.path)):
            document.execute(command)

        output = tmp_path / "audio.mp4"
        export_project(document.project, ExportSettings(path=output, video_codec="libx264"))

        from sashimono.engine.decode import AudioDecoder

        with AudioDecoder(output, sample_rate=48000) as decoder:
            samples = decoder.read_seconds(Fraction(1, 4), Fraction(1, 2))
        assert float(abs(samples).max()) > 0.005, "書き出したファイルが無音"


@pytest.fixture
def bars_project(tmp_path: Path) -> Project:
    """原色と灰色の帯の静止画を 1 枚置いたプロジェクト 行列の違いがいちばん大きく出る"""
    still = tmp_path / "bars.png"
    image = av.VideoFrame.from_ndarray(bars(320, 240), format="rgb24")
    with av.open(str(still), mode="w", format="image2") as container:
        stream = container.add_stream("png")
        stream.width = 320
        stream.height = 240
        stream.pix_fmt = "rgb24"
        container.mux(stream.encode(image))
        container.mux(stream.encode(None))

    document = Document(
        Project.create(ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)))
    )
    for command in insert_media(document.project, probe_media(still)):
        document.execute(command)
    return document.project


class TestColor:
    """書き出しの色は BT.709 / limited で、同じ値のタグが付く（#61）

    直す前は swscale の既定の BT.601 で変換し、タグも無かった 赤の Y が 63 ではなく 81 に
    なり、再生側は行列を推測で読むしかなかった
    """

    @pytest.mark.parametrize("codec", ["libx264", "h264_nvenc", "h264_amf", "h264_qsv"])
    def test_values_and_tags_are_bt709(
        self, codec: str, bars_project: Project, tmp_path: Path
    ) -> None:
        # 候補は開けた物だけ（#67） QSV が入っていても Intel の GPU が無い機械ではここで飛ぶ
        # 飛ばすのは開けないときだけ 書き出し全体の失敗まで飛ばすと、開けたあとの
        # 回帰（変換・エンコード・多重化）が「飛ばした」に紛れる
        if codec not in available_video_codecs():
            pytest.skip(f"{codec} が使えない")
        # 書き出しそのものは囲まない 開けると分かったあとの失敗（変換・エンコード・
        # 多重化）は、どのコーデックでも本物の回帰
        output = tmp_path / f"{codec}.mp4"
        export_project(
            bars_project, ExportSettings(path=output, video_codec=codec, frame_range=(0, 3))
        )

        with av.open(str(output)) as container:
            stream = container.streams.video[0]
            context = stream.codec_context
            # 開き直して読むのは、コンテナとビットストリームに残ったタグ
            assert context.color_primaries == ColorPrimaries.BT709
            assert context.color_trc == ColorTrc.BT709
            assert context.colorspace == AVCOL_SPC_BT709
            assert context.color_range == ColorRange.MPEG
            frame = next(container.decode(stream))
        # ハードウェアのエンコーダは非可逆なので少し幅を持たせる BT.601 との差は 10 以上ある
        assert_close(yuv_at_bars(frame), BT709_YUV, tolerance=3)

    @pytest.mark.parametrize("name", sorted(COLOR_OPTIONS))
    def test_color_options_are_refused(
        self, name: str, bars_project: Project, tmp_path: Path
    ) -> None:
        # options はコーデックを開くときに効くので、付けたタグを後から書き換えてしまう
        # 画素は BT.709 のまま、タグだけ bt470bg などになったファイルができる
        output = tmp_path / "out.mp4"
        settings = ExportSettings(
            path=output, video_codec="libx264", frame_range=(0, 3), options={name: "bt470bg"}
        )
        with pytest.raises(ExportError, match=name):
            export_project(bars_project, settings)
        assert not output.exists()

    @pytest.mark.parametrize(
        ("name", "value", "culprit"),
        [
            ("x264-params", "colorprim=bt470bg:colormatrix=bt470bg", "colorprim"),
            ("x264-params", "keyint=60:Transfer=smpte170m", "transfer"),
            ("x264opts", "keyint=60,fullrange=on", "fullrange"),
            ("x265-params", "range=full", "range"),
        ],
    )
    def test_color_params_inside_encoder_options_are_refused(
        self, name: str, value: str, culprit: str, bars_project: Project, tmp_path: Path
    ) -> None:
        # x264-params の中の色はビットストリームの VUI だけを書き換える MP4 の colr は
        # bt709 のまま残り、生の H.264 を読むと bt470bg、というファイルになっていた
        output = tmp_path / "out.mp4"
        settings = ExportSettings(
            path=output, video_codec="libx264", frame_range=(0, 3), options={name: value}
        )
        with pytest.raises(ExportError, match=culprit):
            export_project(bars_project, settings)
        assert not output.exists()

    def test_other_encoder_params_pass(self, bars_project: Project, tmp_path: Path) -> None:
        # 色と関係の無いまとめ書きまで断ると、プリセットや品質の指定が通せなくなる
        output = tmp_path / "out.mp4"
        settings = ExportSettings(
            path=output,
            video_codec="libx264",
            frame_range=(0, 3),
            options={"x264-params": "keyint=30:bframes=0"},
        )
        export_project(bars_project, settings)
        assert output.exists()

    def test_colors_survive_a_round_trip(self, bars_project: Project, tmp_path: Path) -> None:
        # 書いたタグどおりに読み直せば、元の色へ戻る 変換とタグのどちらかが壊れると、
        # 書き出したものを素材として読み込み直したときに原色がずれる（中間ファイルの色が変わる）
        output = tmp_path / "again.mp4"
        export_project(
            bars_project,
            ExportSettings(path=output, video_codec="libx264", frame_range=(0, 3)),
        )
        with VideoDecoder(output) as decoder:
            image = decoder.frame_at(Fraction(0))
        assert image is not None
        assert_close(rgb_at_bars(image), COLORS, tolerance=4)


class TestBlending:
    """書き出しもプロジェクトの重ね合わせの方法（Issue #65）に従う

    プレビューだけ切り替わって書き出しが既定のままだと、画面で合わせた半透明の明るさが
    書き出した動画で変わる
    """

    @pytest.mark.parametrize(
        ("blending", "expected"), [(Blending.SRGB, 128), (Blending.LINEAR, 188)]
    )
    def test_half_white_on_black(self, blending: str, expected: int, tmp_path: Path) -> None:
        # 見たいのは合成の明るさ エンコーダが入っていない機械の失敗と取り違えないよう飛ばす
        if "libx264" not in available_video_codecs():
            pytest.skip("libx264 が使えない")
        settings = ProjectSettings(width=64, height=64, frame_rate=FrameRate(30), blending=blending)
        project = Project.create(settings)
        track = Track(TrackKind.VIDEO, "V1")
        white = GeneratedSource(
            kind="shape", params={"shape": "background", "color": (1.0, 1.0, 1.0, 1.0)}
        )
        clip = Clip(timeline_start=0, duration=3, source=white, opacity=AnimatedValue(0.5))
        project = AddClip(track.id, clip).apply(AddTrack(track).apply(project))
        output = tmp_path / f"{blending}.mp4"
        export_project(project, ExportSettings(path=output, video_codec="libx264"))
        with VideoDecoder(output) as decoder:
            image = decoder.frame_at(Fraction(0))
        assert image is not None
        # 灰色は行列に左右されない 残るのは limited への変換と圧縮の丸めだけ
        assert abs(int(image[32, 32, 0]) - expected) <= 3


#: 書き出しの途中で台本を書き換える試験の台本
_SCRIPT_KIND = "aviutl:書き出し.anm2:0"


def _with_script(project: Project, monkeypatch: pytest.MonkeyPatch, body: str) -> Project:
    """共有の一覧を ``body`` の台本 1 本にし、最初のクリップへ掛けた作品を返す"""
    from dataclasses import replace

    from sashimono.compat.aviutl import catalog as catalog_module
    from sashimono.compat.aviutl.catalog import ScriptCatalog, set_script_catalog
    from sashimono.core.model import Effect
    from sashimono.effects.definition import registry

    monkeypatch.setattr(catalog_module, "_catalog", catalog_module._catalog)
    monkeypatch.setattr(registry, "_definitions", dict(registry._definitions))
    catalog = ScriptCatalog(roots=())
    catalog.add_text(_SCRIPT_KIND, body)
    set_script_catalog(catalog)
    track = project.timeline.tracks[0]
    clip = replace(track.clips[0], effects=(Effect(kind=_SCRIPT_KIND, params={}),))
    tracks = (replace(track, clips=(clip, *track.clips[1:])), *project.timeline.tracks[1:])
    return project.with_timeline(replace(project.timeline, tracks=tracks))


def _swap_scripts_while_drawing(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """書き出しが 1 コマ目を描いた所で、共有の一覧を ``body`` の台本に差し替える"""
    from sashimono.compat.aviutl.catalog import ScriptCatalog, set_script_catalog
    from sashimono.engine.render import FrameRenderer

    swapped: list[bool] = []

    def swap() -> None:
        if not swapped:
            swapped.append(True)
            catalog = ScriptCatalog(roots=())
            catalog.add_text(_SCRIPT_KIND, body)
            set_script_catalog(catalog)

    class Swapping(FrameRenderer):
        def render(self, frame: int, *args: Any, **kwargs: Any) -> Any:
            drawn = super().render(frame, *args, **kwargs)
            swap()
            return drawn

        def compose(self, frame: int, *args: Any, **kwargs: Any) -> Any:
            drawn = super().compose(frame, *args, **kwargs)
            swap()
            return drawn

    monkeypatch.setattr(exporter, "FrameRenderer", Swapping)
