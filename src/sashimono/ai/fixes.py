"""検査で見つけた問題を AI が直して調べ直す繰り返し（#339 C3）

2026-10-20 に本人が決めた作り

- 直すのは今ある道具のまま（:data:`FIXES` の表が、問題ごとにどの道具で直すかを持つ）
- 回数を数えて上限で止めるのはアプリ（``check_output`` が数え、ブリッジが上限の後の編集を断る）
  AI への説明（``ai/session.py``）は手順を言うだけで、回数を守るかを AI 任せにしない
- 直してから調べ直すと 1 回 上限は本人の設定（``Preferences.ai_fix_rounds`` 既定 3 0 は調べるだけ）
- 直す回ごとに「AI: 検査の直し（n 回目）」の段へ分け、人が Ctrl+Z 1 回でその回だけを戻せる

表の扱いは 4 つ 自動で直す物でも「変更を自動で承認」が切れていれば今までどおり 1 回ずつ確かめる

| 扱い | 値 | AI がすること |
|---|---|---|
| 自動で直す | ``auto`` | 道具で直し、絵か検査で確かめる |
| 尋ねる | ``ask`` | 直す前に人に尋ねる（詰める・削るなど、作品の時刻や中身が変わる） |
| 人へ渡す | ``handoff`` | 直さずに、何がどこにあるかを人へ伝える（直す道具が無い・中身の判断） |
| 直さない | ``leave`` | わざとのことが多い（頭と終わりのフェード・流れるテロップ） |

Qt を知らない（試験から偽のホストで動かす）
"""

from __future__ import annotations

import weakref
from collections.abc import Mapping
from dataclasses import dataclass

from sashimono.core.commands import Author, Document
from sashimono.core.i18n import fill_later
from sashimono.core.mixing import DEFAULT_PEAK_CEILING_DB
from sashimono.engine.checks.report import HIGH, LOW, MEDIUM
from sashimono.engine.checks.scan import (
    BLACK,
    CLIPPING,
    FREEZE,
    LENGTH,
    LOUDNESS,
    MISSING_GLYPH,
    SILENCE,
    SUBTITLE_TIMING,
    SUBTITLE_WORDS,
    TEXT_OVERFLOW,
    WORD_CUT,
)

__all__ = [
    "ASK",
    "AUTO",
    "FIXES",
    "FIX_ACTIONS",
    "FIX_ROUNDS_RANGE",
    "HANDOFF",
    "LEAVE",
    "PASSES_AFTER_LIMIT",
    "CheckTicket",
    "Fix",
    "FixRound",
    "FixStop",
    "current_round",
    "fix_for",
    "fix_label",
    "fix_stop",
    "fixes_closed",
    "leave_after_limit",
    "refuse_after_limit",
    "settle_check",
    "start_check",
]

AUTO = "auto"
ASK = "ask"
HANDOFF = "handoff"
LEAVE = "leave"
FIX_ACTIONS = (AUTO, ASK, HANDOFF, LEAVE)

#: 直す回数の上限の範囲（本人の設定） 10 を超えて回す訳は無く、止まらない繰り返しは費用だけが増える
FIX_ROUNDS_RANGE = (0, 10)

#: 音割れのうち、混ぜた音が最大を超えた物（下げれば消える）と、素材の音が割れている物（下げても
#: 割れは残る）を分ける印 ``engine/checks/scan.py`` が程度の数（measure）に入れる
_MIXED = "mixed"
_SOURCE = "source"

#: 音量が足りないのに、音の山が天井に当たっている物（同じだけ上げる道具ではもう上がらない）を
#: 分ける印
_AT_CEILING = "at_ceiling"
#: 天井に当たっているが、リミッターで山を抑えればまだ上げられる物（#414 本人の設定が入りで、
#: 鳴るクリップにまだリミッターが積まれていない）
_LIMITABLE = "limitable"
#: シーンの中のクリップの問題を分ける印（切れ目・字幕・はみ出し・無い字）
_INSIDE_SCENE = "inside_scene"
#: 字幕の時刻のずれのうち、焼き込んだ字幕か人が直した行（#414） 合わせ直すと焼き直しが要るか、
#: 人がわざと決めた時刻を戻すことになる
_HELD = "held"
#: 山がこれより天井に近ければ天井に当たっていると読む（dB） 測りと丸めの差
_CEILING_SLACK_DB = 0.05


