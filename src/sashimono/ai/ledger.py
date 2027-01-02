"""操作の台帳 画面で人ができる操作と、AI の道具の対応（#347）

方針は「画面で人ができる操作は、AI アシスタントも全部できる」（#298 の追記） 足りない道具を
場当たりではなく、この一覧から抜けを数えて埋める（互換と同じ「数えて、多い順に埋める」）

行は画面の操作 1 つ ``key`` はその在りかで、試験（``tests/ui/test_operation_ledger.py``）が
本物の窓から取り出す名前と同じ書き方にする

- ``メニュー/<メニュー>/<項目>`` メニューバー（``MainWindow._actions`` の名前そのまま）
- ``タイムラインの右クリック/<項目>`` サブメニューは ``/`` でつなぐ トラックの名前は
  ``〔トラック〕`` に置き換え、何本か選んだときの「（3 本）」は外す
- ``設定パネル/<字>｜<説明の頭>`` パネルのボタンは字と説明の頭をつなぐ（同じ「有効」が
  別の操作に付いているため） 値の欄は 1 つずつ数えず ``設定パネル/欄の値`` の 1 行
- ``*`` を含む行は一覧（エフェクト・エイリアス・シーンなど データで中身が変わる物）を
  まとめて受ける

道具を足す PR は、ここにも行を足す（``same`` か ``partial`` へ書き換える） 足さないと
``tests/ai/test_operation_ledger.py`` が落ちる 画面に項目を足す PR も同じで、行が無いと
``tests/ui/test_operation_ledger.py`` が落ちる 1 行 1 操作なので、並行して進む PR どうしで
同じ行を書き換えない限り、取り込むときにぶつからない
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum

from sashimono.ai.safety import Safety

__all__ = [
    "AI_ONLY",
    "CHILD_ISSUES",
    "DECIDED_READ_ONLY",
    "LEDGER",
    "READING",
    "Entry",
    "Safety",
    "Status",
    "counts",
    "hidden",
    "missing",
    "partial",
    "read_only",
    "same",
]

#: 足りない道具を足す先の Issue #298 の子（A1〜E6） 台帳の ``issue`` はこの範囲から選ぶ
#: 範囲の外の番号を書くと、どの段で足すのかが親の Issue から辿れなくなる
CHILD_ISSUES = frozenset(range(319, 353))

#: AI に出さない線引きを決める Issue（E4）
_LINE_DRAWING = 350

#: メモの一覧を読む道具（#691）で足りない所 人の画面には全部のメモが出る
_NOTE_LIST = "「AI に読ませる」を外したメモは、数も含めて返さない"
_NOTE_RANGE = (
    "書き出し範囲は get_project の work_area で読み、add_notes の frame と duration に渡す"
)

#: 利用者が決めた線引き（2026-10-14 #298 #350 のコメント）
#: アプリ自身の操作（設定・更新・画面配置・ショートカット・ヘルプ）は、AI は読むだけ
#: 変えるのは人だけ
DECIDED_READ_ONLY = "2026-10-14 に決めた: アプリ自身の操作は AI は読むだけ（#350）"


class Status(Enum):
    """AI からどこまでできるか"""

    #: 同じ結果になる道具がある
    SAME = "AI でできる"
    #: 道具はあるが、画面でできることの一部だけ（足りない所は ``note`` に書く）
    PARTIAL = "一部だけできる"
    #: 道具が無い 足す先の Issue を ``issue`` に書く
    MISSING = "まだできない"
    #: アプリ自身の操作 AI は値を読めるが、変えるのは人だけ **利用者が決めた**
    #: （:data:`DECIDED_READ_ONLY`） 読む道具ができたら ``tools`` に書く
    READ_ONLY = "AI は読むだけ（決定）"
    #: AI に出さない **候補** 上の決定に当たらず、利用者がまだ決めていない
    #: 決まるまでは「出さない」と言い切らず、理由の案だけを ``note`` に持つ
    HIDDEN = "出さない候補"


@dataclass(frozen=True, slots=True)
class Entry:
    """画面の操作 1 つ"""

    #: 画面の在りか（上の書き方） ``*`` は一覧をまとめて受ける
    key: str
    status: Status
    #: 対応する AI の道具の名前（``ai/operations.py`` の ``Operation.name``）
    tools: tuple[str, ...] = ()
    #: 足す・決める先の Issue（#298 の子）
    issue: int | None = None
    #: 足りない所、出さない理由の案、など
    note: str = ""
    #: この画面の操作の区分（#350 の 読むだけ・取り消せる・取り消せない） 省くと
    #: :attr:`expected_safety` の決まりで決める 対応する道具はこの区分と同じでなければならない
    #: 取り消せない操作（保存・書き出し）を取り消せる道具で受けると、確かめが省かれる
    safety: Safety | None = None
    #: 読むだけの行（:attr:`Status.READ_ONLY`）で、人が画面で見る値が ``get_app_settings`` の
    #: 結果のどこにあるか（``preferences.timeline_snap`` のように点でつなぐ #352）
    #: ``tests/ui/test_screen_reading.py`` が本物の窓の設定の写しで辿る 書かないと、読むだけと
    #: 決めた操作の値が実は写しに無く、AI が読めないまま「読める」と数える
    reads: tuple[str, ...] = ()

    @property
    def expected_safety(self) -> Safety | None:
        """対応する道具が持つべき区分 出さない候補は線引きが未決なので ``None``

        アプリ自身の操作は決定どおり読むだけ 書いていない編集の操作は取り消せる編集
        表示や再生位置だけを変える操作と、取り消せない操作は、行に区分を書く
        """
        if self.safety is not None:
            return self.safety
        if self.status is Status.READ_ONLY:
            return Safety.READ_ONLY
        if self.status is Status.HIDDEN:
            return None
        return Safety.UNDOABLE


def same(key: str, *tools: str, note: str = "", safety: Safety | None = None) -> Entry:
    return Entry(key, Status.SAME, tools, note=note, safety=safety)


def partial(key: str, *tools: str, issue: int, note: str, safety: Safety | None = None) -> Entry:
    return Entry(key, Status.PARTIAL, tools, issue, note, safety)


def missing(key: str, issue: int, note: str = "", safety: Safety | None = None) -> Entry:
    return Entry(key, Status.MISSING, (), issue, note, safety)


#: アプリ自身の設定を読む道具（#354） 設定・ショートカット・画面配置・版・ヘルプを返す
_APP_SETTINGS = "get_app_settings"


def read_only(key: str, what: str, *reads: str) -> Entry:
    """アプリ自身の操作 AI は読むだけ（決定） 値は :data:`_APP_SETTINGS` の ``reads`` で読む"""
    return Entry(
        key,
        Status.READ_ONLY,
        (_APP_SETTINGS,),
        _LINE_DRAWING,
        f"{what} {DECIDED_READ_ONLY}",
        reads=reads,
    )


def hidden(key: str, note: str) -> Entry:
    """出さない候補 線引きは #350（E4）で決める"""
    return Entry(key, Status.HIDDEN, (), _LINE_DRAWING, note)


