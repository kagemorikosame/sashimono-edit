"""TypeScript の SDK が求める Node.js の下限が、置き場ごとに食い違っていないか（#586）

下限は脆弱性の修正版に合わせて上げる 上げるときに package.json だけを直すと、
lock・README・CI が古いまま残り、修正前の版で試したまま緑になる
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SDK = ROOT / "sdk" / "typescript"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _floor() -> str:
    engines = json.loads((SDK / "package.json").read_text(encoding="utf-8"))["engines"]["node"]
    match = re.fullmatch(r">=(\d+\.\d+\.\d+)", engines)
    # 「26 以上」のような粗い書き方だと、同じ系列の修正前の版も通ってしまう
    assert match, f"engines.node は >=x.y.z の形で修正版を指す: {engines}"
    return match.group(1)


def test_the_lock_has_the_same_floor() -> None:
    # npm ci は lock の engines で確かめるので、package.json と違うと古い下限で入る
    lock = json.loads((SDK / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["packages"][""]["engines"]["node"] == f">={_floor()}"


def test_the_readme_names_the_floor() -> None:
    # 使う人が読むのは README の表 数字が古いと、修正前の版で足りると思わせる
    readme = (SDK / "README.md").read_text(encoding="utf-8")
    assert f"| 対応する Node.js | {_floor()} 以上" in readme


def test_ci_refuses_a_node_below_the_floor() -> None:
    # check-latest が無いとランナーに前から入っている古い版を使い、--engine-strict が無いと
    # 下限より古くても警告だけで通る どちらが欠けても、修正前の版で試したことに気付かない
    ci = CI.read_text(encoding="utf-8")
    major = _floor().split(".")[0]
    assert f'node-version: "{major}"' in ci
    assert "check-latest: true" in ci
    assert "npm ci --engine-strict" in ci
    # pwsh だと npm ci が断っても次の行へ進むので、止める段で止まらない
    sdk_step = ci.split("npm ci --engine-strict")[0].rsplit("- name:", 1)[1]
    assert "shell: bash" in sdk_step


def test_typescript_is_held_only_while_the_generator_needs_it() -> None:
    # Dependabot に TypeScript の 6 以上を出させていないのは、openapi-typescript の peer が ^5.x
    # だから（#628） peer が広がったら外す 外し忘れると新しい TypeScript が届かないまま残る
    lock = json.loads((SDK / "package-lock.json").read_text(encoding="utf-8"))
    peer = lock["packages"]["node_modules/openapi-typescript"]["peerDependencies"]["typescript"]
    dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    held = 'dependency-name: "typescript"' in dependabot
    if peer == "^5.x":
        assert held, "openapi-typescript が TypeScript 5 系だけなのに、6 以上を止めていない"
    else:
        assert not held, (
            f"openapi-typescript の peer が {peer} になった "
            "dependabot.yml の typescript の ignore を外して上げる（#628）"
        )


def test_the_floor_and_the_parts_are_kept_up_to_date() -> None:
    # 下限は node-floor.yml が、部品は Dependabot が上げる どちらかが外れると、修正版が出ても
    # 誰も気付かないまま古い版が残る
    workflow = (ROOT / ".github" / "workflows" / "node-floor.yml").read_text(encoding="utf-8")
    assert "tools/node_floor.py update" in workflow
    assert "schedule:" in workflow
    # GITHUB_TOKEN の PR では CI が走らず、main の保護が求める検査が付かないまま止まる
    assert "gh workflow run ci.yml" in workflow
    dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'directory: "/sdk/typescript"' in dependabot
    coderabbit = (ROOT / ".coderabbit.yaml").read_text(encoding="utf-8")
    assert '"github-actions[bot]"' in coderabbit