@dataclass(frozen=True, slots=True)
class Fix:
    """問題 1 つの直し方 ``tools`` は使う道具の名前（``ai/operations.py`` の ``Operation.name``）"""

    action: str
    tools: tuple[str, ...]
    how: str

    def as_dict(self) -> dict[str, object]:
        return {"action": self.action, "tools": list(self.tools), "how": self.how}


_RAISE_BLOCKED = (
    "音の山が天井に当たっていて、全部を同じだけ上げる normalize_loudness ではもう上がらない"
    " 山の出る音のクリップだけを set_volume で下げてから normalize_loudness を呼ぶか、"
    "基準に届かないまま進めるかを人に尋ねる"
)

_RAISE_WITH_LIMITER = (
    "音の山が天井に当たっている normalize_loudness が音のクリップの最後にリミッターを積んで山だけを"
    "抑え、基準まで上げる（limiter_db に抑えた量） それでも reached が false なら、山の出る音の"
    "クリップだけを set_volume で下げるか、基準に届かないまま進めるかを人に尋ねる"
)

_TEXT_IN_SCENE = (
    "シーンの中の文字で、今のタイムラインの set_param では届かない set_active_scene でシーンを"
    "開いて clip_ids のクリップを直すか、シーンを置いたクリップ（in_scene_clip）を動かすかを"
    "人に伝える"
)

