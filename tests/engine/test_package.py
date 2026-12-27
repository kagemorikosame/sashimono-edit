"""持ち出し用のパッケージ（#423）

書き出して開き直す往復で、作品の形と、素材の使う範囲の絵が元と同じかを見る
素材はその場で ffmpeg で作る
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import av
import numpy as np
import pytest

from sashimono.core.commands import Document, TrimClip
from sashimono.core.io.serialize import load_project
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    MediaId,
    MediaItem,
    PackedSpan,
    Project,
    Track,
    TrackKind,
)
from sashimono.effects.spec import FileSpec
from sashimono.engine.decode import AudioDecoder, VideoDecoder, probe_media
from sashimono.engine.decode.rational import as_fraction
from sashimono.engine.package import archive, plan, remux
from sashimono.engine.package.archive import (
    PACKAGE_SUFFIX,
    PackageError,
    PackOptions,
    open_package,
    write_package,
)
from sashimono.engine.package.plan import fonts_used, media_spans, scripts_used
from sashimono.engine.package.remux import Cancelled, Span, cut_media, output_format
from sashimono.engine.package.scrub import scrub_image
from tests.media_fixtures import (
    encoder_available,
    libx264_available,
    make_delayed,
    make_rotated,
)


def _ffmpeg(*arguments: str) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *arguments],
        check=True,
        capture_output=True,
    )


def _video(directory: Path, name: str = "package-long.mp4", seconds: int = 8) -> Path:
    """GOP 1 秒・B フレームありの 8 秒の動画 撮った場所と機器の名前を持たせる"""
    if not libx264_available():
        pytest.skip("ffmpeg に libx264 が無いので実素材のテストを飛ばす")
    path = directory / name
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        _ffmpeg(
            "-f", "lavfi", "-i", f"testsrc2=size=96x64:rate=30000/1001:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:v", "libx264", "-g", "30", "-bf", "2", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-metadata", "location=+35.6586+139.7454/", "-metadata", "make=TestPhone",
            str(path),
        )  # fmt: skip
    return path


def _frames_equal(a: Path, b: Path, spans: list[Span], *, index: int | None = None) -> bool:
    """使う範囲の絵がコマごとに同じで、音も標本ごとに同じか（音の道があれば）

    絵だけを比べると、音のパケットを写し漏らしても通ってしまう
    """
    with VideoDecoder(a, index) as left, VideoDecoder(b, index) as right:
        for span in spans:
            moment = span.start
            while moment <= span.end:
                one, two = left.frame_at(moment), right.frame_at(moment)
                if one is None or two is None or not np.array_equal(one, two):
                    return False
                moment += Fraction(1001, 30000)
    return _sound_equal(a, b, spans)


def _sound_equal(a: Path, b: Path, spans: list[Span]) -> bool:
    for stream in probe_media(a).audio_streams:
        with (
            AudioDecoder(a, sample_rate=stream.sample_rate, stream_index=stream.index) as left,
            AudioDecoder(b, sample_rate=stream.sample_rate, stream_index=stream.index) as right,
        ):
            for span in spans:
                one = left.read_seconds(span.start, span.end - span.start)
                two = right.read_seconds(span.start, span.end - span.start)
                # 解けなかった所は無音で埋まり、両方とも無音なら同じに見える
                if left.decode_error is not None or right.decode_error is not None:
                    return False
                if one.shape != two.shape or not np.allclose(one, two, atol=1e-4):
                    return False
    return True


def _rewrite(package: Path, change: object) -> None:
    """パッケージの作品と目録を書き換える（細工したパッケージを作る） SHA-256 は合わせ直す"""
    assert callable(change)
    with zipfile.ZipFile(package) as zipped:
        files = {name: zipped.read(name) for name in zipped.namelist()}
    manifest = json.loads(files["manifest.json"])
    project = json.loads(files["project.sme"])
    change(manifest, project)
    data = json.dumps(project, ensure_ascii=False).encode("utf-8")
    files["project.sme"] = data
    manifest["project"]["size"] = len(data)
    manifest["project"]["sha256"] = hashlib.sha256(data).hexdigest()
    files["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    with zipfile.ZipFile(package, "w") as zipped:
        for name, content in files.items():
            zipped.writestr(name, content)


def _project(media: list[MediaItem], clips: list[Clip]) -> Project:
    project = Project.create(media=tuple(media), name="持ち出しの試験")
    track = Track(kind=TrackKind.VIDEO, name="映像 1", clips=tuple(clips))
    return replace(project, timeline=replace(project.timeline, tracks=(track,)))


def _clip(item: MediaItem, start: int, frames: int, source_in: Fraction) -> Clip:
    return Clip(timeline_start=start, duration=frames, media_id=item.id, source_in=source_in)


class TestCut:
    def test_the_used_range_keeps_every_pixel_and_shrinks_the_file(
        self, media_dir: Path, tmp_path: Path
    ) -> None:
        """使う範囲の絵が 1 画素でも違えば品質の約束が崩れる 小さくならなければ切る意味が無い"""
        source = _video(media_dir)
        spans = [Span(Fraction(3), Fraction(4))]
        muxer, extension = output_format(source) or ("", "")
        target = tmp_path / f"cut{extension}"
        assert cut_media(source, target, spans, muxer=muxer)
        assert target.stat().st_size < source.stat().st_size * 0.6
        assert _frames_equal(source, target, spans)

    def test_two_far_ranges_share_one_file(self, media_dir: Path, tmp_path: Path) -> None:
        """離れた 2 つの範囲を 1 つに入れたとき後ろの範囲の絵が崩れると後ろのクリップが壊れる"""
        source = _video(media_dir)
        spans = [Span(Fraction(1), Fraction(3, 2)), Span(Fraction(6), Fraction(13, 2))]
        muxer, extension = output_format(source) or ("", "")
        target = tmp_path / f"two{extension}"
        assert cut_media(source, target, spans, muxer=muxer)
        assert _frames_equal(source, target, spans)

    def test_matroska_keeps_the_frames_too(self, media_dir: Path, tmp_path: Path) -> None:
        """matroska は時刻を 1ms に丸める 丸めで隣の絵を出すなら写した後の確かめで見つける"""
        source = media_dir / "package-long.mkv"
        if not source.exists():
            _ffmpeg("-i", str(_video(media_dir)), "-c", "copy", str(source))
        spans = [Span(Fraction(2), Fraction(5, 2)), Span(Fraction(5), Fraction(6))]
        assert output_format(source) == ("matroska", ".mkv")
        target = tmp_path / "cut.mkv"
        assert cut_media(source, target, spans, muxer="matroska")
        assert _frames_equal(source, target, spans)

    def test_a_late_starting_media_keeps_its_clock(self, media_dir: Path, tmp_path: Path) -> None:
        """頭が 0 より後ろの素材で原点がずれると、作品の中の時刻がすべて別の絵を指す

        ffmpeg 9 で作ると音の頭が 1ms の区切りから外れ（2.47678 秒）、書き手の既定の
        時間の単位では写した音が早まって確かめに落ちた（#635 :func:`remux._movie_timescale`）
        """
        source = make_delayed(media_dir, "package-late.mp4", _video(media_dir), 2.5)
        spans = [Span(Fraction(3), Fraction(4))]
        target = tmp_path / "late.mp4"
        assert cut_media(source, target, spans, muxer="mp4")
        assert _frames_equal(source, target, spans)

    def test_the_head_of_a_late_sound_is_written_exactly(self) -> None:
        """壊れると、1ms の区切りに無い音の頭を書き手が切り捨て、範囲で済む素材をまるごと入れる

        配る PyAV 18 の FFmpeg 8 は遅く始まる道の頭を入れ物の時間の単位（既定 1ms）で書く
        単位を頭が書き切れる細かさにし、ほとんどの素材（頭が 1ms の区切りにある）は既定のまま書く
        """

        def stream(start: int | None, base: Fraction) -> Any:
            return SimpleNamespace(start_time=start, time_base=base)

        audio = Fraction(1, 44100)
        video = Fraction(1, 30000)
        # 2.47678 秒（AAC の前置きの分だけ映像の 2.5 秒より早い音）は 1ms の区切りに無い
        late = [stream(75000, video), stream(109226, audio)]
        scale = int(remux._movie_timescale(late, "mp4")["movie_timescale"])
        assert all((s.start_time * s.time_base * scale).denominator == 1 for s in late)
        assert remux._movie_timescale(late, "mov") == {"movie_timescale": str(scale)}
        # 頭が 0・負・分からない道と、1ms の区切りにある頭は今まで通り（既定のまま書く）
        plain = [stream(0, video), stream(-1024, audio), stream(None, audio), stream(2205, audio)]
        assert remux._movie_timescale(plain, "mp4") == {}
        # mov と mp4 の書き手の外は単位を持たない 渡すと知らない設定として断られる
        assert remux._movie_timescale(late, "matroska") == {}
        # 書き手の受け取れる上限を越える単位は渡さず、確かめに任せる
        odd = [stream(1, Fraction(1, 2**31 - 1)), stream(1, Fraction(1, 2**31 - 19))]
        assert remux._movie_timescale(odd, "mp4") == {}

    def test_rotation_stays_and_the_location_goes(self, media_dir: Path, tmp_path: Path) -> None:
        """回転を落とすと縦の動画が寝る 撮った場所を残すと、渡した相手に住まいが分かる"""
        source = make_rotated(media_dir, "package-turned.mp4", _video(media_dir), 90)
        target = tmp_path / "turned.mp4"
        assert cut_media(source, target, [Span(Fraction(2), Fraction(3))], muxer="mp4")
        assert (
            probe_media(target).video_streams[0].rotation
            == probe_media(source).video_streams[0].rotation
            != 0
        )
        with av.open(str(source)) as before, av.open(str(target)) as after:
            assert "location" in before.metadata
            assert "location" not in after.metadata
            assert "make" not in after.metadata

    def test_keeping_metadata_keeps_the_location(self, media_dir: Path, tmp_path: Path) -> None:
        """残すと選んだのに消すと、選んだ意味が無い"""
        source = _video(media_dir)
        target = tmp_path / "kept.mp4"
        assert cut_media(
            source, target, [Span(Fraction(2), Fraction(3))], muxer="mp4", keep_metadata=True
        )
        with av.open(str(target)) as after:
            assert "location" in after.metadata

    def test_keeping_metadata_does_not_drop_trailing_streams(
        self, media_dir: Path, tmp_path: Path
    ) -> None:
        """残すと選んだのに後ろの道（字幕・位置の記録）を落とすと選んだ意味が無い まるごと入れる"""
        source = media_dir / "package-trailing.mkv"
        if not source.exists():
            subtitles = media_dir / "package-trailing.srt"
            subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nx\n", encoding="utf-8")
            _ffmpeg("-i", str(_video(media_dir)), "-i", str(subtitles), "-map", "0", "-map", "1",
                    "-c", "copy", str(source))  # fmt: skip
        target = tmp_path / "kept.mkv"
        span = [Span(Fraction(2), Fraction(3))]
        assert not cut_media(source, target, span, muxer="matroska", keep_metadata=True)
        assert cut_media(source, target, span, muxer="matroska")

    def test_every_picture_stream_keeps_its_frames(self, media_dir: Path, tmp_path: Path) -> None:
        """2 本目の映像の道はキーフレームの位置が違う 最初の道で切ると 2 本目の頭の絵が欠ける"""
        # 先に元の動画を作る libx264 の無い ffmpeg では、ここで飛ぶ（下の libx264 で落とさない）
        base = _video(media_dir)
        source = media_dir / "package-two-pictures.mkv"
        if not source.exists():
            other = media_dir / "package-other-gop.mp4"
            _ffmpeg("-f", "lavfi", "-i", "testsrc=size=96x64:rate=30000/1001:duration=8",
                    "-c:v", "libx264", "-g", "45", "-pix_fmt", "yuv420p", str(other))  # fmt: skip
            _ffmpeg("-i", str(base), "-i", str(other), "-map", "0:v", "-map", "1:v",
                    "-map", "0:a", "-c", "copy", str(source))  # fmt: skip
        item = probe_media(source)
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(33, 10))]),
            package,
            PackOptions(margin=Fraction(0)),
            scratch=tmp_path / "s",
        )
        moved = load_project(open_package(package, tmp_path / "opened").project_path).media[0]
        span = [Span(Fraction(33, 10), Fraction(43, 10))]
        assert _frames_equal(source, moved.path, span, index=1)

    def test_stopping_leaves_nothing(self, media_dir: Path, tmp_path: Path) -> None:
        """止めた後に書きかけが残ると、ディスクに使えないファイルが溜まる"""
        target = tmp_path / "stopped.mp4"
        with pytest.raises(Cancelled):
            cut_media(
                _video(media_dir),
                target,
                [Span(Fraction(1), Fraction(7))],
                muxer="mp4",
                cancelled=lambda: True,
            )
        assert not target.exists()

    def test_stopping_while_checking_leaves_nothing(self, media_dir: Path, tmp_path: Path) -> None:
        """写し終えた後の確かめも止められる 止められないと、窓を閉じても比べ終わるまで待たされる"""
        source = _video(media_dir)
        span = [Span(Fraction(1), Fraction(2))]
        checking = False
        real = remux._same_as_source

        def spy(*arguments: object) -> bool:
            # 確かめに入ったら止めるよう頼む（写す間は止めない）
            nonlocal checking
            checking = True
            return real(*arguments)  # type: ignore[arg-type]

        target = tmp_path / "checking.mp4"
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(remux, "_same_as_source", spy)
            with pytest.raises(Cancelled):
                cut_media(source, target, span, muxer="mp4", cancelled=lambda: checking)
        assert checking and not target.exists()

    def test_surround_sound_is_checked_in_every_channel(
        self, media_dir: Path, tmp_path: Path
    ) -> None:
        """2 つへ混ぜて比べると、混ぜると消える LFE の欠けを見落とす 道のチャンネルのまま比べる"""
        source = media_dir / "package-surround.mp4"
        if not source.exists():
            _ffmpeg("-i", str(_video(media_dir)), "-f", "lavfi", "-i",
                    "sine=frequency=220:duration=8", "-filter_complex",
                    "[1:a]pan=5.1|FL=c0|FR=c0|FC=c0|LFE=c0|BL=c0|BR=c0[a]", "-map", "0:v",
                    "-map", "[a]", "-c:v", "copy", "-c:a", "aac", str(source))  # fmt: skip
        target = tmp_path / "surround.mp4"
        assert cut_media(source, target, [Span(Fraction(2), Fraction(3))], muxer="mp4")
        assert probe_media(target).audio_streams[0].channels == 6

    def test_a_missing_lfe_is_noticed(self, tmp_path: Path) -> None:
        """LFE だけが違う 2 本は、2 つへ混ぜると同じに見える 道のチャンネルのまま比べれば違う"""
        if shutil.which("ffmpeg") is None:
            pytest.skip("ffmpeg が無いので素材を作れない")
        paths = []
        for name, lfe in (("with.wav", "c0"), ("without.wav", "0*c0")):
            path = tmp_path / name
            _ffmpeg("-f", "lavfi", "-i", "sine=frequency=60:duration=2", "-filter_complex",
                    f"pan=5.1|FL=c0|FR=c0|FC=c0|LFE={lfe}|BL=c0|BR=c0", str(path))  # fmt: skip
            paths.append(path)
        stream = probe_media(paths[0]).audio_streams[0]
        span = [Span(Fraction(0), Fraction(1))]
        assert remux._same_sound(paths[0], paths[0], stream.index, stream.sample_rate, 6, span,
                                 lambda: False)  # fmt: skip
        assert not remux._same_sound(paths[0], paths[1], stream.index, stream.sample_rate, 6,
                                     span, lambda: False)  # fmt: skip

    def test_the_video_decoder_remembers_why_it_stopped(self, media_dir: Path) -> None:
        """読めない所で黙って終わると、終端と見分けられず、確かめが絵の無いまま通る"""
        decoder = VideoDecoder(_video(media_dir))
        try:
            assert decoder.decode_error is None

            def broken() -> Iterator[av.VideoFrame]:
                raise av.error.InvalidDataError(1094995529, "壊れた")
                yield

            decoder._frames = broken()
            assert decoder._read_next() is None
            assert decoder.decode_error is not None and "壊れた" in decoder.decode_error
        finally:
            decoder.close()

    def test_aac_with_noise_substitution_is_cut(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、雑音の置き換え（PNS）を使う AAC の録画を範囲だけ写せず、毎回まるごと入れる

        PNS の音は復号器の中の乱数で作るので、同じパケットでも解き始めた所で音が変わる
        解いた音だけで比べると、正しく写した切り出しを違うと見て捨てていた（#455 の実物は
        3.1 GB の録画がまるごと入った） パケットが時刻も中身も同じなら写し漏れではない
        """
        if not libx264_available():
            pytest.skip("ffmpeg に libx264 が無いので実素材のテストを飛ばす")
        source = media_dir / "package-pns.mp4"
        if not source.exists():
            # 符号の探し方は twoloop に決める ffmpeg 9 は既定が nmr に変わり、この素材では
            # 解いた音が揃って PNS の比べを通らなくなった（#635 macOS の Homebrew の 9.1）
            # twoloop は 8 の既定で、9 にも残っている
            _ffmpeg(
                "-f", "lavfi", "-i", "anoisesrc=d=20:c=white:r=48000:a=0.3:seed=455",
                "-f", "lavfi", "-i", "testsrc=d=20:s=96x64:r=30",
                "-ac", "2", "-c:a", "aac", "-aac_coder", "twoloop", "-aac_pns", "1", "-b:a", "48k",
                "-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p", "-shortest", str(source),
            )  # fmt: skip
        spans = [Span(Fraction(73, 10), Fraction(9)), Span(Fraction(13), Fraction(15))]
        target = tmp_path / "pns.mp4"
        # 切り出しの中でパケットの比べを通ったことも見る 素材の作り方が変わって解いた音が
        # 揃うようになると、比べを通らずに通り、この試験が何も確かめなくなる
        compared: list[bool] = []
        same_packets = remux._same_packets

        def spy(*arguments: Any) -> bool:
            answer = same_packets(*arguments)
            compared.append(answer)
            return answer

        monkeypatch.setattr(remux, "_same_packets", spy)
        assert cut_media(source, target, spans, muxer="mp4")
        assert True in compared
        monkeypatch.undo()
        # 切り出した音のパケットは、使う範囲で元とバイトごとに同じ
        stream = probe_media(source).audio_streams[0]
        for span in spans:
            assert remux._same_packets(
                source, target, stream.index, span.start, span.end, lambda: False
            )

    def test_changed_packets_are_not_trusted(self, media_dir: Path, tmp_path: Path) -> None:
        """壊れると、中身の違うパケットを比べても同じと見て、別の音の切り出しを入れる"""
        source = _video(media_dir)
        other = tmp_path / "other.mp4"
        _ffmpeg("-i", str(source), "-af", "volume=0.5", "-c:v", "copy", "-c:a", "aac", str(other))
        stream = probe_media(source).audio_streams[0]
        span = (Fraction(2), Fraction(3))
        assert remux._same_packets(source, source, stream.index, *span, lambda: False)
        assert not remux._same_packets(source, other, stream.index, *span, lambda: False)
        # 解いた音がずれたときにパケットで認め直す道を通しても、中身の違う音は拒む
        assert not remux._same_sound(
            source, other, stream.index, stream.sample_rate, stream.channels,
            [Span(*span)], lambda: False,
        )  # fmt: skip
        # 範囲にパケットが無ければ確かめられないとする（空どうしを同じと見ない）
        assert not remux._same_packets(
            source, source, stream.index, Fraction(100), Fraction(101), lambda: False
        )

    def test_a_missing_packet_before_a_long_aac_packet_is_noticed(self, tmp_path: Path) -> None:
        """壊れると、1 パケットが長い音（8 kHz の AAC は 128 ms）で頭の 1 つ前が欠けても認める

        AAC は 1 つ前のパケットと重ね合わせて頭の音を作る 比べる所を決め打ちの長さで
        さかのぼると、長いパケットでは 1 つ前まで届かず、頭の音が変わった切り出しを入れる
        """
        if shutil.which("ffmpeg") is None:
            pytest.skip("ffmpeg が無いので素材を作れない")
        source = tmp_path / "slow.mka"
        _ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=300:duration=6:sample_rate=8000",
            "-c:a", "aac", "-ar", "8000", str(source),
        )  # fmt: skip
        moment = Fraction(3)
        with av.open(str(source)) as reader:
            stream = reader.streams.audio[0]
            length = Fraction(stream.codec_context.frame_size, stream.codec_context.sample_rate)
            stamps = [
                packet.pts * as_fraction(packet.time_base)
                for packet in reader.demux(stream)
                if packet.pts is not None
            ]
        assert length > Fraction(1, 10)
        # 頭を含むパケットの 1 つ前（頭の音を作るのに要る物）
        holding = max(stamp for stamp in stamps if stamp <= moment)
        before = max(stamp for stamp in stamps if stamp < holding)
        whole = tmp_path / "whole.mka"
        missing = tmp_path / "missing.mka"
        for target, dropped in ((whole, None), (missing, before)):
            with av.open(str(source)) as reader, av.open(str(target), "w", format="matroska") as w:
                stream = reader.streams.audio[0]
                copy = w.add_stream_from_template(stream)
                for packet in reader.demux(stream):
                    if packet.dts is None:
                        continue
                    if (
                        packet.pts is not None
                        and packet.pts * as_fraction(packet.time_base) == dropped
                    ):
                        continue
                    packet.stream = copy
                    w.mux(packet)
        index = probe_media(source).audio_streams[0].index
        end = moment + Fraction(1, 4)
        assert remux._same_packets(source, whole, index, moment, end, lambda: False)
        assert not remux._same_packets(source, missing, index, moment, end, lambda: False)

    def test_matching_mp3_packets_are_not_trusted(self, tmp_path: Path) -> None:
        """壊れると、MP3 でもパケットが同じなら認め、比べる窓の外の欠けを見落とす

        MP3 は前のパケットの残り（bit reservoir）を引くので、窓の中が同じでも頭の音が
        変わりうる 解き始めで音が変わる理由の分かっている AAC だけを認める
        """
        # libmp3lame は ffmpeg を組むときに入れないと無い 無い組み方では素材を作れずに落ちる
        if shutil.which("ffmpeg") is None or not encoder_available("libmp3lame"):
            pytest.skip("ffmpeg か libmp3lame が無いので MP3 の素材を作れない")
        source = tmp_path / "tone.mp3"
        _ffmpeg(
            "-f", "lavfi", "-i", "sine=frequency=300:duration=4:sample_rate=44100",
            "-c:a", "libmp3lame", str(source),
        )  # fmt: skip
        index = probe_media(source).audio_streams[0].index
        assert not remux._same_packets(
            source, source, index, Fraction(1), Fraction(2), lambda: False
        )

    def test_unreadable_pictures_are_not_trusted(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """両方とも絵が読めないと、どちらも無いので同じに見える 確かめられないとする"""
        monkeypatch.setattr(VideoDecoder, "decode_error", property(lambda _self: "壊れた"))
        target = tmp_path / "broken-picture.mp4"
        assert not cut_media(
            _video(media_dir), target, [Span(Fraction(2), Fraction(3))], muxer="mp4"
        )
        assert not target.exists()

    def test_unreadable_sound_is_not_trusted(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """解けなかった所は無音で埋まる 両方とも無音なら同じに見えるので、確かめられないとする"""
        monkeypatch.setattr(AudioDecoder, "decode_error", property(lambda _self: "壊れた"))
        target = tmp_path / "broken.mp4"
        assert not cut_media(
            _video(media_dir), target, [Span(Fraction(2), Fraction(3))], muxer="mp4"
        )
        assert not target.exists()

    def test_a_stream_without_a_time_base_is_read_in_milliseconds(self) -> None:
        """壊れると、配る版の PyAV（18）が時間の単位を ``None`` で返す道で、範囲の確かめが落ちる"""

        class _Stream:
            time_base: Fraction | None = None

        assert remux._stream_base(_Stream()) == Fraction(1, 1000)
        _Stream.time_base = Fraction(1, 90000)
        assert remux._stream_base(_Stream()) == Fraction(1, 90000)


class TestPlan:
    def test_one_media_used_twice_is_one_range_list(self, media_dir: Path) -> None:
        """同じ素材を 2 回入れると大きさが倍になる 1 本にまとめ、範囲は両方を含める"""
        item = probe_media(_video(media_dir))
        project = _project(
            [item], [_clip(item, 0, 30, Fraction(1)), _clip(item, 30, 30, Fraction(6))]
        )
        spans = media_spans(project, Fraction(0))
        assert list(spans) == [item.id]
        found = spans[item.id]
        assert found is not None and len(found) == 2
        assert found[0].start == 1 and found[1].start == 6

    def test_a_reverb_reaches_back_before_the_clip(self, media_dir: Path) -> None:
        """リバーブは頭より前の音を読む 入れないと別の PC で響きの頭が欠ける"""
        item = probe_media(_video(media_dir))
        clip = _clip(item, 0, 30, Fraction(5))
        reverb = Effect(kind="audio_reverb", params={"decay": AnimatedValue(static=2.0)})
        reverbed = replace(clip, effects=(reverb,))
        sounding = Track(kind=TrackKind.AUDIO, name="音声 1", clips=(reverbed,))
        project = _project([item], [])
        project = replace(project, timeline=replace(project.timeline, tracks=(sounding,)))
        found = media_spans(project, Fraction(0))[item.id]
        assert found is not None and found[0].start <= 3
        # 映像トラックの動画は音を鳴らさないので、前の音も要らない
        quiet = media_spans(_project([item], [reverbed]), Fraction(0))[item.id]
        assert quiet is not None and quiet[0].start == 5

    def test_a_held_picture_still_keeps_its_sound(self, media_dir: Path) -> None:
        """絵を止めても音は長さの分だけ読み続ける 止めた時刻で切ると持ち出した先で音が欠ける"""
        item = probe_media(_video(media_dir))
        clip = replace(_clip(item, 0, 90, Fraction(1)), hold_at=Fraction(3, 2))
        project = _project([item], [clip])
        sounding = Track(kind=TrackKind.AUDIO, name="音声 1", clips=(clip,))
        project = replace(project, timeline=replace(project.timeline, tracks=(sounding,)))
        found = media_spans(project, Fraction(0))[item.id]
        assert found is not None and found[0].start == 1 and found[-1].end >= 3
        # 音を鳴らさない映像のトラックでは、止めた絵より後ろは要らない
        quiet = media_spans(_project([item], [clip]), Fraction(0))[item.id]
        assert quiet is not None and quiet[-1].end == Fraction(3, 2)

    def test_fonts_and_scripts_are_listed(self, media_dir: Path) -> None:
        """書体と配布物のスクリプトは入れない 一覧に出ないと、開いた人が何が足りないかを知れない"""

        text = Clip(
            timeline_start=0,
            duration=30,
            source=GeneratedSource(kind="text", params={"text": "題", "font": "游明朝"}),
            effects=(Effect(kind="aviutl:アニメーション効果/震える.anm:震える", params={}),),
        )
        project = _project([], [text])
        assert fonts_used(project) == ("游明朝",)
        assert scripts_used(project) == ("アニメーション効果/震える.anm",)


class TestRoundTrip:
    def test_the_package_opens_as_the_same_work(self, media_dir: Path, tmp_path: Path) -> None:
        """往復でクリップの位置・長さ・エフェクトが変わると、持ち出した先で別の作品になる"""
        item = probe_media(_video(media_dir))
        blend = Effect(kind="image_blend", params={"image_file": str(_picture(tmp_path))})
        clips = [
            _clip(item, 0, 30, Fraction(2)),
            replace(_clip(item, 40, 15, Fraction(6)), effects=(blend,)),
        ]
        project = _project([item], clips)
        package = tmp_path / f"持ち出し{PACKAGE_SUFFIX}"
        result = write_package(
            project, package, PackOptions(margin=Fraction(0)), scratch=tmp_path / "scratch"
        )
        assert result.media_count == 1 and result.file_count == 1
        assert package.stat().st_size < item.path.stat().st_size

        opened = open_package(package, tmp_path / "opened")
        again = load_project(opened.project_path)
        assert [
            (c.timeline_start, c.duration, c.source_in) for c in again.timeline.tracks[0].clips
        ] == [(c.timeline_start, c.duration, c.source_in) for c in clips]
        moved = again.media[0]
        assert moved.id == item.id and moved.path.is_file()
        assert moved.path.is_relative_to(opened.folder)
        image = again.timeline.tracks[0].clips[1].effects[0].params["image_file"]
        assert isinstance(image, str) and Path(image).is_relative_to(opened.folder)
        assert Path(image).read_bytes() == _picture(tmp_path).read_bytes()
        spans = [Span(Fraction(2), Fraction(3)), Span(Fraction(6), Fraction(13, 2))]
        assert _frames_equal(item.path, moved.path, spans)

    def test_a_model_keeps_its_materials_on_another_pc(self, tmp_path: Path) -> None:
        """OBJ だけを入れると、別の PC で開いたモデルは MTL と絵が無く灰色と白になる（#654 の
        CodeRabbit の講評） MTL と絵をモデルの一部として収め、中の名前を付け替えて同じ見た目にする
        元の PC の場所（注釈や収めない場所）は残さない
        """
        from sashimono.effects.sources import MODEL
        from sashimono.engine.shapes3d import load_model

        folder = tmp_path / "秘密の人" / "モデル"
        (folder / "tex").mkdir(parents=True)
        # 外の道具（ffmpeg）を使わずに作る 無い所でも、モデルを収める試験は走らせたい
        skin = _png((255, 0, 0))
        (folder / "tex" / "肌.png").write_bytes(skin)
        (folder / "形.mtl").write_text(
            "# C:/Users/秘密の人/作った\nnewmtl red\nKd 1 0 0\nmap_Kd -s 1 1 1 tex/肌.png\n"
            "map_Bump C:/Users/秘密の人/凸凹.png\n",
            encoding="utf-8",
        )
        obj = folder / "形.obj"
        obj.write_text(
            "# C:/Users/秘密の人/作った\nmtllib 形.mtl\nmtllib ../外.mtl\n"
            "v 0 0 0\nv 1 0 0\nv 0 1 0\nvt 0 0\nvt 1 0\nvt 0 1\nusemtl red\nf 1/1 2/2 3/3\n",
            encoding="utf-8",
        )
        params = {**MODEL.default_params(), "file": str(obj)}
        source = GeneratedSource(kind=MODEL.kind, params=params)
        project = _project([], [Clip(timeline_start=0, duration=30, source=source)])
        before = load_model(obj, False)
        assert before is not None
        package = tmp_path / f"モデル{PACKAGE_SUFFIX}"
        result = write_package(
            project, package, PackOptions(margin=Fraction(0)), scratch=tmp_path / "scratch"
        )
        assert result.file_count == 3
        with zipfile.ZipFile(package) as zipped:
            for name in zipped.namelist():
                if name.endswith((".obj", ".mtl")):
                    assert "秘密の人" not in zipped.read(name).decode("utf-8"), name
        shutil.rmtree(tmp_path / "秘密の人")

        opened = open_package(package, tmp_path / "別の PC")
        again = load_project(opened.project_path)
        clip = again.timeline.tracks[0].clips[0]
        assert clip.source is not None
        moved = clip.source.params["file"]
        assert isinstance(moved, str) and Path(moved).is_relative_to(opened.folder)
        after = load_model(Path(moved), False)
        assert after is not None and not after.refused
        assert np.array_equal(after.vertices, before.vertices)
        ((texture, _first, _count),) = after.parts
        assert texture is not None and texture.is_relative_to(opened.folder.resolve())
        assert texture.read_bytes() == skin

    def test_an_outside_ai_model_packs_only_what_is_drawn(self, tmp_path: Path) -> None:
        """外の AI が置いたモデルは、描く時に AI に使わせない場所の MTL と絵を断る 収める時に同じ
        範囲で決めないと、プレビューで断った物まで人へ渡る（#654 の CodeRabbit の講評） 収めな
        かった物は結果に出す
        """
        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL

        shared = tmp_path / "共有"
        private = shared / "非公開"
        private.mkdir(parents=True)
        (private / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
        obj = shared / "形.obj"
        obj.write_text(
            "mtllib 非公開/a.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl red\nf 1 2 3\n",
            encoding="utf-8",
        )
        params = {**MODEL.default_params(), "file": str(obj), "outside_ai": True}
        source = GeneratedSource(kind=MODEL.kind, params=params)
        project = _project([], [Clip(timeline_start=0, duration=30, source=source)])
        scope = ModelScope(
            folders=((str(shared), "効果音"), (str(private), "動画")), ai_categories=("効果音",)
        )
        package = tmp_path / f"外の AI{PACKAGE_SUFFIX}"
        result = write_package(
            project, package, PackOptions(), scratch=tmp_path / "scratch", scope=scope
        )
        assert result.file_count == 1
        assert result.withheld_model_files == ("a.mtl",)
        with zipfile.ZipFile(package) as zipped:
            assert not [name for name in zipped.namelist() if name.endswith(".mtl")]
        # 同じモデルを本人が置いた物なら、OBJ のフォルダの下の MTL も収める
        own = replace(source, params={**params, "outside_ai": False})
        mine = _project([], [Clip(timeline_start=0, duration=30, source=own)])
        result = write_package(
            mine,
            tmp_path / f"本人{PACKAGE_SUFFIX}",
            PackOptions(),
            scratch=tmp_path / "s",
            scope=scope,
        )
        assert result.file_count == 2 and result.withheld_model_files == ()

    def test_an_outside_ai_model_outside_the_places_is_left_out(self, tmp_path: Path) -> None:
        """外の AI が置いた OBJ そのものが範囲の外なら、描く時に開かないので収めない"""
        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL

        obj = tmp_path / "外" / "形.obj"
        obj.parent.mkdir()
        obj.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
        params = {**MODEL.default_params(), "file": str(obj), "outside_ai": True}
        source = GeneratedSource(kind=MODEL.kind, params=params)
        project = _project([], [Clip(timeline_start=0, duration=30, source=source)])
        package = tmp_path / f"外{PACKAGE_SUFFIX}"
        result = write_package(
            project,
            package,
            PackOptions(),
            scratch=tmp_path / "scratch",
            scope=ModelScope(project_folder=str(tmp_path / "作品")),
        )
        assert result.file_count == 0 and result.withheld_model_files == ("形.obj",)
        with zipfile.ZipFile(package) as zipped:
            assert not [name for name in zipped.namelist() if name.endswith(".obj")]

    def test_an_outside_ai_model_outside_the_places_is_not_asked_about(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """外の AI の物だけが指す OBJ は、有るかを見る前に今の範囲を当てる 範囲を取り消した後の
        共有のフォルダへ stat を打たない（#654 の CodeRabbit の講評）
        """
        import os

        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL

        obj = tmp_path / "取り消した共有" / "形.obj"
        obj.parent.mkdir()
        obj.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
        params = {**MODEL.default_params(), "file": str(obj), "outside_ai": True}
        source = GeneratedSource(kind=MODEL.kind, params=params)
        project = _project([], [Clip(timeline_start=0, duration=30, source=source)])
        asked: list[str] = []
        real_stat, real_realpath = os.stat, os.path.realpath

        def counted_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            asked.append(os.fspath(path) if not isinstance(path, int) else "")
            return real_stat(path, *args, **kwargs)

        def counted_realpath(path: Any, *args: Any, **kwargs: Any) -> str:
            asked.append(os.fspath(path))
            return str(real_realpath(path, *args, **kwargs))

        monkeypatch.setattr(os, "stat", counted_stat)
        monkeypatch.setattr(os.path, "realpath", counted_realpath)
        result = write_package(
            project,
            tmp_path / f"外{PACKAGE_SUFFIX}",
            PackOptions(),
            scratch=tmp_path / "scratch",
            scope=ModelScope(project_folder=str(tmp_path / "作品")),
        )
        monkeypatch.undo()
        assert str(obj) not in asked
        assert result.file_count == 0 and result.withheld_model_files == ("形.obj",)

    def test_an_outside_ai_model_swapped_after_the_check_is_not_copied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """外の AI が置いた OBJ を確かめた後に範囲の外の物へ差し替えられたら、読めなかった物として
        収めない 普通のファイルの写しへ回すと、名前で開き直して範囲の外の中身を収める（#654 の
        CodeRabbit の講評）
        """
        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL
        from tests.engine.test_model_access import _swapped_before_opening

        project_folder, outside = tmp_path / "作品", tmp_path / "外"
        models = project_folder / "models"
        models.mkdir(parents=True)
        outside.mkdir()
        shape = "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n"
        (models / "形.obj").write_text(shape, encoding="utf-8")
        (outside / "形.obj").write_text(f"# 範囲の外の秘密\n{shape}", encoding="utf-8")
        params = {**MODEL.default_params(), "file": str(models / "形.obj"), "outside_ai": True}
        project = _project(
            [], [Clip(timeline_start=0, duration=30, source=GeneratedSource(MODEL.kind, params))]
        )
        _swapped_before_opening(monkeypatch, "形.obj", models, outside)
        package = tmp_path / f"差し替え{PACKAGE_SUFFIX}"
        result = write_package(
            project,
            package,
            PackOptions(),
            scratch=tmp_path / "scratch",
            scope=ModelScope(project_folder=str(project_folder)),
        )
        monkeypatch.undo()
        assert result.withheld_model_files == ("形.obj",)
        with zipfile.ZipFile(package) as zipped:
            for name in zipped.namelist():
                assert "範囲の外の秘密".encode() not in zipped.read(name), name

    @pytest.mark.parametrize("spelling", ["same", "other"])
    def test_one_model_used_by_the_user_and_an_outside_ai_is_packed_for_each(
        self, tmp_path: Path, spelling: str
    ) -> None:
        """同じ OBJ を本人のクリップと外の AI のクリップの両方が使う時、由来ごとに描く時と同じ範囲で
        収める 場所ごとに 1 つにまとめると、本人のクリップまで狭い範囲になって材質を失う 外の AI の
        物を本人の範囲で収めると、使わせない場所の MTL が外の AI のクリップに渡る（#654 の
        CodeRabbit の講評） 書き方の違う同じ場所（``//``）でも同じ
        """
        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL
        from sashimono.engine.shapes3d import load_model

        shared = tmp_path / "共有"
        private = shared / "非公開"
        private.mkdir(parents=True)
        (private / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
        obj = shared / "形.obj"
        obj.write_text(
            "mtllib 非公開/a.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl red\nf 1 2 3\n",
            encoding="utf-8",
        )

        def clip(value: str, start: int, *, outside: bool) -> Clip:
            params = {**MODEL.default_params(), "file": value, "outside_ai": outside}
            return Clip(
                timeline_start=start, duration=30, source=GeneratedSource(MODEL.kind, params)
            )

        own = str(obj) if spelling == "same" else f"{shared}//{obj.name}"
        assert Path(own) == obj
        project = _project([], [clip(str(obj), 0, outside=True), clip(own, 40, outside=False)])
        scope = ModelScope(
            folders=((str(shared), "効果音"), (str(private), "動画")), ai_categories=("効果音",)
        )
        red = load_model(obj, False)
        plain = load_model(obj, False, scope=scope)
        assert red is not None and plain is not None
        assert not np.array_equal(red.vertices, plain.vertices)
        package = tmp_path / f"本人と外の AI{PACKAGE_SUFFIX}"
        result = write_package(
            project, package, PackOptions(), scratch=tmp_path / "scratch", scope=scope
        )
        assert "a.mtl" in result.withheld_model_files
        opened = open_package(package, tmp_path / "開く")
        clips = load_project(opened.project_path).timeline.tracks[0].clips
        drawn = []
        for found in clips:
            assert found.source is not None
            model = load_model(Path(str(found.source.params["file"])), False)
            assert model is not None
            drawn.append(model.vertices)
        ai, mine = drawn
        assert np.array_equal(mine, red.vertices), "本人のクリップが材質を失った"
        assert np.array_equal(ai, plain.vertices), "外の AI のクリップに範囲の外の材質が渡った"

    def test_two_models_whose_names_differ_only_in_case_keep_their_own_origin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """大文字と小文字を区別するフォルダでは、大文字と小文字だけが違う 2 つの OBJ は別の物
        Windows の ``Path`` はそれを同じと見るので、由来を ``Path`` でまとめると、外の AI の物まで
        本人の広い範囲で読み、範囲の外の MTL を収める（#654 の CodeRabbit の講評） 大文字と小文字を
        区別するフォルダをどの OS でも作れるとは限らないので、2 つの値を別の実体へ差し替えて作る
        """
        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL
        from sashimono.engine import shapes3d
        from sashimono.engine.package import archive

        def model(folder: Path) -> Path:
            private = folder / "非公開"
            private.mkdir(parents=True)
            (private / "a.mtl").write_text("newmtl red\nKd 1 0 0\n# 範囲の外\n", encoding="utf-8")
            obj = folder / "形.obj"
            obj.write_text(
                "mtllib 非公開/a.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl red\nf 1 2 3\n",
                encoding="utf-8",
            )
            return obj

        mine = model(tmp_path / "本人")
        theirs = model(tmp_path / "共有")
        # 欄の値は同じフォルダの大文字と小文字だけが違う 2 つ（どちらもファイルとして在る）
        named = tmp_path / "欄"
        named.mkdir()
        lower, upper = named / "m.obj", named / "M.OBJ"
        for path in (lower, upper):
            path.write_text("v 0 0 0\n", encoding="utf-8")
        real = {str(lower): mine, str(upper): theirs}
        original = shapes3d.model_files
        fits = shapes3d.model_file_fits

        def swapped(path: Path, scope: ModelScope | None = None) -> shapes3d.ModelFiles | None:
            return original(real.get(str(path), path), scope)

        def swapped_fits(path: Path, scope: ModelScope | None = None) -> bool:
            return fits(real.get(str(path), path), scope)

        authorize = shapes3d.authorize_model_file

        def swapped_authorize(
            path: Path, purpose: shapes3d.Purpose, *, scope: ModelScope | None = None
        ) -> Path | None:
            return authorize(real.get(str(path), path), purpose, scope=scope)

        # 容量の前の確かめと、有るかを見る前の範囲の確かめにも同じ実体を当てる 当てないと外の AI の
        # 物が範囲の外として先に外れ、由来の取り違えを見ずに通る（#654 の CodeRabbit）
        monkeypatch.setattr(archive, "model_files", swapped)
        monkeypatch.setattr(archive, "model_file_fits", swapped_fits)
        monkeypatch.setattr(archive, "authorize_model_file", swapped_authorize)

        def clip(value: Path, start: int, *, outside: bool) -> Clip:
            params = {**MODEL.default_params(), "file": str(value), "outside_ai": outside}
            return Clip(
                timeline_start=start, duration=30, source=GeneratedSource(MODEL.kind, params)
            )

        project = _project([], [clip(lower, 0, outside=False), clip(upper, 40, outside=True)])
        shared = theirs.parent
        scope = ModelScope(
            folders=((str(shared), "効果音"), (str(shared / "非公開"), "動画")),
            ai_categories=("効果音",),
        )
        package = tmp_path / f"大文字と小文字{PACKAGE_SUFFIX}"
        write_package(project, package, PackOptions(), scratch=tmp_path / "scratch", scope=scope)
        with zipfile.ZipFile(package) as zipped:
            libraries = [name for name in zipped.namelist() if name.endswith(".mtl")]
            models = [name for name in zipped.namelist() if name.lower().endswith(".obj")]
        # 両方の OBJ が入り、MTL は本人の物だけ（外の AI の物の範囲の外の MTL は入らない）
        assert len(models) == 2
        assert len(libraries) == 1

    def test_a_stopped_package_does_not_read_the_model_parts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """モデルの MTL と絵は容量と取り消しを確かめてから読む 先に読むと、止めた書き出しでも依存を
        読み終えるまで待たせ、読んだ中身を持ち続ける（#654 の CodeRabbit の講評）
        """
        from sashimono.effects.sources import MODEL
        from sashimono.engine.package import archive

        obj = tmp_path / "形.obj"
        obj.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
        read: list[Path] = []
        monkeypatch.setattr(archive, "model_files", lambda path, scope=None: read.append(path))
        params = {**MODEL.default_params(), "file": str(obj)}
        project = _project(
            [], [Clip(timeline_start=0, duration=30, source=GeneratedSource(MODEL.kind, params))]
        )
        with pytest.raises(Cancelled):
            write_package(
                project,
                tmp_path / f"止める{PACKAGE_SUFFIX}",
                PackOptions(),
                scratch=tmp_path / "scratch",
                cancelled=lambda: True,
            )
        assert read == []

    @staticmethod
    def _outside_models(tmp_path: Path, count: int) -> tuple[Any, Any, list[Path]]:
        """共有のフォルダに絵を使う外の AI のモデルを ``count`` 個置いた作品と、読んでよい範囲"""
        from sashimono.core.model_scope import ModelScope
        from sashimono.effects.sources import MODEL

        shared = tmp_path / "共有"
        shared.mkdir()
        (shared / "t.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (shared / "a.mtl").write_text("newmtl red\nKd 1 0 0\nmap_Kd t.png\n", encoding="utf-8")
        objs = []
        clips = []
        for number in range(count):
            obj = shared / f"形{number}.obj"
            obj.write_text(
                "mtllib a.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl red\nf 1 2 3\n", encoding="utf-8"
            )
            objs.append(obj)
            params = {**MODEL.default_params(), "file": str(obj), "outside_ai": True}
            clips.append(
                Clip(
                    timeline_start=40 * number,
                    duration=30,
                    source=GeneratedSource(MODEL.kind, params),
                )
            )
        scope = ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))
        return _project([], clips), scope, objs

    def test_a_package_is_not_placed_when_the_scope_narrows_before_it_is_finished(
        self, tmp_path: Path
    ) -> None:
        """作り始めた後に外の AI の素材の許しを取り消したら、ZIP を仕上げても置かず、仮のファイルも
        残さない 始めた時の範囲で収めたまま置くと、取り消した素材を人へ渡す（#654 の CodeRabbit の
        講評）
        """
        from sashimono.core.model_scope import ModelScope, set_scope_source
        from sashimono.engine.encode.export_job import ScopeGuard

        project, scope, _objs = self._outside_models(tmp_path, 1)
        current = [scope]

        def taken_back(_fraction: float, _text: str) -> None:
            # 中身を書いている間に取り消す
            current[0] = ModelScope(project_folder=str(tmp_path / "作品"))

        out = tmp_path / "出力"
        out.mkdir()
        package = out / f"取り消し{PACKAGE_SUFFIX}"
        guard = ScopeGuard()
        set_scope_source(lambda: current[0])
        try:
            with pytest.raises(PackageError, match="狭まった"):
                write_package(
                    project,
                    package,
                    PackOptions(),
                    scratch=tmp_path / "scratch",
                    progress=taken_back,
                    scope=scope,
                    guard=guard,
                )
            assert guard.narrowed()
        finally:
            set_scope_source(None)
        assert list(out.iterdir()) == []

    def test_a_package_is_not_placed_when_the_scope_narrows_while_it_is_synced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """書き終えて同期している間に許しを取り消しても、名前を付ける直前に見て置かない 前からある
        パッケージは変えない ``fill`` の最後で見ると、同期の間の取り消しを見落とす（#654 の
        CodeRabbit）
        """
        from sashimono.core.model_scope import ModelScope, set_scope_source
        from sashimono.engine.encode.export_job import ScopeGuard

        project, scope, _objs = self._outside_models(tmp_path, 1)
        current = [scope]
        plain = os.fsync

        def synced_then_taken_back(number: int) -> None:
            plain(number)
            current[0] = ModelScope(project_folder=str(tmp_path / "作品"))

        monkeypatch.setattr(os, "fsync", synced_then_taken_back)
        out = tmp_path / "出力"
        out.mkdir()
        package = out / f"取り消し{PACKAGE_SUFFIX}"
        package.write_bytes(b"old")
        set_scope_source(lambda: current[0])
        try:
            with pytest.raises(PackageError, match="狭まった"):
                write_package(
                    project,
                    package,
                    PackOptions(),
                    scratch=tmp_path / "scratch",
                    scope=scope,
                    guard=ScopeGuard(),
                )
        finally:
            set_scope_source(None)
        assert package.read_bytes() == b"old"
        assert list(out.iterdir()) == [package]

    def test_a_package_stops_at_the_next_model_when_the_scope_narrows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """収める途中で許しを取り消したら、次のモデルを読まずに止める（モデルごとの境界で見る）"""
        from sashimono.core.model_scope import ModelScope, set_scope_source
        from sashimono.engine.encode.export_job import ScopeGuard
        from sashimono.engine.package import archive
        from sashimono.engine.shapes3d import model_files as plain

        project, scope, _objs = self._outside_models(tmp_path, 2)
        current = [scope]
        read: list[Path] = []

        def read_then_taken_back(path: Path, chosen: ModelScope | None = None) -> Any:
            read.append(path)
            current[0] = ModelScope(project_folder=str(tmp_path / "作品"))
            return plain(path, chosen)

        monkeypatch.setattr(archive, "model_files", read_then_taken_back)
        package = tmp_path / f"取り消し{PACKAGE_SUFFIX}"
        set_scope_source(lambda: current[0])
        try:
            with pytest.raises(PackageError, match="狭まった"):
                write_package(
                    project,
                    package,
                    PackOptions(),
                    scratch=tmp_path / "scratch",
                    scope=scope,
                    guard=ScopeGuard(),
                )
        finally:
            set_scope_source(None)
        assert len(read) == 1
        assert not package.exists()

    def test_a_package_whose_manifest_would_be_too_large_is_refused_before_writing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """モデルの MTL と絵は欄から見えないまま目録の項目になる 書く側が開く側と同じ上限で
        見ないと、書けても同じ版で開けないパッケージになる（#654 の CodeRabbit の講評）
        """
        from sashimono.effects.sources import MODEL
        from sashimono.engine.package import archive

        folder = tmp_path / "モデル"
        folder.mkdir()
        names = []
        for number in range(40):
            (folder / f"{number}.mtl").write_text(f"newmtl m{number}\nKd 1 0 0\n", encoding="utf-8")
            names.append(f"mtllib {number}.mtl\n")
        obj = folder / "形.obj"
        obj.write_text("".join(names) + "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
        params = {**MODEL.default_params(), "file": str(obj)}
        project = _project(
            [], [Clip(timeline_start=0, duration=30, source=GeneratedSource(MODEL.kind, params))]
        )
        # 開く側と同じ定数を下げると、書く側も同じ値で断る
        monkeypatch.setattr(archive, "_MANIFEST_LIMIT", 8 << 10)
        package = tmp_path / f"大きな目録{PACKAGE_SUFFIX}"
        with pytest.raises(PackageError, match="目録"):
            write_package(project, package, PackOptions(), scratch=tmp_path / "scratch")
        assert not package.exists()

    def test_an_obj_that_cannot_be_read_does_not_count_for_the_space(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """読めないと決まっている大きな OBJ は収めない 容量の見積もりに入れると、収めない分まで
        空きを求め、書ける書き出しを断る（#654 の CodeRabbit）
        """
        from sashimono.effects.sources import MODEL
        from sashimono.engine import shapes3d
        from sashimono.engine.package import archive

        obj = tmp_path / "大きい.obj"
        obj.write_text("v 0 0 0\n" * 1000, encoding="utf-8")
        monkeypatch.setattr(shapes3d, "MAX_MODEL_BYTES", 4000)
        monkeypatch.setattr(archive, "_SPACE_RATIO", Fraction(1))
        monkeypatch.setattr(archive, "_SPACE_EXTRA", 0)
        monkeypatch.setattr(archive, "_free_space", lambda _folder: 2000)
        params = {**MODEL.default_params(), "file": str(obj)}
        project = _project(
            [], [Clip(timeline_start=0, duration=30, source=GeneratedSource(MODEL.kind, params))]
        )
        result = write_package(
            project, tmp_path / f"収めない{PACKAGE_SUFFIX}", PackOptions(), scratch=tmp_path / "s"
        )
        assert result.withheld_model_files == ("大きい.obj",)
        assert result.file_count == 0

    def test_one_mtl_used_from_two_folders_keeps_each_picture(self, tmp_path: Path) -> None:
        """絵の名前は OBJ のフォルダから解くので、同じ MTL でも OBJ ごとに指す絵が違いうる MTL を
        場所だけで 1 度にまとめると、後の OBJ が前の OBJ の絵を指す（#654 の CodeRabbit）
        """
        from sashimono.effects.sources import MODEL
        from sashimono.engine.shapes3d import load_model

        top = tmp_path / "モデル"
        (top / "sub").mkdir(parents=True)
        (top / "sub" / "m.mtl").write_text(
            "newmtl pic\nKd 1 1 1\nmap_Kd 絵.png\n", encoding="utf-8"
        )
        (top / "絵.png").write_bytes(_png((255, 0, 0)))
        (top / "sub" / "絵.png").write_bytes(_png((0, 255, 0)))
        shape = "v 0 0 0\nv 1 0 0\nv 0 1 0\nvt 0 0\nvt 1 0\nvt 0 1\nusemtl pic\nf 1/1 2/2 3/3\n"
        (top / "上.obj").write_text(f"mtllib sub/m.mtl\n{shape}", encoding="utf-8")
        (top / "sub" / "下.obj").write_text(f"mtllib m.mtl\n{shape}", encoding="utf-8")

        def clip(path: Path, start: int) -> Clip:
            params = {**MODEL.default_params(), "file": str(path)}
            return Clip(
                timeline_start=start, duration=30, source=GeneratedSource(MODEL.kind, params)
            )

        project = _project([], [clip(top / "上.obj", 0), clip(top / "sub" / "下.obj", 40)])
        package = tmp_path / f"2 つ{PACKAGE_SUFFIX}"
        write_package(project, package, PackOptions(), scratch=tmp_path / "scratch")
        opened = open_package(package, tmp_path / "開く")
        clips = load_project(opened.project_path).timeline.tracks[0].clips
        pictures = []
        for found in clips:
            assert found.source is not None
            model = load_model(Path(str(found.source.params["file"])), False)
            assert model is not None
            ((texture, _first, _count),) = model.parts
            assert texture is not None
            pictures.append(texture.read_bytes())
        assert pictures == [
            (top / "絵.png").read_bytes(),
            (top / "sub" / "絵.png").read_bytes(),
        ]

    def test_a_packaged_model_reads_nothing_outside_the_opened_folder(self, tmp_path: Path) -> None:
        """細工したパッケージの OBJ が展開した先の外の MTL を指しても、OBJ のフォルダの下しか
        開かない（#654 の CodeRabbit の講評） 開くと、渡された作品が手元の別のファイルを読む
        """
        from sashimono.effects.sources import MODEL
        from sashimono.engine.shapes3d import load_model

        obj = tmp_path / "形.obj"
        obj.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
        params = {**MODEL.default_params(), "file": str(obj)}
        source = GeneratedSource(kind=MODEL.kind, params=params)
        project = _project([], [Clip(timeline_start=0, duration=30, source=source)])
        package = tmp_path / f"細工{PACKAGE_SUFFIX}"
        write_package(project, package, PackOptions(), scratch=tmp_path / "scratch")
        # 中の OBJ は files/ の下に出る 2 つ上は展開した先の外
        hostile = "mtllib ../../手元.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl red\nf 1 2 3\n".encode()
        with zipfile.ZipFile(package) as zipped:
            files = {name: zipped.read(name) for name in zipped.namelist()}
        manifest = json.loads(files["manifest.json"])
        for entry in manifest["entries"]:
            if entry["path"].endswith(".obj"):
                files[entry["path"]] = hostile
                entry["size"] = len(hostile)
                entry["sha256"] = hashlib.sha256(hostile).hexdigest()
        files["manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        with zipfile.ZipFile(package, "w") as zipped:
            for name, content in files.items():
                zipped.writestr(name, content)
        opened = open_package(package, tmp_path / "開く")
        (opened.folder.parent / "手元.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
        clip = load_project(opened.project_path).timeline.tracks[0].clips[0]
        assert clip.source is not None
        moved = clip.source.params["file"]
        assert isinstance(moved, str)
        model = load_model(Path(moved), False)
        assert model is not None
        assert [place.name for place in model.refused] == ["手元.mtl"]
        colors = {tuple(round(float(c), 2) for c in row[8:11]) for row in model.vertices}
        assert (1.0, 0.0, 0.0) not in colors

    def test_the_package_hides_the_original_folders(self, media_dir: Path, tmp_path: Path) -> None:
        """元のフォルダにはユーザー名が入る 渡した相手に見せない"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        with zipfile.ZipFile(package) as zipped:
            for name in zipped.namelist():
                if name.endswith((".sme", ".json")):
                    assert str(item.path.parent) not in zipped.read(name).decode("utf-8")
            assert all(info.compress_type == zipfile.ZIP_STORED for info in zipped.infolist())

    def test_spans_outside_the_earlier_range_are_refused(self) -> None:
        """重なりが無いのに空の範囲で書くと、全体がある素材と読まれて範囲の外の編集が通る"""
        item = MediaItem(
            path=Path("D:/展開/media/0001.mp4"),
            duration=Fraction(60),
            packed=(PackedSpan(Fraction(10), Fraction(20)),),
        )
        with pytest.raises(PackageError, match="重なりません"):
            archive._packed_spans(item, [Span(Fraction(30), Fraction(40))])
        assert archive._packed_spans(item, [Span(Fraction(15), Fraction(25))]) == (
            PackedSpan(Fraction(15), Fraction(20)),
        )

    def test_a_renamed_folder_still_finds_its_media(self, media_dir: Path, tmp_path: Path) -> None:
        """仮のフォルダから相対の場所を数えると ../作品/media/… になり、名前を変えると見失う"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        opened = open_package(package, tmp_path / "opened")
        renamed = opened.folder.with_name("名前を変えた")
        opened.folder.rename(renamed)
        again = load_project(renamed / opened.project_path.name)
        assert again.media[0].path.is_file()
        assert again.media[0].path.is_relative_to(renamed.resolve())

    def test_an_unused_media_does_not_block_opening(self, media_dir: Path, tmp_path: Path) -> None:
        """素材一覧に使っていない素材があるだけで開けないと、書き出せたのに渡した先で開けない"""
        item = probe_media(_video(media_dir))
        spare = replace(probe_media(_picture(tmp_path)), id=MediaId("spare"))
        project = _project([item, spare], [_clip(item, 0, 30, Fraction(1))])
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        result = write_package(project, package, PackOptions(), scratch=tmp_path / "s")
        assert result.media_count == 1 and result.unused_media == ("模様.png",)
        opened = open_package(package, tmp_path / "opened")
        again = load_project(opened.project_path)
        assert [m.id for m in again.media] == [item.id, spare.id]
        assert str(tmp_path) not in str(again.media[1].path.relative_to(opened.folder))

    def test_an_unloaded_script_stops_the_export(self, media_dir: Path, tmp_path: Path) -> None:
        """読み込んでいないスクリプトはどの欄がファイルか分からず、元の PC の場所が残ったまま渡る"""
        item = probe_media(_video(media_dir))
        unknown = Effect(
            kind="aviutl:無い/無い.anm:無い", params={"file": "C:/Users/秘密/画像.png"}
        )
        clip = replace(_clip(item, 0, 30, Fraction(1)), effects=(unknown,))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        with pytest.raises(PackageError, match="読み込んでいないスクリプト"):
            write_package(_project([item], [clip]), package, PackOptions(), scratch=tmp_path / "s")
        assert not package.exists()

    def test_a_file_outside_the_package_is_not_followed(
        self, media_dir: Path, tmp_path: Path
    ) -> None:
        """細工した作品が共有のフォルダを指すと、描くたびにその機械へつないで認証を試みる"""
        item = probe_media(_video(media_dir))
        blend = Effect(kind="image_blend", params={"image_file": str(_picture(tmp_path))})
        clip = replace(_clip(item, 0, 30, Fraction(1)), effects=(blend,))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(_project([item], [clip]), package, PackOptions(), scratch=tmp_path / "s")

        def point_outside(manifest: dict[str, object], project: dict[str, object]) -> None:
            clips = project["timeline"]["tracks"][0]["clips"]  # type: ignore[index]
            clips[0]["effects"][0]["params"]["image_file"] = r"\\attacker\share\x.png"
            clips[0]["source"] = {
                "kind": "aviutl:無い/無い.anm:無い",
                "params": {
                    "f": "files/0002.png",
                    "g": "C:/Users/秘密/y.png",
                    "u": r"\\attacker\z",
                    "h": "D:/秘密/h.png",
                    "n": "files/0001.png",
                    "t": "/字幕",
                },
            }
            # 書き出した側が g をファイルの欄と記した（スクリプトの無い PC でも付け替える）
            # u と h は記さずに共有のフォルダと手元の場所を指させる（細工したパッケージ）
            fields = manifest["file_fields"]
            assert isinstance(fields, list)
            fields.append(f"source:aviutl:無い/無い.anm:無い:{clips[0]['id']}/g")

        _rewrite(package, point_outside)
        opened = open_package(package, tmp_path / "opened")
        clip = load_project(opened.project_path).timeline.tracks[0].clips[0]
        image = clip.effects[0].params["image_file"]
        assert isinstance(image, str) and Path(image).is_relative_to(opened.folder)
        assert clip.source is not None
        assert "attacker" not in str(clip.source)
        assert Path(str(clip.source.params["g"])) == opened.folder / "missing" / "y.png"
        # 記していなくても、手元の場所を指す文字は外を指さない場所へ置き換える
        assert Path(str(clip.source.params["h"])) == opened.folder / "missing" / "h.png"
        # ファイルの欄と記していない文字は、場所に見えても、中の名前と同じでも文のまま残す
        assert clip.source.params["t"] == "/字幕"
        assert clip.source.params["n"] == "files/0001.png"

    def test_a_folder_field_stops_the_export(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """フォルダはまだ入れられない 書き出すと欄に元の PC の場所（ユーザー名）が残って渡る"""
        item = probe_media(_video(media_dir))
        effect = Effect(kind="image_blend", params={"image_file": "C:/Users/秘密/素材"})
        clip = replace(_clip(item, 0, 30, Fraction(1)), effects=(effect,))
        folder = (FileSpec("image_file", "フォルダ", directory=True),)
        real = plan._specs_of
        monkeypatch.setattr(
            plan,
            "_specs_of",
            lambda kind, *, source: folder if kind == "image_blend" else real(kind, source=source),
        )
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        with pytest.raises(PackageError, match="フォルダを指すエフェクト"):
            write_package(_project([item], [clip]), package, PackOptions(), scratch=tmp_path / "s")
        assert not package.exists()

    def test_a_folder_field_stops_the_open(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """フォルダの欄に値があるのは細工したパッケージ 描くたびに置いた場所を読みに行く"""
        item = probe_media(_video(media_dir))
        blend = Effect(kind="image_blend", params={"image_file": str(_picture(tmp_path))})
        clip = replace(_clip(item, 0, 30, Fraction(1)), effects=(blend,))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(_project([item], [clip]), package, PackOptions(), scratch=tmp_path / "s")

        def point_outside(_manifest: dict[str, object], project: dict[str, object]) -> None:
            clips = project["timeline"]["tracks"][0]["clips"]  # type: ignore[index]
            clips[0]["effects"][0]["params"]["image_file"] = r"\\attacker\share"

        _rewrite(package, point_outside)
        # 開く PC では、この欄がフォルダを指す（書き出しでは断るので、細工しないと値は入らない）
        folder = (FileSpec("image_file", "フォルダ", directory=True, texture=True),)
        real = plan._specs_of
        monkeypatch.setattr(
            plan,
            "_specs_of",
            lambda kind, *, source: folder if kind == "image_blend" else real(kind, source=source),
        )
        with pytest.raises(PackageError, match="フォルダを指すエフェクト"):
            open_package(package, tmp_path / "opened")
        assert not any((tmp_path / "opened").iterdir())

    @pytest.mark.parametrize("limit", ["_MANIFEST_LIMIT", "_PROJECT_LIMIT"])
    def test_a_huge_manifest_or_project_is_refused(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
    ) -> None:
        """目録と作品はまるごと読む 巨大な物を置かれると、開くだけでメモリを使い切って落ちる"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        monkeypatch.setattr(archive, limit, 16)
        with pytest.raises(PackageError, match="大きすぎます"):
            open_package(package, tmp_path / "opened")
        opened = tmp_path / "opened"
        assert not opened.exists() or not any(opened.iterdir())

    def test_a_lying_size_does_not_read_past_the_limit(self, tmp_path: Path) -> None:
        """中の見出しの大きさは偽れる 見出しを信じず、読むときも上限の先は手元に置かない"""
        package = tmp_path / "lie.zip"
        with zipfile.ZipFile(package, "w") as zipped:
            zipped.writestr("big.json", b"x" * 64)
        with zipfile.ZipFile(package) as zipped:
            zipped.getinfo("big.json").file_size = 8
            with pytest.raises((PackageError, zipfile.BadZipFile)):
                archive._bounded_read(zipped, "big.json", 16, "目録")

    def test_a_file_for_a_missing_script_is_moved_too(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """開く PC にスクリプトが無くても、入れたファイルを指す欄は展開した先へ付け替える
        付け替えないと、後でスクリプトを入れても画像が見つからない"""
        item = probe_media(_video(media_dir))
        blend = Effect(kind="image_blend", params={"image_file": str(_picture(tmp_path))})
        clip = replace(_clip(item, 0, 30, Fraction(1)), effects=(blend,))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(_project([item], [clip]), package, PackOptions(), scratch=tmp_path / "s")
        # 開く PC には定義が無い（スクリプトを入れていない）
        real = plan._specs_of
        monkeypatch.setattr(
            plan,
            "_specs_of",
            lambda kind, *, source: None if kind == "image_blend" else real(kind, source=source),
        )
        opened = open_package(package, tmp_path / "opened")
        monkeypatch.undo()
        params = load_project(opened.project_path).timeline.tracks[0].clips[0].effects[0].params
        assert Path(str(params["image_file"])) == opened.folder / "files" / "0001.png"

    def test_the_media_keeps_its_name(self, media_dir: Path, tmp_path: Path) -> None:
        """中の名前は番号だけなので、名前を残さないと開いた先で 0001.mp4 としか出ない"""
        item = replace(probe_media(_video(media_dir)), display_name="")
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        moved = load_project(open_package(package, tmp_path / "opened").project_path).media[0]
        assert moved.display_name == item.path.name

    def test_sound_files_kept_as_they_are_are_reported(self, tmp_path: Path) -> None:
        """WAV も作った人の名前などを持ちうる 取り除けずに入れたのに黙ると、気付かずに渡す"""
        if shutil.which("ffmpeg") is None:
            pytest.skip("ffmpeg が無いので素材を作れない")
        sound = tmp_path / "声.wav"
        _ffmpeg("-f", "lavfi", "-i", "sine=duration=2", "-metadata", "artist=秘密の人", str(sound))
        item = probe_media(sound)
        clip = _clip(item, 0, 30, Fraction(0))
        result = write_package(
            _project([item], [clip]),
            tmp_path / f"p{PACKAGE_SUFFIX}",
            PackOptions(),
            scratch=tmp_path / "s",
        )
        assert result.metadata_kept == ("声.wav",)

    def test_a_broken_font_list_leaves_nothing_behind(
        self, media_dir: Path, tmp_path: Path
    ) -> None:
        """展開の後に目録の形で落ちると、取り出したフォルダが残り、開き直すたびに増える"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )

        def break_fonts(manifest: dict[str, object], _project: dict[str, object]) -> None:
            manifest["fonts"] = None

        _rewrite(package, break_fonts)
        with pytest.raises(PackageError, match="fonts"):
            open_package(package, tmp_path / "opened")
        opened = tmp_path / "opened"
        assert not opened.exists() or not list(opened.iterdir())

    def test_a_broken_package_is_not_opened(self, media_dir: Path, tmp_path: Path) -> None:
        """壊れた素材のまま開くと、編集の途中で絵が崩れて原因が分からない 展開した物も残さない"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        data = bytearray(package.read_bytes())
        with zipfile.ZipFile(package) as zipped:
            media = next(info for info in zipped.infolist() if info.filename.startswith("media/"))
            offset = (
                media.header_offset + 30 + len(media.filename.encode()) + len(media.extra) + 100
            )
        data[offset] ^= 0xFF
        package.write_bytes(bytes(data))
        with pytest.raises(PackageError):
            open_package(package, tmp_path / "opened")
        assert not any((tmp_path / "opened").iterdir())

    def test_a_cut_short_package_is_not_opened(self, media_dir: Path, tmp_path: Path) -> None:
        """途中で切れたパッケージ（写しかけ）を開くと、素材の足りない作品になる"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        package.write_bytes(package.read_bytes()[: package.stat().st_size // 2])
        with pytest.raises(PackageError):
            open_package(package, tmp_path / "opened")

    def test_a_newer_package_asks_for_an_update(self, tmp_path: Path) -> None:
        """読めない形を推して開くと黙って何かを落とす 更新を頼む"""
        package = tmp_path / f"new{PACKAGE_SUFFIX}"
        with zipfile.ZipFile(package, "w") as zipped:
            zipped.writestr(
                "manifest.json",
                json.dumps({"format": "sashimono-package", "version": 9, "minimum": 9}),
            )
        with pytest.raises(PackageError, match="更新"):
            open_package(package, tmp_path / "opened")

    def test_a_name_that_leaves_the_folder_is_refused(self, tmp_path: Path) -> None:
        """``..`` を含む名前を展開すると、展開先の外のファイルを書き換えられる"""
        package = tmp_path / f"evil{PACKAGE_SUFFIX}"
        manifest = {
            "format": "sashimono-package",
            "version": 1,
            "minimum": 1,
            "project": {"path": "project.sme", "size": 0, "sha256": "0" * 64},
            "entries": [{"path": "../../evil.txt", "size": 1, "sha256": "0" * 64}],
        }
        with zipfile.ZipFile(package, "w") as zipped:
            zipped.writestr("manifest.json", json.dumps(manifest))
            zipped.writestr("../../evil.txt", "x")
        with pytest.raises(PackageError, match="扱えない名前"):
            open_package(package, tmp_path / "opened")
        assert not (tmp_path.parent / "evil.txt").exists()

    def test_too_little_space_is_refused_before_writing(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """書いている途中で空きが尽きると、時間を掛けた後で失敗する 先に断る"""
        item = probe_media(_video(media_dir))
        monkeypatch.setattr(archive, "_free_space", lambda _folder: 1024)
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        with pytest.raises(PackageError, match="空きが足りません"):
            write_package(
                _project([item], [_clip(item, 0, 30, Fraction(1))]),
                package,
                PackOptions(),
                scratch=tmp_path / "s",
            )
        assert not package.exists()

    def test_too_little_space_is_refused_before_extracting(
        self, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """展開の途中で空きが尽きると、半分だけ取り出した物が残る 先に断る"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(),
            scratch=tmp_path / "s",
        )
        monkeypatch.setattr(archive, "_free_space", lambda _folder: 1024)
        with pytest.raises(PackageError, match="空きが足りません"):
            open_package(package, tmp_path / "opened")

    def test_a_missing_media_file_is_refused(self, media_dir: Path, tmp_path: Path) -> None:
        """素材の無い作品をまとめると、開いた先でも絵が出ない 何が無いかを言って断る"""
        source = tmp_path / "消える.mp4"
        shutil.copyfile(_video(media_dir), source)
        item = probe_media(source)
        source.unlink()
        with pytest.raises(PackageError, match="消える"):
            write_package(
                _project([item], [_clip(item, 0, 30, Fraction(1))]),
                tmp_path / f"p{PACKAGE_SUFFIX}",
                PackOptions(),
                scratch=tmp_path / "s",
            )

    def test_whole_media_lets_trims_grow(self, media_dir: Path, tmp_path: Path) -> None:
        """まるごとを選んだのに範囲だけ入ると、範囲の外へトリムを伸ばせない"""
        item = probe_media(_video(media_dir))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [_clip(item, 0, 30, Fraction(1))]),
            package,
            PackOptions(whole=True),
            scratch=tmp_path / "s",
        )
        opened = open_package(package, tmp_path / "opened")
        moved = load_project(opened.project_path).media[0]
        assert _frames_equal(item.path, moved.path, [Span(Fraction(0), Fraction(7))])
        # まるごと入れた素材は範囲を持たない 持たせると、入っている所まで断る
        assert moved.packed == ()

    def test_the_opened_work_knows_which_range_is_inside(
        self, media_dir: Path, tmp_path: Path
    ) -> None:
        """範囲を持たないと、開いた先で範囲の外へトリムを伸ばしたクリップが黙って何も出さない"""
        item = probe_media(_video(media_dir))
        clip = _clip(item, 60, 30, Fraction(2))
        package = tmp_path / f"p{PACKAGE_SUFFIX}"
        write_package(
            _project([item], [clip]),
            package,
            PackOptions(margin=Fraction(1, 2)),
            scratch=tmp_path / "s",
        )
        opened = open_package(package, tmp_path / "opened")
        again = load_project(opened.project_path)
        assert again.media[0].packed == (PackedSpan(Fraction(3, 2), Fraction(7, 2)),)
        document = Document(again)
        with pytest.raises(ValueError, match="持ち出し用パッケージに入っている範囲"):
            document.execute(TrimClip(clip.id, head_delta=-30))
        document.execute(TrimClip(clip.id, head_delta=-10))


def _png(colour: tuple[int, int, int]) -> bytes:
    """1 色の 2×2 の PNG 外の道具を使わずに組む（ffmpeg の無い所でも作れる）"""
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + bytes(colour) * 2
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * 2))
        + chunk(b"IEND", b"")
    )


def _picture(directory: Path) -> Path:
    path = directory / "模様.png"
    if not path.exists():
        _ffmpeg("-f", "lavfi", "-i", "color=c=red:size=8x8", "-frames:v", "1", str(path))
    return path


def _jpeg_with_exif(orientation: int) -> bytes:
    """向きと撮った場所（GPS の札）を持つ EXIF の付いた小さな JPEG"""
    entries = [
        struct.pack(">HHI", 0x0112, 3, 1) + struct.pack(">HH", orientation, 0),
        struct.pack(">HHII", 0x8825, 4, 1, 0),
    ]
    tiff = (
        b"MM\x00\x2a" + struct.pack(">I", 8) + struct.pack(">H", len(entries)) + b"".join(entries)
    )
    tiff += struct.pack(">I", 0) + b"GPS-SECRET-PLACE"
    body = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body
    jfif = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    dqt = b"\xff\xdb" + struct.pack(">H", 67) + b"\x00" + bytes(64)
    return b"\xff\xd8" + jfif + app1 + dqt + b"\xff\xda\x00\x02PIXELS\xff\xd9"


class TestScrub:
    def test_a_jpeg_loses_the_place_but_keeps_the_turn(self) -> None:
        """場所が残ると渡した相手に住まいが分かる 向きが消えると縦の写真が寝る"""
        cleaned = scrub_image(_jpeg_with_exif(6), ".jpg")
        assert cleaned is not None
        assert b"GPS-SECRET-PLACE" not in cleaned
        assert b"Exif\x00\x00" in cleaned
        position = cleaned.index(b"Exif\x00\x00") + 6
        tiff = cleaned[position:]
        assert struct.unpack(">HHIHH", tiff[10:22])[0] == 0x0112
        assert struct.unpack(">H", tiff[18:20])[0] == 6
        assert cleaned.endswith(b"PIXELS\xff\xd9")

    def test_an_exif_after_the_tables_keeps_the_turn(self) -> None:
        """画素の表の後ろに EXIF がある写真で向きを落とすと、寝た絵になる"""
        original = _jpeg_with_exif(8)
        start = original.index(b"\xff\xe1")
        end = original.index(b"\xff\xdb")
        moved = original[:start] + original[end:-12] + original[start:end] + original[-12:]
        cleaned = scrub_image(moved, ".jpg")
        assert cleaned is not None and b"GPS-SECRET-PLACE" not in cleaned
        tiff = cleaned[cleaned.index(b"Exif\x00\x00") + 6 :]
        assert struct.unpack(">H", tiff[18:20])[0] == 8

    def test_metadata_between_scans_and_after_the_end_goes(self) -> None:
        """段階的な JPEG は走査の間にも注記を置ける 終わりの後ろの別の絵も EXIF を持つ"""
        original = _jpeg_with_exif(6)
        head = original[: original.index(b"\xff\xda")]
        comment = b"NAME-SECRET"
        xmp = b"http://ns.adobe.com/xap/1.0/\x00PLACE-SECRET"
        dht = b"\xff\xc4" + struct.pack(">H", 3) + b"\x00"
        # Adobe の APP14 は色の並びの印 走査の間にあっても、落とすと色が変わる
        adobe = b"\xff\xee" + struct.pack(">H", 14) + b"Adobe\x00\x64\x00\x00\x00\x00\x01"
        scans = (
            b"\xff\xda\x00\x02SCAN1\xff\x00a"
            + b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment
            + b"\xff\xe1" + struct.pack(">H", len(xmp) + 2) + xmp
            + dht
            + adobe
            + b"\xff\xda\x00\x02SCAN2\xff\xd0b"
            + b"\xff\xd9"
        )  # fmt: skip
        cleaned = scrub_image(head + scans + b"TRAILER-SECRET", ".jpg")
        assert cleaned is not None
        for secret in (b"NAME-SECRET", b"PLACE-SECRET", b"TRAILER-SECRET", b"GPS-SECRET-PLACE"):
            assert secret not in cleaned
        assert b"SCAN1\xff\x00a" in cleaned and dht in cleaned and adobe in cleaned
        assert cleaned.endswith(b"SCAN2\xff\xd0b\xff\xd9")

    def test_a_jpeg_without_its_end_is_left_alone(self) -> None:
        """終わりが無い（途中で切れた）JPEG は読み違えうる 取り除いたと言わず、そのまま入れる"""
        assert scrub_image(_jpeg_with_exif(6)[:-2], ".jpg") is None

    def test_an_upright_jpeg_gets_no_exif(self) -> None:
        """向きが既定なら EXIF ごと要らない 空の EXIF を足すと読めない読み手がある"""
        cleaned = scrub_image(_jpeg_with_exif(1), ".jpg")
        assert cleaned is not None and b"Exif" not in cleaned

    def test_a_png_loses_its_text(self) -> None:
        """PNG の文字の塊にも撮った場所や作った人の名前が入りうる"""
        import zlib

        def chunk(kind: bytes, data: bytes) -> bytes:
            return (
                struct.pack(">I", len(data))
                + kind
                + data
                + struct.pack(">I", zlib.crc32(kind + data))
            )

        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", bytes(13)) + chunk(b"tEXt", b"Author\x00secret")
        png += chunk(b"IDAT", b"pixels") + chunk(b"IEND", b"")
        cleaned = scrub_image(png, ".png")
        assert cleaned is not None and b"secret" not in cleaned and b"pixels" in cleaned
