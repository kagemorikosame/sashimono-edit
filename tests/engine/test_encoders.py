"""映像のエンコーダの選び方（#365 AMD の GPU の AMF）

AMD の GPU の無い機械（この開発機と CI）では、AMF は FFmpeg に入っていても開けない
候補に足しても、必ず次の候補へ落ちることをここで押さえる AMD の実機での確かめは Issue に残す
"""

from __future__ import annotations

import ctypes
import random
import sys
import threading
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import av.error
import numpy as np
import pytest

from sashimono import native
from sashimono.core.model import MediaItem, VideoStreamInfo
from sashimono.core.timebase import FrameRate
from sashimono.engine import encoders
from sashimono.engine.cache import proxy
from sashimono.engine.cache.store import CacheStore
from sashimono.engine.encode import exporter
from sashimono.engine.encoders import (
    ENCODER_PRIORITIES,
    PRIORITY_AMD,
    PRIORITY_AUTO,
    PRIORITY_CPU,
    PRIORITY_INTEL,
    encoder_vendor,
    order_by_priority,
)
from tests.media_fixtures import SampleMedia

#: 試験で使う並び 書き出しと控えの既定と同じ形
ALL = ["h264_nvenc", "h264_amf", "h264_qsv", "libx264"]


@pytest.fixture
def forget_usable(probe_here: None) -> None:
    """書けるかの答えを、試験の前後で忘れる 偽の答えが後の試験へ漏れると本物の NVENC が外れる

    差し替えた偽のエンコーダは子のプロセスに届かないので、確かめはこの中で行う
    """


def _no_amd(name: str) -> None:
    """AMD の GPU の無い機械を真似る AMF だけ、この開発機と同じ失敗で断る"""
    if name.endswith("_amf"):
        raise RuntimeError("AMF を開けない（AMD の GPU が無い）")


class TestOrder:
    def test_amf_sits_between_nvenc_and_qsv(self) -> None:
        # 崩れると、NVENC の無い AMD の機械で CPU に落ちて書き出しが遅いまま、
        # または NVIDIA と AMD の両方がある機械で NVENC より AMF が先に選ばれる
        for preference in (exporter.VIDEO_CODEC_PREFERENCE, proxy.CODEC_PREFERENCE):
            assert list(preference) == ALL

    def test_auto_keeps_the_order(self) -> None:
        # 崩れると、設定を触っていない人の既定のエンコーダが変わる
        assert order_by_priority(ALL, PRIORITY_AUTO) == ALL

    @pytest.mark.parametrize(
        ("priority", "first"),
        [(PRIORITY_AMD, "h264_amf"), (PRIORITY_INTEL, "h264_qsv"), (PRIORITY_CPU, "libx264")],
    )
    def test_the_chosen_side_comes_first_and_the_rest_keep_their_order(
        self, priority: str, first: str
    ) -> None:
        # 崩れると、設定で選んだ側が使われないか、選んだ側が使えないときの落ち先が変わる
        ordered = order_by_priority(ALL, priority)
        assert ordered[0] == first
        assert [name for name in ordered if name != first] == [n for n in ALL if n != first]

    def test_an_unknown_priority_is_refused(self) -> None:
        # 黙って自動に戻すと、選んだ物が効かない理由が分からない
        with pytest.raises(ValueError, match="優先"):
            order_by_priority(ALL, "matrox")

    @pytest.mark.parametrize(
        ("name", "vendor"),
        [
            ("h264_nvenc", "nvidia"),
            ("hevc_amf", PRIORITY_AMD),
            ("h264_amf", PRIORITY_AMD),
            ("h264_qsv", PRIORITY_INTEL),
            ("libx264", PRIORITY_CPU),
        ],
    )
    def test_the_vendor_is_read_from_the_name(self, name: str, vendor: str) -> None:
        # 外れると、AMD を先にと選んでも AMF が前に来ない
        assert encoder_vendor(name) == vendor

    def test_every_priority_is_known(self) -> None:
        # 設定画面に出す項目と、ここで受け付ける項目が食い違うと、選んだだけで書き出しが断られる
        assert set(ENCODER_PRIORITIES) == {
            PRIORITY_AUTO,
            PRIORITY_AMD,
            PRIORITY_INTEL,
            PRIORITY_CPU,
        }