#: 種類と程度ごとの直し方 2026-10-20 に本人が決めた表（#339 の Issue の本文）
#: 音割れだけは程度が 1 つなので、混ぜた音か素材かで分ける（3 つ目の値）
#: 種類か程度を足したらここにも足す 足さないと :func:`fix_for` が人へ渡す側に倒すが、
#: 試験（``tests/ai/test_fix_loop.py``）が表の抜けとして落とす
FIXES: Mapping[tuple[str, str, str | None], Fix] = {
    (LOUDNESS, HIGH, None): Fix(
        AUTO,
        ("normalize_loudness",),
        "作品全体を基準の音量へそろえる 声と BGM の釣り合いは変わらない",
    ),
    (LOUDNESS, MEDIUM, None): Fix(
        AUTO,
        ("normalize_loudness",),
        "作品全体を基準の音量へそろえる 声と BGM の釣り合いは変わらない",
    ),
    # 通しの確かめで、auto のまま同じ道具を勧め続け、直す回数を使い切った（#413）
    # 山だけを抑えれば上がる（#414） 抑えるのは 1 度だけ（積んだ後は _AT_CEILING へ回る）
    (LOUDNESS, HIGH, _LIMITABLE): Fix(
        AUTO,
        ("normalize_loudness",),
        _RAISE_WITH_LIMITER,
    ),
    (LOUDNESS, MEDIUM, _LIMITABLE): Fix(
        AUTO,
        ("normalize_loudness",),
        _RAISE_WITH_LIMITER,
    ),
    (LOUDNESS, HIGH, _AT_CEILING): Fix(
        ASK,
        ("set_volume", "normalize_loudness"),
        _RAISE_BLOCKED,
    ),
    (LOUDNESS, MEDIUM, _AT_CEILING): Fix(
        ASK,
        ("set_volume", "normalize_loudness"),
        _RAISE_BLOCKED,
    ),
    (CLIPPING, HIGH, _MIXED): Fix(
        AUTO,
        ("normalize_loudness", "set_volume"),
        "混ぜた音が最大を超えている normalize_loudness の peak_ceiling_db か、"
        "その区間の音のクリップを set_volume の gain_db で下げる",
    ),
    (CLIPPING, HIGH, _SOURCE): Fix(
        HANDOFF,
        (),
        "素材の音が割れている 下げても割れは消えないので、録り直すか素材を替えるかは人が決める",
    ),
    (TEXT_OVERFLOW, HIGH, None): Fix(
        AUTO,
        ("set_param", "clean_subtitles"),
        "文字を小さくするか位置を内側へ寄せる（set_param） 字幕から置いた文なら clean_subtitles の"
        " max_line_chars で折り返す 直したら preview_frame で見る",
    ),
    (TEXT_OVERFLOW, MEDIUM, None): Fix(
        AUTO,
        ("set_param", "clean_subtitles"),
        "余白（安全域）の内側へ寄せる 文字を小さくするか位置を内側へ寄せる（set_param）"
        " 直したら preview_frame で見る",
    ),
    (TEXT_OVERFLOW, LOW, None): Fix(
        LEAVE, (), "動く文字（流れるテロップなど）はわざと外へ出すことが多い"
    ),
    (MISSING_GLYPH, MEDIUM, None): Fix(
        AUTO,
        ("set_param",),
        "書体に無い字が細い代わりの書体で出る set_param で match_fallback（無い字の太さをそろえる）"
        "を true にして preview_frame で見る 書体は本人の選んだ物なので替えない"
        " AviUtl2 の組み方では効かないので、その字を人に伝える",
    ),
    (MISSING_GLYPH, LOW, None): Fix(
        LEAVE, (), "代わりの書体で出るが太さはそろえてある 字の形まで揃えたいかは人が決める"
    ),
    # シーンの中の文字は、開いているタイムラインの set_param では見つからない
    (TEXT_OVERFLOW, HIGH, _INSIDE_SCENE): Fix(HANDOFF, (), _TEXT_IN_SCENE),
    (TEXT_OVERFLOW, MEDIUM, _INSIDE_SCENE): Fix(HANDOFF, (), _TEXT_IN_SCENE),
    (TEXT_OVERFLOW, LOW, _INSIDE_SCENE): Fix(
        LEAVE, (), "動く文字（流れるテロップなど）はわざと外へ出すことが多い"
    ),
    (MISSING_GLYPH, MEDIUM, _INSIDE_SCENE): Fix(HANDOFF, (), _TEXT_IN_SCENE),
    (MISSING_GLYPH, LOW, _INSIDE_SCENE): Fix(
        LEAVE, (), "代わりの書体で出るが太さはそろえてある 字の形まで揃えたいかは人が決める"
    ),
    (BLACK, HIGH, None): Fix(
        ASK,
        ("move_clips", "delete_clips"),
        "何も置いていない隙間 詰めると後ろの時刻がすべて動き、間をわざと空けたこともあるので、"
        "詰めるかを人に尋ねてから move_clips で後ろを前へ寄せる",
    ),
    (BLACK, MEDIUM, None): Fix(
        HANDOFF, (), "置いた絵が暗いか透明になっている 演出か素材の問題かは人が見て決める"
    ),
    (BLACK, LOW, None): Fix(LEAVE, (), "頭か終わりの黒 フェードの演出ならそのままでよい"),
    (FREEZE, MEDIUM, None): Fix(
        HANDOFF, (), "動画の絵が止まっている 止め絵の演出か素材の終わりかは人が見て決める"
    ),
    (FREEZE, LOW, None): Fix(LEAVE, (), "静止画・文字だけの区間 意図した止め絵ならそのままでよい"),
    (SILENCE, HIGH, None): Fix(
        HANDOFF, (), "全体が無音 音を置き忘れたか、すべて消音になっている 人に伝える"
    ),
    (SILENCE, MEDIUM, None): Fix(
        ASK,
        ("jet_cut", "place_sound"),
        "途中の無音 間の演出か録り漏れかで直し方が違うので、詰めるか（jet_cut）音を置くか"
        "（place_sound）を人に尋ねてから直す",
    ),
    (SILENCE, LOW, None): Fix(LEAVE, (), "頭か終わりの無音 フェードの演出ならそのままでよい"),
    (LENGTH, MEDIUM, None): Fix(HANDOFF, (), "どこを削るか・足すかは中身の判断なので、人に伝える"),
    # 端を数コマ動かすだけで、話の中身も全体の流れも変わらないので auto（#420）
    (WORD_CUT, HIGH, None): Fix(
        AUTO,
        ("trim_clip",),
        "言葉の途中で切れている suggested の head_delta か tail_delta を trim_clip へ渡して語の"
        "境目へ動かす suggested が無ければ word_boundaries で切ってよい位置を読む",
    ),
    # 波形が無いと語の時刻だけで動かすことになり、動かした後の検査も音を見ない（#420）
    (WORD_CUT, MEDIUM, None): Fix(
        ASK,
        ("trim_clip",),
        "語の時刻の上では途中だが、波形の解析がまだで音を確かめていない word_boundaries で切って"
        "よい位置を読み、動かすかを人に尋ねてから trim_clip で動かす",
    ),
    # シーンの中の切れ目は、置いたクリップの端を動かしても残り、窓の端の絵と音だけが変わる
    (WORD_CUT, HIGH, _INSIDE_SCENE): Fix(
        HANDOFF,
        (),
        "シーンの中のクリップの切れ目で、シーンを置いたクリップの端を動かしても直らない"
        " set_active_scene でシーンを開いて scene_clip_id のクリップを直すかを人に伝える",
    ),
    (WORD_CUT, MEDIUM, _INSIDE_SCENE): Fix(
        HANDOFF,
        (),
        "シーンの中のクリップの切れ目で、波形の解析もまだ シーンを開いて直すかを人に伝える",
    ),
    # シーンの中の焼き込みは、開いているタイムラインの道具では文字に届かない
    (SUBTITLE_WORDS, MEDIUM, _INSIDE_SCENE): Fix(
        HANDOFF,
        (),
        "シーンの中の焼き込み字幕の語が残した音に無い set_active_scene でシーンを開いて"
        " scene_clip_id の文字を直すか、シーンを置いたクリップの端を動かすかを人に伝える",
    ),
    # 行の時刻だけを声へ寄せ直す 文言も音も変わらず、取り消し 1 回で戻る（#414）
    (SUBTITLE_TIMING, MEDIUM, None): Fix(
        AUTO,
        ("retime_subtitles",),
        "字幕の行の時刻が声とずれている retime_subtitles に media_id と audio と segment_ids と、"
        "start_offset_ms と end_offset_ms（本人の設定のずらし どれも問題に書いてある値）を渡して"
        "合わせる",
    ),
    (SUBTITLE_TIMING, MEDIUM, _HELD): Fix(
        ASK,
        ("retime_subtitles",),
        "焼き込んだ字幕か、人が直した行の時刻が声とずれている 焼き込んだ字幕は合わせた後に"
        "焼き込み直しが要り、人が直した行はわざとの時刻かもしれないので、合わせるかを人に"
        "尋ねてから retime_subtitles で合わせる（引数は問題に書いてある media_id と audio と"
        " segment_ids と start_offset_ms と end_offset_ms）",
    ),
    (SUBTITLE_WORDS, MEDIUM, None): Fix(
        ASK,
        ("trim_clip", "set_subtitle_text", "set_param"),
        "字幕の文言の語が残した音に入っていない 音を伸ばすか（trim_clip）、文言を heard に合わせて"
        "直すか（set_subtitle_text 焼き込んだ字幕は set_param）を人に尋ねてから直す",
    ),
}

