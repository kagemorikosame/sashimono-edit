"""欄に書いた Lua を走らせるエフェクト（AviUtl2 の スクリプト制御 #594）

AviUtl2 の スクリプト制御 は、オブジェクトの欄に書いた Lua を ``obj`` を相手に走らせる
AviUtl2 に描かせると、``obj.ox=200`` で右へ 200、``obj.zoom=0.5 obj.rz=30`` で半分の大きさで
回り、``obj.effect`` で縁取りが付き、``obj.draw`` を 2 回呼べば 2 つ描かれた 改行は ``\\n``
として 1 行に保存され、そのとおり 2 行として走った（``tools/aviutl_filter_probes.py --sixth``）

走らせるのは配布スクリプトと同じ仕組み（:mod:`sashimono.compat.aviutl.runtime` の
サンドボックス） 描くシェーダは持たず、エンジンが種類を見てスクリプトの道へ回す
（:func:`sashimono.engine.render.scripts.split_effects`）
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.spec import TextSpec

__all__ = ["SCRIPT_CONTROL_KIND", "SCRIPT_SOURCE", "register_script_control"]

#: 種類の名前 プロジェクトファイルにそのまま出るので変えない
SCRIPT_CONTROL_KIND = "lua_script"
#: Lua の本文を持つ欄の名前
SCRIPT_SOURCE = "source"


def register_script_control() -> None:
    if SCRIPT_CONTROL_KIND in registry:
        return
    registry.register(
        EffectDefinition(
            kind=SCRIPT_CONTROL_KIND,
            label=tr_later("スクリプト（Lua）"),
            category=tr_later("動き"),
            parameters=(TextSpec(SCRIPT_SOURCE, tr_later("スクリプト"), "", multiline=True),),
        )
    )
