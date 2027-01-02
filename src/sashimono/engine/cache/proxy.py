"""プレビュー用の低解像度の控え（プロキシ）を作る

4K の素材は、重ねるとプレビューが 60fps（1 フレーム 16.7ms）に入らない
読む元のファイルを小さくして、デコードの分を軽くする

**測った値はここに集める** 他の所（設定の画面や :mod:`sashimono.ui.workspace`）は
この表を指す 同じ数を何か所にも書くと、測り直したときに片方だけ古くなる

``.venv\\Scripts\\python.exe tools\\bench_proxy.py``（3840x2160 を 30fps で 3 秒 95 パーセンタイル
プレビューと同じ道＝合成と、1920x1080 の描画先への転送 CPU へ読み戻す分は数えない
重ねる枚数は**別々の素材**として置く 同じ素材を重ねるとデコードが 1 回で済む）

=================== ========= ======== ========== ========== ========== ==========
条件                  元 + 等倍  元 + 1/2  控え + 等倍  控え + 1/2  控え + 1/4  入る組
=================== ========= ======== ========== ========== ========== ==========
1 枚                  12.3ms    11.7ms   6.1ms      5.7ms      5.6ms      元 + 等倍
2 枚                  20.1ms    19.3ms   8.0ms      7.8ms      7.6ms      控え + 等倍
3 枚                  29.0ms    28.5ms   11.0ms     10.1ms     10.1ms     控え + 等倍
3 枚 + blur           62.1ms    61.2ms   16.4ms     13.6ms     13.6ms     控え + 等倍
3 枚 + blur/glow      65.8ms    62.7ms   26.3ms     18.6ms     17.3ms     **無い**
=================== ========= ======== ========== ========== ========== ==========

「入る組」は予算（60fps の 1 コマ）に入る一番きれいな組

読み取れること

* **1 枚だけなら元の素材のままで入る** 重ねた時点で外れる（2 枚で 20.1ms）
* **効くのは控えの側** 3 枚で 29.0 → 11.0ms 画面を落とすだけでは 28.5ms で
  ほとんど効かない（重ねた絵ではデコードが重さの中心）
* **4K を 3 枚重ねて blur を積んでも、控えなら入る**（16.4ms 予算まで 0.3ms しかないので、
  画面も 1/2 に落とすと 13.6ms で余裕が出る）
* **blur/glow まで積むと、どの組でも入らない**（一番速い控え + 1/4 で 17.3ms）
  ここから先は先読み（バックグラウンドレンダリング）の仕事で、控えでは届かない
* 1ms 前後のばらつきがあるので、細かい上下は読まない（控え + 1/4 が
  控え + 1/2 と同じに出ることもある）

先読み（:mod:`sashimono.engine.render.prefetch`）

``--prefetch`` を足して測った 4K 3 枚 + blur（元の素材 + 等倍 大きさは既定のまま）

.. code-block:: text

    .venv\\Scripts\\python.exe tools\\bench_proxy.py --layers 3 --effects blur --prefetch

===================== ========
貯める 1 枚            66.1ms
出す 1 枚（貯まった後） 0.3ms
3 秒ぶん貯めるのに      5.5 秒
===================== ========

* **出すのは 0.3ms** 重さに関係なく転送だけになる どんなに積んでも、
  貯まってさえいれば予算に入る
* **貯めるのは元の重さのまま** 3 秒ぶんに 5.5 秒 掛かるのは手が止まっている間で、
  再生中ではない 先読みは「間に合わせる」仕組みではなく「先に払っておく」仕組み
* 控えと組にすると貯めるのも速くなる（控え + 1/4 なら 1 枚 17.5ms #98 の前に測った値）
* **貯めるのが現実的でない所もある** 1080p の動画を 20 本重ねて blur/glow を
  積むと 1 枚 2178.2ms で、3 秒ぶん（90 枚）貯めるのに 175 秒（#98 の前に測った値）
  出すのは 0.3ms のままだが、先読みは万能ではない
  そこまで重ねる作り方は、素材を先に書き出して差し替える
  （1 枚の値は 95 パーセンタイル、175 秒は 90 枚の実測の合計 割り算で一致はしない
  中央の重さは 95 パーセンタイルより軽い）

キーフレームの間隔（#430）

``.venv\\Scripts\\python.exe tools\\bench_seek.py``（1920x1080 30fps 60 秒の素材を
キーフレームの間隔だけ変えて作り、ランダムな 80 か所へ飛んで 1 コマ出すまで
控えは 50 秒間隔の素材から :func:`create_proxy` で作った 540p 版 2 の控えは
変える前の :func:`create_proxy` で同じ素材から作り、40 か所で測った）

======================= ========== ================
読む物                    中央値       95 パーセンタイル
======================= ========== ================
元 1 秒間隔                21.9ms     29.7ms
元 2 秒間隔                23.6ms     36.3ms
元 4 秒間隔                31.1ms     50.1ms
元 8 秒間隔                46.7ms     90.2ms
元 16 秒間隔               79.9ms     170.8ms
元 50 秒間隔               197.3ms    419.4ms
控え 8.3 秒間隔（版 2）     39.4ms     60.2ms
元 60fps 250 コマごと      49.5ms     73.8ms
控え 0.5 秒間隔（版 3）     5.8ms      7.6ms
======================= ========== ================

読み取れること

* **飛ぶ待ちを決めるのはキーフレームの間隔** 2 秒までは 1 秒と変わらず、4 秒で少し増え、
  8 秒から先は間隔に比例して増える 素材の長さそのものはほとんど響かない
* **1080p でも間隔が長ければ控えが効く** 50 秒間隔なら 197.3 → 5.8ms
* **控え自身の間隔も短くないと効かない** 版 2 までの控えは符号化器の既定（250 コマ
  30fps で 8.3 秒）のままで、540p に縮めても 39.4ms 1080p で 2 秒間隔の元（23.6ms）より遅かった
  版 3 から 0.5 秒ごとにキーフレームを置く（:data:`PROXY_KEYFRAME_SECONDS`）
* **効くのは秒ではなくコマの数** 60fps で 250 コマごと（4.2 秒 録画ソフトの既定）は、
  30fps の 8 秒間隔と同じくらい遅い（2026-11-08 #441 で足した行 素材は 30 秒）
  線を秒で持つままでも、60fps の 4.2 秒は線を超えて控えの対象になるので、見直しでは線を
  変えなかった 控えを作る時間の長さは、別のプロセスで作る（#440）ことと、使っていない
  素材を後回しにする（#441）ことで払う
* 線は :data:`KEYFRAME_GAP_LIMIT`（4 秒） 4 秒までは元のまま読んでも 2 秒間隔と 8ms ほどしか
  違わず、変換で CPU か GPU を使う方が損 8 秒では倍になる 録画ソフトの既定に多い
  250 コマごと（60fps で 4.2 秒 30fps で 8.3 秒）は線を超えるので控えを作る

控えを使うのは**プレビューだけ** 書き出しは必ず元の素材から読む 混ざると、
画面では気付かないまま低解像度の絵が最終出力に入る

鍵は解析キャッシュと同じ「パス + サイズ + 更新時刻」に、控えの高さを足して作る
素材を差し替えても設定で大きさを変えても別の鍵になるので、古い控えを掴むことはない
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import cast

import av
import av.container
import av.error
import av.video.stream
import numpy as np

from sashimono import fault_log
from sashimono.core.model import MediaId, MediaItem, Project, SceneId
from sashimono.core.model.timeline import Timeline
from sashimono.engine.cache.progress import JobBoard, ProgressSnapshot
from sashimono.engine.cache.store import CacheStore, media_key
from sashimono.engine.colorspace import tag_bt709, to_bt709, to_rgb_array
from sashimono.engine.decode import ProbeError, VideoDecoder, keyframe_gap, probe_media
from sashimono.engine.decode.probe import KEYFRAME_SCAN_TIMEOUT
from sashimono.engine.decode.rational import as_fraction
from sashimono.engine.encoders import (
    PRIORITY_AUTO,
    MonotonicProgress,
    encoder_options,
    order_by_priority,
    trouble_notice,
    usable_encoders,
)
from sashimono.engine.worker import WorkerUnavailableError, run_in_process

_log = logging.getLogger(__name__)

__all__ = [
    "KEYFRAME_GAP_LIMIT",
    "MEASURED_KEYFRAME_SEEK_MS",
    "MEASURED_PREFETCH_MS",
    "MEASURED_PROXY_SPEED",
    "PROXY_HEIGHT",
    "PROXY_KEYFRAME_SECONDS",
    "ProxyBuilder",
    "ProxyStore",
    "create_proxy",
    "is_worth_proxying",
    "needs_keyframe_check",
    "proxy_codecs",
    "proxy_job",
    "proxy_order",
    "used_media",
]

#: 上の表の「3 枚」の行（元 + 等倍 / 控え + 等倍 / 控え + 1/4）と「1 枚」の元 + 等倍
#: 設定の画面がここから文言を組み立てる 数を画面へ直に書くと、測り直したときに
#: 片方だけ古くなる 機械によって変わるので、あくまで目安
MEASURED_THREE_LAYERS_MS = (29.0, 11.0, 10.1)
MEASURED_ONE_LAYER_MS = 12.3

#: 先読みの表（貯める 1 枚 / 出す 1 枚） 4K 3 枚 + blur を元の素材のまま
#: 設定の画面はここを指す
MEASURED_PREFETCH_MS = (66.1, 0.3)

#: 60fps の 1 コマ（ミリ秒） 上の表の予算
BUDGET_MS = 1000 / 60

#: 控えの縦の画素数 1080p の素材なら作らない（下の :func:`is_worth_proxying` 参照）
PROXY_HEIGHT = 540

#: 控えを作る値打ちがある縦の画素数 これ以下なら元のまま読む方が速い
#: 変換にかかる時間の方が、再生で取り返す時間より長くなる
#: ただしキーフレームの間隔が長い素材は別（:data:`KEYFRAME_GAP_LIMIT`）
MIN_SOURCE_HEIGHT = 1081

#: これより長い間キーフレームが無い素材は、小さくても控えを作る（秒 上の表の「線」）
#: 飛ぶたびに遠くのキーフレームから読み直すので、縦の画素数が小さくても飛ぶ待ちが長い
KEYFRAME_GAP_LIMIT = Fraction(4)

#: 控えに置くキーフレームの間隔（秒） 飛んだ先の 1 コマを出すのに読み直す量を決める
#: 符号化器の既定（250 コマ）に任せると 30fps で 8.3 秒になり、控えなのに飛ぶ待ちが残る
#: 0 にして全部をキーフレームにしないのは、同じビットレートで絵が粗くなり、
#: NVENC が B フレームの数より短い間隔を断るため
PROXY_KEYFRAME_SECONDS = Fraction(1, 2)

#: 上の表の、元 1080p の 2 秒・8 秒・50 秒間隔と 0.5 秒間隔の控え（中央値 ミリ秒）
#: 設定の画面がここから文言を組み立てる
MEASURED_KEYFRAME_SEEK_MS = (23.6, 46.7, 197.3, 5.8)

#: 控えを作る速さ（素材の秒数 / 掛かった秒数 #440） 画面を操作しながら、裏で Python を
#: 回し続けるスレッド（先読みや解析の代わり）もある所で、アプリの中のスレッドで作った場合と、
#: 別のプロセスで作った場合 設定の画面がここから文言を組み立てる
#:
#: ``tools/bench_contention.py``（2026-11-08 RTX 5060 Ti 1080p60 60 秒 250 コマごと NVENC）
#:
#: ============================  ==============  ===============
#: 条件                          スレッド         別のプロセス
#: ============================  ==============  ===============
#: 単体（画面は何もしない）        19.3 倍速        17.7 倍速
#: 画面を操作しながら              13.5 倍速        16.9 倍速
#: 同じ + Python の回るスレッド    0.2 倍速         14.4 倍速
#: ============================  ==============  ===============
#:
#: 別のプロセスは 1 本ごとに子の起動と NVENC の用意（1 秒ほど）が乗るので、短い素材の単体では
#: スレッドよりわずかに遅い 取り合いがあると、スレッドは 0.2 倍速まで落ちる（#440 の再現）
MEASURED_PROXY_SPEED = (0.2, 14.4)

#: 控えの置き場（:class:`~sashimono.engine.cache.store.CacheStore` の名前空間）
NAMESPACE = "proxy"

#: 控えの中身の版 作り方を変えて、前の控えをそのまま読むと絵が違ってしまうときに上げる
#: 2: BT.709 へ変換してタグを付けるようにした（#61）
#: 3: キーフレームを 0.5 秒ごとに置くようにした（#430） 絵は同じだが、版 2 の控えは
#: 8 秒ほどの間隔で、飛ぶ待ちが元の 1080p より長いことがある 作り直させる
FORMAT_VERSION = 3

#: 控えに使うコーデックの優先順 GPU のエンコーダは CPU をほとんど使わないので、
#: 変換しながら編集を続けられる 無い環境では CPU の libx264 へ落ちる
#: 並びは書き出し（:data:`~sashimono.engine.encode.exporter.VIDEO_CODEC_PREFERENCE`）と同じ
#: NVIDIA → AMD → Intel → CPU（#365）
CODEC_PREFERENCE = ("h264_nvenc", "h264_amf", "h264_qsv", "libx264")


def proxy_codecs(priority: str = PRIORITY_AUTO) -> list[str]:
    """この環境で控えを作れるコーデックを、優先順に返す

    入っているだけでは数えず、開けて 1 コマ書けた物だけを返す
    （:func:`usable_encoders` 別のプロセスで試す #464）
    前は入っているかだけを見ていた AMF や QSV は GPU の無い機械でも FFmpeg に入っているので、
    素材を読み込むたびに開けない物から変換を始め、失敗してから次へ移っていた
    ``priority`` の作り手を前へ寄せる 知らない値は ``ValueError``
    """
    return order_by_priority(usable_encoders(CODEC_PREFERENCE), priority)


def is_worth_proxying(media: MediaItem, keyframe_gap: Fraction | None = None) -> bool:
    """控えを作る値打ちがあるか

    小さい素材まで変換すると、待たされるだけで速くならない ただしキーフレームの間隔が
    :data:`KEYFRAME_GAP_LIMIT` より長い素材（``keyframe_gap`` 調べていなければ ``None``）は、
    小さくても飛ぶたびに待たされるので作る
    """
    if not media.has_video or media.is_still:
        return False
    if any(stream.display_size[1] >= MIN_SOURCE_HEIGHT for stream in media.video_streams):
        return True
    return keyframe_gap is not None and keyframe_gap > KEYFRAME_GAP_LIMIT


def needs_keyframe_check(media: MediaItem) -> bool:
    """大きさでは決まらず、キーフレームの間隔を調べて決める素材か

    大きい素材は調べなくても作る 調べると、4K の素材のたびに無駄に読むことになる
    """
    return media.has_video and not media.is_still and not is_worth_proxying(media)


#: 別のシーンにだけある素材の順位の下駄 メインの再生位置からの距離は測れないので、
#: メインで使う素材の後、使っていない素材の前に並べる
_OTHER_SCENE = 1 << 40


#: 置いたシーンの中へ入る回数の上限 入れ子のシーンをいくつもの速さで何か所にも置いた作品
#: では、起点の組み合わせが段の数の指数で増え、先回りの枝切りでも減らないことがある
#: 越えた先は中へ入らず、ほかのタイムラインとして後ろへ並べる 順が少し粗くなるだけで、
#: 作品を開くたびに画面が長く止まるよりよい
MAX_SCENE_VISITS = 4096


@dataclass
class _Walk:
    """シーンの中をたどる間の覚え

    ``seen`` はシーンの ID と中の再生位置ごとに、たどった（下駄, 縮み）の組 中の距離は
    下駄 + 中のコマ数 × 縮み なので、下駄も縮みも前の組以上なら何も縮めず、たどらずに済む
    """

    seen: dict[tuple[SceneId, int], list[tuple[Fraction, Fraction]]] = field(default_factory=dict)
    visits: int = 0

    def enter(self, scene: SceneId, inner: int, base: Fraction, scale: Fraction) -> bool:
        """この起点から中へ入るか 入るなら覚える"""
        if self.visits >= MAX_SCENE_VISITS:
            return False
        known = self.seen.setdefault((scene, inner), [])
        if any(old_base <= base and old_scale <= scale for old_base, old_scale in known):
            return False
        # 今度の組に負ける組は捨てる 残すと比べる数が増えるだけ
        known[:] = [
            (old_base, old_scale)
            for old_base, old_scale in known
            if not (base <= old_base and scale <= old_scale)
        ]
        known.append((base, scale))
        self.visits += 1
        return True


def _distances(
    project: Project,
    timeline: Timeline,
    playhead: int,
    base: Fraction,
    found: dict[MediaId, Fraction],
    *,
    deep: bool = True,
    scale: Fraction = Fraction(1),
    inside: frozenset[SceneId] = frozenset(),
    walk: _Walk | None = None,
) -> None:
    """``timeline`` の素材の、再生位置からの距離（いちばん外の時間軸のコマ数）を ``found`` へ入れる

    ``scale`` はこのタイムラインの 1 コマが外の何コマに当たるか 10 倍速で置いたシーンの中の
    100 コマ先は、外では 10 コマ先に見える 縮めずに足すと、外のすぐ先の素材より後へ回る
    ``deep`` が偽なら置いたシーンの中へ入らない どのタイムラインもそれぞれ 1 度ずつ数える
    呼び方（使っている素材を集めるとき）で、中へ入ると同じシーンを何度も数えることになる
    """
    if walk is None:
        walk = _Walk()
    for track in timeline.tracks:
        for clip in track.clips:
            if clip.media_id is None and clip.scene_id is None:
                continue
            if clip.timeline_start <= playhead < clip.timeline_end:
                distance = 0
            else:
                distance = min(
                    abs(clip.timeline_start - playhead), abs(clip.timeline_end - 1 - playhead)
                )
            reach = base + distance * scale
            if clip.scene_id is not None:
                # 置いたシーンの中も、再生位置が指す所からの近さで並べる 中を見ないと、
                # 再生位置で見えている素材が、ほかのシーンにだけある素材と同じ後ろへ回る
                # 外れていればクリップの端の所を起点にし、離れている分を下駄に足す
                scene = project.find_scene(clip.scene_id)
                if not deep or scene is None or scene.id in inside:
                    continue
                local = min(max(playhead - clip.timeline_start, 0), clip.duration - 1)
                rate = timeline.rate
                inner = int(clip.picture_time(local, rate) / rate.frame_duration)
                inner_scale = scale / clip.speed
                if not walk.enter(scene.id, inner, reach, inner_scale):
                    continue
                _distances(
                    project,
                    scene.timeline,
                    inner,
                    reach,
                    found,
                    scale=inner_scale,
                    inside=inside | {scene.id},
                    walk=walk,
                )
                continue
            assert clip.media_id is not None
            current = found.get(clip.media_id)
            if current is None or reach < current:
                found[clip.media_id] = reach


def proxy_order(project: Project, playhead: int, active: Timeline | None = None) -> list[MediaId]:
    """控えを作る順（#441） タイムラインで使っている素材を再生位置に近い順 → それ以外

    ``active`` は再生位置のあるタイムライン（開いているシーン） 省けばメイン
    ほかのタイムライン（メインとシーン）でだけ使う素材は、そのあとに並べる 使っていない素材は
    素材一覧の並びのまま最後に置く 開いてすぐ見る所の控えが先にできれば、待つのは
    見ていない所の分だけになる
    """
    found: dict[MediaId, Fraction] = {}
    _distances(
        project, active if active is not None else project.timeline, playhead, Fraction(0), found
    )
    # ほかのタイムラインは全部並べて見るので、置いたシーンの中へは入らない
    for timeline in (project.timeline, *(scene.timeline for scene in project.scenes)):
        _distances(project, timeline, 0, Fraction(_OTHER_SCENE), found, deep=False)
    used = sorted(found, key=lambda media_id: found[media_id])
    taken = set(used)
    return [*used, *(media.id for media in project.media if media.id not in taken)]


def used_media(project: Project) -> set[MediaId]:
    """どこかのタイムライン（シーンも）のクリップが指している素材"""
    found: dict[MediaId, Fraction] = {}
    for timeline in (project.timeline, *(scene.timeline for scene in project.scenes)):
        _distances(project, timeline, 0, Fraction(0), found, deep=False)
    return set(found)


class ProxyStore:
    """素材ごとの控えを置く場所

    :class:`~sashimono.engine.cache.store.CacheStore` の上に乗る 作るのは
    :func:`create_proxy` で、こちらは「どこに置くか」と「あるか」だけを見る

    ``long_gop`` は、キーフレームの間隔が長い小さい素材にも控えを使うか（本人の設定）
    切ったときは作らないだけでなく、前に作った控えも :meth:`find` で返さない 返すと、
    切ったのに 1080p の素材が粗い控えのまま映り続ける
    """

    def __init__(
        self,
        store: CacheStore | None = None,
        *,
        height: int = PROXY_HEIGHT,
        long_gop: bool = True,
    ) -> None:
        self._store = store if store is not None else CacheStore()
        self._height = height
        self._long_gop = long_gop

    @property
    def height(self) -> int:
        return self._height

    @property
    def long_gop(self) -> bool:
        """キーフレームの間隔が長い小さい素材にも控えを使うか"""
        return self._long_gop

    def with_long_gop(self, enabled: bool) -> ProxyStore:
        """同じ置き場・同じ大きさで、``long_gop`` だけを替えた物"""
        return ProxyStore(self._store, height=self._height, long_gop=enabled)

    def key_for(self, media: MediaItem, version: int = FORMAT_VERSION) -> str:
        # 縦の画素数を鍵に混ぜる 設定を変えたときに、前の大きさの控えを掴まない
        # 書式の版も混ぜる 版 1 の控えはタグが無く元の行列のままなので、今の読み方では
        # BT.601 とみなされて色がずれる 版を上げれば作り直される
        return media_key(media.path, extra=f"proxy{self._height}v{version}")

    def discard_older(self, media: MediaItem) -> None:
        """同じ素材・同じ大きさの、前の版の控えを捨てる 今の版を作り終えたときに呼ぶ

        置き場には古い物を片付ける仕組みが無い 版を上げると前の控えはもう読まれないのに、
        素材 1 本ぶんの控え（1080p の 1 分で十数 MB）がずっと残る
        """
        for version in range(1, FORMAT_VERSION):
            path = self._store.path_for(NAMESPACE, self.key_for(media, version), ".mp4")
            path.unlink(missing_ok=True)

    def path_for(self, media: MediaItem) -> Path:
        """控えの置き場 まだ無くてもパスは返す"""
        return self._store.path_for(NAMESPACE, self.key_for(media), ".mp4")

    def find(self, media: MediaItem) -> Path | None:
        """使える控え 無ければ ``None``"""
        if not self._long_gop and needs_keyframe_check(media):
            return None
        path = self.path_for(media)
        try:
            return path if path.stat().st_size > 0 else None
        except OSError:
            # 空のファイルは作りかけか失敗の跡 掴むと「映らない素材」になる
            return None

    def discard(self, media: MediaItem) -> None:
        """使えない控えを捨てる

        残すと :meth:`find` が毎回それを返し、作り直す機会も無いまま
        「その素材だけ映らない」が続く 捨てておけば次の求めで作り直せる
        """
        self.path_for(media).unlink(missing_ok=True)

    def prepare(self, media: MediaItem) -> Path:
        """書き込み先を用意して返す 親フォルダも作る"""
        return self._store.prepare(NAMESPACE, self.key_for(media), ".mp4")


def create_proxy(
    source: Path,
    target: Path,
    *,
    height: int = PROXY_HEIGHT,
    stream_index: int | None = None,
    codec: str | None = None,
    codecs: Sequence[str] | None = None,
    encoder_priority: str = PRIORITY_AUTO,
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    working: Path | None = None,
    fell_back: Callable[[str], None] | None = None,
) -> Path | None:
    """``source`` の映像を縮めて ``target`` へ書く 作れなければ ``None``

    重い処理なのでバックグラウンドで呼ぶこと ``should_cancel`` が真を返したら
    書きかけを消して ``None`` を返す

    音は入れない プレビューの音は元の素材から混ぜるので、控えに入れても
    使われないまま場所を取る

    **時刻は元の素材と同じに保つ** 縮めるのは大きさだけで、フレームの並びも
    長さも変えない ここがずれると、控えのときだけ絵が 1 フレーム早い/遅い
    という、原因の分かりにくい不具合になる

    ``codec`` を名指ししなければ、``codecs``（試す順）か、それも無ければ ``encoder_priority`` の
    作り手を先に試す（#365） 別のプロセスで作るときは親が試した ``codecs`` を渡す 子の中で
    試し直すと、控えを 1 本作るたびに NVENC を開く試し（1 回 100 ms ほど）を払う

    ``working`` は書きかけの場所 別のプロセスで作るときに親が決めて渡す 子を止めたときに
    消す物を、親の側で知っておくため

    ``fell_back`` は、候補の 1 つで作れずに次へ移る（か諦める）ときに理由の文を受ける
    GPU で作れずに CPU で作ると何倍も待つのに、黙って移ると理由が誰にも分からない
    """
    if codec is not None:
        names = [codec]
    elif codecs is not None:
        names = list(codecs)
    else:
        names = proxy_codecs(encoder_priority)
    if not names:
        return None

    target.parent.mkdir(parents=True, exist_ok=True)
    # 書きかけの名前を分けておく 同じ素材を 2 回読み込んでも取り合いにならず、
    # 途中で落ちても壊れた控えが残らない
    if working is None:
        working = working_path(target)
    # 次の候補で作り直しても進み具合を戻さない（#365） 戻ると素材の一覧の進み具合が下がる
    shown = MonotonicProgress(progress) if progress is not None else None

    for index, name in enumerate(names):
        if index > 0 and shown is not None:
            shown.start_again()
        try:
            made = _transcode(
                source,
                working,
                height=height,
                stream_index=stream_index,
                codec=name,
                progress=shown.report if shown is not None else None,
                should_cancel=should_cancel,
            ) and _has_a_frame(working)
            # 最後の 1 枚を書いたあとにやめると言われることがある 置かずに捨てる
            # 置くと、素材を外したり控えを切ったりしたのに控えが残り、
            # 「止めたはずなのに使われている」ことになる
            if made and (should_cancel is None or not should_cancel()):
                working.replace(target)
                return target
            # 例外を出さずに作れないこともある（1 枚も復号できない控えになった など）
            if not made and fell_back is not None and not (should_cancel and should_cancel()):
                fell_back(f"{name} では控えを作れなかった: 映る絵が 1 枚もできなかった")
        except (av.error.FFmpegError, OSError, ValueError) as exc:
            # このコーデックでは作れなかった 次の候補へ移るので、ここで投げると
            # NVENC が使えない環境で控えが一切作れなくなる
            if fell_back is not None:
                fell_back(f"{name} では控えを作れなかった: {type(exc).__name__}: {exc}")
        working.unlink(missing_ok=True)
        if should_cancel is not None and should_cancel():
            # やめると言われている 次の候補を試さない 試すと、候補の数だけ
            # 変換を始め直すことになり、止めたのに止まらないように見える
            return None
    return None


def working_path(target: Path) -> Path:
    """``target`` の書きかけの場所 プロセスとスレッドごとに分ける"""
    return target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.part")


def proxy_job(
    *,
    progress: Callable[[float], None],
    should_cancel: Callable[[], bool],
    publish: Callable[[str], None] | None = None,
    source: str,
    target: str,
    working: str,
    height: int,
    stream_index: int | None,
    codecs: tuple[str, ...],
) -> str | None:
    """別のプロセスで控えを作る入口（:func:`~sashimono.engine.worker.run_in_process` が呼ぶ）

    場所は文字で受け渡す 子と親で同じ物を指せばよく、型ごと pickle する理由が無い
    """
    made = create_proxy(
        Path(source),
        Path(target),
        height=height,
        stream_index=stream_index,
        codecs=codecs,
        progress=progress,
        should_cancel=should_cancel,
        working=Path(working),
        fell_back=publish,
    )
    return str(made) if made is not None else None


def _has_a_frame(path: Path) -> bool:
    """作った控えが 1 枚でも出せるか

    映像の見出しはあるのに 1 枚も復号できない素材では、変換そのものは
    成功して**中身の無い控え**ができる 置いてしまうと、描く側が捨てて
    作り直しを頼み、また同じものができる、の繰り返しになる ここで止める
    """
    try:
        with VideoDecoder(path) as decoder:
            return decoder.frame_at(Fraction(0)) is not None
    except ProbeError:
        return False


def _transcode(
    source: Path,
    target: Path,
    *,
    height: int,
    stream_index: int | None,
    codec: str,
    progress: Callable[[float], None] | None,
    should_cancel: Callable[[], bool] | None,
) -> bool:
    """1 つのコーデックで変換を試す 終わりまで書けたら ``True``"""
    with av.open(str(source)) as container:
        streams = container.streams.video
        if not streams:
            return False
        stream = (
            streams[0]
            if stream_index is None
            else next((s for s in streams if s.index == stream_index), streams[0])
        )
        stream.thread_type = "AUTO"

        # 回転の印はコンテナに付いている 控えへは引き継がれないので、
        # **画素の側を回して**焼き込む 引き継がずに黙って写すと、スマホで撮った
        # 縦の映像が控えのときだけ横向きになる（デコーダは開いたファイルの
        # 印だけを見て回すため）
        rotation = _rotation_of(source, stream.index)
        size = _target_size(stream, height, rotation)
        if size is None:
            return False
        width, scaled = size
        # 回す前の大きさ 90 度と 270 度では縦横が入れ替わる
        before = (scaled, width) if rotation in (90, 270) else (width, scaled)
        rate = stream.average_rate or Fraction(30)
        duration = _duration_of(container, stream)

        # 書式を名前から当てさせない 書きかけの名前は ``.part`` で終わるので、
        # 拡張子から当てる作りだと「書式が分からない」で落ちる
        with av.open(str(target), mode="w", format="mp4") as output:
            video = cast(
                "av.video.stream.VideoStream", output.add_stream(codec, rate=as_fraction(rate))
            )
            video.width = width
            video.height = scaled
            video.pix_fmt = "yuv420p"
            tag_bt709(video)
            # 控えは見るためだけのもの 画質より、小ささと変換の速さを取る
            video.bit_rate = width * scaled * 4
            # AMF は品質と上限のビットレートを書き出しと同じ組み方で渡す（#365） 試し
            # （:func:`usable_encoders`）も同じ組み方で開くので、選択肢の名前を駆動が受けないなら
            # 試しで外れる
            options = encoder_options(codec, video.bit_rate)
            if options:
                video.options = dict(options)
            video.time_base = stream.time_base
            # 飛んだ先を早く出すための控えなので、キーフレームを細かく置く（上の表）
            # B フレームも切る NVENC は B フレームの数 + 1 より短い間隔を断り、
            # 断られると CPU の libx264 まで落ちて変換が遅くなる
            video.codec_context.gop_size = _keyframe_every(as_fraction(rate))
            video.codec_context.max_b_frames = 0

            for frame in container.decode(stream):
                if should_cancel is not None and should_cancel():
                    return False
                converted = _shrunk(frame, before, rotation)
                # 元の時刻をそのまま持たせる 振り直すと、可変フレームレートの
                # 素材で控えと元の絵がずれる
                converted.pts = frame.pts
                converted.time_base = frame.time_base
                for packet in video.encode(converted):
                    output.mux(packet)
                if progress is not None and duration > 0 and frame.time is not None:
                    progress(min(1.0, float(frame.time) / float(duration)))

            for packet in video.encode():
                output.mux(packet)

    if progress is not None:
        progress(1.0)
    return True


def _keyframe_every(rate: Fraction) -> int:
    """控えのキーフレームを何コマごとに置くか（:data:`PROXY_KEYFRAME_SECONDS` をコマに直す）

    2 コマより細かくしない NVENC は 1 コマごと（全部キーフレーム）を B フレームが
    無くても断る 低いフレームレート（1fps の定点の録画など）で 0 や 1 になるのを防ぐ
    """
    return max(2, round(rate * PROXY_KEYFRAME_SECONDS))


def _shrunk(frame: av.VideoFrame, size: tuple[int, int], rotation: int) -> av.VideoFrame:
    """縮めて、必要なら回した 1 枚

    回すのはここだけ 控えを作るときの 1 回で済み、再生のたびには走らない
    """
    # 元の行列のまま縮めてはいけない 控えは 540p なので、タグが無いと読む側は SD とみなして
    # BT.601 で読む 元が HD の BT.709 なら、控えのときだけ色がずれる BT.709 へ変換して
    # タグも付け（:func:`tag_bt709`）、控えの大きさに関係なく同じ色で読めるようにする
    converted = to_bt709(frame, "yuv420p", width=size[0], height=size[1])
    if rotation == 0:
        return converted
    # 回すのは色の並びが素直な rgb24 で yuv420p のまま回すと、
    # 色差の面が半分の大きさなので縦横がずれる
    image = np.rot90(to_rgb_array(converted, "rgb24"), k=-rotation // 90)
    turned = av.VideoFrame.from_ndarray(np.ascontiguousarray(image), format="rgb24")
    return to_bt709(turned, "yuv420p")


def _rotation_of(source: Path, stream_index: int) -> int:
    """写すストリームに付いている回転角 読めなければ 0

    :func:`~sashimono.engine.decode.probe_media` と同じ所から読む 別の読み方を
    すると、元の素材と控えで向きが食い違う 写すストリームを指して読むのは、
    1 本目とは別のストリームを控えにする日が来ても食い違わないようにするため
    """
    try:
        info = probe_media(source)
    except ProbeError:
        return 0
    for stream in info.video_streams:
        if stream.index == stream_index:
            return stream.rotation
    return info.video_streams[0].rotation if info.video_streams else 0


def _target_size(
    stream: av.video.stream.VideoStream, height: int, rotation: int = 0
) -> tuple[int, int] | None:
    """縮めたあとの**見た目の**大きさ 縦横とも偶数にする（yuv420p が奇数を受けない）

    90 度と 270 度の素材は、縦横が入れ替わった側が見た目の大きさ
    こちらで縮めないと、縦の映像の控えだけ小さすぎる/大きすぎることになる
    """
    source_width = stream.codec_context.width
    source_height = stream.codec_context.height
    if source_width <= 0 or source_height <= 0:
        return None
    if rotation in (90, 270):
        source_width, source_height = source_height, source_width
    scaled = min(height, source_height)
    width = max(2, round(source_width * scaled / source_height))
    return width - width % 2, max(2, scaled - scaled % 2)


def _duration_of(
    container: av.container.InputContainer, stream: av.video.stream.VideoStream
) -> float:
    """素材の長さ（秒） 進み具合を出すためだけに使う"""
    if stream.duration is not None and stream.time_base is not None:
        return float(stream.duration * stream.time_base)
    if container.duration is not None:
        return float(container.duration) / av.time_base
    return 0.0


#: 間隔を調べるのを待つ上限（秒） 調べる側の上限（:data:`KEYFRAME_SCAN_TIMEOUT`）に少し足す
#: 調べる側の上限は読み込みが返ってきた所でしか効かない 共有フォルダの読み込みが
#: 止まったままだと戻らないので、待つ側でも区切る
SCAN_WAIT_SECONDS = KEYFRAME_SCAN_TIMEOUT + 1.0


def _gap_in_time(media: MediaItem) -> Fraction | None:
    """素材のキーフレームの間隔を、待つ上限の中で調べる 間に合わなければ ``None``（分からない）

    調べるのは使い捨ての裏のスレッド（daemon） 控えの係は 1 本ずつ回すので、係のスレッドで
    読み込みが止まると、ほかの素材の控えがいつまでも作られず、窓を閉じてもプロセスが
    終わらない 間に合わなかったスレッドは置いていく 止まった読み込みは Python から
    割り込めないが、daemon なので終了は妨げない
    """
    found: list[Fraction | None] = []
    done = threading.Event()

    def scan() -> None:
        try:
            found.append(
                keyframe_gap(
                    media.path,
                    media.video_streams[0].index if media.video_streams else None,
                    enough=KEYFRAME_GAP_LIMIT,
                )
            )
        finally:
            done.set()

    threading.Thread(target=scan, name="sashimono-keyframes", daemon=True).start()
    if not done.wait(SCAN_WAIT_SECONDS) or not found:
        return None
    return found[0]


class ProxyBuilder:
    """控えをバックグラウンドで作る

    変換は**同時に 1 本だけ**にする 何本も並べると CPU と GPU の符号化器を
    取り合って、編集中のプレビューそのものが重くなる 控えは待てば済むが、
    操作が重いのは待てない

    :class:`~sashimono.engine.cache.analyzer.MediaAnalyzer` と同じ作りで、
    取り消しは「鍵の集合」で持つ Future を辞書に入れ直す形にすると、
    投入前に終わったものを消し損ねる

    ``separate_process`` なら変換そのものを**別のプロセス**で走らせる（#440） 同じプロセスの
    スレッドで走らせると、画面や先読みのスレッドと GIL を取り合い、単体の 8 分の 1 ほどの
    速さになっていた 係のスレッドは子の知らせを待って眠るだけになる 子を起こせなかったら
    （配布版の exe が止められた等）、以後はこのプロセスのスレッドで作る
    画面は設定（:attr:`Preferences.proxy_process` 既定は入）から渡す 係そのものの既定は
    同じプロセス 子を起こすと 1 本ごとに起動の分（0.2 秒ほど）掛かり、作り方を差し替えて
    確かめる試験も子の中までは届かない

    待っている物は頼まれた順ではなく、:meth:`set_order` で渡された順に作る（#441）
    画面の側は、タイムラインで使っている素材 → 再生位置に近い順 → それ以外、の順を渡す
    """

    def __init__(
        self,
        store: ProxyStore | None = None,
        *,
        encoder_priority: str = PRIORITY_AUTO,
        separate_process: bool = False,
    ) -> None:
        self._store = store if store is not None else ProxyStore()
        self._separate = separate_process
        #: 子のプロセスを起こせなかった 以後はスレッドで作る 毎回起こし直して失敗すると、
        #: 素材ごとに起動の失敗を待つことになる
        self._process_broken = False
        #: 記録へ残した「GPU で作れなかった」理由 係のスレッドだけが触る
        self._told: set[str] = set()
        # どの作り手のエンコーダを先に試すか（#365） 本人の設定から来る 変えたときは
        # 呼ぶ側が作り直す（大きさを変えたときと同じ） 途中で替えられる形にすると、
        # 走っている変換と次の変換で選び方が混ざる
        self._encoder_priority = encoder_priority
        # 本数は外から変えられないようにする 増やせる形にすると、
        # 「同時に 1 本だけ」という約束が呼ぶ側の都合で破れる
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sashimono-proxy")
        self._lock = threading.Lock()
        #: 作っている最中の進み具合 UI に出すために持つ
        self._progress: dict[MediaId, float] = {}
        self._running: set[MediaId] = set()
        self._cancelled: set[MediaId] = set()
        #: 取り消し印の付いた変換が走っている間に、また頼まれた物（素材と知らせ先）
        #: 走っている変換は控えを残さずに終わるので、終わってから作り直す
        #: （:class:`~sashimono.engine.cache.analyzer.MediaAnalyzer` と同じ） 捨てると、
        #: 素材一覧から消してすぐ取り消したときに、控えがいつまでも作られない
        self._again: dict[
            MediaId,
            tuple[MediaItem, Callable[[MediaId], None] | None, Callable[[MediaId], None] | None],
        ] = {}
        self._closed = False
        #: 画面へ出す進み具合 ``_progress`` は描画の側が 1 本ずつ引くためのもので、
        #: 何本のうち何本目か・失敗したかは持たない
        self._board = JobBoard()
        #: キーフレームの間隔を調べて、控えは要らないと分かった素材（控えの鍵）
        #: 設定を当て直すたびに全部の素材を頼み直すので、覚えないと毎回読み直す
        #: 鍵は素材の大きさと更新時刻を含むので、差し替えた素材は調べ直す
        self._short: set[str] = set()
        #: 走っている物のうち、間隔を調べて決める小さい素材 設定で間隔の長い素材への控えを
        #: 切ったとき、これだけを止める（:meth:`set_long_gop`）
        self._small: set[MediaId] = set()
        #: 係のスレッドを待っている変換（頼まれた順の番号と、走らせる手）
        #: 係は空くたびに :attr:`_ranks` の順で 1 つ選ぶ 投げた順に走らせると、素材一覧の
        #: 並びの順に作ることになり、使っている素材の控えがいつまでも後回しになる（#441）
        self._waiting: dict[MediaId, tuple[int, Callable[[], None]]] = {}
        self._numbers = itertools.count()
        #: 作る順（素材 → 順位） 無い素材は順位の付いた物の後ろに、頼まれた順で並ぶ
        self._ranks: dict[MediaId, int] = {}

    @property
    def store(self) -> ProxyStore:
        return self._store

    @property
    def encoder_priority(self) -> str:
        """どの作り手のエンコーダを先に試すか"""
        return self._encoder_priority

    def poll(self) -> ProgressSnapshot:
        """画面へ出す進み具合 画面のスレッドのタイマーから呼ぶ（:meth:`JobBoard.poll`）"""
        return self._board.poll()

    def settle(self, seen: ProgressSnapshot) -> bool:
        """画面が終わりを見届けた ひと続きの数を戻す（:meth:`JobBoard.settle`）"""
        return self._board.settle(seen)

    @property
    def separate_process(self) -> bool:
        """変換を別のプロセスで走らせるか（起こせずにスレッドへ戻した後は偽）"""
        return self._separate and not self._process_broken

    def set_order(self, order: Sequence[MediaId]) -> None:
        """待っている変換を作る順 先頭ほど先に作る 走っている変換は止めない

        画面のスレッドから呼ぶ 係は次の 1 本を選ぶときにこれを見る
        """
        ranks = {media_id: index for index, media_id in enumerate(order)}
        with self._lock:
            self._ranks = ranks

    def waiting(self) -> int:
        """係のスレッドを待っている変換の数 順を渡し直す要があるかを画面が見るのに使う"""
        with self._lock:
            return len(self._waiting)

    def progress(self, media_id: MediaId) -> float | None:
        """作っている最中なら 0..1 それ以外は ``None``

        描画のたびに呼ばれるので、ここでは決してブロックしない
        """
        with self._lock:
            return self._progress.get(media_id)

    def request(
        self,
        media: MediaItem,
        *,
        on_ready: Callable[[MediaId], None] | None = None,
        on_progress: Callable[[MediaId], None] | None = None,
    ) -> None:
        """控えを作るよう予約する すでにあるもの・作っている最中のものは何もしない

        小さい素材は、裏のスレッドでキーフレームの間隔を調べてから決める（#430）
        読むのは頭と真ん中の十数秒ずつのパケットだけ（:func:`keyframe_gap`）でも、画面のスレッドで
        読むと素材を読み込むたびに手が止まる
        """
        check = needs_keyframe_check(media)
        if check and not self._store.long_gop:
            return
        if not check and not is_worth_proxying(media):
            return
        if self._store.find(media) is not None:
            return
        # 鍵はファイルの大きさと時刻を読んで作るので、錠の外で求める
        key = self._store.key_for(media) if check else None

        with self._lock:
            if self._closed:
                return
            if key is not None and key in self._short:
                return
            if media.id in self._running:
                if media.id in self._cancelled:
                    self._again[media.id] = (media, on_ready, on_progress)
                return
            self._cancelled.discard(media.id)
            self._running.add(media.id)
            if check:
                self._small.add(media.id)
            self._begin(media, counted=not check)
        self._launch(media, on_ready, on_progress)

    def _begin(self, media: MediaItem, *, counted: bool) -> None:
        """変換を数え始める ``_lock`` を持って呼ぶ

        調べてから決める素材（``counted`` が偽）は、作ると決まるまで数えない 数えると、
        間隔の短い 1080p を読み込むたびに「控えを作っています」が出て、何もできずに消える
        """
        if counted:
            self._progress[media.id] = 0.0
            # 重さは素材の長さ 残り時間の見込み（#441）は、ここまでに作った秒数の速さで割る
            self._board.start(media.id, media.id, weight=float(media.duration) or None)

    def _long_enough(self, media: MediaItem) -> bool:
        """キーフレームの間隔を調べて、控えを作るか決める 裏のスレッドで呼ぶ

        要らなければ覚えておく 分からなかった（開けない・キーフレームが無い）ときは
        覚えない 一時的に読めなかっただけなら、次に頼まれたときに調べ直せる
        """
        gap = _gap_in_time(media)
        if is_worth_proxying(media, gap):
            return True
        if gap is not None:
            key = self._store.key_for(media)
            with self._lock:
                self._short.add(key)
        return False

    def _launch(
        self,
        media: MediaItem,
        on_ready: Callable[[MediaId], None] | None,
        on_progress: Callable[[MediaId], None] | None,
    ) -> None:
        """``_running`` に載せた変換を投げる 載せるのは呼ぶ側（:meth:`request` と作り直し）"""

        def report(value: float) -> None:
            with self._lock:
                self._progress[media.id] = value
            self._board.report(media.id, value)
            if on_progress is not None:
                on_progress(media.id)

        def cancelled() -> bool:
            with self._lock:
                return media.id in self._cancelled

        check = needs_keyframe_check(media)

        def run() -> None:
            made: Path | None = None
            # 止められていたかどうかを、消す前に控えておく 消してから見ると
            # 分からなくなり、閉じたあとに「控えができた」と伝えてしまう
            stopped = False
            failure: str | None = None
            # 調べた結果、控えは要らなかった 失敗ではないので数えずに外す
            skipped = False
            try:
                if check:
                    skipped = cancelled() or not self._long_enough(media)
                    if not skipped:
                        with self._lock:
                            # 調べている間に外された素材は数え始めない 数えると、
                            # 一覧に無い素材の分が全体の割合に一瞬混ざる
                            if media.id not in self._cancelled and not self._closed:
                                self._begin(media, counted=True)
                # 待っている間に外された素材は、子を起こす前にやめる 起こすと消した素材を
                # 開きに行き、その分だけ使っている素材の控えが遅れる
                if not skipped and not cancelled():
                    self._board.begin(media.id)
                    made = self._make(media, report, cancelled)
            except Exception as exc:  # 裏のスレッドの例外は誰にも見えずに消える
                # 投げ直さずに失敗として数える 前は executor の中で黙って消え、
                # 控えが無いまま「作っている最中」にも見えなかった
                failure = f"控えを作れなかった: {exc}"
            finally:
                with self._lock:
                    stopped = self._closed or media.id in self._cancelled
                    self._cancelled.discard(media.id)
                    self._progress.pop(media.id, None)
                    again = self._again.pop(media.id, None)
                    # 作り直すなら ``_running`` に載せたまま次へ渡す 1 度外してから頼み直すと、
                    # その間に素材を外された（forget）とき、forget は旧い変換も次の変換も
                    # 見つけられず、外した素材の控えを作り始める（解析と同じ）
                    if again is None:
                        self._running.discard(media.id)
                        self._small.discard(media.id)
            if stopped or skipped:
                self._board.drop(media.id)
            elif made is None:
                # 開けない・映像の大きさが分からない素材は None で返る 何も出さないと、
                # プレビューが重いまま控えを待ち続けることになる
                self._board.finish(media.id, failure or "控えを作れなかった")
            else:
                self._board.finish(media.id)
                # 前の控えを開いたままの読み手がいると Windows では消せない 残っても
                # 読まれないだけなので、できた控えの知らせは止めない
                with contextlib.suppress(OSError):
                    self._store.discard_older(media)
            # 止められていたなら伝えない 伝えると、窓を閉じている最中や
            # 控えを切った直後に「控えができた」として描き直しが走る
            if made is not None and not stopped and on_ready is not None:
                on_ready(media.id)
            if again is not None:
                with self._lock:
                    # 間に外されていれば ``_cancelled`` に入っている 次の変換はすぐ止まる
                    self._begin(again[0], counted=not needs_keyframe_check(again[0]))
                self._launch(*again)

        with self._lock:
            # close と同じロックの中で投げる 外で投げると、止めた直後の
            # executor へ投げて RuntimeError になる
            if self._closed:
                self._running.discard(media.id)
                self._cancelled.discard(media.id)
                self._progress.pop(media.id, None)
                self._board.drop(media.id)
                return
            # 投げるのは「次の 1 本を選んで走らせる」 何を走らせるかは係が空いたときに決める
            # 待っている物と投げた数は同じなので、どれも 1 回ずつ走る
            self._waiting[media.id] = (next(self._numbers), run)
            self._executor.submit(self._run_next)

    def _run_next(self) -> None:
        """待っている変換のうち、順位が一番前の物を走らせる 係のスレッドで呼ぶ"""
        with self._lock:
            if not self._waiting:
                return
            last = len(self._ranks)
            chosen = min(
                self._waiting,
                key=lambda media_id: (self._ranks.get(media_id, last), self._waiting[media_id][0]),
            )
            _number, run = self._waiting.pop(chosen)
        run()

    def _make(
        self,
        media: MediaItem,
        report: Callable[[float], None],
        cancelled: Callable[[], bool],
    ) -> Path | None:
        """控えを 1 本作る 別のプロセスで作れるならそちらで 係のスレッドで呼ぶ"""
        target = self._store.prepare(media)
        # 1 本目の映像だけを控えにする 読む側（レンダラ）も 1 本目を指すクリップにしか渡さない
        stream_index = media.video_streams[0].index if media.video_streams else None

        def fell_back(reason: str) -> None:
            # 同じ理由は 1 度だけ 素材の数だけ残すと、診断情報に載る新しい 5 件が埋まる
            if reason in self._told:
                return
            self._told.add(reason)
            _log.warning("%s", reason)
            fault_log.note(reason, source="sashimono-proxy")

        # 確かめで落ちたか間に合わなかった GPU は候補に入らない その時も理由を残す
        # 見るのは、選んだ物より先に試すはずだった物だけ 後ろの物の不調は選び方に関わらず、
        # 残すと「GPU が使えなかったので」と違う訳を書くことになる
        usable = proxy_codecs(self._encoder_priority)
        wanted = order_by_priority(list(CODEC_PREFERENCE), self._encoder_priority)
        skipped = trouble_notice(wanted[: wanted.index(usable[0])] if usable else wanted)
        if skipped is not None:
            fell_back(skipped)
        if self.separate_process:
            # 試すのは親の側で 1 度だけ（:func:`usable_encoders` が覚える） 子は渡された順に試す
            codecs = tuple(proxy_codecs(self._encoder_priority))
            if not codecs:
                return None
            working = working_path(target)
            try:
                made = run_in_process(
                    proxy_job,
                    {
                        "source": str(media.path),
                        "target": str(target),
                        "working": str(working),
                        "height": self._store.height,
                        "stream_index": stream_index,
                        "codecs": codecs,
                    },
                    progress=report,
                    should_cancel=cancelled,
                    partial=fell_back,
                    name="sashimono-proxy",
                )
            except WorkerUnavailableError as exc:
                # 起こせない環境 このプロセスで作る 起動の失敗を素材ごとに待たないよう覚える
                _log.warning("控えを別のプロセスで作れないので、スレッドで作る: %s", exc)
                with self._lock:
                    self._process_broken = True
            else:
                return Path(made) if made is not None else None
            finally:
                # 止めた子は書きかけを消せずに終わることがある 残すと置き場に溜まる
                with contextlib.suppress(OSError):
                    working.unlink(missing_ok=True)
        return create_proxy(
            media.path,
            target,
            height=self._store.height,
            stream_index=stream_index,
            encoder_priority=self._encoder_priority,
            progress=report,
            should_cancel=cancelled,
            fell_back=fell_back,
        )

    def set_long_gop(self, enabled: bool) -> None:
        """間隔の長い小さい素材にも控えを作るかを切り替える（本人の設定）

        係を作り直さない 作り直すと走っている 4K の変換まで止まり、最初からになる
        置き場は新しい物に替える 読む側（プレビュー）は置き場が替われば素材を開き直すので、
        切ったときは作った控えから元の素材へ、入れたときは控えへ切り替わる
        切ったときは、走っている小さい素材の調べと変換だけを止める 走り続けると、
        切った後も裏で CPU か GPU を使い続ける
        """
        with self._lock:
            if enabled == self._store.long_gop:
                return
            self._store = self._store.with_long_gop(enabled)
            if not enabled:
                self._cancelled.update(self._small)
                for media_id in self._small:
                    self._again.pop(media_id, None)

    def forget(self, media_id: MediaId) -> None:
        """素材を外したときに、作りかけを止める"""
        with self._lock:
            if media_id in self._running:
                self._cancelled.add(media_id)
            # 外した素材を、取り消し中の変換が終わった後に作り直さない
            self._again.pop(media_id, None)
        self._board.forget(media_id)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cancelled.update(self._running)
            self._again.clear()
            # 待っている手は素材と知らせ先（画面の部品）を抱えている 消さないと、設定で
            # 係を作り直した後も古い係ごと残り、次に開き直すまで解放されない
            self._waiting.clear()
            self._executor.shutdown(wait=False, cancel_futures=True)
