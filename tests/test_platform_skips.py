"""機械ごとの違いを許す比べ方が、許し過ぎていないか（#678）"""

from __future__ import annotations

import numpy as np
import pytest

from tests import platform_skips
from tests.platform_skips import assert_same_picture, same_picture


@pytest.mark.parametrize(
    ("renderer", "gap", "same"),
    [
        ("NVIDIA GeForce RTX 5060 Ti", 0, True),
        ("NVIDIA GeForce RTX 5060 Ti", 1, False),
        ("llvmpipe (LLVM 22.1.2, 256 bits)", 1, False),
        ("Apple Software Renderer", 1, True),
        ("Apple Software Renderer", 2, False),
    ],
)
def test_only_the_unsteady_renderer_may_differ_by_one_step(
    monkeypatch: pytest.MonkeyPatch, renderer: str, gap: int, same: bool
) -> None:
    # 広く許すと、描き直しで絵が変わる不具合がどの機械でも見つからなくなる
    monkeypatch.setattr(platform_skips, "gl_renderer", lambda: renderer)
    first = np.full((4, 4, 4), 100, np.uint8)
    second = first.copy()
    second[1, 2, 0] -= gap  # 符号の無い型のまま引くと、-1 が 255 の差になる
    assert same_picture(first, second) == same
    assert same_picture(second, first) == same
    assert same_picture(first / 255.0, second / 255.0, white=1.0) == same
    if not same:
        with pytest.raises(pytest.fail.Exception, match=f"最大の差 {gap}"):
            assert_same_picture(first, second)


def test_pictures_of_another_size_are_never_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    # 大きさの違う 2 枚は引き算が広げられ、同じに見える事がある
    monkeypatch.setattr(platform_skips, "gl_renderer", lambda: "Apple Software Renderer")
    assert not same_picture(np.zeros((4, 4)), np.zeros((1, 4)))