#: 表に無い組み合わせ 黙って直すより、人へ渡す側に倒す
_UNKNOWN = Fix(HANDOFF, (), "直し方を決めていない種類 人に伝える")

#: 直す回数の上限に達した後も通す、取り消せる編集の区分の道具（ブリッジが見る）
#: どれも作品を新しく変えない 取り消しとやり直しは前の形へ辿るだけで、人に頼まれて直しを戻すことが
#: ある 書き出しの中止は人が許した書き出しを止めるだけで、断ると AI が始めた書き出しを止められない
#: 保存と書き出しと開く・新規（#349）は取り消せない操作の道を通るので、ここに書かなくても断られない
#: 足したら docs/development.md の「検査で見つけた問題を AI が直す繰り返し」にも書く（試験が照らす）
PASSES_AFTER_LIMIT = frozenset({"undo", "redo", "cancel_export"})

#: 上限に達した後の直し方 直さずに人へ渡す
_CLOSED = "直す回数の上限に達したので、直さずに人へ伝える"

#: 使えない結果の直し方 途中までの結果や古い作品の問題とクリップ ID で直すと、調べ直しが新しい回に
#: 数えられるか、消えた・動いたクリップを触る
_UNSETTLED = (
    "使えない結果（検査が終わっていない・止められた・調べている間に作品が変わった）なので、"
    "この結果からは直さない 終わった結果か、調べ直した結果で直す"
)

