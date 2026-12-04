"""AI に見せる編集操作

ここが AI からの唯一の入口なので、読み取りが正しい形を返すことと、変更が
ちゃんと履歴に載ることを押さえる 失敗したときの文面も見る AI はエラーの
文面だけを頼りに次の手を決めるため
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from sashimono.ai.host import ToolError
from sashimono.ai.operations import OPERATIONS, ImageResult, find_operation
from sashimono.core.model import AnimatedValue, ClipId, MediaItem, Project
from tests.ai.conftest import FakeHost


def run(host: FakeHost, tool: str, /, **arguments: Any) -> Any:
    """ツールを 1 つ呼ぶ

    引数は位置専用にしてある ツールの引数に ``name`` があるので、普通に書くと
    この関数の引数と衝突する
    """
    operation = find_operation(tool)
    assert operation is not None, f"そんなツールは無い: {tool}"
    return operation(host, arguments)


def _clip_id(project: Project) -> ClipId:
    return project.timeline.tracks[0].clips[0].id


class TestCatalogue:
    def test_every_operation_has_a_schema_and_description(self) -> None:
        # 説明や引数の形が欠けたツールは、AI が使い方を知れず、
        # 頼んでも使われないか引数を外して失敗する
        for operation in OPERATIONS:
            assert operation.description.strip()
            assert operation.schema["type"] == "object"
            assert "properties" in operation.schema

    def test_names_are_unique(self) -> None:
        # 名前が重なると片方のツールへ AI から届かなくなり、頼んだのと別の操作が走る
        names = [operation.name for operation in OPERATIONS]
        assert len(set(names)) == len(names)

    def test_read_and_write_are_separated(self) -> None:
        # この区別が確認ダイアログの要否を決める 読み取りに writes が付くと、
        # 一覧を見るだけで許可を求められることになる
        assert find_operation("list_clips") is not None
        assert find_operation("list_clips").writes is False  # type: ignore[union-attr]
        assert find_operation("split_clip").writes is True  # type: ignore[union-attr]


class TestReading:
    def test_get_project(self, host: FakeHost) -> None:
        # 解像度や長さを取り違えると、AI がテロップを画面の外へ置いたり、
        # 尺の外を指したりする
        result = run(host, "get_project")
        assert result["resolution"] == "1920x1080"
        assert result["fps"] == 30.0
        assert result["duration_frames"] == 300

    def test_list_media_exposes_ids(self, host: FakeHost) -> None:
        # 字幕の数や音の有無が見えないと、AI は起こし済みの素材を起こし直したり、
        # 音の無い素材に無音カットを掛けようとしたりする
        rows = run(host, "list_media")["media"]
        assert len(rows) == 1
        assert rows[0]["subtitle_count"] == 3
        assert rows[0]["has_audio"] is True

    def test_list_clips_reports_positions(self, host: FakeHost) -> None:
        # 位置と長さがずれると、AI が「3 秒目で切って」を別の場所で切る
        rows = run(host, "list_clips")["clips"]
        assert rows[0]["start"] == 0
        assert rows[0]["duration"] == 300
        assert rows[0]["start_timecode"] == "00:00:00:00"

    def test_list_clips_can_filter_by_track(self, host: FakeHost) -> None:
        # 絞り込みが効かないと、別のトラックのクリップまで返り、AI がそれを触ってしまう
        assert run(host, "list_clips", track_id="そんなものは無い")["clips"] == []

    def test_get_subtitles_returns_timeline_positions(self, host: FakeHost) -> None:
        # 素材の中の時刻を返すと、カットした後の動画で AI が字幕と違う所を切る
        rows = run(host, "get_subtitles")["subtitles"]
        # 素材の 1 秒は 30 フレーム目 AI が見るのは編集後の位置
        assert [row["start"] for row in rows] == [30, 120, 210]
        assert rows[0]["text"] == "今日は"

    def test_list_effects_includes_ranges(self, host: FakeHost) -> None:
        # パラメータまでは kind を渡したときだけ（全部並べると返事が長すぎる）
        rows = run(host, "list_effects", kind="blur")["effects"]
        blur = next(row for row in rows if row["kind"] == "blur")
        radius = next(p for p in blur["parameters"] if p["name"] == "radius")
        assert radius["type"] == "number"
        assert radius["max"] > radius["min"]

    def test_get_history_is_empty_at_first(self, host: FakeHost) -> None:
        # 開いたばかりで戻せると答えると、AI が「戻します」と言ったのに何も戻らない
        assert run(host, "get_history")["can_undo"] is False


class TestPreviewFrame:
    def test_playback_stops_before_drawing(self, host: FakeHost) -> None:
        # 再生しながら別のフレームを描くと GL の資源を取り合う
        result = run(host, "preview_frame", frame=60)
        assert host.stopped == 1
        assert isinstance(result, ImageResult)
        assert result.png.startswith(b"\x89PNG")

    def test_it_defaults_to_the_playhead(self, host: FakeHost) -> None:
        # 再生位置を使わないと、「今の画面を見て」と頼んでも AI は別のフレームを見て答える
        host.frame = 90
        run(host, "preview_frame")
        assert host.rendered[-1][0] == 90

    def test_the_frame_is_clamped_to_the_timeline(self, host: FakeHost) -> None:
        # 尺の外を描かせると何も映らない絵か失敗が返り、AI が動画の終わりの画面を確かめられない
        run(host, "preview_frame", frame=99999)
        assert host.rendered[-1][0] == 299

    def test_the_width_is_clamped(self, host: FakeHost) -> None:
        # 大きな幅をそのまま描くと、1 枚の絵で使う量がかさみ、返事も遅くなる
        run(host, "preview_frame", width=99999)
        assert host.rendered[-1][1] == 1280

    def test_the_caption_carries_the_timecode(self, host: FakeHost) -> None:
        # 絵だけを返すと AI はどの時刻の画面か分からず、場面の時刻を言い間違える
        result = run(host, "preview_frame", frame=30)
        assert isinstance(result, ImageResult)
        assert "00:00:01:00" in result.caption


class TestEditing:
    def test_split_uses_the_playhead_and_the_selection(self, host: FakeHost) -> None:
        # 画面で選んで再生位置を合わせただけの「ここで切って」が、ID を聞き返されて通らなくなる
        host.select_clip(_clip_id(host.document.project))
        host.frame = 100
        run(host, "split_clip")
        assert len(host.document.project.timeline.tracks[0].clips) == 2

    def test_editing_lands_in_the_history(self, host: FakeHost) -> None:
        # AI の編集が履歴に載らないと、Ctrl+Z で AI のやったことを戻せない
        run(host, "split_clip", clip_id=str(_clip_id(host.document.project)), frame=100)
        assert host.document.can_undo is True

    def test_a_failed_edit_explains_itself(self, host: FakeHost) -> None:
        # 分割位置が外れていると文面に出ないと、AI は同じ位置で何度も切ろうとする
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="分割位置"):
            run(host, "split_clip", clip_id=clip, frame=9999)

    def test_an_unknown_clip_points_at_the_listing_tool(self, host: FakeHost) -> None:
        # list_clips へ導かないと、AI は推測した ID のまま同じ失敗を繰り返す
        with pytest.raises(ToolError, match="list_clips"):
            run(host, "split_clip", clip_id="ないよ", frame=10)

    def test_without_a_selection_it_asks_for_an_id(self, host: FakeHost) -> None:
        # 選択が無いときに clip_id を求めないと、AI は何が足りないのか分からず、
        # 同じ呼び出しを繰り返す
        with pytest.raises(ToolError, match="clip_id"):
            run(host, "split_clip")

    def test_delete_with_ripple(self, host: FakeHost) -> None:
        # 詰めずに消すと、「消して詰めて」と頼んでも消した所に何も映らない間が残る
        clip = str(_clip_id(host.document.project))
        run(host, "delete_clip", clip_id=clip, ripple=True)
        assert host.document.project.duration == 0

    def test_trim_needs_a_direction(self, host: FakeHost) -> None:
        # どちらの端も指さない呼び出しを黙って通すと、AI は「詰めました」と言うのに長さが変わらない
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="head_delta"):
            run(host, "trim_clip", clip_id=clip)

    def test_speed_is_kept_exact(self, host: FakeHost) -> None:
        # 小数のまま入れると分数として書けずに保存の所で落ち、AI に半速を頼んだ後に保存できない
        clip = str(_clip_id(host.document.project))
        run(host, "set_clip_property", clip_id=clip, name="speed", value=0.5)
        assert host.document.project.timeline.tracks[0].clips[0].speed == Fraction(1, 2)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("1.5", Fraction(3, 2)), (2, Fraction(2)), (0.5, Fraction(1, 2)), (None, None)],
    )
    def test_the_hold_is_kept_as_a_fraction(
        self, host: FakeHost, value: object, expected: Fraction | None
    ) -> None:
        # 直さずに渡すと、整数や小数は保存の所で落ち、文字列はクリップを作る所で落ちる
        clip = str(_clip_id(host.document.project))
        run(host, "set_clip_property", clip_id=clip, name="hold_at", value=value)
        held = host.document.project.timeline.tracks[0].clips[0].hold_at
        assert held == expected
        assert held is None or isinstance(held, Fraction)

    @pytest.mark.parametrize("value", ["止める", -1, True, [1]])
    def test_a_hold_that_is_not_a_time_is_refused(self, host: FakeHost, value: object) -> None:
        # 通すと、読めない値で落ちるか、true が 1 秒として入り、どこで止めたのか分からない
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="hold_at"):
            run(host, "set_clip_property", clip_id=clip, name="hold_at", value=value)
        assert host.document.project.timeline.tracks[0].clips[0].hold_at is None

    def test_a_bad_start_position_names_itself(self, host: FakeHost) -> None:
        # 文面に hold_at と出すと、AI は source_in ではなく hold_at を直しに行く
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="source_in は 0 以上"):
            run(host, "set_clip_property", clip_id=clip, name="source_in", value=-1)

    def test_only_allowed_properties_can_change(self, host: FakeHost) -> None:
        # 長さや位置を検査無しで書き換えさせると、素材と合わないクリップができ、
        # 再生や書き出しで絵が途切れる
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="変えられるのは"):
            run(host, "set_clip_property", clip_id=clip, name="duration", value=10)


class TestEffects:
    def test_adding_an_effect_returns_its_id(self, host: FakeHost) -> None:
        # ID が返らないと、AI は足したばかりのエフェクトの強さやキーフレームを続けて変えられない
        clip = str(_clip_id(host.document.project))
        result = run(host, "add_effect", clip_id=clip, kind="blur", params={"radius": 12})
        assert result["kind"] == "blur"
        effects = host.document.project.timeline.tracks[0].clips[0].effects
        assert str(effects[0].id) == result["effect_id"]

    @pytest.mark.parametrize("color", [[1, 0, 0, 1], "#FF0000"])
    def test_an_effect_color_given_as_json_is_kept(self, host: FakeHost, color: object) -> None:
        # list_effects が書く [R, G, B, A] や 16 進をそのまま色の欄へ渡すと、黙って既定の白になり、
        # 赤を頼んだのに白で塗られる
        clip = str(_clip_id(host.document.project))
        run(host, "add_effect", clip_id=clip, kind="fill", params={"color": color})
        effect = host.document.project.timeline.tracks[0].clips[0].effects[0]
        assert effect.params["color"] == (1.0, 0.0, 0.0, 1.0)

    @pytest.mark.parametrize(
        "color",
        [
            ["赤", 0, 0],
            [1, 0],
            [1, 0, 0, 1, 0],
            [10**400, 0, 0],
            "#FF00GG",
            "赤",
            [float("nan"), 0, 0],
            ["NaN", 0, 0],
            [float("inf"), 0, 0],
            [0, float("-inf"), 0],
            True,
            1,
            None,
            {"r": 1},
        ],
    )
    def test_an_effect_color_that_cannot_be_read_is_refused(
        self, host: FakeHost, color: object
    ) -> None:
        # 読めない色（数でない・成分が足りない・多すぎる・float に直せない大きさ・16 進でない）を
        # 白で通すと、頼んだ色で積まれたと思い、渡し間違いに気付けない 大きすぎる整数で内部の
        # 誤りにすると、HTTP のジョブが直し方の無い失敗になる NaN は範囲の切り詰めをすり抜けて
        # エフェクトに残り、真偽値・数・null・オブジェクトは黙って既定の白になる
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="R, G, B"):
            run(host, "add_effect", clip_id=clip, kind="fill", params={"color": color})
        assert host.document.project.timeline.tracks[0].clips[0].effects == ()

    @pytest.mark.parametrize(
        ("kind", "params", "message"),
        [
            ("blur", {"radius": "大きく"}, "有限の数"),
            ("blur", {"radius": float("nan")}, "有限の数"),
            ("blur", {"radius": True}, "有限の数"),
            ("blur", {"radiuss": 12}, "項目はありません"),
            ("fill", {"keep_luma": "maybe"}, "true か false"),
            ("emboss", {"basis": "nothing"}, "どれか"),
            ("gradient", {"gradient": [0, 1, 0, 0]}, "位置, R, G, B, A"),
            ("gradient", {"gradient": [0, 1, 0, 0, 1, 1, 0, 0, 1, float("nan")]}, "位置"),
            ("mesh_deform", {"grid": [2, 2, 0, 0]}, "横の点数"),
            # 有限でも GPU の float32 で無限大になる点は、絵が崩れる
            ("mesh_deform", {"grid": [2, 2, 1e308, 0, 0, 0, 0, 0, 0, 0]}, "大きさ"),
        ],
    )
    def test_effect_params_that_would_fall_back_to_the_default_are_refused(
        self, host: FakeHost, kind: str, params: dict[str, Any], message: str
    ) -> None:
        # 欄の寄せ方は合わない値を黙って既定へ戻し、知らない項目名は捨てる そのまま「足しました」と
        # 返すと、呼んだ側は頼んだ値で積まれたと思い、渡し間違いに気付けない
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match=message):
            run(host, "add_effect", clip_id=clip, kind=kind, params=params)
        assert host.document.project.timeline.tracks[0].clips[0].effects == ()

    @pytest.mark.parametrize("params", [[], [1], 0, "", "radius=12", False])
    def test_effect_params_that_are_not_an_object_are_refused(
        self, host: FakeHost, params: object
    ) -> None:
        # 空の配列や 0 を「省いた」と読むと、既定のエフェクトが積まれて渡し間違いに気付けない
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="オブジェクト"):
            run(host, "add_effect", clip_id=clip, kind="blur", params=params)
        assert host.document.project.timeline.tracks[0].clips[0].effects == ()

    def test_effect_params_left_out_or_null_mean_the_defaults(self, host: FakeHost) -> None:
        # 省いたときと null は既定のまま積む（これまでどおり）
        clip = str(_clip_id(host.document.project))
        run(host, "add_effect", clip_id=clip, kind="blur")
        run(host, "add_effect", clip_id=clip, kind="blur", params=None)
        assert len(host.document.project.timeline.tracks[0].clips[0].effects) == 2

    def test_effect_params_from_json_reach_the_effect(self, host: FakeHost) -> None:
        # JSON の配列（グラデーション）や数の文字・0 と 1 のチェックを既定へ戻すと、AI や HTTP から
        # 頼んだ値が効かない
        clip = str(_clip_id(host.document.project))
        stops = [0, 1, 0, 0, 1, 1, 0, 0, 1, 1]
        run(host, "add_effect", clip_id=clip, kind="gradient", params={"gradient": stops})
        run(host, "add_effect", clip_id=clip, kind="blur", params={"radius": "12"})
        run(host, "add_effect", clip_id=clip, kind="fill", params={"keep_luma": 1})
        gradient, blur, fill = host.document.project.timeline.tracks[0].clips[0].effects
        assert gradient.params["gradient"] == tuple(float(number) for number in stops)
        radius = blur.params["radius"]
        assert isinstance(radius, AnimatedValue) and radius.static == 12.0
        assert fill.params["keep_luma"] is True

    def test_an_effect_color_with_three_parts_is_kept(self, host: FakeHost) -> None:
        # [R, G, B] を断ると、透明度を省いた素直な書き方が通らない
        clip = str(_clip_id(host.document.project))
        run(host, "add_effect", clip_id=clip, kind="fill", params={"color": [0, 1, 0]})
        effect = host.document.project.timeline.tracks[0].clips[0].effects[0]
        assert effect.params["color"] == (0.0, 1.0, 0.0, 1.0)

    def test_emboss_can_be_found_and_animated(self, host: FakeHost) -> None:
        # AI は日本語の名前から探して足す 見つからないと「浮き彫りにして」に応えられない
        # 光の方向は動かせる値なので、キーフレームで光を回せる
        found = run(host, "list_effects", contains="エンボス")["effects"]
        assert [row["kind"] for row in found] == ["emboss"]
        clip = str(_clip_id(host.document.project))
        added = run(
            host,
            "add_effect",
            clip_id=clip,
            kind="emboss",
            params={"basis": "rgb", "keep_color": True},
        )
        for frame, degrees in ((0, 0), (60, 180)):
            run(
                host,
                "add_keyframe",
                clip_id=clip,
                effect_id=added["effect_id"],
                name="angle",
                frame=frame,
                value=degrees,
            )
        effect = host.document.project.timeline.tracks[0].clips[0].effects[0]
        assert effect.kind == "emboss"
        assert effect.params["basis"] == "rgb"
        assert effect.params["keep_color"] is True
        angle = effect.params["angle"]
        assert isinstance(angle, AnimatedValue)
        assert angle.at(30) == pytest.approx(90)

    def test_an_unknown_effect_lists_the_real_ones(self, host: FakeHost) -> None:
        # 使える名前を返さないと、AI は思い付きの名前を試し続け、エフェクトがいつまでも掛からない
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="blur"):
            run(host, "add_effect", clip_id=clip, kind="いい感じにするやつ")

    def test_keyframes_can_be_placed_on_an_effect(self, host: FakeHost) -> None:
        # エフェクトにキーフレームを打てないと、「だんだんぼかして」が一定のぼかしになる
        clip = str(_clip_id(host.document.project))
        added = run(host, "add_effect", clip_id=clip, kind="blur")
        run(
            host,
            "add_keyframe",
            clip_id=clip,
            effect_id=added["effect_id"],
            name="radius",
            frame=0,
            value=0,
        )
        run(
            host,
            "add_keyframe",
            clip_id=clip,
            effect_id=added["effect_id"],
            name="radius",
            frame=60,
            value=30,
        )
        effect = host.document.project.timeline.tracks[0].clips[0].effects[0]
        radius = effect.params["radius"]
        assert len(radius.keyframes) == 2  # type: ignore[union-attr]

    def test_an_unknown_interpolation_lists_the_choices(self, host: FakeHost) -> None:
        # 選べる補間を返さないと、AI は「ぬるっと」のような言葉を送り続け、
        # キーフレームが打てない
        clip = str(_clip_id(host.document.project))
        with pytest.raises(ToolError, match="補間"):
            run(
                host,
                "add_keyframe",
                clip_id=clip,
                target="clip",
                name="opacity",
                frame=0,
                value=1,
                interpolation="ぬるっと",
            )


class TestText:
    def test_adding_text_places_a_clip(self, host: FakeHost) -> None:
        # テロップのクリップが置かれないと、AI の「入れました」に反して画面に文字が出ない
        run(host, "add_text", text="テロップ", at_frame=0, duration=60, size=72)
        placed = [
            clip
            for track in host.document.project.timeline.tracks
            for clip in track.clips
            if clip.source is not None
        ]
        assert len(placed) == 1
        assert placed[0].source is not None
        assert placed[0].source.params["text"] == "テロップ"

    def test_empty_text_is_refused(self, host: FakeHost) -> None:
        # 空白だけのテロップを通すと、見えないクリップがタイムラインに残り、どこにあるか分からない
        with pytest.raises(ToolError, match="text"):
            run(host, "add_text", text="   ")


def _text_clip(host: FakeHost) -> Any:
    return next(
        clip
        for track in host.document.project.timeline.tracks
        for clip in track.clips
        if clip.source is not None and clip.source.kind == "text"
    )


class TestStrokes:
    """縁取りの層（#272）と層のエフェクト（#273）も AI の道具から扱える"""

    def test_layers_can_be_added_listed_and_edited(self, host: FakeHost) -> None:
        # AI の道具が層を指せないと、AI に縁を足させても前の縁が消えたり別の縁が変わったりする
        run(host, "add_text", text="縁", at_frame=0, duration=60, border_width=4)
        clip = _text_clip(host)
        added = run(host, "add_stroke", clip_id=str(clip.id), width=12, color="#FF0000")
        listed = run(host, "list_clips")["clips"]
        strokes = next(row["strokes"] for row in listed if row["clip_id"] == str(clip.id))
        # 前からの縁（太さ 4）が 1 つ目の層になり、足した層が 2 つ目
        assert [row["width"] for row in strokes] == [4.0, 12.0]
        assert strokes[1]["stroke_id"] == added["stroke_id"]
        stroke = added["stroke_id"]
        run(
            host,
            "set_param",
            clip_id=str(clip.id),
            stroke_id=stroke,
            name="position",
            value="inside",
        )
        run(host, "set_stroke_enabled", clip_id=str(clip.id), stroke_id=stroke, enabled=False)
        run(host, "move_stroke", clip_id=str(clip.id), stroke_id=stroke, index=0)
        source = _text_clip(host).source
        assert source.strokes[0].id == stroke
        assert source.strokes[0].params["position"] == "inside"
        assert source.strokes[0].enabled is False
        assert source.strokes[0].params["color"] == pytest.approx((1.0, 0.0, 0.0, 1.0))
        run(host, "remove_stroke", clip_id=str(clip.id), stroke_id=stroke)
        assert len(_text_clip(host).source.strokes) == 1

    def test_effects_go_onto_a_layer(self, host: FakeHost) -> None:
        # 層に掛けたエフェクトがクリップへ入ると、縁だけをぼかすよう頼んでも字全体がぼける
        run(host, "add_text", text="縁", at_frame=0, duration=60)
        clip = _text_clip(host)
        stroke = run(host, "add_stroke", clip_id=str(clip.id))["stroke_id"]
        added = run(
            host,
            "add_effect",
            clip_id=str(clip.id),
            stroke_id=stroke,
            kind="blur",
            params={"radius": 6},
        )
        run(
            host,
            "add_keyframe",
            clip_id=str(clip.id),
            stroke_id=stroke,
            effect_id=added["effect_id"],
            name="radius",
            frame=30,
            value=12,
        )
        held = _text_clip(host).source.strokes[0]
        assert [effect.kind for effect in held.effects] == ["blur"]
        radius = held.effects[0].params["radius"]
        assert isinstance(radius, AnimatedValue) and radius.at(30) == 12.0
        # 層の絵だけで決まらない物（時間で動く・位置を使う）は断る 理由と使える物を返す
        with pytest.raises(ToolError, match="縁取りの層に掛けられません"):
            run(host, "add_effect", clip_id=str(clip.id), stroke_id=stroke, kind="noise")

    def test_an_unknown_layer_is_explained(self, host: FakeHost) -> None:
        # 無い層を指したときに ID の調べ方を返さないと、AI が同じ誤りを繰り返す
        run(host, "add_text", text="縁", at_frame=0, duration=60)
        clip = _text_clip(host)
        with pytest.raises(ToolError, match="list_clips"):
            run(host, "remove_stroke", clip_id=str(clip.id), stroke_id="無い")


