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
    FORMAT_VERSION,
    NEWER_KINDS,
    NEWER_PARAM_NEEDS,
    NEWER_PARAMS,
    NEWEST_FORMAT_VERSION,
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
        return number + 1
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
    assert FORMAT_VERSION <= reads["project"] < NEWEST_FORMAT_VERSION
    assert project_to_dict(_project(_clip(aviutl)))["version"] == NEWEST_FORMAT_VERSION

    assert Preset(name="標準", effects=(plain,)).to_dict()["version"] <= reads["preset"]
    assert Preset(name="互換", effects=(aviutl,)).to_dict()["version"] == PRESET_VERSION
    assert reads["preset"] < PRESET_VERSION

    assert Alias.of("標準", _clip(plain)).to_dict()["clip_version"] <= reads["alias_clip"]
    assert Alias.of("互換", _clip(aviutl)).to_dict()["clip_version"] > reads["alias_clip"]
    assert Alias.of("標準", _clip(plain)).to_dict()["version"] <= reads["alias"]