# 決定に当たる操作の種類（:func:`read_only` の ``what``）
_SETTINGS = "設定"
_LAYOUT = "画面配置（パネルの出し入れ・並べ方）"
_SHORTCUTS = "ショートカット"
_UPDATE = "更新"
_HELP = "ヘルプ"
# まだ決めていない操作の理由の案（#298 の表の「AI には出さない候補」）
_OUTSIDE = "エクスプローラーを開くだけで、プロジェクトを変えない 決定の 5 つに当たらず未決"
_BROWSE = (
    "エクスプローラーで見る場所を移すだけで、プロジェクトを変えない フォルダの中身は"
    " search_library で下まで探せる 決定の 5 つに当たらず未決"
)
#: 表示だけの操作を AI に出すかは #298 の「決めること」の 3 つ目 決まるまでは足す側に数える
#: 表示そのもの（見えている範囲・出ている曲線）は #352 で読めるようにした 行は「一部だけ」で、
#: 足りないのは表示を変える操作 決まるまでは #350 に残す
_ZOOM = (
    "見えている範囲と拡大の度合いは get_screen で読める 表示を変える操作を AI に出すかは未決"
    "（#298 の決めること）"
)
_GRAPH = (
    "出ている値は get_screen、曲線（キーフレームと補間・点の間の形）は get_clip で読める"
    " パネルを出す・閉じる操作を AI に出すかは未決（#298 の決めること）"
)
_LINE = (
    "線の値（不透明度・音量のキーフレーム）は get_clip で読める 線を出すかの切り替え（表示だけ）を"
    " AI に出すかは未決（#298 の決めること）"
)
#: プレビューの 3D の見え方（#592） 表示だけの切り替えなので _ZOOM と同じく未決に数える
_CAMERA_LOOK = (
    "preview_frame は書き出しと同じくいつもカメラから見た絵 正面から見た絵へ切り替える操作"
    "（表示だけ）を AI に出すかは未決（#298 の決めること）"
)
#: 再生の行 動きは見られないが、再生しているかは読める
_PLAYING = "AI は動きを見られない 範囲の連続フレームで確かめる 再生しているかは get_screen で読める"

#: 書き出しの行に添える 書き出し先は決定の場所に限る 進み具合を読む道具と止める道具は
#: 区分が違う（読むだけ・取り消せる）ので行には書かず、:data:`AI_ONLY` に置く（#327）
_EXPORT_NOTE = (
    "進み具合は export_status、止めるのは cancel_export 書き出し先は作品のフォルダと"
    "書き出しの窓で前に選んだフォルダの中だけ（#350 の決定） 窓の「形式」（MP4・MOV・MKV・"
    "WebM・音声だけの WAV・MP3・M4A・FLAC #527）は path の拡張子で選び、音質は audio_kbps"
)
#: 静止画を素材にする（#525） 書く先は作品のフォルダの stills の新しい名前だけ 人は確かめの窓を
#: 出さない（メニューを押したことが確かめ） AI は取り消せない操作として毎回確かめる
_STILL_NOTE = "place を真にすると再生ヘッドへ置く 書いた PNG は取り消しても残る"
_SNAPSHOT_NOTE = "絵を見るだけなら preview_frame で足りる 保存先は作品のフォルダなどの中だけ"
#: プリセットとエイリアスの置き場を書き換える操作（保存・名前と分類の変更・複製・削除・書き出し・
#: 読み込み #328） 置き場は作品の外の本人の持ち物 2026-10-17 に本人が「AI は読むだけ」と
#: 決めた 区分は出さない候補のまま（#350 の決定の 5 つとは別に決めたので、READ_ONLY の
#: 行の読む道具 get_app_settings では読まない 読むのは list_looks）
_LIBRARY = (
    "本人の持ち物（プリセットとエイリアスの置き場）を書き換える 本人が 2026-10-17 に"
    "読むだけと決めた（中身は list_looks で読み、当てる・置くは apply_preset・place_alias）"
)

#: コピーの行 作品は変えず、人の Ctrl+C と同じタイムラインの置き場へ写すだけ（#349）
_COPY_NOTE = "人の Ctrl+C と同じ置き場へ写す（人の Ctrl+V でも貼れる） 作品は変えない"
#: 貼り付けの行 paste_clips は人と同じ置き場から貼り、duplicate_clips は写しと貼りを 1 回で行う
_PASTE_NOTE = (
    "置き場から貼るのは paste_clips（人がコピーした物も貼れる） duplicate_clips は"
    "コピーと貼り付けを 1 回で行う"
)
_INSERT_NOTE = "paste_clips の insert 押し出すトラックは本人の設定（挿入貼り付けで押し出す）のまま"
_EFFECT_TRACK_NOTE = "add_track の effect（FX と番号の名前の映像トラック）"
#: 場面切り替えの前の場面・後の場面（#349） add_effect の after で選ぶ
_AFTER_NOTE = "場面切り替えの前の場面か後の場面かは add_effect の after で選ぶ"

#: OS のクリップボードへ写す行（#349） 作品は変えないが絵と文字がアプリの外へ出るので、
#: 送る物（絵・字幕と文字）を宣言して送る前の同意に乗せる（2026-10-20 利用者の決定）
_OS_COPY_NOTE = "作品は変えない OS のクリップボードへ写すので、送る前の同意（#342）に乗る"