class TestSubtitles:
    def test_text_can_be_rewritten(self, host: FakeHost) -> None:
        # 書き換えが字幕へ届かないと、AI に誤字を直させても画面と字幕の書き出しに誤字が残る
        media = host.document.project.media[0]
        assert media.transcript is not None
        run(
            host,
            "set_subtitle_text",
            media_id=str(media.id),
            segment_id=str(media.transcript.segments[0].id),
            text="こんばんは",
        )
        updated = host.document.project.media[0].transcript
        assert updated is not None
        assert updated.segments[0].text == "こんばんは"

    def test_cleaning_reports_what_changed(self, host: FakeHost) -> None:
        # 整えた後の本数を返さないと、AI は字幕が消えすぎていないか確かめられない
        media = host.document.project.media[0]
        result = run(host, "clean_subtitles", media_id=str(media.id))
        assert result["remaining"] == 3

    def test_cleaning_without_a_transcript_says_so(
        self, host: FakeHost, video_media: MediaItem
    ) -> None:
        # 字幕の無い素材で黙って成功すると、AI は整えたと報告し、
        # 利用者は文字起こしが先に要ることに気付けない
        del video_media
        media = host.document.project.media[0]
        host.document.execute(
            _forget_transcript(host.document.project, str(media.id))  # type: ignore[arg-type]
        )
        with pytest.raises(ToolError, match="字幕がありません"):
            run(host, "clean_subtitles", media_id=str(media.id))

    def test_transcribe_refuses_to_replace_by_default(self, host: FakeHost) -> None:
        # 黙って起こし直すと、人が直した字幕まで置き換わる 既定は断って理由を返す
        media = host.document.project.media[0]
        assert media.transcript is not None
        with pytest.raises(ToolError, match="replace"):
            run(host, "transcribe", media_id=str(media.id))
        assert host.transcription == "起こしは走っていません"

    def test_transcribe_hands_back_a_next_step(self, host: FakeHost) -> None:
        # 次に何を呼ぶかを返さないと、AI は起こしの終わりを待たずに字幕を読み、
        # 空の字幕のまま話を進める
        media = host.document.project.media[0]
        result = run(host, "transcribe", media_id=str(media.id), replace=True)
        assert "transcription_status" in result["next"]
        assert run(host, "transcription_status")["status"] == "large-v3 で開始"
        # 省くと今までどおり 1 本目
        assert host.transcribed_stream is None

    def test_transcribe_can_pick_the_second_voice(self, host: FakeHost) -> None:
        # ゲームの録画のマイクの声（音声 2）を起こせないと、声ではなくゲームの音が字幕になる
        from dataclasses import replace as _replace

        from sashimono.core.commands import AddMedia
        from sashimono.core.model import MediaId

        first = host.document.project.media[0]
        stream = first.audio_streams[0]
        two = _replace(
            first,
            id=MediaId("two-voices"),
            transcripts=(),
            audio_streams=(stream, _replace(stream, index=stream.index + 1)),
        )
        host.document.execute(AddMedia(two))
        listed = {m["media_id"]: m for m in run(host, "list_media")["media"]}
        assert listed["two-voices"]["audio_count"] == 2
        run(host, "transcribe", media_id="two-voices", audio=2)
        assert host.transcribed_stream == stream.index + 1
        with pytest.raises(ToolError, match="2 本"):
            run(host, "transcribe", media_id="two-voices", audio=3)


