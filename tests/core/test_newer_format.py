"""0.2.10 で足した物を使う作品・プリセット・エイリアスだけを新しい版で書く判定

0.2.9 の種類と欄の一覧（``tests/fixtures/specs_0_2_9.json``）と今の一覧を比べる 足した種類や欄を
判定の表（:data:`~sashimono.core.io.serialize.NEWER_KINDS` ・
:data:`~sashimono.core.io.serialize.NEWER_PARAMS`）に入れ忘れると、0.2.9 で開いた作品が欄を
捨てて黙って違う絵になる 表を手で並べるだけでは足し忘れに気付けない
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sashimono.core.io.aliases import Alias
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.io.serialize import (
    AVIUTL2_FORMAT_VERSION,
    FORMAT_VERSION,
    NEWER_KINDS,
    NEWER_PARAM_NEEDS,
    NEWER_PARAM_RANGES,
    NEWER_PARAMS,
    effect_to_json,
    project_to_dict,
    source_to_json,
    uses_newer,
)
from sashimono.core.model import (
    CAMERA_KIND,
    Clip,
    Effect,
    GeneratedSource,
    Project,
    Track,
    TrackKind,
    new_clip_id,
)
from sashimono.effects import registry
from sashimono.effects.sources import source_registry
from sashimono.effects.spec import CheckSpec, ColorSpec, SelectSpec, TrackSpec, ValueSpec

_OLD: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "specs_0_2_9.json").read_text(encoding="utf-8")
)

#: 描く時だけ使う内部の種類 書かれていれば判定が名前の頭で数える（風景の描き分け）
_INTERNAL_PREFIX = "scenery."


def _definitions() -> Iterator[tuple[str, Any]]:
    yield from (("effects", definition) for definition in registry.all())
    yield from (("sources", definition) for definition in source_registry.all())


def _written(group: str, kind: str, params: dict[str, Any]) -> dict[str, Any]:
    if group == "effects":
        return effect_to_json(Effect(kind=kind, params=params))
    return source_to_json(GeneratedSource(kind=kind, params=params))


def test_every_kind_added_since_0_2_9_is_counted() -> None:
    # 足した種類を表に入れ忘れると、0.2.9 は知らない種類を黙って描かずに開く
    added = {
        definition.kind
        for group, definition in _definitions()
        if definition.kind not in _OLD[group] and not definition.kind.startswith(_INTERNAL_PREFIX)
    }
    assert added == NEWER_KINDS


def test_every_field_added_to_an_older_kind_is_counted() -> None:
    # 前からある種類に足した欄を表に入れ忘れると、0.2.9 は欄を捨てて前の描き方で黙って当てる
    # 表に今は無い欄が残ると、名前を変えた欄の既定の外の値を数え忘れる
    added: dict[str, set[str]] = {}
    for group, definition in _definitions():
        old = _OLD[group].get(definition.kind)
        if old is None:
            continue
        names = {spec.name for spec in definition.parameters} - set(old)
        if names:
            added[definition.kind] = names
    listed = {kind: set(fields) for kind, fields in NEWER_PARAMS.items() if kind != CAMERA_KIND}
    assert added == listed


def test_no_older_choice_list_grew() -> None:
    # 0.2.9 にある選択の欄へ値を足すと、0.2.9 は知らない値を既定へ戻して黙って違う絵にする
    # 足すなら表で数える形を作ってから（今は足した物が無いことを確かめる）
    for group, definition in _definitions():
        old = _OLD[group].get(definition.kind, {})
        for spec in definition.parameters:
            before = old.get(spec.name)
            if isinstance(spec, SelectSpec) and before is not None:
                assert {value for value, _ in spec.choices} <= set(before), (
                    definition.kind,
                    spec.name,
                )


def _definition(kind: str) -> tuple[str, Any]:
    effect = registry.get(kind)
    if effect is not None:
        return "effects", effect
    source = source_registry.get(kind)
    assert source is not None, kind
    return "sources", source


@pytest.mark.parametrize("kind", sorted(NEWER_PARAMS))
def test_the_listed_plain_values_are_the_defaults(kind: str) -> None:
    # 表の値が既定と食い違うと、何も変えていない効果まで 12 で書き、0.2.9 で開けなくなる
    group, definition = _definition(kind)
    written = _written(group, kind, definition.default_params())
    if kind in NEWER_KINDS:
        assert uses_newer(written)
        return
    assert not uses_newer(written)
    for name, plain in NEWER_PARAMS[kind].items():
        value = written["params"][name]
        if isinstance(value, dict):
            value = value["static"]
        if isinstance(plain, tuple):
            # 選択の欄は選べる値の並び（頭が既定） 並びがずれると、足した効き方を数え忘れる
            spec = definition.spec(name)
            assert isinstance(spec, SelectSpec)
            assert set(plain) == {choice for choice, _ in spec.choices}, (kind, name)
            plain = plain[0]
        assert value == plain, (kind, name)


def _changed(spec: Any) -> Any:
    """仕様 ``spec`` の既定と違う値（書いた JSON の形）"""
    if isinstance(spec, SelectSpec):
        return next(value for value, _ in spec.choices if value != spec.default)
    if isinstance(spec, CheckSpec):
        return not spec.default_value()
    if isinstance(spec, ColorSpec):
        return [0.25, 0.5, 0.75, 1.0]
    if isinstance(spec, TrackSpec | ValueSpec):
        default = spec.default_value()
        number = default.static if hasattr(default, "static") else default
        # 範囲の中で動かす 素の数は描く側が範囲へ収めるので、上限の既定に 1 足すと同じ絵になる
        return number + 1 if number + 1 <= spec.maximum else number - 1
    raise AssertionError(type(spec))


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (kind, name)
        for kind, fields in sorted(NEWER_PARAMS.items())
        for name in sorted(fields)
        if kind != "transform"
    ],
)
def test_a_listed_field_away_from_its_default_is_counted(kind: str, name: str) -> None:
    # 足した欄を既定の外で使う効果は 12 で書く 書かないと 0.2.9 が欄を捨てて違う絵を当てる
    group, definition = _definition(kind)
    spec = definition.spec(name)
    assert spec is not None
    params = dict(definition.default_params())
    params[name] = _changed(spec)
    needed = NEWER_PARAM_NEEDS.get(name)
    if needed is not None:
        # 効くのに要る欄が 0 の間は絵が変わらないので数えない
        params[needed] = 0.0
        assert not uses_newer(_written(group, kind, params)) or kind in NEWER_KINDS
        params[needed] = 10.0
    written = _written(group, kind, params)
    if kind not in NEWER_KINDS:
        assert uses_newer(written), (kind, name)
    # 種類の表から外しても欄で数える（カメラ制御の深度ぼけ）
    assert _uses_without_kind(written)


def test_the_ranges_are_the_ones_the_renderer_clamps_to() -> None:
    # 食い違うと、描く側が範囲へ収めて前と同じ絵になる素の数を新しい版で書くか、範囲の中で
    # 違う絵になる値を前の版で書く（#666 の CodeRabbit）
    expected: dict[tuple[str, str], tuple[float, float, bool]] = {}
    for kind, fields in NEWER_PARAMS.items():
        definition = registry.get(kind)
        if definition is None:
            continue
        for name, plain in fields.items():
            spec = definition.spec(name)
            if isinstance(plain, bool) or not isinstance(spec, TrackSpec | ValueSpec):
                continue
            whole = isinstance(spec, ValueSpec)
            expected[(kind, name)] = (float(spec.minimum), float(spec.maximum), whole)
    assert expected == NEWER_PARAM_RANGES


def test_a_plain_number_is_clamped_before_it_is_judged() -> None:
    # 壊れると、``amount: 150``（描く側は上限の 100 に収めて 0.2.9 と同じ絵）を 5 で書き、0.2.9 の
    # 一覧から消える アニメーションの値は描く側が収めないので新しい版のまま（#666 の CodeRabbit）
    from sashimono.core.model import AnimatedValue

    plain = Preset(name="強い", effects=(Effect(kind="mesh_deform", params={"amount": 150}),))
    assert plain.to_dict()["version"] != PRESET_VERSION
    animated = Preset(
        name="強い",
        effects=(Effect(kind="mesh_deform", params={"amount": AnimatedValue(150.0)}),),
    )
    assert animated.to_dict()["version"] == PRESET_VERSION


def test_a_plain_number_is_put_right_before_the_size_limit() -> None:
    # 壊れると、素の ``amount: -2e30``（描く側は範囲の下の 0 に収める）や大きな整数の三角形の数
    # （描く側は上限の 100 に収める）を、既定へ戻る大きさとして外して前の版で書き、0.2.9 が欄を
    # 捨てた違う絵になる（#666 の CodeRabbit の 2 回目）
    def written(name: str, value: Any) -> dict[str, Any]:
        return effect_to_json(Effect(kind="mesh_deform", params={name: value}))

    assert uses_newer(written("amount", -2 * 10**30))
    assert uses_newer(written("triangles", 10**40))
    # 壊れた数は描く側も既定へ戻す
    assert not uses_newer(written("amount", float("nan")))


def test_an_animated_value_in_a_whole_number_field_is_the_default() -> None:
    # 壊れると、描く側（ValueSpec）が受け付けずに既定の 0 へ戻すアニメーションの値を、既定と違う
    # 値として新しい版で書き、0.2.9 と同じ絵の作品を開けなくする 素の整数は今までどおり数える
    # （#666 の CodeRabbit の 2 回目）
    from sashimono.core.model import AnimatedValue

    animated = effect_to_json(Effect(kind="mesh_deform", params={"triangles": AnimatedValue(1.0)}))
    assert not uses_newer(animated)
    assert uses_newer(effect_to_json(Effect(kind="mesh_deform", params={"triangles": 1})))


def test_values_between_keys_are_judged() -> None:
    # 壊れると、``2e30`` から ``-2e30`` へ動くキーを、どちらも既定へ戻る大きさとして外し、間の
    # コマで 0 になる量を数え落として 0.2.9 へ違う絵を届ける（#666 の CodeRabbit）
    from sashimono.core.model import AnimatedValue, Keyframe

    moving = AnimatedValue(100.0, keyframes=(Keyframe(0, 2e30), Keyframe(10, -2e30)))
    assert uses_newer(effect_to_json(Effect(kind="mesh_deform", params={"amount": moving})))
    # 1 つの値にそろったキーは静止と同じ（既定へ戻る大きさは既定の絵）
    still = AnimatedValue(100.0, keyframes=(Keyframe(0, 2e30), Keyframe(10, 2e30)))
    assert not uses_newer(effect_to_json(Effect(kind="mesh_deform", params={"amount": still})))


def test_a_field_named_kind_is_not_taken_for_the_kind_of_an_effect() -> None:
    # 壊れると、``params={"kind": "snow"}`` を持つ台本のプリセットを風景の種類と取り違え、新しい物を
    # 使っていないのに 5 で書いて 0.2.9 の一覧から消える（#666 の CodeRabbit）
    preset = Preset(name="雪の台本", effects=(Effect(kind="aviutl:雪", params={"kind": "snow"}),))
    assert preset.to_dict()["version"] != PRESET_VERSION
    # 縁取りやシーンの中の効果はたどって数える
    nested = Preset(
        name="入れ子",
        effects=(Effect(kind="aviutl:雪", params={"kind": "snow"}),),
        source=GeneratedSource(kind=next(iter(sorted(NEWER_KINDS))), params={}),
    )
    assert nested.to_dict()["version"] == PRESET_VERSION


def _uses_without_kind(written: dict[str, Any]) -> bool:
    import sashimono.core.io.serialize as serialize

    saved = serialize.NEWER_KINDS
    serialize.NEWER_KINDS = frozenset()
    try:
        return uses_newer(written)
    finally:
        serialize.NEWER_KINDS = saved


def _clip(effect: Effect) -> Clip:
    return Clip(
        id=new_clip_id(),
        timeline_start=0,
        duration=30,
        source=GeneratedSource(kind="shape", params={}),
        effects=(effect,),
    )


def _project(clip: Clip) -> Project:
    base = Project.create()
    track = Track(TrackKind.VIDEO, "V1", clips=(clip,))
    return base.with_timeline(replace(base.timeline, tracks=(track,)))


def test_0_2_9_opens_what_does_not_use_the_additions_and_refuses_the_rest() -> None:
    # 0.2.9 は作品を 10 まで・プリセットを 3 まで・エイリアスのクリップを 10 まで読み、越える版は
    # 「新しい形式」で断る（v0.2.9 の serialize・presets・aliases の読み込み） 0.2.10 の物を使わ
    # ない物は 0.2.9 で開け、使う物は断られる版で書く 通常の保存の控えや自動の退避まで一律に
    # 上げると、0.2.10 を試して戻る人の作品が前の版で開けない（PR #643 の承認時の講評）
    reads = _OLD["reads"]
    plain = Effect(kind="glow", params={})
    aviutl = Effect(kind="glow", params={"manner": "aviutl_glow"})

    assert project_to_dict(_project(_clip(plain)))["version"] == FORMAT_VERSION
    assert FORMAT_VERSION <= reads["project"] < AVIUTL2_FORMAT_VERSION
    assert project_to_dict(_project(_clip(aviutl)))["version"] == AVIUTL2_FORMAT_VERSION

    assert Preset(name="標準", effects=(plain,)).to_dict()["version"] <= reads["preset"]
    assert Preset(name="互換", effects=(aviutl,)).to_dict()["version"] == PRESET_VERSION
    assert reads["preset"] < PRESET_VERSION

    assert Alias.of("標準", _clip(plain)).to_dict()["clip_version"] <= reads["alias_clip"]
    assert Alias.of("互換", _clip(aviutl)).to_dict()["clip_version"] > reads["alias_clip"]
    assert Alias.of("標準", _clip(plain)).to_dict()["version"] <= reads["alias"]


def test_only_a_clip_left_out_of_the_groups_needs_the_new_version() -> None:
    # 0.2.9 は印を捨てて、外したはずの物をグループ制御で動かす 逆に、使わない作品まで上げると
    # 0.2.9 で開けなくなる
    clip = _clip(Effect(kind="glow", params={}))
    off = replace(clip, group_target=False)
    assert "group_target" not in json.dumps(project_to_dict(_project(clip)))
    assert project_to_dict(_project(clip))["version"] == FORMAT_VERSION
    assert project_to_dict(_project(off))["version"] == AVIUTL2_FORMAT_VERSION
    assert Alias.of("外した", off).to_dict()["clip_version"] > _OLD["reads"]["alias_clip"]
    # 効果の中身に同じ名前の欄があっても、クリップの印とは取り違えない
    named = _clip(Effect(kind="glow", params={"group_target": False}))
    assert project_to_dict(_project(named))["version"] == FORMAT_VERSION