#: 書き出した動画のファイルを調べたときの直し方 今の作品と同じ物かは分からないので直さない
_FILE = (
    "書き出した動画のファイルの問題 今の作品から書き出した物かは確かめていないので、今の作品は"
    "直さない 直すなら path を省いてタイムラインを調べ直す"
)


def _at_ceiling(measure: Mapping[str, object], peak_db: float | None) -> bool:
    short = measure.get("difference_lu")
    return (
        peak_db is not None
        and peak_db >= DEFAULT_PEAK_CEILING_DB - _CEILING_SLACK_DB
        and isinstance(short, int | float)
        and short < 0
    )


def _variant(
    kind: str, measure: Mapping[str, object], peak_db: float | None, limiter: bool
) -> str | None:
    """同じ種類と重さの問題でも直し方が違う場合の印 印が無ければ種類と重さだけで直し方を引く

    分けないと、焼き込んだ字幕や天井に当たった音量まで、ふつうの物と同じ道具で直そうとする
    """
    if kind in (TEXT_OVERFLOW, MISSING_GLYPH):
        return _INSIDE_SCENE if measure.get("in_scene_clip") else None
    if kind in (WORD_CUT, SUBTITLE_WORDS):
        return _INSIDE_SCENE if measure.get("inside_scene") else None
    if kind == SUBTITLE_TIMING:
        return _HELD if measure.get("burned") or measure.get("edited") else None
    if kind == LOUDNESS:
        if not _at_ceiling(measure, peak_db):
            return None
        return _LIMITABLE if limiter else _AT_CEILING
    if kind != CLIPPING:
        return None
    return _MIXED if measure.get("over_full_scale") else _SOURCE


def fix_for(
    kind: str,
    severity: str,
    measure: Mapping[str, object],
    *,
    peak_db: float | None = None,
    limiter: bool = False,
    closed: bool = False,
    timeline: bool = True,
    unsettled: bool = False,
) -> Fix:
    """問題 1 つの直し方 ``closed`` なら（上限に達した後）直す物も人へ渡す

    ``peak_db`` は測った音の山（dBFS） 音量が足りない問題の直し方を選ぶのに使う
    ``limiter`` はリミッターで山を抑えればまだ上げられるか（#414） 偽なら天井に当たった音量は尋ねる

    ``timeline`` が偽（書き出した動画のファイルを調べた）なら、直す物も人へ渡す ファイルが
    今の作品から書き出した物かは確かめていない（古い書き出しや別の作品の動画も、作品のフォルダか
    書き出しのフォルダにあれば調べられる） 直す道具を返すと、AI が関係の無い今の作品を変える
    """
    fix = FIXES.get((kind, severity, _variant(kind, measure, peak_db, limiter)), _UNKNOWN)
    if not timeline and fix.action in (AUTO, ASK):
        return Fix(HANDOFF, (), f"{_FILE}（{fix.how}）")
    if unsettled and fix.action in (AUTO, ASK):
        return Fix(HANDOFF, (), f"{_UNSETTLED}（{fix.how}）")
    if closed and fix.action in (AUTO, ASK):
        return Fix(HANDOFF, (), f"{_CLOSED}（{fix.how}）")
    return fix