def _forget_transcript(project: Project, media_id: str) -> object:
    from sashimono.core.commands import SetTranscript
    from sashimono.core.model import MediaId

    del project
    return SetTranscript(MediaId(media_id), None)


class TestJetCut:
    def test_without_a_waveform_it_says_to_wait(self, host: FakeHost) -> None:
        # 波形を作っている途中で通すと、無音が見つからず「切る所がありません」と誤って返す
        media = host.document.project.media[0]
        with pytest.raises(ToolError, match="波形"):
            run(host, "jet_cut", media_id=str(media.id))

    def test_silence_becomes_a_cut(self, host: FakeHost) -> None:
        # 無音が切られないと、無音カットを頼んでも間延びした動画のまま変わらない
        from tests.ui.test_subtitle_panel import make_waveform

        # 先頭に無音、あとは鳴っている素材
        host.stub_waveform = make_waveform([(0.0, 400), (0.5, 1500)])
        media = host.document.project.media[0]
        result = run(host, "jet_cut", media_id=str(media.id), keep_speech=False)
        assert result["cuts"] == 1
        assert host.document.project.duration < 300


def _moved_voice_two() -> Project:
    """音声 2 本の素材 音声 1 は頭に、リンクを外した音声 2 は 20 秒の所へ別に置いた"""
    from dataclasses import replace

    from sashimono.core.model import AudioStreamInfo, Clip, Track, TrackKind

    media = MediaItem(
        path=Path("C:/素材/録画.mp4"),
        duration=Fraction(10),
        audio_streams=(
            AudioStreamInfo(1, 48000, 2, Fraction(1, 48000), "aac"),
            AudioStreamInfo(2, 48000, 2, Fraction(1, 48000), "aac"),
        ),
    )
    base = Project.create(media=(media,))
    tracks = (
        Track(
            TrackKind.AUDIO,
            "A1",
            (Clip(timeline_start=0, duration=300, media_id=media.id, stream_index=1),),
        ),
        Track(
            TrackKind.AUDIO,
            "A2",
            (Clip(timeline_start=600, duration=300, media_id=media.id, stream_index=2),),
        ),
    )
    return base.with_timeline(replace(base.timeline, tracks=tracks))


