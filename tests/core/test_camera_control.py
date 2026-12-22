"""カメラ制御がどのトラックを撮るか（#592 AviUtl2 のカメラ制御）

受け持つ範囲はグループ制御と同じく、置いたトラックより手前の対象レイヤー数ぶん（0 なら手前の
すべて 空のトラックも数える） 違うのは、手前にもう 1 つカメラ制御があると、そこから先は
そちらが受け持つ所 どれも AviUtl2 v2.1.6a に描かせた絵で確かめた（probe1・probe2）
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from sashimono.core.commands import (
    AddClip,
    AddScene,
    AddTrack,
    InScene,
    insert_generated,
    new_scene,
)
from sashimono.core.io.aliases import Alias
from sashimono.core.io.serialize import (
    CAMERA_FORMAT_VERSION,
    FORMAT_VERSION,
    load_project,
    project_from_dict,
    project_to_dict,
    save_project,
)
from sashimono.core.model import (
    CAMERA_KIND,
    CAMERA_LAYERS,
    Clip,
    GeneratedSource,
    LayerMode,
    Project,
    ProjectSettings,
    Track,
    TrackId,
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


def test_a_project_with_a_camera_is_written_with_the_next_version() -> None:
    # 11 を読む前の本体はカメラを知らず、受け持つ物を平らに並べて描く 同じ 11 で書くと黙って
    # 開いて違う絵を書き出せてしまう カメラを持つ作品だけ 12 で書き、前の本体は断る
    # カメラの無い作品は 11 のまま（前の本体でも開ける） シーンの中のカメラも数える
    base = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
    plain = base.with_timeline(replace(base.timeline, tracks=_layers(_text())))
    assert project_to_dict(plain)["version"] == FORMAT_VERSION == 11
    shot = base.with_timeline(replace(base.timeline, tracks=_layers(_camera(), _text())))
    assert project_to_dict(shot)["version"] == CAMERA_FORMAT_VERSION == 12
    scene = new_scene(base, "中")
    nested = AddScene(scene).apply(base)
    track = Track(TrackKind.MIXED, "S1")
    nested = InScene(scene.id, AddTrack(track)).apply(nested)
    nested = InScene(scene.id, AddClip(track.id, _camera())).apply(nested)
    assert project_to_dict(nested)["version"] == CAMERA_FORMAT_VERSION
    assert project_from_dict(project_to_dict(shot)).timeline.tracks[0].clips[0].is_camera
    alias = Alias.of("カメラ", _camera()).to_dict()
    assert alias["clip_version"] == CAMERA_FORMAT_VERSION
    assert Alias.from_dict(alias).clip.is_camera


def test_the_default_camera_looks_like_the_flat_picture() -> None:
    # 既定のカメラは、カメラ制御を置く前の平らな遠近（距離 1024）と同じ所から見る
    # 置いただけで絵が変わると、何を変えたのか分からない
    params = CAMERA.create().params
    assert params["pos_z"].at(0) == -1024.0  # type: ignore[union-attr]
    assert params["fov"].at(0) == 0.0  # type: ignore[union-attr]
    assert params["manner"] == "native"


def test_the_transform_gains_depth_with_old_defaults() -> None:
    # 変形に足した奥行きの欄は、既定で今までの絵と同じになる 古いプロジェクトはそのまま開く
    transform = registry.get("transform")
    assert transform is not None
    created = transform.create()
    assert created.params["pos_z"].at(0) == 0.0  # type: ignore[union-attr]
    assert created.params["anchor_z"].at(0) == 0.0  # type: ignore[union-attr]
    assert created.params["manner"] == "native"


def test_a_hidden_camera_is_not_chosen() -> None:
    # 奥から「動かしたカメラ A」「ミュートしたカメラ B」「文字 C」 B を選ぶと、A も C を撮らず
    # C が平らなまま出る 本数は B も数える（対象 2 の A は C まで届く）
    tracks = _layers(a := _camera(layers=2), _camera(), _text())
    shown = {tracks[0].id, tracks[2].id}
    found = controlling_camera(tracks, tracks[2].id, 0, drawn=shown)
    assert found is not None and found[1].id == a.id
    assert camera_reaches(tracks, tracks[0].id, 0, tracks[2].id, drawn=shown)
    # 本数は描かないカメラも数える 対象 1 の A は 2 つ先の C へ届かない
    short = _layers(_camera(layers=1), _camera(), _text())
    assert controlling_camera(short, short[2].id, 0, drawn={short[0].id, short[2].id}) is None


def _placed(project: Project, source: GeneratedSource, track_id: TrackId | None = None) -> int:
    """置いたトラックの並びの位置（奥が 0）"""
    commands = insert_generated(project, source, at_frame=0, track_id=track_id)
    for command in commands:
        project = command.apply(project)
    added = next(c for c in commands if isinstance(c, AddClip))
    return next(
        index for index, track in enumerate(project.timeline.tracks) if track.id == added.track_id
    )


def _with_text_on(mode: str, *layers: bool) -> Project:
    project = Project.create(ProjectSettings(layer_mode=mode))
    kind = TrackKind.MIXED if mode == LayerMode.MIXED else TrackKind.VIDEO
    for number, filled in enumerate(layers):
        track = Track(kind, f"T{number + 1}")
        project = AddTrack(track).apply(project)
        if filled:
            project = AddClip(track.id, _text()).apply(project)
    return project


def test_a_camera_goes_behind_the_pictures_it_shoots() -> None:
    # 絵より手前に入れたカメラは下の絵を撮らない（手前の物しか撮らない） 空いた奥へ置く
    for mode in (LayerMode.MIXED, LayerMode.SEPARATED):
        project = _with_text_on(mode, False, True, False)
        assert _placed(project, CAMERA.create()) == 0
        # 奥に空きが無ければ一番奥へ足す
        full = _with_text_on(mode, True, False)
        assert _placed(full, CAMERA.create()) == 0
        assert len(full.timeline.tracks) == 2


def test_text_still_goes_in_front_and_a_chosen_track_is_kept() -> None:
    # 置き方を変えたのはカメラ制御だけ テキストは今までどおり絵より手前 選んだ所はそのまま
    project = _with_text_on(LayerMode.MIXED, False, True, False)
    assert _placed(project, TEXT.create()) == 2
    chosen = project.timeline.tracks[2].id
    assert _placed(project, CAMERA.create(), chosen) == 2