def fix_label(round_number: int) -> str:
    """直す回の段の名前 人が履歴と〔元に戻す〕の名前で、どの回の直しかを見分ける"""
    return fill_later("AI: 検査の直し（{number} 回目）", number=round_number)


@dataclass(frozen=True, slots=True)
class FixRound:
    """今の指示の直しの回数 ``check_output`` が結果に添える"""

    #: 直してから調べ直した回数（直した回の数）
    used: int
    limit: int
    #: これから直す回の番号 上限に達していれば ``None``
    next_round: int | None

    @property
    def closed(self) -> bool:
        return self.next_round is None

    def as_dict(self) -> dict[str, object]:
        return {
            "used": self.used,
            "limit": self.limit,
            "next_round": self.next_round,
            "closed": self.closed,
        }


@dataclass(frozen=True, slots=True)
class CheckTicket:
    """検査の頼み 1 つの控え

    :func:`start_check` が渡し、結果を使えたら :func:`settle_check` へ返す

    数えは頼みごとに持ち、結果を使えたときだけ確定する 頼んだ時点で数えると、頼みが替わる・
    失敗する・結果が無い・途中で止まる・作品が変わる、のどの道でも使えない結果で直す回を使い、
    戻し方を道ごとに足すことになる（#390 で道ごとの戻しを足し続けた反省）
    """

    #: 頼んだ指示（:attr:`Document.checkpoint_serial`） 指示が替わったら確定しない
    serial: int
    #: 頼んだときに AI が作品を変えた回数（:meth:`Document.changes_by`）
    changed: int


@dataclass(slots=True)
class _Loop:
    """1 つの指示の数え 指示（段）が替わると作り直す 確定した数えだけを持つ"""

    serial: int
    #: 最後に使えた検査を頼んだときの AI の変更の回数 ``None`` はまだ使えた検査が無い
    #: 同じなら、その間に AI は何も直していない 人が手で変えただけの回は数えない
    settled: int | None = None
    used: int = 0
    closed: bool = False
    #: 最後に確定した検査のときの上限（本人の設定）
    limit: int = 0
    #: 上限に達した後の検査で、上限が無ければ直せた（auto か ask の）問題 最後に使えた検査の物
    left: tuple[str, ...] = ()
    #: 上限に達した後にブリッジが断った編集の数
    refused: int = 0


#: 文書ごとの数え 文書を閉じたら一緒に消える（弱い参照） ホストに持たせないのは、
#: アプリの設定を変える口と同じ並びに、AI が数えを書き換えられる口を増やさないため
_LOOPS: weakref.WeakKeyDictionary[Document, _Loop] = weakref.WeakKeyDictionary()


def _loop(document: Document) -> _Loop:
    loop = _LOOPS.get(document)
    if loop is None or loop.serial != document.checkpoint_serial:
        loop = _Loop(document.checkpoint_serial)
        _LOOPS[document] = loop
    return loop


def _counted(loop: _Loop, changed: int, limit: int) -> tuple[int, bool]:
    """``changed`` の検査を確定したときの回数と、上限に達したか"""
    used = loop.used
    if loop.settled is not None and changed != loop.settled and not loop.closed:
        used += 1
    return used, loop.closed or used >= max(0, limit)


def _round(used: int, closed: bool, limit: int) -> FixRound:
    return FixRound(used, limit, None if closed else used + 1)


def start_check(document: Document, limit: int) -> CheckTicket:
    """``check_output`` が今のタイムラインを調べ始めるたびに呼ぶ（編集画面のスレッド）

    数えは確定しない（結果を使えたときに :func:`settle_check` が確定する） ここでするのは、
    この検査を確定したときの回が上限の前なら、指示の段を区切って、この後の直しを
    「AI: 検査の直し（n 回目）」の段にすることだけ 結果を使えずに調べ直しても、AI がその間に
    変えていなければ区切りは名前を替えるだけで、段は増えない
    """
    loop = _loop(document)
    ticket = CheckTicket(document.checkpoint_serial, document.changes_by(Author.AI))
    used, closed = _counted(loop, ticket.changed, limit)
    if not closed:
        # 区切って先に積んだ段の中の手の名前は文書が覚える（Document.steps_split_off #346）
        document.split_checkpoint(fix_label(used + 1))
    return ticket