LEDGER: tuple[Entry, ...] = (
    # --- メニュー ファイル ---
    # 開く・新規（#349） 2026-10-20 利用者の決定 毎回確かめ、保存していない変更があれば断る
    same(
        "メニュー/ファイル/新規",
        "new_project",
        note="省いた値は本人の「新しい作品」の設定 作った指示の中ではもう編集しない",
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "メニュー/ファイル/開く…",
        "open_project",
        note=(
            "開けるのは作品のフォルダと書き出しの窓で前に選んだフォルダの中の .sme だけ"
            " 開いた指示の中ではもう編集しない"
        ),
        safety=Safety.IRREVERSIBLE,
    ),
    same("メニュー/ファイル/保存", "save_project", safety=Safety.IRREVERSIBLE),
    same("メニュー/ファイル/名前を付けて保存…", "save_project_as", safety=Safety.IRREVERSIBLE),
    same(
        "メニュー/ファイル/持ち出し用パッケージを開く…",
        "open_package",
        safety=Safety.IRREVERSIBLE,
    ),
    # 見つからない素材の探し直し（#447） 人は窓でファイルを選び、AI は場所を渡す 違う素材に
    # 見えたときは、人には窓で尋ね、AI には訳を返して force で頼み直させる
    same("メニュー/ファイル/見つからない素材を探し直す…", "relink_media"),
    hidden("メニュー/ファイル/バックアップのフォルダを開く", _OUTSIDE),
    same(
        "メニュー/ファイル/プロジェクト設定…",
        "set_project_settings",
        "set_resolution",
        note=(
            "解像度と半透明の重ね合わせ（fps は窓でも作った後は変えられない） 編集の方針（#343）は"
            "本人が AI に渡す決まりなので AI は変えず、get_style_guide で読み check_style_guide で"
            "照らす 組み合わせの保存は本人の持ち物"
        ),
    ),
    same(
        "メニュー/ファイル/置き方の方式を切り替える…",
        "switch_layer_mode",
        note="変換するかは窓で毎回尋ねる所を convert で渡す シーンを開いていれば断る",
    ),
    # 縦動画への作り替え（#334） 2026-10-20 利用者の決定でメニューに足した AI と同じ所を通す
    same("メニュー/ファイル/縦の作品に作り替える…", "reframe"),
    same("メニュー/ファイル/素材を読み込む…", "import_media"),
    same(
        "メニュー/ファイル/書き出し…", "export_video", note=_EXPORT_NOTE, safety=Safety.IRREVERSIBLE
    ),
    same(
        "メニュー/ファイル/持ち出し用に書き出す…",
        "export_package",
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "メニュー/ファイル/静止画を保存…",
        "save_snapshot",
        note=_SNAPSHOT_NOTE,
        safety=Safety.IRREVERSIBLE,
    ),
    hidden("メニュー/ファイル/終了", "アプリを閉じる 編集ではない 決定の 5 つに当たらず未決"),
    # --- メニュー 編集 ---
    same("メニュー/編集/元に戻す", "undo"),
    same("メニュー/編集/やり直す", "redo"),
    same("メニュー/編集/再生ヘッドで分割", "split_clip"),
    same("メニュー/編集/削除", "delete_clips", "delete_clip"),
    same("メニュー/編集/削除して詰める", "delete_clips", "delete_clip"),
    same("メニュー/編集/コピー", "copy_clips", note=_COPY_NOTE, safety=Safety.READ_ONLY),
    same("メニュー/編集/切り取り", "cut_clips"),
    same(
        "メニュー/編集/貼り付け（再生ヘッドの位置）",
        "paste_clips",
        "duplicate_clips",
        note=_PASTE_NOTE,
    ),
    same("メニュー/編集/貼り付け（挿入）", "paste_clips", note=_INSERT_NOTE),
    same("メニュー/編集/すべて選択", "select_all", safety=Safety.READ_ONLY),
    same(
        "メニュー/編集/静止画を素材にする",
        "snapshot_to_media",
        note=_STILL_NOTE,
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "メニュー/編集/静止画をタイムラインへ置く",
        "snapshot_to_media",
        note=_STILL_NOTE,
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "メニュー/編集/静止画をコピー",
        "copy_snapshot",
        note=_OS_COPY_NOTE,
        safety=Safety.READ_ONLY,
    ),
    same("メニュー/編集/書き出し範囲を解除", "set_work_area", note="clear を真にする"),
    same("メニュー/編集/再生ヘッドにメモを置く…", "add_notes"),
    same("メニュー/編集/グループ化", "group_clips"),
    same("メニュー/編集/グループ解除", "ungroup_clips"),
    same("メニュー/編集/トラックをミュート", "set_track_state"),
    same("メニュー/編集/トラックをソロ", "set_track_state"),
    same("メニュー/編集/トラックをロック", "set_track_state"),
    # --- メニュー オブジェクト ---
    same("メニュー/オブジェクト/テキストを追加", "add_text"),
    same("メニュー/オブジェクト/図形を追加", "add_shape"),
    same("メニュー/オブジェクト/場面切り替えを追加", "add_transition"),
    same("メニュー/オブジェクト/フィルタを追加", "add_filter"),
    # 一覧の窓（整理だけ 当てる・置く先は持たない show_library）
    hidden("メニュー/オブジェクト/プリセットとエイリアス…", _LIBRARY),
    # --- メニュー シーン ---
    same("メニュー/シーン/新しいシーン…", "add_scene"),
    same("メニュー/シーン/シーンを置く…", "place_scene"),
    same("メニュー/シーン/シーンの名前を変更…", "rename_scene"),
    same(
        "メニュー/シーン/シーンを削除",
        "remove_scene",
        note="どこにも置かれていないシーンだけ 取り消し 1 回で戻る",
    ),
    same("メニュー/シーン/メインに戻る", "set_active_scene", safety=Safety.READ_ONLY),
    # --- メニュー 字幕 ---
    read_only("メニュー/字幕/字幕パネル", _LAYOUT, "layout.docks.subtitles.visible"),
    same("メニュー/字幕/起こす…", "transcribe"),
    same("メニュー/字幕/整形…", "clean_subtitles"),
    same("メニュー/字幕/無音カット…", "jet_cut"),
    # ナレーション（#335） 2026-10-20 利用者の決定で人の入口を足した 同じ処理を通し、WAV を
    # 書くので取り消せない操作（人は窓の〔作る〕が確かめに当たる）
    same("メニュー/字幕/ナレーションを作る…", "generate_narration", safety=Safety.IRREVERSIBLE),
    same("メニュー/字幕/焼き込み", "place_subtitles"),
    same("メニュー/字幕/書き出し…", "export_subtitles", safety=Safety.IRREVERSIBLE),
    # --- メニュー 互換 ---
    same(
        "メニュー/互換/オブジェクトを読み込む…",
        "import_objects",
        note=(
            "人は窓でファイルを選ぶ 元のレイヤーの並びのまま頭から置き、埋まっていれば"
            "一番手前の新しいトラックへ（画面と同じ）"
        ),
    ),
    same(
        "メニュー/互換/テンプレート…",
        "place_template",
        "apply_template",
        note=(
            "〔置く〕は place_template、〔選択中のクリップに適用〕は apply_template 棚は list_looks"
        ),
    ),
    same(
        "メニュー/互換/スクリプトを読み直す",
        "reload_scripts",
        note="置き場の AviUtl スクリプトを読み直すだけで、プロジェクトを変えない",
        safety=Safety.READ_ONLY,
    ),
    hidden("メニュー/互換/スクリプトフォルダを開く", _OUTSIDE),
    hidden(
        "メニュー/互換/exe の隣のスクリプトを移す…",
        "アプリの置き場の整理で、編集ではない 更新のときに勧める物だが、更新に数えるかは未決",
    ),
    same(
        "メニュー/互換/互換性レポート…",
        "get_compat_report",
        note="窓と同じ記録を多い順に読む 窓の〔記録を消す〕〔スクリプトを読み直す〕は人だけ",
        safety=Safety.READ_ONLY,
    ),
    # --- メニュー AI・表示・再生・ヘルプ ---
    read_only("メニュー/AI/アシスタント", _LAYOUT, "layout.docks.chat.visible"),
    partial("メニュー/表示/拡大", "get_screen", issue=350, note=_ZOOM, safety=Safety.READ_ONLY),
    partial("メニュー/表示/縮小", "get_screen", issue=350, note=_ZOOM, safety=Safety.READ_ONLY),
    partial(
        "メニュー/表示/全体を表示", "get_screen", issue=350, note=_ZOOM, safety=Safety.READ_ONLY
    ),
    partial(
        "メニュー/表示/グラフエディタ",
        "get_screen",
        "get_clip",
        issue=350,
        note=_GRAPH,
        safety=Safety.READ_ONLY,
    ),
    same("メニュー/表示/トラックを高く", "set_track_height"),
    same("メニュー/表示/トラックを低く", "set_track_height"),
    same("メニュー/表示/トラックの高さを戻す", "set_track_height"),
    read_only(
        "メニュー/表示/画面配置を初期に戻す", _LAYOUT, "layout.docks", "preferences.dock_tabs"
    ),
    read_only("メニュー/表示/ショートカットの設定…", _SHORTCUTS, "shortcuts"),
    read_only("メニュー/表示/エクスプローラー", _LAYOUT, "layout.docks.explorer.visible"),
    read_only("メニュー/表示/メモの帯", _SETTINGS, "preferences.note_strip"),
    same("メニュー/表示/メモの一覧…", "list_notes", note=_NOTE_LIST, safety=Safety.READ_ONLY),
    read_only("メニュー/表示/設定…", _SETTINGS, "preferences"),
    missing(
        "メニュー/再生/再生 / 停止",
        338,
        _PLAYING,
        Safety.READ_ONLY,
    ),
    read_only("メニュー/ヘルプ/使い方", _HELP, "help.manual"),
    read_only("メニュー/ヘルプ/不具合・要望を送る", _HELP, "help.report"),
    # 診断情報（#516）は人が中身を確かめて保存する物 AI は作らず、置き場の設定を読むだけ
    read_only(
        "メニュー/ヘルプ/診断情報を作る…", _HELP, "help.diagnostics", "preferences.report_folder"
    ),
    read_only(
        "メニュー/ヘルプ/更新を確かめる…",
        _UPDATE,
        "update.checks",
        "update.checking",
        "update.ready_version",
        "preferences.update_check",
    ),
    read_only("メニュー/ヘルプ/前の版に戻す…", _UPDATE, "update.can_roll_back", "version"),
    read_only("メニュー/ヘルプ/バージョン情報…", _HELP, "version"),
    # --- タイムラインの右クリック クリップの上 ---
    same("タイムラインの右クリック/再生ヘッドで分割", "split_clip"),
    same(
        "タイムラインの右クリック/コピー",
        "copy_clips",
        note=_COPY_NOTE,
        safety=Safety.READ_ONLY,
    ),
    same("タイムラインの右クリック/切り取り", "cut_clips"),
    same(
        "タイムラインの右クリック/貼り付け（再生ヘッドの位置）",
        "paste_clips",
        "duplicate_clips",
        note=_PASTE_NOTE,
    ),
    same("タイムラインの右クリック/挿入して貼り付け", "paste_clips", note=_INSERT_NOTE),
    same("タイムラインの右クリック/削除", "delete_clips", "delete_clip"),
    same("タイムラインの右クリック/削除して詰める", "delete_clips", "delete_clip"),
    same("タイムラインの右クリック/グループ化", "group_clips"),
    same("タイムラインの右クリック/グループ解除", "ungroup_clips"),
    # 音量とミックス（#329） 2026-10-17 に利用者が右クリックに足すと決めた 人も AI も
    # core/mixing.py の同じ計算を通る
    same("タイムラインの右クリック/BGM を声に合わせて下げる…", "duck_audio"),
    same("タイムラインの右クリック/音量を基準にそろえる…", "normalize_loudness"),
    # 強調の動き（#331） 2026-10-18 利用者の決定で右クリックに足した AI と同じ所を通す
    same("タイムラインの右クリック/強調の動きを付ける…", "emphasize"),
    # 速度とつなぎ目（#332） 2026-10-18 利用者の決定で右クリックに足した AI と同じ命令を通す
    # 無音カットの窓の「つなぎ目も処理する」は jet_cut の smooth と同じ（窓の中の欄なので行は無い）
    same("タイムラインの右クリック/速度を変える…", "set_speed"),
    same("タイムラインの右クリック/つなぎ目を目立たなくする…", "smooth_cuts"),
    # 色と雑音の自動補正（#336） 2026-10-20 利用者の決定で右クリックに足した AI と同じ計算
    # （ai/auto_fix.py）を通す
    same("タイムラインの右クリック/色を自動で整える…", "auto_color"),
    same("タイムラインの右クリック/ノイズを自動で減らす…", "reduce_noise"),
    same("タイムラインの右クリック/シーンを開く", "set_active_scene", safety=Safety.READ_ONLY),
    same("タイムラインの右クリック/このコマで止める", "freeze_frame"),
    same(
        "タイムラインの右クリック/この設定を素材の既定にする",
        "set_media_defaults",
        note="作品の中の既定だけ ほかの作品の分（本人の置き場）は人だけ アプリ自身の設定は"
        "AI は読むだけ（#350 の決定）",
    ),
    same("タイムラインの右クリック/エフェクトを追加/*/*", "add_effect"),
    hidden("タイムラインの右クリック/エイリアスとして保存…", _LIBRARY),
    partial(
        "タイムラインの右クリック/線に不透明度を出す",
        "get_clip",
        issue=350,
        note=_LINE,
        safety=Safety.READ_ONLY,
    ),
    partial(
        "タイムラインの右クリック/線に音量を出す",
        "get_clip",
        issue=350,
        note=_LINE,
        safety=Safety.READ_ONLY,
    ),
    # --- タイムラインの右クリック 空いた所 ---
    same("タイムラインの右クリック/フィルタを置く", "add_filter", note="track_id を渡す"),
    same("タイムラインの右クリック/追加/テキスト", "add_text"),
    same("タイムラインの右クリック/追加/図形", "add_shape"),
    same("タイムラインの右クリック/追加/場面切り替え", "add_transition"),
    same("タイムラインの右クリック/追加/フィルタ", "add_filter"),
    same("タイムラインの右クリック/追加/グループ制御", "add_group_control"),
    same("タイムラインの右クリック/追加/カメラ制御", "add_camera_control"),
    same("タイムラインの右クリック/追加/ランダム小物配置", "add_random_props"),
    same("タイムラインの右クリック/追加/モデルファイル", "add_model_file"),
    same("タイムラインの右クリック/追加/風景/*", "add_scenery", note="kind で種類を選ぶ"),
    same(
        "タイムラインの右クリック/追加/カスタムオブジェクト/*",
        "add_custom_object",
        note="AviUtl の .obj を置く 一覧は list_custom_objects",
    ),
    partial(
        "タイムラインの右クリック/追加/エイリアス/管理…（見本で選ぶ・名前や分類を変える・消す）",
        "place_alias",
        issue=350,
        note=f"一覧から選んで置くのは place_alias {_LIBRARY}",
    ),
    same(
        "タイムラインの右クリック/追加/エイリアス/*/*",
        "place_alias",
        "place_template",
        note="保存したエイリアスは place_alias、AviUtl・YMM4 のテンプレートの棚は place_template",
    ),
    same(
        "タイムラインの右クリック/追加/エイリアス/保存したもの/*/*",
        "place_alias",
        note="保存したエイリアスの分類が 2 つ以上あると、分類ごとの段に並ぶ",
    ),
    same("タイムラインの右クリック/追加/シーン/*", "place_scene"),
    # --- タイムラインの右クリック トラック・範囲 ---
    same("タイムラインの右クリック/〔トラック〕 をミュート", "set_track_state"),
    same("タイムラインの右クリック/〔トラック〕 をソロ", "set_track_state"),
    same("タイムラインの右クリック/〔トラック〕 をロック", "set_track_state"),
    same("タイムラインの右クリック/〔トラック〕 の高さを戻す", "set_track_height"),
    same("タイムラインの右クリック/〔トラック〕 の名前を変更…", "rename_track"),
    same(
        "タイムラインの右クリック/範囲を解除",
        "set_work_area",
        note="書き出し範囲（ワークエリア） clear を真にする",
    ),
    # --- タイムラインの右クリック 目盛りの目印（#330） ---
    same("タイムラインの右クリック/ここにマーカーを置く", "add_markers"),
    same("タイムラインの右クリック/マーカーの名前を変更…", "update_marker"),
    same("タイムラインの右クリック/マーカーを削除", "delete_markers"),
    # --- メモ（#690） 目盛りの右クリックと、目盛りの上のメモの帯 ---
    same("タイムラインの右クリック/ここにメモを置く…", "add_notes"),
    same("タイムラインの右クリック/書き出し範囲をメモにする…", "add_notes", note=_NOTE_RANGE),
    same(
        "タイムラインの右クリック/メモの一覧…",
        "list_notes",
        note=_NOTE_LIST,
        safety=Safety.READ_ONLY,
    ),
    same("メモの帯の右クリック/ここにメモを置く…", "add_notes"),
    same("メモの帯の右クリック/書き出し範囲をメモにする…", "add_notes", note=_NOTE_RANGE),
    same("メモの帯の右クリック/メモを直す…", "update_note"),
    hidden(
        "メモの帯の右クリック/AI に読ませる",
        "AI に読ませるかを決めるのは本人だけ（#691） AI が変えられると、読ませないと決めたメモを自分で"
        "読めるようにできる",
    ),
    same("メモの帯の右クリック/メモを削除", "delete_notes"),
    same(
        "メモの帯の右クリック/メモの一覧…", "list_notes", note=_NOTE_LIST, safety=Safety.READ_ONLY
    ),
    same(
        "メモの帯/メモ｜メモの一覧を開く メモは動画にも書き出しにも出ない",
        "list_notes",
        note=_NOTE_LIST,
        safety=Safety.READ_ONLY,
    ),
    same("メモの一覧/再生ヘッドに置く…", "add_notes"),
    same("メモの一覧/直す…", "update_note"),
    same("メモの一覧/削除", "delete_notes"),
    hidden("メモの一覧/閉じる", "窓を閉じるだけで、作品も設定も変えない"),
    same("タイムラインの右クリック/トラックを追加/映像トラック", "add_track"),
    same("タイムラインの右クリック/トラックを追加/音声トラック", "add_track"),
    same(
        "タイムラインの右クリック/トラックを追加/エフェクトトラック（フィルタ用）",
        "add_track",
        note=_EFFECT_TRACK_NOTE,
    ),
    same("タイムラインの右クリック/レイヤーを追加", "add_track"),
    same(
        "タイムラインの右クリック/トラックを削除（〔トラック〕）",
        "remove_track",
        note="空のトラックだけ（画面と同じ） 取り消し 1 回で戻る",
    ),
    # --- タイムラインの〔＋ トラック追加〕 ---
    same("タイムラインの〔＋ トラック追加〕/映像トラック", "add_track"),
    same("タイムラインの〔＋ トラック追加〕/音声トラック", "add_track"),
    same(
        "タイムラインの〔＋ トラック追加〕/エフェクトトラック（フィルタ用）",
        "add_track",
        note=_EFFECT_TRACK_NOTE,
    ),
    same("タイムラインの〔＋ トラック追加〕/レイヤー", "add_track"),
    # --- プレビューの右クリック ---
    same(
        "プレビューの右クリック/静止画を保存…",
        "save_snapshot",
        note=_SNAPSHOT_NOTE,
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "プレビューの右クリック/静止画を素材にする",
        "snapshot_to_media",
        note=_STILL_NOTE,
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "プレビューの右クリック/静止画をタイムラインへ置く",
        "snapshot_to_media",
        note=_STILL_NOTE,
        safety=Safety.IRREVERSIBLE,
    ),
    same(
        "プレビューの右クリック/静止画をコピー",
        "copy_snapshot",
        note=_OS_COPY_NOTE,
        safety=Safety.READ_ONLY,
    ),
    partial(
        "プレビューの右クリック/カメラから見た絵",
        "preview_frame",
        issue=350,
        note=_CAMERA_LOOK,
        safety=Safety.READ_ONLY,
    ),
    partial(
        "プレビューの右クリック/正面から見た絵（カメラ無し）",
        "preview_frame",
        issue=350,
        note=_CAMERA_LOOK,
        safety=Safety.READ_ONLY,
    ),
    # --- シーンの帯 ---
    same("シーンの帯/新規｜空のシーンを作って開く", "add_scene"),
    same("シーンの帯/名前…｜開いているシーンの名前を変える", "rename_scene"),
    same(
        "シーンの帯/削除｜開いているシーンを消す（どこにも置かれていないときだけ）",
        "remove_scene",
    ),
    same(
        "シーンの帯/置く｜ほかのシーンを、再生ヘッドの位置へ 1 本のクリップとして置く",
        "place_scene",
    ),
    read_only("シーンの帯/磁石（吸着）", _SETTINGS, "preferences.timeline_snap"),
    read_only(
        "シーンの帯/再生ヘッドの吸い付き（目盛りで動かすとき 掴んだ後に Shift で一時的に外す）",
        _SETTINGS,
        "preferences.playhead_snap",
    ),
    # --- 再生の操作 ---
    same("再生の操作/先頭へ (Home)", "seek", safety=Safety.READ_ONLY),
    same("再生の操作/1 フレーム戻る (←)", "seek", safety=Safety.READ_ONLY),
    missing(
        "再生の操作/再生 / 停止 (Space)",
        338,
        _PLAYING,
        Safety.READ_ONLY,
    ),
    same("再生の操作/1 フレーム進む (→)", "seek", safety=Safety.READ_ONLY),
    same("再生の操作/末尾へ (End)", "seek", safety=Safety.READ_ONLY),
    # --- 素材一覧 ---
    same("素材一覧/読み込み…", "import_media"),
    same("素材一覧/タイムラインへ", "place_media"),
    read_only(
        "素材一覧/一覧｜名前・長さ・大きさを 1 行ずつ並べる", _SETTINGS, "preferences.media_view"
    ),
    read_only("素材一覧/アイコン｜サムネイルを大きく並べる", _SETTINGS, "preferences.media_view"),
    # 素材の意味検索（#326） 人の入口 窓の中の検索の欄から、AI と同じ引き方で引く
    same(
        "素材一覧/探す…｜素材の字幕と場面の説明から、言葉を含む所を探す",
        "search_media",
        safety=Safety.READ_ONLY,
    ),
    same("素材一覧の右クリック/タイムラインへ置く", "place_media"),
    same("素材一覧の右クリック/字幕を起こす…", "transcribe"),
    hidden("素材一覧の右クリック/ファイルの場所を開く", _OUTSIDE),
    same(
        "素材一覧の右クリック/素材の既定を消す",
        "set_media_defaults",
        note="clear で消す 作品の中の既定だけ ほかの作品の分は人だけ",
    ),
    same(
        "素材一覧の右クリック/プールから外す",
        "remove_media",
        note="使っていない素材だけ ファイルは消さない 取り消し 1 回で戻る",
    ),
    # --- エクスプローラー（#520 #521 #522） 登録したフォルダの素材 ---
    # 登録と外しは本人の設定（どのフォルダを AI に見せるかも本人が決める #350 の決定）
    read_only(
        "エクスプローラー/登録…｜フォルダを分類（効果音・BGM・動画・画像など）を付けて登録する",
        _SETTINGS,
        "preferences.explorer_folders",
    ),
    read_only(
        "エクスプローラー/外す｜選んだ登録したフォルダの登録を外す ファイルは消さない",
        _SETTINGS,
        "preferences.explorer_folders",
    ),
    same(
        "エクスプローラー/読み直す｜フォルダの中を見直す 後から足したファイルを一覧へ出す",
        "search_library",
        note="search_library は呼ぶたびにフォルダを見直す 見るのは AI に使わせる分類のフォルダだけ",
        safety=Safety.READ_ONLY,
    ),
    # 表示の切り替え（一覧とアイコン）は本人の好みで覚える 中身は search_library で読める
    read_only(
        "エクスプローラー/一覧｜名前・長さ・大きさなどを列に並べる 見出しで並べ替える",
        _SETTINGS,
        "preferences.explorer_view",
    ),
    read_only(
        "エクスプローラー/アイコン｜見本の絵と波形を大きく並べる",
        _SETTINGS,
        "preferences.explorer_view",
    ),
    # 下見の再生 AI は音を聞けず動きも見られない（作品の再生の行と同じ）
    hidden(
        "エクスプローラー/再生｜選んだファイルを下見で再生する・止める（Space）",
        "AI は音を聞けず動きも見られない 長さと頭の 1 分の大きさは search_library で読む"
        " 決定の 5 つに当たらず未決",
    ),
    same(
        "エクスプローラー/タイムラインへ｜選んだファイルを読み込んで再生位置へ置く"
        " 取り消し 1 回で戻る",
        "place_media",
        "place_sound",
        note=(
            "library_file_id で取り込んで置く AI が使えるのは本人が AI に使わせると選んだ分類の"
            "フォルダの物だけ（既定は効果音と BGM）"
        ),
    ),
    same(
        "エクスプローラーの右クリック/タイムラインへ置く",
        "place_media",
        "place_sound",
        note="library_file_id で取り込んで置く 使えるのは AI に使わせる分類のフォルダの物だけ",
    ),
    same(
        "エクスプローラーの右クリック/素材一覧へ読み込む",
        "import_media",
        note="library_file_ids と pool_only で素材一覧へ入れるだけにする 取り消し 1 回で戻る",
    ),
    hidden("エクスプローラーの右クリック/エクスプローラーで開く", _OUTSIDE),
    # 右側でフォルダを辿る（#554） 見る場所を移すだけで作品は変えない AI は search_library で
    # 登録したフォルダを下まで探すので、1 段ずつ辿る口は要らない
    hidden(
        "エクスプローラー/上へ｜1 つ上のフォルダへ戻る（Backspace） "
        "登録したフォルダとお気に入りのフォルダより上へは出ない",
        _BROWSE,
    ),
    hidden("エクスプローラー/*｜押すとこの段へ戻る", _BROWSE),
    hidden("エクスプローラーのフォルダの右クリック/開く", _BROWSE),
    read_only(
        "エクスプローラーのフォルダの右クリック/お気に入りに入れる",
        _SETTINGS,
        "preferences.explorer_favorite_paths",
    ),
    read_only(
        "エクスプローラーのフォルダの右クリック/お気に入りから外す",
        _SETTINGS,
        "preferences.explorer_favorite_paths",
    ),
    # お気に入り（本人の要望 2026-11-24） 作品ではなく本人の側に覚えるアプリ自身の設定（#350）
    # AI は search_library の favorite と favorites_only で読む
    read_only(
        "エクスプローラーの右クリック/お気に入りに入れる",
        _SETTINGS,
        "preferences.explorer_favorite_paths",
    ),
    read_only(
        "エクスプローラーの右クリック/お気に入りから外す",
        _SETTINGS,
        "preferences.explorer_favorite_paths",
    ),
    read_only(
        "エクスプローラーの木の右クリック/お気に入りに入れる",
        _SETTINGS,
        "preferences.explorer_favorite_paths",
    ),
    read_only(
        "エクスプローラーの木の右クリック/お気に入りから外す",
        _SETTINGS,
        "preferences.explorer_favorite_paths",
    ),
    # --- 字幕パネル ---
    same("字幕パネル/起こす…", "transcribe"),
    same("字幕パネル/整形…", "clean_subtitles"),
    same(
        "字幕パネル/話者を分ける…｜誰が話しているかを見分けて字幕に付ける（この機械で動き、"
        "音は外へ送らない） 焼き込みは話者ごとに別のレイヤーへ入る",
        "separate_speakers",
        note="窓の〔部品を入れる〕は人だけ（部品の導入はアプリ自身の操作 #350 の決定）",
    ),
    same(
        "字幕パネル/時刻を合わせる…｜起こした字幕の行の頭と終わりを声に合わせ、好みの分だけずらす"
        " 文言は変えない 前の版で起こした字幕が声より早く出るときに使う",
        "retime_subtitles",
    ),
    same("字幕パネル/無音カット…", "jet_cut"),
    same("字幕パネル/焼き込み", "place_subtitles"),
    same(
        "字幕パネル/選んだ行を置く｜選んだ字幕の行をテキストとしてタイムラインへ置く"
        " 選んでいなければ再生位置の 1 行",
        "place_subtitles",
    ),
    same("字幕パネル/書き出し…", "export_subtitles", safety=Safety.IRREVERSIBLE),
    same("字幕パネルの右クリック/ここへ移動", "seek", safety=Safety.READ_ONLY),
    same(
        "字幕パネルの右クリック/文字をコピー",
        "copy_subtitle_text",
        "get_subtitles",
        note=f"本文を読むのは get_subtitles {_OS_COPY_NOTE}",
        safety=Safety.READ_ONLY,
    ),
    same("字幕パネルの右クリック/テキストとして置く", "place_subtitles"),
    same("字幕パネルの右クリック/再生ヘッドで分割", "split_subtitle"),
    same("字幕パネルの右クリック/次と結合", "merge_subtitles"),
    same("字幕パネルの右クリック/削除", "delete_subtitle"),
    same("字幕パネルの右クリック/話者の名前を変える…", "rename_speaker"),
    # --- 設定パネル ---
    same(
        "設定パネル/欄の値",
        "set_param",
        "add_keyframe",
        "set_volume",
        note=(
            "中身・エフェクト・縁取りの層の値 クリップ自身の欄は下の行（set_clip_property）"
            " 音量とパンの欄は set_volume でも変えられる（何本かまとめて dB で動かす #329）"
        ),
    ),
    # クリップ自身の欄 SetClipProperty で変わる set_param では型が合わない（再生速度は分数）
    same("設定パネル/クリップ自身の欄/blend_mode", "set_clip_property", note="合成モード"),
    same("設定パネル/クリップ自身の欄/speed", "set_clip_property", note="再生速度"),
    same("設定パネル/クリップ自身の欄/source_in", "set_clip_property", note="再生開始位置"),
    same("設定パネル/クリップ自身の欄/clip_to_below", "set_clip_property", note="クリッピング"),
    same("設定パネル/クリップ自身の欄/native_size", "set_clip_property", note="画素で置く"),
    same("設定パネル/クリップ自身の欄/group_target", "set_clip_property", note="グループの対象"),
    same("設定パネル/エフェクトを追加…", "add_effect"),
    # 素材の既定の入口（#556） 右クリックと同じ口を通る
    same(
        "設定パネル/この設定を素材の既定にする｜このクリップの位置・大きさ・音量・頭のずれを素材に"
        "覚え、次にこの素材を置くときの初めの値にする（タイムラインの右クリックと同じ）"
        " 取り消しで戻る",
        "set_media_defaults",
        note="作品の中の既定だけ ほかの作品の分（本人の置き場）は人だけ アプリ自身の設定は"
        "AI は読むだけ（#350 の決定）",
    ),
    same(
        "設定パネル/素材の既定を消す｜この素材の置き方の既定を消す（素材一覧の右クリックと同じ）"
        " 取り消しで戻る まだ覚えていない素材では押せない",
        "set_media_defaults",
        note="clear で消す 作品の中の既定だけ ほかの作品の分は人だけ",
    ),
    partial(
        "設定パネル/プリセット…｜選んでいるクリップの見た目を保存し、ほかのクリップへ当てる",
        "apply_preset",
        issue=350,
        note=f"当てるのは apply_preset {_LIBRARY}",
    ),
    same(
        "設定パネル/有効｜この組の欄を掛けるかどうか 無効にすると既定の置き方・鳴り方に戻る",
        "set_effect_enabled",
        note="組の欄の ID を effect_ids にまとめて渡す",
    ),
    same("設定パネル/有効｜掛ける前と後を見比べる", "set_effect_enabled"),
    same("設定パネル/▲｜順番を変える 掛ける順で結果が変わる", "move_effect"),
    same("設定パネル/▼｜順番を変える 掛ける順で結果が変わる", "move_effect"),
    same("設定パネル/✕｜このエフェクトを外す", "remove_effect"),
    same(
        "設定パネル/◆｜再生位置のキーを打つ・消す",
        "add_keyframe",
        "remove_keyframe",
        note="打つのは add_keyframe、消すのは remove_keyframe",
    ),
    same(
        "設定パネル/◀｜前のキーへ再生位置を動かす",
        "seek_keyframe",
        safety=Safety.READ_ONLY,
    ),
    same(
        "設定パネル/▶｜次のキーへ再生位置を動かす",
        "seek_keyframe",
        safety=Safety.READ_ONLY,
    ),
    same("設定パネル/解除", "set_clip_property", note="止めた絵を解く（hold_at を null）"),
    same(
        "設定パネル/画面に合わせる｜画素で置くのをやめ、拡大率を 100% に戻して画面に収めます"
        "（取り消しで戻せます）",
        "set_clip_property",
        note="小さく入った動画に出る（#494） native_size を偽に（拡大率は set_param で 100 に）",
    ),
    same(
        "設定パネル/組み方を「標準」にする｜組み方を「標準」に変えて、この欄を使えるようにします"
        "（取り消しで戻せます）",
        "use_standard_layout",
        note="AviUtl2 の組み方のテキストの灰色の欄に出る（#301） 選んだ何本かを 1 回で切り替える",
    ),
    same(
        "設定パネル/＋ 縁取りを追加｜今の縁の外側に縁取りを足します"
        " 上の層ほど手前に描き、太さは字の輪郭から数えます",
        "add_stroke",
    ),
    same("設定パネル/有効｜この縁取りを描くかどうか 消さずに隠して見比べる", "set_stroke_enabled"),
    same("設定パネル/▲｜上へ（手前に描く）", "move_stroke"),
    same("設定パネル/▼｜下へ（奥に描く）", "move_stroke"),
    same(
        "設定パネル/効果｜この縁取りだけにエフェクトを掛ける（ぼかし・グロー・色など）",
        "add_effect",
    ),
    same("設定パネル/✕｜この縁取りを外す 掛けたエフェクトも一緒に外れる", "remove_stroke"),
    *(
        same(
            f"設定パネル/{arrow}｜{place}へ揃える（見えている範囲の端を画面の端へ付ける）",
            "align_clip",
            note="枠は画面と同じくプレビューの今のコマから取る",
        )
        for arrow, place in (
            ("↖", "左上"),
            ("↑", "上の中央"),
            ("↗", "右上"),
            ("←", "左の中央"),
            ("●", "中央"),
            ("→", "右の中央"),
            ("↙", "左下"),
            ("↓", "下の中央"),
            ("↘", "右下"),
        )
    ),
    same("設定パネルの〔エフェクトを追加…〕/*/*", "add_effect"),
    same("設定パネルの〔エフェクトを追加…〕/前の場面へ/*/*", "add_effect", note=_AFTER_NOTE),
    same("設定パネルの〔エフェクトを追加…〕/後の場面へ/*/*", "add_effect", note=_AFTER_NOTE),
    hidden("設定パネルの〔プリセット…〕/この見た目を保存…", _LIBRARY),
    partial(
        "設定パネルの〔プリセット…〕/管理…（見本で選ぶ・名前や分類を変える・消す）",
        "apply_preset",
        issue=350,
        note=f"一覧から選んで当てるのは apply_preset {_LIBRARY}",
    ),
    same(
        "設定パネルの〔プリセット…〕/*/*",
        "apply_preset",
        note="保存したプリセットを当てる（分類ごとの一覧） 当て方は本人の設定のまま",
    ),
    same("設定パネルの縁取りの〔効果〕/*/*", "add_effect", note="stroke_id を渡す"),
    same("設定パネルの ◆ の右クリック/アニメーションを解除", "clear_keyframes"),
    partial(
        "設定パネルの ◆ の右クリック/グラフエディタで開く",
        "get_clip",
        issue=350,
        note=_GRAPH,
        safety=Safety.READ_ONLY,
    ),
)