class TestProbe:
    def test_amf_without_an_amd_gpu_is_not_usable(self, forget_usable: None) -> None:
        """この開発機と CI には AMD の GPU が無い 入っているだけの AMF を使えると数えない

        数えると、書き出しの既定や控えの作成が AMF を先に試し、失敗してから次へ移る
        """
        try:
            encoders.probe_encoder("h264_amf")
        except Exception:
            assert not encoders.usable("h264_amf")
        else:
            pytest.skip("この機械では AMF で書ける（AMD の GPU がある）")

    def test_an_encoder_that_opens_but_writes_nothing_is_not_usable(
        self, monkeypatch: pytest.MonkeyPatch, forget_usable: None
    ) -> None:
        """開けても 1 コマも書けないエンコーダは使えないと数える

        開けるかだけで選ぶと、駆動が最初のコマで断る機械では書き出しの途中で失敗する
        """

        class Silent:
            """開けるが何も出さない文脈"""

            def encode(self, _frame: object) -> list[object]:
                return []

        monkeypatch.setattr(encoders, "_open_context", lambda _name: Silent())
        assert not encoders.usable("h264_amf")

    def test_libx264_is_usable(self, forget_usable: None) -> None:
        # 書けないと判定されると、GPU の無い機械で書き出しも控えも作れなくなる
        assert encoders.usable("libx264")


class _Recording:
    """開けたときの選択肢とビットレートを覚える偽のエンコーダ 1 コマ渡せば 1 つ出す"""

    def __init__(self) -> None:
        self.width = self.height = 0
        self.pix_fmt = ""
        self.time_base: object = None
        self.bit_rate = 0
        self.options: dict[str, str] = {}
        self.opened_with: dict[str, str] | None = None

    def open(self) -> None:
        self.opened_with = dict(self.options)

    def encode(self, frame: object) -> list[object]:
        return [] if frame is None else [object()]


def _x264_capabilities(options: dict[str, str]) -> str:
    """libx264 を ``options`` で開いたとき、x264 が使うと言った CPU の命令の一覧"""
    before = av.logging.get_level()
    av.logging.set_level(av.logging.INFO)
    try:
        with av.logging.Capture() as logs:
            context = av.CodecContext.create("libx264", "w")
            assert isinstance(context, av.VideoCodecContext)
            context.width, context.height, context.pix_fmt = 64, 64, "yuv420p"
            context.time_base = Fraction(1, 30)
            context.options = dict(options)
            context.open()
    finally:
        av.logging.set_level(before)
    return "".join(message for _level, _name, message in logs if "cpu capabilities" in message)


def _leave_scraps(rng: random.Random) -> None:
    """いろいろな大きさのメモリを取り、ばらばらの中身を書いて返す 次に取る人がこの中身を見る

    描画や前の書き出しが使った後の形を、決まった形で起こすための物 何もしないと、試験の
    プロセスのメモリはほとんどまっさらで、揺れが 100 回に 1 回ほどしか出ない
    """
    libc = ctypes.CDLL("ucrtbase" if sys.platform == "win32" else None)
    libc.malloc.restype = ctypes.c_void_p
    libc.malloc.argtypes = [ctypes.c_size_t]
    libc.free.argtypes = [ctypes.c_void_p]
    held = []
    for _ in range(400):
        size = rng.choice((256, 1024, 2600, 5000, 9000, 20000, 60000, 120000, 200000))
        at = libc.malloc(size)
        ctypes.memset(at, rng.randrange(256), size)
        held.append(at)
    rng.shuffle(held)
    for at in held:
        libc.free(at)