def settle_check(document: Document, ticket: CheckTicket, limit: int) -> FixRound:
    """結果を使えた検査の数えを確定する 前に使えた検査の後に AI の段で作品が変わっていれば
    1 回と数える（人の段だけで変わったなら数えない 数えると人が手で直した分だけ AI の
    直せる回が減る）

    上限に達したら、この指示の残りの編集をブリッジが断る（:func:`fixes_closed`）
    同じ作品のまま続きを読み直しただけなら数えない 指示が替わった後の結果なら確定しない
    """
    loop = _loop(document)
    if ticket.serial != loop.serial:
        return current_round(document, limit)
    loop.used, loop.closed = _counted(loop, ticket.changed, limit)
    loop.settled = ticket.changed
    loop.limit = limit
    return _round(loop.used, loop.closed, limit)


def current_round(document: Document, limit: int) -> FixRound:
    """確定した数え 結果を使えなかった検査はこれを返す（数えは動かさない）"""
    loop = _loop(document)
    return _round(loop.used, loop.closed, limit)


def fixes_closed(document: Document) -> bool:
    """今の指示が直す回数の上限に達したか 達したら、ブリッジは取り消せる編集を断る"""
    loop = _now(document)
    return loop is not None and loop.closed


def _now(document: Document) -> _Loop | None:
    """今の指示（段を閉じた後は最後に開いた指示）の数え 無ければ ``None``"""
    loop = _LOOPS.get(document)
    return loop if loop is not None and loop.serial == document.checkpoint_serial else None


def refuse_after_limit(document: Document) -> bool:
    """上限に達した後の編集を断るか ブリッジが取り消せる編集の前に呼ぶ（編集画面のスレッド）

    断るときは数えておく 引き継ぎ（#346）が、AI の言葉で締めた指示でも上限で止めたと書けるように
    """
    loop = _now(document)
    if loop is None or not loop.closed:
        return False
    loop.refused += 1
    return True


def leave_after_limit(document: Document, ticket: CheckTicket, left: tuple[str, ...]) -> None:
    """上限に達した後に使えた検査で、上限が無ければ直せた問題を覚える（``check_output`` が呼ぶ）

    最後に使えた検査の物で置き換える 上限の後に人が直して調べ直し、何も残らなければ空になる
    """
    loop = _now(document)
    if loop is not None and loop.closed and ticket.serial == loop.serial:
        loop.left = left


@dataclass(frozen=True, slots=True)
class FixStop:
    """直す回数の上限で止めた指示 引き継ぎ（#346）の止まった訳に使う"""

    limit: int
    #: 上限が無ければ直せた問題（:func:`leave_after_limit`）
    left: tuple[str, ...]
    #: 上限の後に断った編集の数
    refused: int

    def text(self) -> str:
        parts = [f"検査の後に直す回数の上限（本人の設定 {self.limit} 回）に達しました"]
        if self.left:
            parts.append(f"直せる問題が {len(self.left)} 件残っています")
        if self.refused:
            parts.append(f"上限の後の編集を {self.refused} 回断りました")
        return " ".join(parts)


def fix_stop(document: Document) -> FixStop | None:
    """今の指示が直す回数の上限で止まったか 止まっていなければ ``None``

    上限に達しただけでは止まったとしない 最後の回で直し切ったなら、指示は済んでいる
    上限の後に直せる問題が残った（上限 0 は調べるだけと本人が決めたので数えない）か、
    上限の後の編集を断ったときだけ返す
    """
    loop = _now(document)
    if loop is None or not loop.closed:
        return None
    left = loop.left if loop.limit else ()
    if not left and not loop.refused:
        return None
    return FixStop(loop.limit, left, loop.refused)
