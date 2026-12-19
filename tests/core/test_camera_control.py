"""カメラ制御がどのトラックを撮るか（#592 AviUtl2 のカメラ制御）

受け持つ範囲はグループ制御と同じく、置いたトラックより手前の対象レイヤー数ぶん（0 なら手前の
すべて 空のトラックも数える） 違うのは、手前にもう 1 つカメラ制御があると、そこから先は
そちらが受け持つ所 どれも AviUtl2 v2.1.6a に描かせた絵で確かめた（probe1・probe2）
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from sashimono.core.io.serialize import load_project, save_project
from sashimono.core.model import (
    CAMERA_KIND,
    CAMERA_LAYERS,
    Clip,
    GeneratedSource,
    LayerMode,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
    camera_layers,
    camera_reaches,
    controlling_camera,
)
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA, TEXT


def _camera(start: int = 0, duration: int = 60, layers: int = 0) -> Clip:
    return Clip(
        timeline_start=start,
        duration=duration,
        source=GeneratedSource(kind=CAMERA_KIND, params={CAMERA_LAYERS: layers}),
    )


def _text(start: int = 0, duration: int = 60) -> Clip:
    return Clip(timeline_start=start, duration=duration, source=TEXT.create())


def _layers(*clips: Clip | None) -> tuple[Track, ...]:
    return tuple(
        Track(TrackKind.MIXED, f"レイヤー {n + 1}", (clip,) if clip is not None else ())
        for n, clip in enumerate(clips)
    )


def _camera_of(tracks: tuple[Track, ...], index: int, frame: int = 0) -> str | None:
    found = controlling_camera(tracks, tracks[index].id, frame)
    return None if found is None else found[1].id


def test_zero_means_every_layer_in_front() -> None:
    # AviUtl2 の既定の対象レイヤー数は 0 手前の全部を撮る
    camera = CAMERA.create()
    assert camera_layers(Clip(timeline_start=0, duration=1, source=camera)) == 0
    tracks = _layers(c := _camera(), _text(), _text(), _text())
    assert [_camera_of(tracks, n) for n in (1, 2, 3)] == [c.id] * 3
    # 奥（並びの前）は撮らない 撮ると、背景までカメラと一緒に回る
    assert _camera_of(tracks, 0) is None


def test_empty_layers_count_too() -> None:
    # AviUtl2 で対象 2 の間に空のレイヤーを挟むと、その先の物は撮られなかった（probe2 d00）
    tracks = _layers(c := _camera(layers=2), None, _text(), _text())
    assert _camera_of(tracks, 2) == c.id
    assert _camera_of(tracks, 3) is None


def test_a_nearer_camera_takes_over() -> None:
    # カメラ制御を 2 つ重ねると、奥のカメラの物は手前のカメラの絵に入らない（probe1 c50）
    tracks = _layers(far := _camera(), _text(), near := _camera(), _text())
    assert _camera_of(tracks, 1) == far.id
    assert _camera_of(tracks, 3) == near.id
    assert camera_reaches(tracks, tracks[2].id, 0, tracks[3].id)
    assert not camera_reaches(tracks, tracks[0].id, 0, tracks[3].id)


def test_a_nearer_camera_that_does_not_reach_blocks_the_far_one() -> None:
    # 手前のカメラの範囲の外でも、奥のカメラまでは届かない（平らに描く）
    tracks = _layers(_camera(), _camera(layers=1), _text(), _text())
    assert _camera_of(tracks, 2) == tracks[1].clips[0].id
    assert _camera_of(tracks, 3) is None


def test_only_while_the_camera_is_there() -> None:
    # 時間が重ならない所まで撮ると、カメラの後ろに置いた物までカメラから見た絵になる
    tracks = _layers(_camera(start=0, duration=30), _text(start=0, duration=90))
    assert _camera_of(tracks, 1, 29) is not None
    assert _camera_of(tracks, 1, 30) is None


def test_a_disabled_camera_does_nothing() -> None:
    # 見比べようとカメラを無効にしたのに、カメラから見た絵のままだと外した絵が見られない
    tracks = _layers(replace(_camera(), enabled=False), _text())
    assert _camera_of(tracks, 1) is None


def test_it_controls_others_like_a_group() -> None:
    # 制御として扱わないと、枠や合成モードなど自分の絵を前提にする欄がカメラ制御に並ぶ
    clip = _camera()
    assert clip.is_camera and clip.controls_others and not clip.is_group


def test_it_survives_saving(tmp_path: Path) -> None:
    # 保存に残らないと、開き直すとカメラ制御がただの空の物になる
    camera = Clip(timeline_start=0, duration=60, source=CAMERA.create())
    assert camera.source is not None
    camera = replace(camera, source=camera.source.with_param(CAMERA_LAYERS, 3))
    base = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
    project = base.with_timeline(replace(base.timeline, tracks=_layers(camera, _text())))
    path = tmp_path / "カメラ.sme"
    save_project(project, path)
    loaded = load_project(path).timeline.tracks[0].clips[0]
    assert loaded.is_camera
    assert camera_layers(loaded) == 3
    assert loaded.source == camera.source


def test_the_default_camera_looks_like_the_flat_picture() -> None:
    # 既定のカメラは、カメラ制御を置く前の平らな遠近（距離 1024）と同じ所から見る
    # 置いただけで絵が変わると、何を変えたのか分からない
    params = CAMERA.create().params
    assert params["pos_z"].at(0) == -1024.0  # type: ignore[union-attr]
    assert params["fov"].at(0) == 0.0  # type: ignore[union-attr]
    assert params["same_depth"] == "later"


def test_the_transform_gains_depth_with_old_defaults() -> None:
    # 変形に足した奥行きの欄は、既定で今までの絵と同じになる 古いプロジェクトはそのまま開く
    transform = registry.get("transform")
    assert transform is not None
    created = transform.create()
    assert created.params["pos_z"].at(0) == 0.0  # type: ignore[union-attr]
    assert created.params["anchor_z"].at(0) == 0.0  # type: ignore[union-attr]
    assert created.params["tilt_order"] == "xy"