@pytest.mark.parametrize("audio", [None, 1])
def test_jet_cut_of_voice_one_leaves_the_moved_voice_two_alone(audio: int | None) -> None:
    # 壊れると、audio を省いたとき音で絞らず、別の所へ置いた音声 2 の位置でも音声 1 の無音を
    # 切り、タイムライン全体から削った audio=1 と結果が違った（PR #231 の指摘）
    from sashimono.core.commands import RippleCut
    from tests.ui.test_subtitle_panel import make_waveform

    host = FakeHost(_moved_voice_two())
    host.stub_waveform = make_waveform([(0.0, 400), (0.5, 1500)])
    media = host.document.project.media[0]
    arguments: dict[str, Any] = {"media_id": str(media.id), "keep_speech": False}
    if audio is not None:
        arguments["audio"] = audio
    cuts: list[tuple[int, int]] = []
    original = host.apply_commands

    def watching(commands: list[Any], label: str) -> None:
        cuts.extend(r for c in commands if isinstance(c, RippleCut) for r in c.ranges)
        original(commands, label)

    host.apply_commands = watching  # type: ignore[method-assign]
    result = run(host, "jet_cut", **arguments)
    assert result["cuts"] == 1
    assert all(end <= 600 for _, end in cuts)


class TestImport:
    def test_import_probes_and_places(self, host: FakeHost, tmp_path: Path) -> None:
        # 素材を調べずに置くと、長さの分からないクリップができ、取り込んだ素材が正しく並ばない
        target = tmp_path / "追加.mp4"
        target.write_bytes(b"dummy")
        result = run(host, "import_media", paths=[str(target)])
        assert len(result["imported"]) == 1
        assert host.probed == [target]
        # 波形とサムネイルの用意も頼む 頼まないと無音カットがいつまでも使えない
        assert len(host.analyzed) == 1

    def test_a_missing_file_is_reported(self, host: FakeHost, tmp_path: Path) -> None:
        # 無いファイルを黙って飛ばすと、AI は取り込んだと報告し、
        # 利用者は素材が足りないことに気付けない
        with pytest.raises(ToolError, match="ファイルがありません"):
            run(host, "import_media", paths=[str(tmp_path / "無い.mp4")])


