"""試験の組分け（tests/parts.py）が、どの試験も落とさず重ねないこと"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.parts import PART_VARIABLE, in_part, read_part

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_every_test_is_in_exactly_one_part(count: int) -> None:
    """どの組にも入らない試験があると、CI は緑のまま、その試験だけがどこでも走らない"""
    names = [f"tests/test_x.py::test_{index}[字-{index}]" for index in range(300)]
    held = [sum(in_part(name, (part, count)) for part in range(1, count + 1)) for name in names]
    assert held == [1] * len(names)


def test_the_parts_are_about_the_same_size() -> None:
    """片方に寄ると、分けても終わる時刻が早くならない"""
    names = [f"tests/test_x.py::test_{index}" for index in range(2000)]
    first = sum(in_part(name, (1, 2)) for name in names)
    assert 900 <= first <= 1100


def test_nothing_is_split_without_the_variable() -> None:
    """手元と Windows・Linux の CI は値を立てないか空にする そこでは全部を走らせる

    空を組として読むと、手元の試験が半分だけになり、残りが壊れていても通ったと言ってしまう
    """
    assert read_part("") is None
    assert read_part("  ") is None
    assert read_part("2/2") == (2, 2)


@pytest.mark.parametrize("value", ["3/2", "0/2", "1", "a/b", "1/0", "-1/2"])
def test_a_wrong_value_is_refused_with_its_name(value: str) -> None:
    """読めない値を黙って通すと、全部を走らせるか、1 本も走らせずに緑になる"""
    with pytest.raises(ValueError, match=PART_VARIABLE):
        read_part(value)


def test_two_parts_collect_everything_once() -> None:
    """conftest が本当に組で絞っているか 2 組を集めて、分けない時と同じ名前がそろうのを見る

    組で落とす試験があると、どの回でも走らないまま CI が緑になる
    """

    def collected(part: str) -> list[str]:
        environment = {
            name: value for name, value in os.environ.items() if name != "PYTEST_ADDOPTS"
        }
        # 本体の .venv は本体のフォルダの src を指すので、worktree で走らせる時のために立てる
        environment["PYTHONPATH"] = str(ROOT / "src")
        environment[PART_VARIABLE] = part
        environment["PYTHONIOENCODING"] = "utf-8"
        found = subprocess.run(
            # -q は pyproject の addopts にある 重ねると名前でなく件数だけが出る
            [sys.executable, "-m", "pytest", "--collect-only", "tests/test_verify_tool.py"],
            cwd=ROOT,
            env=environment,
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        return [line for line in found.stdout.splitlines() if "::" in line]

    whole, first, second = collected(""), collected("1/2"), collected("2/2")
    assert first
    assert second
    assert sorted(first + second) == sorted(whole)
