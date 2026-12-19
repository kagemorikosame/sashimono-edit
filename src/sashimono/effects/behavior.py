"""効果の「効き方」の欄 AviUtl2 から読んだ物だけが AviUtl2 と同じ効き方を使う（#600 #604）

点滅・振動・砕け散る・リール回転・エッジ抽出・粒子化 は、写し先の効果と AviUtl2 で効き方そのものが
違う 写し先の効き方を AviUtl2 へ寄せると、今までの作品（.sme）の見た目が変わるので、効果に
選択肢を足し、読み込み（:mod:`sashimono.compat.aviutl.mapping`）だけが ``aviutl`` を入れる
既定は ``native`` で、この欄を持たない古い .sme も今の見た目のまま開く（本人の決定 2026-12-19）
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later
from sashimono.effects.spec import SelectSpec

__all__ = ["AVIUTL", "AVIUTL_TREMBLE", "BEHAVIOR", "NATIVE", "behavior_spec"]

#: 欄の名前 シェーダには選んだ番号（``native`` が 0、``aviutl`` が 1）で渡る
BEHAVIOR = "behavior"
#: 今までの効き方
NATIVE = "native"
#: AviUtl2 に描かせて測った効き方
AVIUTL = "aviutl"
#: AviUtl2 の 震える（振動と同じ写し先で、揺れ方が違う）
AVIUTL_TREMBLE = "aviutl_tremble"


def behavior_spec(*aviutl: tuple[str, str]) -> SelectSpec:
    """効き方の欄 並びの最後に置く 保存した値の並びと、ほかの欄の位置を動かさないため

    ``aviutl`` は AviUtl2 の効き方の選択肢 1 つの写し先へ AviUtl2 の効果が 2 つ来るとき
    （振動 と 震える）に分ける 省けば ``AviUtl2 と同じ`` 1 つ シェーダへは並びの番号で渡る
    """
    choices = aviutl or ((AVIUTL, tr_later("AviUtl2 と同じ")),)
    return SelectSpec(BEHAVIOR, tr_later("効き方"), ((NATIVE, tr_later("標準")), *choices), NATIVE)
