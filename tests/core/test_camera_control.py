"""カメラ制御がどのトラックを撮るか（#592 AviUtl2 のカメラ制御）

受け持つ範囲はグループ制御と同じく、置いたトラックより手前の対象レイヤー数ぶん（0 なら手前の
すべて 空のトラックも数える） 違うのは、手前にもう 1 つカメラ制御があると、そこから先は
そちらが受け持つ所 どれも AviUtl2 v2.1.6a に描かせた絵で確かめた（probe1・probe2）
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from sashimono.core.commands import (
    AddClip,
    AddScene,
    AddTrack,
    InScene,
    insert_generated,
    new_scene,
)
from sashimono.core.io import serialize
from sashimono.core.io.aliases import Alias
from sashimono.core.io.serialize import (
    AVIUTL2_FORMAT_VERSION,
    FORMAT_VERSION,
    PRE_UPGRADE_SUFFIX,
    keep_pre_upgrade_copy,
    load_project,
    project_from_dict,
    project_to_dict,
    project_version,
    save_project,
)
from sashimono.core.model import (
    CAMERA_KIND,
    CAMERA_LAYERS,
    AnimatedValue,
    Clip,
    GeneratedSource,
    Interpolation,
    Keyframe,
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
    # 10 までの本体はカメラを知らず、受け持つ物を平らに並べて描く 同じ 10 で書くと黙って
    # 開いて違う絵を書き出せてしまう カメラを持つ作品だけ 12 で書き、前の本体は断る
    # カメラの無い作品は 10 のまま（前の本体でも開ける） シーンの中のカメラも数える
    base = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
    plain = base.with_timeline(replace(base.timeline, tracks=_layers(_text())))
    assert project_to_dict(plain)["version"] == FORMAT_VERSION == 10
    shot = base.with_timeline(replace(base.timeline, tracks=_layers(_camera(), _text())))
    assert project_to_dict(shot)["version"] == AVIUTL2_FORMAT_VERSION == 12
    scene = new_scene(base, "中")
    nested = AddScene(scene).apply(base)
    track = Track(TrackKind.MIXED, "S1")
    nested = InScene(scene.id, AddTrack(track)).apply(nested)
    nested = InScene(scene.id, AddClip(track.id, _camera())).apply(nested)
    assert project_to_dict(nested)["version"] == AVIUTL2_FORMAT_VERSION
    assert project_from_dict(project_to_dict(shot)).timeline.tracks[0].clips[0].is_camera
    alias = Alias.of("カメラ", _camera()).to_dict()
    assert alias["clip_version"] == AVIUTL2_FORMAT_VERSION
    assert Alias.from_dict(alias).clip.is_camera


def test_the_default_camera_looks_like_the_flat_picture() -> None:
    # 既定のカメラは、カメラ制御を置く前の平らな遠近（距離 1024）と同じ所から見る
    # 置いただけで絵が変わると、何を変えたのか分からない
    params = CAMERA.create().params
    # 数の欄は動かせる値で持つ 違う形で作ると、カメラの距離をキーフレームで動かせない
    depth, fov = params["pos_z"], params["fov"]
    assert isinstance(depth, AnimatedValue) and isinstance(fov, AnimatedValue)
    assert depth.at(0) == -1024.0
    assert fov.at(0) == 0.0
    assert params["manner"] == "native"


def test_the_transform_gains_depth_with_old_defaults() -> None:
    # 変形に足した奥行きの欄は、既定で今までの絵と同じになる 古いプロジェクトはそのまま開く
    transform = registry.get("transform")
    assert transform is not None
    created = transform.create()
    depth, anchor = created.params["pos_z"], created.params["anchor_z"]
    assert isinstance(depth, AnimatedValue) and isinstance(anchor, AnimatedValue)
    assert depth.at(0) == 0.0
    assert anchor.at(0) == 0.0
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


def test_a_new_camera_track_keeps_the_solo_of_every_picture_track() -> None:
    # 混合のレイヤーをソロにした後で分ける方式へ切り替えた作品 映像トラックの中だけでソロを
    # 見ると、足したカメラにソロが付かず、映る物から外れて動かしても絵が変わらない
    project = Project.create(ProjectSettings(layer_mode=LayerMode.SEPARATED))
    layer = Track(TrackKind.MIXED, "L1", solo=True)
    project = AddTrack(layer).apply(project)
    project = AddClip(layer.id, _text()).apply(project)
    commands = insert_generated(project, CAMERA.create(), at_frame=0)
    for command in commands:
        project = command.apply(project)
    added = next(c for c in commands if isinstance(c, AddClip))
    assert added.track_id in {t.id for t in project.timeline.active_picture_tracks()}
    # 音だけのソロは絵の役割に入らない 付けると、ほかの映像がすべて消える
    sound = Project.create(ProjectSettings(layer_mode=LayerMode.SEPARATED))
    picture = Track(TrackKind.VIDEO, "V1")
    sound = AddTrack(picture).apply(sound)
    sound = AddClip(picture.id, _text()).apply(sound)
    sound = AddTrack(Track(TrackKind.AUDIO, "A1", solo=True)).apply(sound)
    commands = insert_generated(sound, CAMERA.create(), at_frame=0)
    added_track = next(c for c in commands if isinstance(c, AddTrack))
    assert not added_track.track.solo


def _transformed(**values: float | str | bool | AnimatedValue) -> Clip:
    transform = registry.require("transform").create()
    for name, value in values.items():
        transform = transform.with_param(
            name, AnimatedValue(value) if isinstance(value, float) else value
        )
    return replace(_text(), effects=(transform,))


def _version_of(clip: Clip) -> int:
    base = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
    project = base.with_timeline(replace(base.timeline, tracks=_layers(clip)))
    version = project_to_dict(project)["version"]
    assert version == project_version(project)
    return int(version)


def test_depth_without_a_camera_is_written_with_the_next_version() -> None:
    # 11 を読む前の本体は変形の奥行きを知らず、奥へ置いた絵を画面の面に描く カメラが無くても
    # 既定の外の奥行きを使う作品は 12 で書き、前の本体では「更新してください」で止める
    assert _version_of(_text()) == FORMAT_VERSION
    assert _version_of(_transformed()) == FORMAT_VERSION
    assert _version_of(_transformed(pos_z=300.0)) == AVIUTL2_FORMAT_VERSION
    assert _version_of(_transformed(anchor_z=-50.0)) == AVIUTL2_FORMAT_VERSION
    moving = AnimatedValue(0.0, (Keyframe(0, 0.0), Keyframe(30, 200.0)))
    assert _version_of(_transformed(pos_z=moving)) == AVIUTL2_FORMAT_VERSION
    # 傾ける順は X 軸と Y 軸の両方で傾けるときだけ絵を変える AviUtl2 から読んだ物はどれも
    # aviutl を持つので、傾けない物まで 12 にすると、前の本体で同じ絵になる作品も開けない
    assert _version_of(_transformed(manner="aviutl")) == FORMAT_VERSION
    assert _version_of(_transformed(manner="aviutl", rotation_x=30.0)) == FORMAT_VERSION
    tilted = _transformed(manner="aviutl", rotation_x=30.0, rotation_y=40.0)
    assert _version_of(tilted) == AVIUTL2_FORMAT_VERSION
    assert _version_of(_transformed(rotation_x=30.0, rotation_y=40.0)) == FORMAT_VERSION
    # エイリアスのクリップも同じ決まり
    assert Alias.of("奥", _transformed(pos_z=300.0)).to_dict()["clip_version"] == 12


def test_a_depth_written_as_true_counts_as_one() -> None:
    # 手で書いた作品の pos_z: true は描く側が Z = 1 と読む 版の判定が真偽を外すと 11 で書き、
    # 11 までの本体で奥行きの無い絵になる（#650 の CodeRabbit） false は 0 なので 11 のまま
    assert _version_of(_transformed(pos_z=True)) == AVIUTL2_FORMAT_VERSION
    assert _version_of(_transformed(anchor_z=True)) == AVIUTL2_FORMAT_VERSION
    assert _version_of(_transformed(pos_z=False)) == FORMAT_VERSION
    # 傾きの真偽も同じ 描く側は rotation_x: true を 1 度と読み、Y のキーと同時に傾く
    y_key = AnimatedValue(0.0, (Keyframe(0, 40.0),))
    for x, y in ((True, y_key), (y_key, True)):
        tilted = _transformed(manner="aviutl", rotation_x=x, rotation_y=y)
        assert _version_of(tilted) == AVIUTL2_FORMAT_VERSION


def test_tilting_one_axis_at_a_time_stays_with_eleven() -> None:
    # 傾ける順が絵を変えるのは X と Y で同時に傾ける時だけ X で傾けて戻してから Y で傾ける
    # 動き（瞬間移動）はどの時刻も 1 軸なので 11 のまま 両方の欄がどこかで 0 でないだけで
    # 数えると、前の本体で同じ絵になる作品まで開けなくなる
    hold = Interpolation.HOLD
    x_first = AnimatedValue(0.0, (Keyframe(0, 30.0, hold), Keyframe(30, 0.0, hold)))
    y_after = AnimatedValue(0.0, (Keyframe(0, 0.0, hold), Keyframe(30, 40.0, hold)))
    taking_turns = _transformed(manner="aviutl", rotation_x=x_first, rotation_y=y_after)
    assert _version_of(taking_turns) == FORMAT_VERSION
    # 直線で動くと、0 から 30 の間は X が戻りきる前に Y が傾き始めるので両方で傾く
    x_line = AnimatedValue(0.0, (Keyframe(0, 30.0), Keyframe(30, 0.0)))
    y_line = AnimatedValue(0.0, (Keyframe(0, 0.0), Keyframe(30, 40.0)))
    crossing = _transformed(manner="aviutl", rotation_x=x_line, rotation_y=y_line)
    assert _version_of(crossing) == AVIUTL2_FORMAT_VERSION
    # 片方が止まった値でも、もう片方が 0 でない時があれば同時に傾く
    steady = _transformed(manner="aviutl", rotation_x=10.0, rotation_y=y_after)
    assert _version_of(steady) == AVIUTL2_FORMAT_VERSION
    # 区切りの点の上だけで両方 0 でない時も数える
    late = AnimatedValue(0.0, (Keyframe(0, 0.0, hold), Keyframe(30, 30.0, hold)))
    assert _version_of(_transformed(manner="aviutl", rotation_x=late, rotation_y=y_after)) == (
        AVIUTL2_FORMAT_VERSION
    )


def test_the_tilt_check_does_not_search_every_key_again(monkeypatch: pytest.MonkeyPatch) -> None:
    # 保存と自動退避のたびに見る 区切りごとに値を先頭から引くと、X が前半だけ Y が後半だけ
    # 傾く多くのキーを持つ作品で 2 乗の時間になる 区切りを前から 1 度なめ、引くのは挟む 2 つ
    # だけにする 結果は前と同じ（瞬間移動で持ち替える物は 11）
    hold = Interpolation.HOLD
    count = 400
    x_keys = tuple(Keyframe(i, 30.0 if i < count else 0.0, hold) for i in range(2 * count))
    y_keys = tuple(Keyframe(i, 0.0 if i < count else 40.0, hold) for i in range(2 * count))
    looked: list[int] = []
    real_at = AnimatedValue.at

    def counting(self: AnimatedValue, frame: float) -> float:
        looked.append(len(self.keyframes))
        return real_at(self, frame)

    monkeypatch.setattr(AnimatedValue, "at", counting)
    taking_turns = _transformed(
        manner="aviutl",
        rotation_x=AnimatedValue(0.0, x_keys),
        rotation_y=AnimatedValue(0.0, y_keys),
    )
    assert _version_of(taking_turns) == FORMAT_VERSION
    assert max(looked, default=0) <= 2


def _blurred(depth: float | AnimatedValue) -> Clip:
    """深度ぼけを付けたカメラ制御"""
    camera = _camera()
    assert camera.source is not None
    value = depth if isinstance(depth, AnimatedValue) else AnimatedValue(depth)
    params = {**camera.source.params, "depth_blur": value}
    return replace(camera, source=replace(camera.source, params=params))


def test_depth_blur_is_counted_in_twelve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 版 11 の作品に深度ぼけを付けたカメラ制御を足して上書きすると 12 になり、前の版用の写しを
    # 取る 深度ぼけはカメラ制御の種類とは別にも 12 の段（NEWER_VALUES）で数える 12 はまだ
    # 公開版が書いていないので、深度ぼけを知らない開発版の 12 とは分けない（#653 の CodeRabbit）
    base = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
    plain = base.with_timeline(replace(base.timeline, tracks=_layers(_text())))
    path = tmp_path / "作品.sme"
    save_project(plain, path)
    blurred = base.with_timeline(replace(base.timeline, tracks=_layers(_blurred(40.0), _text())))
    assert project_version(blurred) == AVIUTL2_FORMAT_VERSION == 12
    copy = keep_pre_upgrade_copy(path, writing=project_version(blurred))
    assert copy == path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    assert copy.read_bytes() == path.read_bytes()
    # カメラ制御の種類を数えなくても、深度ぼけだけで 12 にする 0 なら 11 のまま キーで動かす
    # 深度ぼけ（キーのどれかが 0 でない）も 12 カメラ制御は種類だけでも 12 なので、深度ぼけの
    # 数え方は種類を表から外して見る
    monkeypatch.setattr(serialize, "NEWER_KINDS", serialize.NEWER_KINDS - {CAMERA_KIND})

    def version(camera: Clip) -> int:
        return project_version(base.with_timeline(replace(base.timeline, tracks=_layers(camera))))

    assert version(_blurred(0.0)) == FORMAT_VERSION
    assert version(_blurred(40.0)) == AVIUTL2_FORMAT_VERSION
    moving = AnimatedValue(0.0, (Keyframe(0, 0.0), Keyframe(10, 30.0)))
    assert version(_blurred(moving)) == AVIUTL2_FORMAT_VERSION
    resting = AnimatedValue(5.0, (Keyframe(0, 0.0), Keyframe(10, 0.0)))
    assert version(_blurred(resting)) == FORMAT_VERSION


def test_raising_eleven_to_twelve_keeps_a_copy_for_the_older_version(tmp_path: Path) -> None:
    # 11 の作品にカメラを足して上書きすると 12 になる 写しを 11 未満の時だけ取ると、11 を読む版で
    # 開ける最後の中身が残らない 11 のまま上書きするときは取らない
    base = Project.create(ProjectSettings(layer_mode=LayerMode.MIXED))
    plain = base.with_timeline(replace(base.timeline, tracks=_layers(_text())))
    path = tmp_path / "作品.sme"
    save_project(plain, path)
    shot = base.with_timeline(replace(base.timeline, tracks=_layers(_camera(), _text())))
    assert keep_pre_upgrade_copy(path, writing=project_version(plain)) is None
    copy = keep_pre_upgrade_copy(path, writing=project_version(shot))
    assert copy == path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    assert copy.read_bytes() == path.read_bytes()