class TestNavigation:
    def test_seek_moves_the_playhead(self, host: FakeHost) -> None:
        # 再生位置が動かないと、AI が「ここです」と言った場面を画面で見られない
        run(host, "seek", frame=42)
        assert host.playhead == 42

    def test_select_checks_the_clip_exists(self, host: FakeHost) -> None:
        # 無い ID を選べてしまうと、選択が空のまま AI は選んだつもりで次の操作に進む
        with pytest.raises(ToolError, match="list_clips"):
            run(host, "select_clip", clip_id="ないよ")

    def test_undo_reports_what_it_undid(self, host: FakeHost) -> None:
        # 何を戻したかを返さないと、AI は自分の操作を戻したのか人の編集まで戻したのか言えない
        clip = str(_clip_id(host.document.project))
        run(host, "split_clip", clip_id=clip, frame=100)
        result = run(host, "undo")
        assert result["undone"] == ["クリップを分割"]
        assert len(host.document.project.timeline.tracks[0].clips) == 1

    def test_undo_with_nothing_to_undo(self, host: FakeHost) -> None:
        # 戻す物が無いときに黙って成功すると、AI は「戻しました」と言うのに画面は何も変わらない
        with pytest.raises(ToolError, match="戻せる操作がありません"):
            run(host, "undo")


