"""試験が、Qt の側から呼ばれる関数（``eventFilter`` など）をクラスごと差し替えていないか

PySide6 は、C++ から初めて呼んだ時に Python の関数を覚え、参照を持たずに呼び続ける（6.11.2 と
6.12.0 で確かめた） ``monkeypatch.setattr(クラス, "eventFilter", ...)`` は次のどちらかになる

- 先に 1 度でも呼ばれていれば、差し替えが効かない 何も数えないまま試験が通る
- 初めて呼ばれるのが差し替えの最中なら、戻した後も捨てた関数を呼ぶ その場所に別の関数が
  入ると「scenes() takes 2 positional arguments but 3 were given」になり、関係の無い後の試験で
  access violation になる（#665 何も変えていない試験が、走る順番しだいで落ちた）

数えたい時は ``sys.setprofile`` で呼ばれたかを見るか、差し替えた関数を持つ子のクラスを作る
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).parent

#: 名前が ``Event`` で終わらない、Qt の側から呼ばれる関数
_OTHER_OVERRIDES = frozenset(
    {
        "event",
        "eventFilter",
        "heightForWidth",
        "initializeGL",
        "minimumSizeHint",
        "paintGL",
        "resizeGL",
        "sizeHint",
    }
)


def _patched_overrides(source: str) -> list[int]:
    """Qt の側から呼ばれる関数を ``setattr`` で差し替えている行"""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        called = node.func
        name = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
        if name != "setattr":
            continue
        # 名前は 2 つ目か ``name=`` に来る ``monkeypatch.setattr("部品.クラス.関数", 代わり)`` の
        # 形では 1 つ目（``target=``）の最後に来るので、文字で渡した物はどれも見る
        given = [*node.args[:2], *(k.value for k in node.keywords if k.arg in ("target", "name"))]
        names = [
            value.value.rsplit(".", 1)[-1]
            for value in given
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        ]
        if any(patched in _OTHER_OVERRIDES or patched.endswith("Event") for patched in names):
            lines.append(node.lineno)
    return lines


def test_the_check_finds_a_patched_override() -> None:
    # 壊れると、下の試験が何も見つけないまま通る
    assert _patched_overrides('monkeypatch.setattr(Keys, "eventFilter", counting)') == [1]
    assert _patched_overrides('monkeypatch.setattr(View, "paintEvent", drawn)') == [1]
    assert _patched_overrides('monkeypatch.setattr(Keys, name="eventFilter", value=f)') == [1]
    assert _patched_overrides('monkeypatch.setattr(target=Keys, name="event", value=f)') == [1]
    assert _patched_overrides('monkeypatch.setattr("ui.keys.Keys.eventFilter", f)') == [1]
    assert _patched_overrides('monkeypatch.setattr(Dialog, "exec", popped)') == []


def test_no_test_patches_what_qt_calls() -> None:
    # 壊れると、走る順番しだいで、関係の無い試験がプロセスごと落ちる
    found = [
        f"{path.relative_to(TESTS).as_posix()}:{line}"
        for path in sorted(TESTS.rglob("*.py"))
        for line in _patched_overrides(path.read_text(encoding="utf-8"))
    ]
    assert found == []
