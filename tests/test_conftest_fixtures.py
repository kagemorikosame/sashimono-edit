"""下のフォルダの conftest.py に fixture を置かないこと（#515）

pytest 9.1.1 は、引数で 1 つのフォルダのファイルを渡し、別のフォルダのファイルを挟んで同じ
フォルダへ戻ると、戻った側にそのフォルダの入れ物をもう 1 つ作り、下の conftest の fixture を
見失う（``pytest tests/core/a.py tests/b.py tests/core/c.py`` で c の fixture が無いと出る）
フォルダごと走らせる verify.py と CI では起きないが、落ちた試験を名前で並べて走らせ直すと
中身の正しい試験が「fixture が無い」で落ち、何が壊れたのかを見誤る 共有する fixture は
根の tests/conftest.py に置く
"""

from __future__ import annotations

import ast
from pathlib import Path

_TESTS = Path(__file__).resolve().parent


def _fixtures_in(path: Path) -> list[str]:
    """ファイルの中で ``@pytest.fixture``（引数付きも）を付けた関数の名前"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if ast.unparse(target) in {"pytest.fixture", "fixture"}:
                found.append(node.name)
    return found


def test_only_the_root_conftest_holds_fixtures() -> None:
    """下の conftest に fixture を置くと、試験を名前で並べて走らせ直したときだけ「fixture が
    無い」で落ち、壊れていない試験を壊れたと見誤る
    """
    misplaced = {
        str(path.relative_to(_TESTS)): names
        for path in sorted(_TESTS.rglob("conftest.py"))
        if path.parent != _TESTS and "fixtures" not in path.relative_to(_TESTS).parts
        for names in [_fixtures_in(path)]
        if names
    }
    assert misplaced == {}, f"根の tests/conftest.py へ移す: {misplaced}"


def test_the_check_sees_a_fixture(tmp_path: Path) -> None:
    """見張りが fixture を見分けられないと、下の conftest に置かれても気付けない"""
    sample = tmp_path / "conftest.py"
    sample.write_text(
        "import pytest\n\n@pytest.fixture\ndef a():\n    return 1\n\n"
        "@pytest.fixture(scope='module')\ndef b():\n    return 2\n\ndef c():\n    return 3\n",
        encoding="utf-8",
    )
    assert _fixtures_in(sample) == ["a", "b"]
