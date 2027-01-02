"""CI が走らせる OS と Python と組（tools/ci_matrix.py #687）が、どの試験も落とさないこと"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.parts import in_part, read_part

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"

Legs = list[dict[str, Any]]


@pytest.fixture(scope="module")
def planner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_matrix", ROOT / "tools" / "ci_matrix.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _where(legs: Legs) -> set[tuple[str, str]]:
    return {(leg["os"], leg["python"]) for leg in legs}


WINDOWS = {("windows", "3.12"), ("windows", "3.14")}
UBUNTU = {("ubuntu", "3.12"), ("ubuntu", "3.14")}


@pytest.mark.parametrize("event", ["pull_request", "push", "schedule", "workflow_dispatch"])
def test_the_parts_of_each_os_cover_every_test_once(planner: ModuleType, event: str) -> None:
    """組の数と走らせる台数がずれると、CI は緑のまま、残りの組の試験がどこでも走らない"""
    names = [f"tests/test_x.py::test_{index}" for index in range(200)]
    legs: Legs = planner.legs(event)
    for where in _where(legs):
        splits = [read_part(leg["split"]) for leg in legs if (leg["os"], leg["python"]) == where]
        for name in names:
            held = sum(split is None or in_part(name, split) for split in splits)
            assert held == 1, (where, name)


@pytest.mark.parametrize("event", ["pull_request", "push", "schedule", "workflow_dispatch"])
def test_the_required_names_are_always_there(planner: ModuleType, event: str) -> None:
    """main の保護が名前で見ている検査が無くなると、どの PR もマージできなくなる"""
    names = [leg["name"] for leg in planner.legs(event)]
    assert {"verify (3.12)", "verify (3.14)"} <= set(names)
    # 同じ名前が 2 つあると、片方が落ちても、後から通った方で緑に見える
    assert len(set(names)) == len(names)


def test_macos_runs_one_python_by_day_and_both_by_night(planner: ModuleType) -> None:
    """push で 2 つとも回すと台数の上限に当たって待ち時間が倍になり、夜にも 3.12 を回さないと
    macOS の 3.12 だけの壊れ方を誰も知らないままになる（本人の決定 2027-01-02）
    """
    assert _where(planner.legs("pull_request")) == WINDOWS | UBUNTU
    assert _where(planner.legs("push")) == WINDOWS | UBUNTU | {("macos", "3.14")}
    both = {("macos", "3.12"), ("macos", "3.14")}
    assert _where(planner.legs("schedule")) == WINDOWS | UBUNTU | both


def test_a_manual_run_can_choose(planner: ModuleType) -> None:
    """macOS だけを選べないと、PR で macOS を確かめるたびに Windows と Ubuntu も 2 回走る"""
    event = "workflow_dispatch"
    assert _where(planner.legs(event)) == _where(planner.legs("push"))
    assert _where(planner.legs(event, system="macos")) == {("macos", "3.14")}
    assert _where(planner.legs(event, system="ubuntu", python="3.12")) == {("ubuntu", "3.12")}
    both = planner.legs(event, system="macos", python="both")
    assert _where(both) == {("macos", "3.12"), ("macos", "3.14")}


def test_a_repeat_does_not_pass_for_the_whole_check(planner: ModuleType) -> None:
    """数本を繰り返しただけの回が必須の検査と同じ名前だと、全部を通していないコミットを
    main へ入れられる 組にも分けない 分けると、頼んだ試験の居ない組が走る
    """
    legs: Legs = planner.legs("workflow_dispatch", python="both", repeat=True)
    assert all(leg["name"].startswith("repeat-") and leg["split"] == "" for leg in legs)
    assert len(legs) == len(_where(legs)) == 6


@pytest.mark.parametrize(("tests", "repeat"), [("  \t", False), (" tests/a.py ", True)])
def test_blank_tests_mean_the_whole_check(
    planner: ModuleType, capsys: pytest.CaptureFixture[str], tests: str, repeat: bool
) -> None:
    """空白だけの入力を、組は検証・段は繰り返しと読むと、何も確かめないまま赤くなる
    段も同じ答え（matrix.repeat）で選ぶ
    """
    assert planner.main(["--event", "workflow_dispatch", f"--tests={tests}"]) == 0
    include = json.loads(capsys.readouterr().out)["include"]
    assert {leg["repeat"] for leg in include} == {repeat}
    steps = CI.read_text(encoding="utf-8").split("\n  verify:\n", 1)[1]
    assert not re.search(r"^ *if:.*inputs\.tests", steps, re.M)


def test_the_empty_inputs_of_a_push_are_accepted(
    planner: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    """push と夜は手動の入力が空で渡る 断ると、main の CI が 1 本も走らない"""
    assert planner.main(["--event", "push", "--os", "", "--python", "", "--tests="]) == 0
    written = capsys.readouterr().out
    # GITHUB_OUTPUT へ「名前=値」の 1 行で渡す 行が分かれると値が途中で切れる
    assert written.count("\n") == 1
    assert json.loads(written) == {"include": planner.legs("push")}


def test_the_workflow_uses_the_plan(planner: ModuleType) -> None:
    """ci.yml が組を自分で書くと、ここで見張った組み合わせと違う物が走る"""
    written = CI.read_text(encoding="utf-8")
    assert "matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}" in written
    assert "SASHIMONO_TEST_PART: ${{ matrix.split }}" in written
    used = set(re.findall(r"(?<!ci_)matrix\.(\w+)", written.split("\n  verify:\n", 1)[1]))
    # 一覧に無い名前は空として読まれ、条件が黙って外れる
    assert used <= set(planner.legs("push")[0]), used
