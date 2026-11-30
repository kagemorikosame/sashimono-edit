"""読み込みの生成試験で、辞書と配列の値を壊す道具（#515）

作品（``test_io_fuzz.py``）とプリセット・エイリアス（``test_library_fuzz.py``）が同じ壊し方を使う
試験のファイルどうしで読み込み合うと、pytest が片方の conftest の fixture を見失うので分けてある
"""

from __future__ import annotations

import copy
import random
from typing import Any

#: 値を差し替えるときの候補 型違い、極端な数、壊れた文字、入れ子の取り違え
BROKEN_VALUES: tuple[Any, ...] = (
    None,
    True,
    -1,
    0,
    2**63,
    -(2**63),
    1e308,
    float("inf"),
    float("nan"),
    "",
    "abc",
    "1/0",
    "-1/3",
    "９",
    [],
    [None],
    {},
    {"a": 1},
)


def _paths(node: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """辞書と配列の中の、差し替えられる場所をすべて並べる"""
    found: list[tuple[Any, ...]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            found.append((*prefix, key))
            found.extend(_paths(value, (*prefix, key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.append((*prefix, index))
            found.extend(_paths(value, (*prefix, index)))
    return found


def mutate(data: Any, rng: random.Random) -> None:
    """どこか 1 か所を、消す・配列の項目を増やす・壊れた値に差し替えるのどれかで壊す"""
    paths = _paths(data)
    path = rng.choice(paths)
    parent = data
    for step in path[:-1]:
        parent = parent[step]
    key = path[-1]
    action = rng.random()
    if action < 0.15 and isinstance(parent, dict):
        del parent[key]
    elif action < 0.25 and isinstance(parent, list):
        parent.append(copy.deepcopy(parent[key]))
    else:
        parent[key] = copy.deepcopy(rng.choice(BROKEN_VALUES))