def _moving_pictures() -> list[np.ndarray]:
    """動く模様の 24 枚（320x240 yuv420p） x264 が前後のコマから画質を配る仕事を使う長さ"""
    y, x = np.mgrid[0:360, 0:320]
    pictures = []
    for index in range(24):
        waves = np.sin((x + index * 5) / 9.0) * np.cos((y - index * 3) / 13.0)
        blocks = (((x + index * 7) // 40 + y // 30) % 2) * 60
        pictures.append(np.clip(128 + waves * 50 + blocks - 30, 16, 235).astype(np.uint8))
    return pictures


class TestX264Options:
    """AVX-512 を持つ CPU では、libx264 の使う命令を AVX2 までにする（#665）"""

    def test_a_cpu_with_avx512_is_held_to_avx2(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 渡さないと、同じ作品を同じ設定で書き出しても、回ごとに違う絵のファイルになることがある
        monkeypatch.setattr(native, "cpu_has_avx512", lambda: True)
        assert encoders.encoder_options("libx264", None) == {"x264-params": "asm=avx2"}

    def test_a_cpu_without_avx512_is_left_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # AVX2 の無い古い CPU や ARM へ渡すと、持たない命令を使わせて書き出しごと落としうる
        monkeypatch.setattr(native, "cpu_has_avx512", lambda: False)
        assert encoders.encoder_options("libx264", None) == {}

    def test_x264_really_stays_below_avx512(self) -> None:
        """渡した名前を x264 が受けずに黙って捨てると、選択肢だけが正しくて、揺れは残る

        実際に開いて、x264 が使うと言った命令の一覧で見る AVX-512 の無い機械では一覧に出ない
        のが当たり前なので、選択肢を渡した時に一覧が AVX2 で終わることだけを見る
        """
        said = _x264_capabilities({"x264-params": encoders.X264_WITHOUT_AVX512})
        if "AVX2" not in _x264_capabilities({}):
            pytest.skip("AVX2 の無い CPU")
        assert "AVX2" in said
        assert "AVX512" not in said
        assert "AVX512" not in _x264_capabilities(encoders.encoder_options("libx264", None))

    def test_the_same_pictures_make_the_same_file_whatever_was_in_memory(self) -> None:
        """AVX-512 の道のままだと、使い終えたメモリの中身しだいで、同じ絵から違うファイルができる

        書き出しと同じ選択肢で繰り返し書く AVX-512 の無い機械では前から通る（CI の機械の
        多くは持っている）
        """
        rng = random.Random(665)
        pictures = _moving_pictures()
        made = set()
        for _ in range(12):
            _leave_scraps(rng)
            context = av.CodecContext.create("libx264", "w")
            assert isinstance(context, av.VideoCodecContext)
            context.width, context.height, context.pix_fmt = 320, 240, "yuv420p"
            context.time_base = Fraction(1, 30)
            context.options = dict(encoders.encoder_options("libx264", None))
            written = []
            for index, picture in enumerate(pictures):
                _leave_scraps(rng)
                frame = av.VideoFrame.from_ndarray(picture, format="yuv420p")
                frame.pts = index
                written += [bytes(packet) for packet in context.encode(frame)]
            written += [bytes(packet) for packet in context.encode(None)]
            made.add(b"".join(written))
        assert len(made) == 1

    def test_the_users_own_x264_params_do_not_drop_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # 丸ごと置き換えると、本人がキーフレームの間隔を足しただけで、回ごとに揺れる道へ戻る
        # 本人の項目は後ろに置く 前に置くと、本人が asm を選んでも効かない
        monkeypatch.setattr(native, "cpu_has_avx512", lambda: True)
        settings = exporter.ExportSettings(
            path=tmp_path / "a.mp4", options={"x264-params": "keyint=30"}
        )
        assert exporter._video_options("libx264", settings) == {"x264-params": "asm=avx2:keyint=30"}

    @pytest.mark.parametrize(
        "options",
        [
            # 値を省いて頭に no を付けた書き方は x264opts だけが受ける（x264-params は = が要る）
            *({"x264opts": item} for item in ("noasm", "no-asm", "no_asm")),
            *(
                {name: item}
                for name in ("x264opts", "x264-params")
                for item in ("asm=sse2", "asm=0", "noasm=1", "no-asm=1", "no_asm=1")
            ),
            {"x264opts": "keyint=30:no_asm=1"},
            {"x264-params": "keyint=30:no_asm=1"},
            {"x264opts": "asm=sse2", "x264-params": "keyint=30"},
        ],
        ids=lambda options: " ".join(f"{name}:{value}" for name, value in options.items()),
    )
    def test_the_users_own_asm_wins(
        self, options: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """FFmpeg は ``x264-params`` を ``x264opts`` より後に当てるので、既定を足すだけだと
        ``x264opts`` に書いた本人の指定が黙って消える x264 が受ける書き方を並べ、実際に開いて、
        本人の指定だけを渡した時と同じ命令を使うかで見る"""
        if "SSE4.2" not in _x264_capabilities({}):
            pytest.skip("SSE2 までにしても一覧が変わらない CPU")
        monkeypatch.setattr(native, "cpu_has_avx512", lambda: True)
        settings = exporter.ExportSettings(path=tmp_path / "a.mp4", options=options)
        said = _x264_capabilities(exporter._video_options("libx264", settings))
        assert said == _x264_capabilities(options)
        assert "SSE4.2" not in said

    @pytest.mark.parametrize("item", ["no-asm=0", "no_asm=0", "noasm=0"])
    def test_asking_for_every_instruction_is_also_the_users_choice(
        self, item: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # 切らない（使える命令を全部使う）と書いた人の指定を、AVX2 までに狭めない
        monkeypatch.setattr(native, "cpu_has_avx512", lambda: True)
        settings = exporter.ExportSettings(path=tmp_path / "a.mp4", options={"x264opts": item})
        assert exporter._video_options("libx264", settings) == {"x264opts": item}

    def test_other_x264opts_keep_the_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # asm に触れない x264opts まで既定を外すと、キーフレームの間隔を選んだだけで揺れる
        monkeypatch.setattr(native, "cpu_has_avx512", lambda: True)
        settings = exporter.ExportSettings(
            path=tmp_path / "a.mp4", options={"x264opts": "keyint=30"}
        )
        assert exporter._video_options("libx264", settings) == {
            "x264-params": "asm=avx2",
            "x264opts": "keyint=30",
        }


class TestAmfOptions:
    """AMF に渡す品質と上限のビットレート（2026-10-20 利用者の決定 AMD の実機で確かめていない）"""

    def test_amf_gets_balanced_quality_and_a_peak_of_one_and_a_half(self) -> None:
        # 崩れると、AMF の駆動の既定任せになり、機械ごとに画とファイルの大きさが変わる
        assert encoders.encoder_options("h264_amf", 12_000_000) == {
            "quality": "balanced",
            "maxrate": "18000000",
        }
        assert encoders.encoder_options("hevc_amf", 8_000_000)["maxrate"] == "12000000"

    def test_without_a_bit_rate_only_the_quality_is_given(self) -> None:
        # 上限だけ 0 で渡すと、amfenc は上限なしの扱いと食い違い、駆動に断られうる
        assert encoders.encoder_options("h264_amf", None) == {"quality": "balanced"}

    @pytest.mark.parametrize("name", ["h264_nvenc", "h264_qsv", "libx264"])
    def test_other_encoders_get_nothing(self, name: str) -> None:
        # AMF の選択肢を NVENC や libx264 へ渡すと、知らない名前で開けずに書き出せなくなる
        assert "quality" not in encoders.encoder_options(name, 12_000_000)
        assert "maxrate" not in encoders.encoder_options(name, 12_000_000)

    def test_the_probe_opens_amf_with_the_same_options_as_the_export(
        self, monkeypatch: pytest.MonkeyPatch, forget_usable: None
    ) -> None:
        """試しに開くときも、書き出しと同じ選択肢を渡す

        渡さずに試すと、駆動が選択肢を断る機械で、試しには通って書き出しで落ちる
        """
        made: list[_Recording] = []

        def fake(_name: str) -> _Recording:
            made.append(_Recording())
            return made[-1]

        monkeypatch.setattr(encoders, "_new_context", fake)
        assert encoders.usable("h264_amf")
        assert made[0].bit_rate == encoders.PROBE_BIT_RATE
        assert made[0].opened_with == encoders.encoder_options("h264_amf", encoders.PROBE_BIT_RATE)

    def test_the_export_lets_the_users_own_options_win(self, tmp_path: Path) -> None:
        # 既定が後に勝つと、品質を名指しした人の指定が黙って消える
        settings = exporter.ExportSettings(
            path=tmp_path / "a.mp4", video_bitrate=10_000_000, options={"quality": "speed"}
        )
        assert exporter._video_options("h264_amf", settings) == {
            "quality": "speed",
            "maxrate": "15000000",
        }
        # AVX-512 を持つ機械では libx264 に使う命令の指定が足されるので、全体では比べない（#665）
        assert exporter._video_options("libx264", settings)["quality"] == "speed"


class TestExportCandidates:
    def test_amf_is_dropped_on_a_machine_without_amd(
        self, monkeypatch: pytest.MonkeyPatch, forget_usable: None
    ) -> None:
        # 落ちないと、AMD の無い機械で書き出しの窓の既定が開けない AMF になる
        monkeypatch.setattr(encoders, "probe_encoder", _no_amd)
        monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", ("h264_amf", "libx264"))
        assert exporter.available_video_codecs() == ["libx264"]

    def test_the_priority_reorders_the_candidates(
        self, monkeypatch: pytest.MonkeyPatch, forget_usable: None
    ) -> None:
        # 効かないと、設定で CPU を先にと選んでも GPU で書き出される
        monkeypatch.setattr(encoders, "probe_encoder", lambda _name: None)
        monkeypatch.setattr(exporter, "VIDEO_CODEC_PREFERENCE", tuple(ALL))
        assert exporter.available_video_codecs() == ALL
        assert exporter.available_video_codecs(PRIORITY_CPU)[0] == "libx264"
        assert exporter.available_video_codecs(PRIORITY_AMD)[0] == "h264_amf"


class TestProxyCandidates:
    def test_amf_is_dropped_on_a_machine_without_amd(
        self, monkeypatch: pytest.MonkeyPatch, forget_usable: None
    ) -> None:
        # 落ちないと、素材を読み込むたびに控えの作成が開けない AMF から試してやり直す
        monkeypatch.setattr(encoders, "probe_encoder", _no_amd)
        monkeypatch.setattr(proxy, "CODEC_PREFERENCE", ("h264_amf", "libx264"))
        assert proxy.proxy_codecs() == ["libx264"]

    def test_the_priority_reorders_the_candidates(
        self, monkeypatch: pytest.MonkeyPatch, forget_usable: None
    ) -> None:
        # 効かないと、設定で選んだ側が控えの作成にだけ効かない
        monkeypatch.setattr(encoders, "probe_encoder", lambda _name: None)
        monkeypatch.setattr(proxy, "CODEC_PREFERENCE", tuple(ALL))
        assert proxy.proxy_codecs(PRIORITY_INTEL)[0] == "h264_qsv"

    def test_a_proxy_is_made_with_the_next_candidate(
        self,
        monkeypatch: pytest.MonkeyPatch,
        forget_usable: None,
        sample_av: SampleMedia,
        tmp_path: Path,
    ) -> None:
        """AMF を先に置いても、AMD の無い機械では次の候補で控えができる

        できないと、AMD の GPU の無い機械で 4K の素材を読み込んでも、プレビューが軽くならない
        """
        # 落ちる先の libx264 で書けない機械では、確かめる相手がいない 落とすと理由が AMF に見える
        if not encoders.usable("libx264"):
            pytest.skip("libx264 で書けない")
        monkeypatch.setattr(proxy, "CODEC_PREFERENCE", ("h264_amf", "libx264"))
        target = tmp_path / "proxy.mp4"
        assert proxy.create_proxy(sample_av.path, target, height=120) == target

    def test_the_progress_does_not_go_back_when_the_next_candidate_starts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sample_av: SampleMedia,
        tmp_path: Path,
    ) -> None:
        """先頭の候補が途中で失敗し次の候補で作り直しても、進み具合は戻らない

        戻ると、素材の一覧のプロキシの進み具合が 60% から 1% へ下がり、壊れたように見える
        """
        if not encoders.usable("libx264"):
            pytest.skip("libx264 で書けない")
        real = proxy._transcode

        def fails_mid_way(*args: Any, **options: Any) -> bool:
            if options["codec"] == "h264_amf":
                # 途中まで進めてから、駆動に断られた形で落ちる
                options["progress"](0.6)
                raise av.error.ExternalError(-542398533, "偽の駆動の失敗")
            made: bool = real(*args, **options)
            return made

        monkeypatch.setattr(proxy, "CODEC_PREFERENCE", ("h264_amf", "libx264"))
        monkeypatch.setattr(proxy, "proxy_codecs", lambda _priority: ["h264_amf", "libx264"])
        monkeypatch.setattr(proxy, "_transcode", fails_mid_way)
        seen: list[float] = []
        target = tmp_path / "proxy.mp4"
        assert proxy.create_proxy(sample_av.path, target, height=120, progress=seen.append)
        assert seen == sorted(seen), f"進み具合が戻った: {seen}"
        assert seen[-1] == pytest.approx(1.0)

    def test_the_builder_passes_the_priority(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # 渡さないと、設定で選んだ優先が控えの作成にだけ効かない
        seen: list[tuple[str, ...]] = []
        done = threading.Event()

        def fake(*_args: object, codecs: tuple[str, ...], **_kwargs: object) -> None:
            seen.append(codecs)
            done.set()

        # 優先が問う時に渡り、答えが作る側へ届くことを見る
        monkeypatch.setattr(
            proxy,
            "proxy_codecs",
            lambda priority: ["libx264" if priority == PRIORITY_CPU else "h264_nvenc"],
        )
        monkeypatch.setattr(proxy, "create_proxy", fake)
        builder = proxy.ProxyBuilder(
            proxy.ProxyStore(CacheStore(tmp_path), height=120), encoder_priority=PRIORITY_CPU
        )
        media = MediaItem(
            path=tmp_path / "素材.mp4",
            duration=Fraction(2),
            video_streams=(
                VideoStreamInfo(
                    index=0,
                    width=3840,
                    height=2160,
                    frame_rate=FrameRate(30),
                    time_base=Fraction(1, 30),
                    codec="h264",
                    pixel_format="yuv420p",
                ),
            ),
        )
        try:
            assert builder.encoder_priority == PRIORITY_CPU
            builder.request(media)
            assert done.wait(30)
        finally:
            builder.close()
        assert seen == [("libx264",)]
