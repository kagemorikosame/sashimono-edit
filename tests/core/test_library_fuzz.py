"""壊れたプリセットとエイリアスを読んでも、ProjectFileError 以外で落ちないこと（#515）

プリセット（``.smep``）とエイリアス（``.smea``）は人から渡り、管理の画面（#276）で選んで読める
一覧は ProjectFileError の物だけを読み飛ばすので、素の例外が漏れると壊れた 1 つで一覧全体が
出なくなるか、選んだときに知らせではなく落ちる JSON の段は ``test_effect_commands.py`` と
``test_track_add_and_aliases.py`` が見ている ここはその先の、値の段を ``test_io_fuzz.py`` と同じ
形で、決まった種で何百通りにも壊して確かめる
"""

from __future__ import annotations

import copy
import random
from collections.abc import Callable
from typing import Any

import pytest

from sashimono.core.io import ProjectFileError
from sashimono.core.io.aliases import Alias
from sashimono.core.io.presets import Preset
from sashimono.core.model import AnimatedValue, Clip, Effect, Keyframe
from sashimono.effects import registry
from sashimono.effects.sources import TEXT
from tests.broken_values import mutate

_FILES = 400
_MUTATIONS_PER_FILE = 3


def _effects() -> tuple[Effect, ...]:
    """動きのある値・ベジェの制御点・普通の値を持つエフェクト 壊す場所を多く持たせる"""
    moving = AnimatedValue(
        keyframes=(
            Keyframe(frame=0, value=0.0),
            Keyframe(frame=30, value=40.0, control_points=(0.25, 0.1, 0.25, 1.0)),
        )
    )
    return (
        Effect(kind="blur", params={"radius": moving}),
        registry.require("border").create(width=6),
        registry.require("shadow").create(blur=10),
    )


def _preset() -> dict[str, Any]:
    preset = Preset(
        name="見出し",
        effects=_effects(),
        source=TEXT.create(text="見出し", size=96),
        after_effects=(registry.require("blur").create(),),
        opacity=AnimatedValue(0.5),
        blend_mode="add",
        clip_to_below=True,
        span=30,
    )
    return dict(preset.to_dict())


def _alias() -> dict[str, Any]:
    clip = Clip(
        timeline_start=0,
        duration=45,
        source=TEXT.create(text="決め台詞"),
        effects=_effects(),
        opacity=AnimatedValue(0.5),
        blend_mode="add",
    )
    return dict(Alias.of("決め台詞", clip).to_dict())


@pytest.mark.parametrize(
    ("label", "source", "read"),
    [
        pytest.param("プリセット", _preset, Preset.from_dict, id="プリセット"),
        pytest.param("エイリアス", _alias, Alias.from_dict, id="エイリアス"),
    ],
)
def test_broken_values_fail_only_as_file_errors(
    label: str, source: Callable[[], dict[str, Any]], read: Callable[[object], object]
) -> None:
    """手で書き換えた・途中で書き込みが止まった・配布された 1 つの値の壊れで素の例外が漏れると、
    プリセットやエイリアスの一覧全体が出なくなり、正しい物まで使えない
    """
    original = source()
    read(copy.deepcopy(original))  # 壊す前は読めること（読めない見本では何も確かめられない）
    rng = random.Random(20261130)
    leaks: list[str] = []
    for _ in range(_FILES):
        data = copy.deepcopy(original)
        for _ in range(_MUTATIONS_PER_FILE):
            mutate(data, rng)
        try:
            read(data)
        except ProjectFileError:
            continue
        except Exception as exc:
            leaks.append(f"{type(exc).__name__}: {exc}")
    assert leaks == [], f"{label}: {len(leaks)} 件漏れた 例: {sorted(set(leaks))[:5]}"
