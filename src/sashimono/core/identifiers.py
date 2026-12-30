"""シェーダの本文へ足す名前を決める 台本を移す側（compat）と組む側（engine）の両方が使う"""

from __future__ import annotations

import re

__all__ = ["unused_name"]


def unused_name(name: str, source: str) -> str:
    """``source`` に出てこない名前 出てくれば後ろに ``_`` と番号を足す"""
    found = name
    number = 1
    while re.search(rf"\b{found}\b", source):
        number += 1
        found = f"{name}_{number}"
    return found
