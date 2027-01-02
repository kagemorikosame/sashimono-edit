"""別のプロセスの書き出しへ、親で効いている値をすべて届ける（#453 #466）

子は spawn で起こすので、親のプロセスの中だけで持つ値（モジュールの大域の値・設定画面から
当てた値）は子で既定へ戻る 環境変数は子が起きたときに写るので要らない
設定の項目とモジュールの大域の値を 1 つずつ「子へ渡す」「子は要らない」に分けておき、
どちらにも入らない物が増えたら落とす 足した人が子のことを決めずに済ませると、本人が切った
DLL を子だけが読む（Codex の 2 回目の P1）ような食い違いがまた起きる
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

from sashimono.engine.encode.export_job import AviUtlRuntime
from sashimono.engine.encode.exporter import ExportSettings
from sashimono.ui.workspace import Preferences

SRC = Path(__file__).resolve().parents[2] / "src" / "sashimono"

#: プロセスごとの値として当てる設定 → それを運ぶ :class:`AviUtlRuntime` の欄
#: 安全に関わる物（DLL を読むか）もここ 子で既定に戻ると、本人が禁じた物を子が走らせる
BY_RUNTIME = {
    "native_modules": "native_modules",
    "all_aviutl_plugins": "all_plugins",
    # 本体のシーンチェンジ（#593） 子で既定に戻ると、切ったのに書き出しだけ本体の台本で描く
    "aviutl2_folder": "builtin_folder",
    "aviutl2_builtin_scripts": "builtin_scripts",
    # 利用者の台本のシェーダ（#593） 子で既定に戻ると、入れたのに書き出しだけ飛ばして描く
    "aviutl_user_pixelshader": "user_shaders",
    # AI が作品の欄の Lua を書くのを許すか（PR #649 の 41 回目のレビュー） 子で既定に戻ると、
    # 許したのに AI が開いた作品の欄の Lua が書き出しでだけ止まる
    "ai_field_lua": "field_lua_allowed",
}

#: :class:`AviUtlRuntime` の欄のうち設定の項目ではない物
#: ``scripts`` は親が読んだ台本の要約で、子が同じ台本を読んだかを比べるのに使う（#593）
#: ``model_scope`` は外の AI が置いたモデルの MTL と絵を読んでよい場所 作品の場所と素材ライブラリの
#: 登録から作り、1 つの設定の項目ではない（#654）
#: ``models`` は外の AI が置いたモデルの、始めた時に親が読んだ中身（#654）
RUNTIME_NOT_PREFERENCES = frozenset({"scripts", "model_scope", "models"})

#: 書き出しの窓が :class:`ExportSettings` に入れて渡す設定（子へは書き出しの設定ごと届く）
#: ``export_process`` は子を使うかそのもの ``export_folder`` は書き出し先の既定の置き場
#: ``export_format`` は窓の初めの形式で、子へは書き出し先の名前の拡張子として届く
#: ビットレートの 2 つは親が素材に合わせて求め、``video_bitrate`` に入れて渡す
BY_EXPORT_SETTINGS = frozenset(
    {
        "export_pipeline_depth",
        "decode_threads",
        "smooth_audio_motion",
        "export_gpu_color",
        "export_chapters",
        "encoder_priority",
        "export_folder",
        "export_format",
        "export_process",
        "export_bitrate_auto",
        "export_bitrate_mbps",
    }
)

#: 子の書き出しが読まない設定 書き出しの絵を変えない物だけをここへ入れる
#: 編集の時に作品へ書き込む物（字幕・強調・つなぎ目など）は作品ごと子へ渡る
NOT_FOR_THE_CHILD = frozenset(
    {
        # 3D の品質はプレビューの速さ用 書き出しのレンダラはいつも高で描く（#592）
        "scene_quality",
        # 控え・先読み・解析 プレビューの速さ用で、書き出しは控えを使わない
        "use_proxy",
        "proxy_height",
        "proxy_long_gop",
        "proxy_process",
        "analysis_process",
        "proxy_unused",
        "auto_quality",
        "auto_quality_divisor",
        "prefetch",
        "prefetch_budget_mb",
        "prefetch_thread",
        "prefetch_yield",
        # プレビューの雨を軽く描くか 書き出しはいつも指定の拡散のまま描くので子へ渡さない
        "light_rain_preview",
        "scene_analysis",
        "scene_threads",
        "screen_analysis",
        "screen_samples",
        "ocr_engine",
        # 画面を持つ親のプロセスの速さと見張り 子は画面を持たない
        "responsive_switch",
        "gc_manual",
        "stall_watch",
        # 診断情報（#516）を保存する窓の初めの場所 画面で作る物で、子は作らない
        "report_folder",
        # 画面の見た目と操作の癖
        "pool_progress",
        "hdr_notice",
        "media_view",
        "dock_tabs",
        "preview_handles",
        "camera_handles",
        "preview_fill",
        "preview_margin",
        "keyframe_drag",
        "value_lines",
        "note_strip",
        "detail_min_width",
        "stretch_waves",
        "double_click_reset",
        "library_thumbnails",
        "library_backdrop",
        "library_confirm_delete",
        "shelf_thumbnails",
        "save_overwrite_without_asking",
        "wheel_unfocused",
        "timeline_snap",
        "snap_distance",
        "preview_snap",
        "playhead_snap",
        "playhead_snap_clips",
        "playhead_snap_keyframes",
        "playhead_snap_work_area",
        "playhead_snap_markers",
        "theme",
        # 起動画面（#526）の動き 子は起動画面を出さない
        "splash_motion",
        # 表示の言語（#577） 子は画面を出さない 書き出す絵に文言は入らない
        "language",
        "language_offered",
        # 作品を開くときに素材を探す順 子は場所を決め終えた作品をそのまま受け取る
        "media_relative_first",
        # 素材を読み込むときと既定を覚えるときに見る（#524） 子は置き終えた作品を受け取る
        "media_defaults_global",
        # 静止画を素材にして置く長さ（#525） 子は置き終えた作品を受け取る
        "still_seconds",
        # 編集の時に作品へ書き込む物 書き込んだ結果は作品ごと子へ渡る
        "match_video",
        "preset_with_text",
        "preset_with_position",
        "preset_keep_effects",
        "insert_paste",
        "new_project_layers",
        "new_project_style_guide",
        "media_split",
        "subtitle_wrap",
        "subtitle_wrap_percent",
        "subtitle_look_remember",
        "subtitle_look_last",
        "speakers_after_transcribe",
        "restyle_keep_wrap",
        "ripple_playhead",
        "ripple_layers",
        "check_loudness_target",
        "loudness_limiter",
        "loudness_depth",
        "ai_transcribe_model",
        "direction_genre",
        "direction_strength",
        "explorer_folders",
        "explorer_ai_categories",
        "explorer_ai_bgm",
        "explorer_preview_volume",
        "explorer_place_volumes",
        "explorer_view",
        "explorer_icon_size",
        "explorer_double_click",
        "explorer_favorite_paths",
        "explorer_last_folder",
        "explorer_last_file",
        "word_timestamps",
        "subtitle_fit_voice",
        "subtitle_start_offset_ms",
        "subtitle_end_offset_ms",
        "duck_depth_db",
        "duck_attack_ms",
        "duck_release_ms",
        "emphasis_zoom_percent",
        "emphasis_pop_percent",
        "emphasis_shake_px",
        "emphasis_pan_px",
        "emphasis_ramp_ms",
        "emphasis_easing",
        "seam_video",
        "seam_crossfade_ms",
        "seam_zoom_percent",
        "seam_audio_fade_ms",
        "narration_engine_url",
        "narration_voice",
        "narration_voice_name",
        "narration_speed_percent",
        "narration_volume_percent",
        "narration_ai_picks_voice",
        "narration_subtitles",
        "auto_color_strength",
        "denoise_reduction_db",
        "reframe_size",
        "reframe_follow",
        "reframe_smooth_ms",
        "reframe_faces",
        # 保存・退避・更新・素材をまとめる
        "update_check",
        "update_beta",
        "update_confirm",
        "scripts_move",
        "autosave",
        "autosave_seconds",
        "backup",
        "backup_generations",
        "state_folder",
        "recovery_keep_days",
        "state_limit_mb",
        "package_folder",
        "package_whole",
        "package_margin_seconds",
        "package_keep_metadata",
        # AI の相手 書き出しの子は AI を呼ばない
        "ai_model",
        "ai_effort",
        "chat_enter_sends",
        "ai_busy_animation",
        "ai_done_alert",
        "ai_handoff",
        "ai_auto_update",
        "ai_ask_questions",
        "ai_plan_first",
        "ai_ask_before_ungroup",
        "ai_auto_approve",
        "ai_external_access",
        "ai_external_auto_approve",
        "ai_external_clients",
        "ai_external_wait_seconds",
        # HTTP の API（#507）は編集画面の受け口 書き出しの子は受け口を開かない
        "http_api_enabled",
        "http_api_port",
        "http_api_token",
        "http_api_auto_approve",
        "ai_fix_rounds",
        "ai_send_frames",
        "ai_send_text",
        "ai_send_files",
        "ai_send_ask_each_call",
        "ai_send_log",
        "ai_limit_turn_tokens",
        "ai_limit_turn_images",
        "ai_limit_turn_minutes",
        "ai_limit_day_tokens",
        "ai_limit_day_images",
        "ai_limit_action",
        "ai_image_edge",
    }
)

#: 画面の外（``ui`` の外）でモジュールの大域の値を書き換える所 → 子でどうするか
#: ``global`` で書く所が増えたら、ここで決めるまで落ちる
MODULE_GLOBALS = {
    # 画面の言語の表（#577） 子は画面を出さず、書き出す絵に文言は入らない
    ("core/i18n.py", "_active"): "要らない",
    # DLL を読むか・汎用プラグインを全部読むか :class:`AviUtlRuntime` で渡す
    ("compat/aviutl/native.py", "_enabled"): "渡す",
    ("compat/aviutl/plugin.py", "_scan_all"): "渡す",
    # 本体の台本の置き場と読むか（#593） :class:`AviUtlRuntime` で渡す
    ("compat/aviutl/catalog.py", "_builtin_folder"): "渡す",
    ("compat/aviutl/catalog.py", "_builtin_enabled"): "渡す",
    ("compat/aviutl/catalog.py", "_user_shaders"): "渡す",
    ("compat/aviutl/catalog.py", "_field_lua_allowed"): "渡す",
    # 外の AI が置いたモデルの MTL と絵を読んでよい場所を返す物（#654） 値を写して渡す
    ("core/model_scope.py", "_source"): "渡す",
    # 書き出しの子が描く外の AI のモデルの写し（#654） 親が始めた時に読んだ中身を渡す
    ("engine/shapes3d.py", "_frozen"): "渡す",
    # プレビューの記録の世代（#593） 記録はそのプロセスのプレビューの物で、子は比べない
    ("compat/aviutl/snapshot.py", "_epoch"): "要らない",
    # スクリプトの一覧 置き場は設定に依らないので、子は :meth:`AviUtlRuntime.apply` で読み直す
    ("compat/aviutl/catalog.py", "_catalog"): "子で読む",
    # 見本の設定を試すときだけ指す置き場 アプリは書き換えない
    ("compat/aviutl/plugin.py", "_app_data"): "要らない",
    # 字幕のテンプレートの一覧 編集の時に使い、描くときは引かない
    ("compat/catalog.py", "_catalog"): "要らない",
    # 読み込みの間だけ記録の器を指す 書き出しでは使わない
    ("compat/ymm4/effects.py", "_active_report"): "要らない",
    # 退避のファイルの名前に付ける時刻 保存の側だけ
    ("core/io/recovery.py", "_last_stamp"): "要らない",
    # 自己診断が作る Qt のアプリ 子は自分で作る
    ("selfcheck.py", "_application"): "要らない",
    # 落ちた起動とエラーの記録の係（#516） 編集画面の起動だけが掛ける 子は掛けない
    ("fault_log.py", "_installed"): "要らない",
}


def test_every_preference_is_decided_for_the_export_child() -> None:
    """壊れると、設定の項目を足した人が子のことを決めずに済ませ、親と子で絵が食い違う"""
    names = {field.name for field in dataclasses.fields(Preferences)}
    groups = (set(BY_RUNTIME), set(BY_EXPORT_SETTINGS), set(NOT_FOR_THE_CHILD))
    undecided = names - set().union(*groups)
    assert not undecided, f"子の書き出しへ渡すかを決めていない設定: {sorted(undecided)}"
    gone = set().union(*groups) - names
    assert not gone, f"もう無い設定が一覧に残っている: {sorted(gone)}"
    for first, second in ((0, 1), (0, 2), (1, 2)):
        assert not groups[first] & groups[second]


def test_the_runtime_carries_exactly_the_process_wide_preferences() -> None:
    """壊れると、プロセスごとに当てる設定を足しても子へ運ぶ欄が無いか、運ぶ欄だけ残る"""
    fields = {f.name for f in dataclasses.fields(AviUtlRuntime)}
    assert set(BY_RUNTIME.values()) == fields - RUNTIME_NOT_PREFERENCES


def test_export_settings_keep_their_fields() -> None:
    """壊れると、書き出しの設定から欄が消えたのに、渡しているつもりの一覧が残る"""
    fields = {field.name for field in dataclasses.fields(ExportSettings)}
    assert {"pipeline_depth", "decode_threads", "smooth_history", "gpu_color"} <= fields
    assert {"chapters", "encoder_priority", "path", "video_bitrate"} <= fields


def _module_globals() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(SRC).as_posix()
        if relative.startswith("ui/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Global):
                found.update((relative, name) for name in node.names)
    return found


def test_every_module_global_is_decided_for_the_export_child() -> None:
    """壊れると、描く側に大域の値を足した人が子のことを決めずに済ませ、子だけ既定で描く"""
    found = _module_globals()
    undecided = found - set(MODULE_GLOBALS)
    assert not undecided, f"子の書き出しでどうするかを決めていない大域の値: {sorted(undecided)}"
    assert not set(MODULE_GLOBALS) - found, "もう無い大域の値が一覧に残っている"