class TestParameterCoercion:
    """AI が渡した値を、パラメータ定義に従って寄せること

    ここを通さないと、色に "#FFFFFF" という文字列がそのまま入る 描画側は
    黙って無視するので、見た目が変わらないまま「やりました」と言われる
    """

    def _text_clip(self, host: FakeHost) -> str:
        run(host, "add_text", text="テロップ", at_frame=0, duration=60)
        for track in host.document.project.timeline.tracks:
            for clip in track.clips:
                if clip.source is not None:
                    return str(clip.id)
        raise AssertionError("テキストが置かれていない")

    def _source_params(self, host: FakeHost, clip_id: str) -> dict[str, object]:
        located = host.document.project.timeline.locate_clip(ClipId(clip_id))
        assert located is not None and located[1].source is not None
        return dict(located[1].source.params)

    def test_hex_colours_become_channels(self, host: FakeHost) -> None:
        # 「#FF8000」を色として読まないと、オレンジにしてと頼んでも文字の色が変わらない
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="color", value="#FF8000")
        color = self._source_params(host, clip)["color"]
        assert isinstance(color, tuple)
        assert color[0] == pytest.approx(1.0)
        assert color[1] == pytest.approx(128 / 255, abs=0.01)
        assert color[3] == pytest.approx(1.0)

    def test_hex_with_alpha(self, host: FakeHost) -> None:
        # 8 桁目までの不透明度を落とすと、半透明の文字を頼んでも不透明な文字になる
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="color", value="#00000080")
        color = self._source_params(host, clip)["color"]
        assert isinstance(color, tuple)
        assert color[3] == pytest.approx(128 / 255, abs=0.01)

    def test_a_list_also_works(self, host: FakeHost) -> None:
        # 数の並びで送った色を受け付けないと、AI は書き方を変えて何度もやり直す
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="color", value=[1.0, 0.0, 0.0, 1.0])
        assert self._source_params(host, clip)["color"] == (1.0, 0.0, 0.0, 1.0)

    def test_numbers_are_clamped_to_the_declared_range(self, host: FakeHost) -> None:
        # 範囲の外の大きさを通すと、文字が画面からはみ出し、設定パネルの範囲でも表せない値が残る
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="size", value=9999)
        size = self._source_params(host, clip)["size"]
        # サイズの上限は 512 範囲外を渡しても定義の側に寄る
        assert isinstance(size, AnimatedValue)
        assert float(size.at(0)) == 512.0

    def test_booleans_reach_check_parameters(self, host: FakeHost) -> None:
        # true が切り替えの項目に届かないと、太字にしてと頼んでも細いままになる
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="bold", value=True)
        assert bool(self._source_params(host, clip)["bold"]) is True

    def test_select_parameters_take_their_identifier(self, host: FakeHost) -> None:
        # 選ぶ項目の名前を受け取れないと、左寄せにしてと頼んでも寄せ方が変わらない
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="align", value="left")
        assert self._source_params(host, clip)["align"] == "left"

    def test_text_stays_text(self, host: FakeHost) -> None:
        # 文字の中身まで色や数へ寄せると、テロップを差し替えたときに文字が化けたり消えたりする
        clip = self._text_clip(host)
        run(host, "set_param", clip_id=clip, name="text", value="差し替えた")
        assert self._source_params(host, clip)["text"] == "差し替えた"

    def test_effect_parameters_use_the_effect_definition(self, host: FakeHost) -> None:
        # クリップの定義で読むと、縁取りの色に「#00FF00」を渡しても緑にならない
        target = str(_clip_id(host.document.project))
        added = run(host, "add_effect", clip_id=target, kind="border")
        run(
            host,
            "set_param",
            clip_id=target,
            effect_id=added["effect_id"],
            name="color",
            value="#00FF00",
        )
        effect = host.document.project.timeline.tracks[0].clips[0].effects[0]
        assert effect.params["color"] == (0.0, 1.0, 0.0, 1.0)

    def test_the_colour_format_is_advertised(self, host: FakeHost) -> None:
        # 形式を伝えておかないと、AI は色名や rgb() を送ってくる
        rows = run(host, "list_effects", kind="text")["effects"]
        text = next(row for row in rows if row["kind"] == "text")
        color = next(p for p in text["parameters"] if p["name"] == "color")
        assert "#RRGGBB" in color["format"]

    def test_a_gradient_can_be_set(self, host: FakeHost) -> None:
        # 並びの形を伝えないと、AI は色だけの並びを送り、既定へ戻されて何も変わらない（#312）
        rows = run(host, "list_effects", kind="text")["effects"]
        text = next(row for row in rows if row["kind"] == "text")
        gradient = next(p for p in text["parameters"] if p["name"] == "fill_gradient")
        assert gradient["type"] == "gradient"
        assert "位置" in gradient["format"]
        clip = self._text_clip(host)
        stops = [0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0]
        run(host, "set_param", clip_id=clip, name="fill_type", value="linear")
        run(host, "set_param", clip_id=clip, name="fill_gradient", value=stops)
        params = self._source_params(host, clip)
        assert params["fill_type"] == "linear"
        assert params["fill_gradient"] == tuple(stops)