#: 画面のメニュー・右クリック・ボタンに当たらない道具と、その訳 道具を足して、台帳の
#: どの行にも当たらないときはここへ書く 書かないと ``tests/ai/test_operation_ledger.py`` が落ちる
READING = "人が画面を見て分かることを読む道具"
_GESTURE = "画面ではドラッグや表の書き込みで行う 台帳はメニュー・右クリック・ボタンだけを数える"
AI_ONLY: dict[str, str] = {
    # 範囲を全部のトラックから切る（#413） 画面では範囲の頭と終わりで割って消す 画面の手順の
    # 道具（split_clip delete_clip）は台帳の行にある
    "cut_range": "画面では分割と削除を組み合わせる 層がずれないよう 1 回で切れる口を足した",
    # 言いよどみ（#414） 人は字幕パネルで語を見て、分割と削除で詰める（台帳の行にある操作）
    "cut_fillers": (
        "画面では字幕パネルで語を見て、分割と削除で詰める 言いよどみを語の時刻からまとめて探して"
        "詰める口は AI の道具だけ"
    ),
    "get_project": READING,
    "list_media": READING,
    "list_tracks": READING,
    "list_clips": READING,
    "get_selection": READING,
    "list_effects": READING,
    "get_history": READING,
    # 途中で止まった指示の引き継ぎ（#346） 人は AI のパネルの引き継ぎの欄で読む
    # 欄の〔コピー〕〔続きを頼む〕はパネルの外のメニュー・右クリック・ボタンの操作ではない
    "get_handoff": READING,
    "preview_frame": READING,
    "contact_sheet": READING,
    "preview_range": READING,
    # 完成物の検査（#337） 人は再生して目と耳で確かめる 画面に同じ入口は無い
    # ステータスバーの〔止める〕は走っている検査を止めるだけで、検査を始める操作ではない
    "check_output": READING,
    # 音の推移と見分け（#322）・音量の推移のグラフ（#338） 人は再生して耳で聞き、タイムラインの
    # 波形を目で見る 数の並びとグラフの画像を返す入口は画面に無い
    "analyze_audio": READING,
    # 語の境目（#420） 人は再生して耳で聞き、波形を見て切る 語の時刻と切ってよい位置を返す入口は
    # 画面に無い
    "word_boundaries": READING,
    "heard_words": READING,
    "audio_graph": READING,
    # 場面の切り替わり（#319） 人は再生して目で見つける物を、フレーム間の差の一覧で読む
    # 読むだけ（Safety.READ_ONLY）で、画面のメニュー・右クリック・ボタンに同じ入口は無い
    "detect_scenes": READING,
    # 場面の説明（#326） 人は素材の絵を見れば中身が分かり、説明を書いて覚える入口は要らない
    # AI は場面の絵を見て説明を作り、覚えた説明を search_media で引く（人も〔探す…〕で引ける）
    "media_scene_sheet": READING,
    "remember_scene_descriptions": (
        "AI が場面の絵を見て作った説明を、素材の解析の控えに覚える 人は絵を見れば分かるので、"
        "画面に同じ入口は無い 作品は変えない"
    ),
    # 盛り上がり（#325） 人は再生して目と耳で見つける物を、笑い声・音量の山・動きの点で読む
    # 読むだけで、画面のメニュー・右クリック・ボタンに同じ入口は無い
    "find_highlights": READING,
    # 画面の中の文字と顔の位置（#324） 人は再生して目で読む物を、場面ごとに数枚調べた一覧で読む
    # 読むだけで、画面のメニュー・右クリック・ボタンに同じ入口は無い
    "detect_text": READING,
    "detect_faces": READING,
    "list_scenes": READING,
    # 目印とチャプター（#330） 人は目盛りの旗を見て読む 目次の文は画面に同じ入口が無い
    "list_markers": READING,
    # 保存した見た目と棚の一覧（#328） 人は〔プリセット…〕と〔追加〕→〔エイリアス〕のメニューで
    # 名前を見て選ぶ 一覧を読むだけで、当てる・置くのは台帳の行の道具
    "list_looks": READING,
    # カスタムオブジェクトの一覧（#349） 人は〔追加〕→〔カスタムオブジェクト〕の名前を見て選ぶ
    "list_custom_objects": READING,
    "get_chapters": READING,
    # 編集の方針（#343） 人はプロジェクト設定の窓で読み書きする 窓の欄は台帳で数えない
    # （台帳はメニュー・右クリック・パネルのボタンだけ） 方針を変える道具は置かない
    "get_style_guide": READING,
    "check_style_guide": READING,
    # 演出の密度（#470 段 1） 人は再生して目で見て、付けすぎ・足りないを感じ取る 型ごとの回数と
    # 間隔を返す入口は画面に無い 読むだけ
    "measure_direction": READING,
    # 演出のレシピ（#478） 本人は設定画面で強さとジャンルを選ぶ 決まりの一覧を返す入口は
    # 画面に無い 読むだけ
    "get_direction_recipes": READING,
    # 演出の計画（#479） AI が計画の欄に項目を出し、人が外して〔付ける〕を押す 作品は
    # 変えない（付けるのは人のボタン） 計画の欄のボタンは台帳で数えない
    "propose_direction": "AI が演出の計画を AI のパネルの計画の欄へ出す 画面に同じ入口は無い",
    "get_direction_plan": "人が AI のパネルの演出の計画を見て分かることを読む",
    "transcription_status": READING,
    "select_clip": _GESTURE,
    "select_clips": _GESTURE,
    # トラックの並べ替え（#349） 画面では見出しをつかんでドラッグする
    "move_track": _GESTURE,
    "trim_clip": _GESTURE,
    "move_clip": _GESTURE,
    "move_clips": _GESTURE,
    "set_subtitle_text": _GESTURE,
    # 字幕パネルの話者の列の書き換え（#323）
    "set_subtitle_speaker": _GESTURE,
    "replace_subtitle_text": "字幕と、字幕から置いたテキストをまとめて直す 画面に同じ入口は無い",
    "ask_user": "AI から利用者へ尋ねる",
    # 長い作業の計画（#340） AI が自分の作業の段取りを AI のパネルへ書き、読む 作品は変えない
    # 人は欄を見て〔区切りで止める〕〔続ける〕を押す（AI のパネルのボタンは台帳で数えない）
    "set_plan": "AI が長い作業の目標と手順を AI のパネルの計画の欄へ書く 画面に同じ入口は無い",
    "update_plan_step": "AI が計画の手順の進み具合を書く 画面に同じ入口は無い",
    "get_plan": "人が AI のパネルの計画の欄を見て分かることを読む（止めた所から続ける）",
    "export_status": READING,
    # 持ち出し用パッケージ（#423）の様子 人はステータスバーの進み具合と終わりの知らせで見る
    "package_status": READING,
    "cancel_export": (
        "AI が始めた書き出しを止める 画面ではステータスバーの〔中止〕（台帳はメニュー・"
        "右クリック・パネルのボタンだけを数え、ステータスバーは数えない）"
    ),
    # BGM と効果音を置く（#329） 画面では素材をドラッグして置き、右端を詰める
    "place_sound": _GESTURE,
    # ナレーション（#335） 声の一覧はエンジンのアプリで見る物で、画面に同じ入口は無い
    # 設定の窓の〔声の一覧を読む〕は既定の声を選ぶ欄の中の釦（台帳は窓の欄を数えない）
    "list_voices": READING,
}


def counts() -> dict[Status, int]:
    """状態ごとの行の数 PR の本文と #298 の棚卸しに書く数"""
    tally = Counter(entry.status for entry in LEDGER)
    return {status: tally[status] for status in Status}
