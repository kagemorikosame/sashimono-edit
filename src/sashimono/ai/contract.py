"""編集操作の共通の契約（#503）

AI の道具（アプリの中の MCP）も、これから作る外の受け口（標準入出力の MCP と名前付きパイプ #559・
CLI #505・HTTP の API #507）も、同じ操作を同じ決まりで呼ぶ ここはその決まりの 1 か所

受け口の形（MCP のツール・CLI の引数・HTTP の要求）には寄せない 契約が持つのは次の 4 つだけ

- 操作の名前
- 引数の JSON Schema（:attr:`Operation.schema` 受け口はこれをそのまま見せる）
- 結果（JSON にできる値か :class:`ImageResult`）と、断りの文
- 承認の要否（:class:`Gate` 確かめの窓・質問・送る前の同意を誰が出すか）

1 回の呼び出しは次の順に進む 受け口が受け持つのは 1 と 5 だけで、2〜4 は受け口を問わず同じ

1. 受け口が要求を読み、操作の名前と引数の辞書に直す（MCP の ``tools/call``・CLI の引数・
   HTTP の本文）
2. 登録 :class:`Registry` が名前から :class:`Operation` を引く 受け口が出してよい操作だけに
   絞るのもここ（``exposed`` 読み取りだけを出す #559 など） 出さない操作は名前を知っていても
   知らない名前と同じに断る
3. 検証 :func:`check_arguments` が引数の形（object であること・要る引数・知らない引数）を
   スキーマで確かめる 値の型と範囲は操作ごとの handler が直し方を書いて断る
4. 実行と承認 :class:`Invoke`（アプリでは :meth:`EditorBridge.invoke`）に渡す 承認・送る前の
   同意・取り消しの段・編集画面のスレッドの順番は、すべてブリッジが持つ 受け口に同じ処理を
   書かない 書くと受け口ごとに確かめが抜ける
5. 受け口が :class:`Reply` を自分の形へ直す（MCP の content と is_error・CLI の JSON と
   終了コード・HTTP の状態の番号）

ここは Qt も MCP の SDK も知らない ブリッジも import しない（ブリッジがこちらを使うので、
読み込みが輪になる 実行は :class:`Invoke` の形で受け取る）
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from sashimono.ai.field_lua import guarded
from sashimono.ai.host import EditorHost, ToolError, reason_of, remember_failure
from sashimono.ai.outbound import ASKED, Outbound, Preview, PreviewSource
from sashimono.ai.safety import Consent, Safety
from sashimono.core.i18n import fill_later

__all__ = [
    "ArgumentError",
    "Choice",
    "Continue",
    "FirstAsk",
    "Gate",
    "ImageResult",
    "Invoke",
    "Operation",
    "OperationSpec",
    "QuestionSpec",
    "Registry",
    "Reply",
    "Status",
    "allowing",
    "check_arguments",
    "finish",
    "read_only",
    "run",
    "spec_of",
]


@dataclass(frozen=True, slots=True)
class ImageResult:
    """画像を返すツールの戻り値"""

    png: bytes
    caption: str = ""


@dataclass(frozen=True, slots=True)
class Continue:
    """長い道具の続き 道具はこれを返して、いったん編集画面へ手を返す

    ブリッジは編集画面の次の回で ``step`` を呼ぶ（:meth:`EditorBridge.invoke`） 続きもまた
    ``Continue`` を返してよく、最後に本当の結果を返す 1 回で全部を描くと、その間は
    画面が描き直されず、中断の釦も効かない
    """

    step: Callable[[], object]


def finish(result: object) -> object:
    """``Continue`` を終わりまで辿って本当の結果を返す 編集画面へ手を返さない呼び方用"""
    while isinstance(result, Continue):
        result = result.step()
    return result


@dataclass(frozen=True, slots=True)
class Operation:
    """AI に見せるツール 1 つ"""

    name: str
    description: str
    #: MCP へ渡す JSON Schema 省略可能な引数を表せるよう、素の辞書で持つ
    schema: dict[str, Any]
    handler: Callable[[EditorHost, dict[str, Any]], object]
    #: プロジェクトを変えるか 確認ダイアログの要否がこれで決まる
    writes: bool = False
    #: 人に尋ねる道具か（#296） 編集画面では動かさず、ブリッジが答えを待つ
    #: ``handler`` は引数を確かめて :class:`QuestionSpec` を返すだけ
    asks: bool = False
    #: 「元に戻す」で戻らない操作か（上書き保存・書き出し・ファイルを開く・外へ送るなど）
    #: 真なら「変更を自動で承認」を入れていても毎回確かめる（2026-10-14 利用者の決定）
    irreversible: bool = False
    #: 取り消せない操作で、確かめの窓に出す「何をどこへ」を作る 編集画面のスレッドで呼ぶ
    #: 書けない場所ならここで :class:`ToolError` を投げ、窓を出さずに断る
    consent: Callable[[EditorHost, dict[str, Any]], Consent] | None = None
    #: 取り消せない操作の本体 人が許した確かめの中身（:class:`Consent`）を受け取って動く
    #: ブリッジは許した後にこれを呼ぶ 書く処理は確かめの中身の身元（``basis``）で照らす
    #: 書く処理の中で身元を採り直すと、照らし合わせの後の変更を受け入れてしまう（#327）
    #: 無ければ ``handler`` を呼ぶ（書く先の身元を持たない道具）
    approved: Callable[[EditorHost, dict[str, Any], Consent], object] | None = None

    #: 結果に入りうる物 結果はそのまま外（Anthropic）へ渡る（:mod:`sashimono.ai.outbound` #342）
    #: 既定を置かない 置くと、絵や字幕を返す道具を足した人が書き忘れても黙って通り、
    #: 同意を取らずに外へ送る 書き忘れたら道具を作る所で落ちる
    sends: frozenset[Outbound] = field(kw_only=True)
    #: ``sends`` のうち、許されていなければ尋ねも断りもせず、結果の中を伏せ字にして送る物
    #: 今は取り消しと履歴の道具の字幕と文字だけ（操作の名前に文の頭が混ざるだけで、
    #: 道具の役目は文を送ることではない 2026-10-15 利用者の決定）
    hidden: frozenset[Outbound] = field(default=frozenset(), kw_only=True)
    #: ``sends`` のうち、送る前に尋ね、断られていても道具は動かして、道具が自分で欄を伏せ字にして
    #: 送る物 メモの一覧（``list_notes`` #691）の本文だけ ``hidden`` にすると尋ねないので、
    #: まだ答えていない人の AI がメモを読めず、どちらにも書かないと、断った人の所で位置まで
    #: 読めなくなる ブリッジは伏せない 道具が :func:`~sashimono.ai.outbound.masked_value` を通す
    masked: frozenset[Outbound] = field(default=frozenset(), kw_only=True)
    #: 結果が操作の名前（履歴と取り消し）か 名前の「動き: 対象」の対象には素材の名前や本文が
    #: 入るが、消した素材の名前は今の作品に無いので、表
    #: （:func:`~sashimono.ai.outbound.file_secrets`）では伏せられない
    #: 名前と場所か字幕と文字を許していなければ、対象を形で伏せる
    labels: bool = field(default=False, kw_only=True)
    #: 結果のうち、作品や素材の名前そのものを返す欄の名前（``get_project`` の ``name`` など）
    #: 名前と場所を許していなければ、表（:func:`~sashimono.ai.outbound.file_secrets`）に
    #: 頼らず、長さに関係なく値ごと伏せる 表だけだと 1 文字の名前や、表に入る前の名前が漏れる
    #: トラック・シーン・エフェクトの名前は作品の中身の名前で、ここには書かない
    name_keys: frozenset[str] = field(default=frozenset(), kw_only=True)
    #: 取り消せない操作のうち、作品も変える物（ナレーション #335 は WAV を書き、声を置く）
    #: 検査の直しの回数の上限（#339）の後は、取り消せる編集と同じく断る 書かないと、保存や
    #: 書き出しと同じ扱いで上限の後も通り、「これ以上は編集しません」の後に声が置かれる
    edits: bool = field(default=False, kw_only=True)
    #: 絵（``sends`` の :attr:`Outbound.FRAMES`）を AI への結果ではなくアプリの外（OS の
    #: クリップボード）へ出す道具か（``copy_snapshot`` #349） 同意は絵と同じく取るが、AI には
    #: 絵を返さないので、使う量の上限（#344）の送った絵には数えず、絵の上限でも止めない
    #: 数えると、絵の上限に当たった人は貼るための写しまで AI に頼めなくなる
    frames_elsewhere: bool = field(default=False, kw_only=True)
    #: 動かす前に人へ尋ねる問い（#428） 最初の選択肢を選んだときだけ動かし、答えを操作の
    #: 許可として扱う（もう 1 度「許可しますか」は出さない） 「変更を自動で承認」でも尋ねる
    #: 人が付けた束を解くなど、取り消せても AI に任せたくない操作に付ける 許可の窓だけだと
    #: 「グループを解除する」の重さが伝わらず、自動で承認なら確かめも出ない
    #: 尋ねるかは本人の設定で切れる（:attr:`EditorBridge.ask_first`）
    #: 問いは編集画面のスレッドで、今の作品から作る（:class:`FirstAsk`） 何に効くかを決めてから
    #: 尋ね、許された後は決めた引数のまま、対象が変わっていないことを確かめてから動かす
    #: 尋ねる前に対象を決めないと、clip_ids を省いた呼び出しで、答える間に選び直した別の
    #: クリップのグループを解いてしまう（CodeRabbit の指摘 #435）
    asks_first: Callable[[EditorHost, dict[str, Any]], FirstAsk] | None = field(
        default=None, kw_only=True
    )
    #: 送る前の確かめの窓に出す下見の作り方（#425 :class:`~sashimono.ai.outbound.Preview`）
    #: 同意の要る物（:data:`~sashimono.ai.outbound.ASKED`）を ``sends`` に書いた道具は省けない
    #: 先に動かしてよい（読み取りだけで、外にも何も出さない）かは道具を書いた人にしか
    #: 分からない 決め打ちにすると、クリップボードへ写す道具を断った後も写してしまう
    preview: Preview | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not self.sends:
            # 結果を返す以上、何かは送る 空にすると、何も送らない道具と見分けが付かない
            raise ValueError(f"{self.name}: 結果に入りうる物（sends）を書いてください")
        if self.asked_kinds and self.preview is None:
            # 書き忘れると、確かめの窓に何も出ないまま送ってよいかを尋ねる
            raise ValueError(f"{self.name}: 確かめの窓の下見の作り方（preview）を書いてください")
        if (
            self.preview is not None
            and self.preview.source is PreviewSource.RESULT
            and (self.writes or self.asks or self.frames_elsewhere)
        ):
            # 結果から作る下見は、確かめる前に道具を動かす 作品を変える・外へ出す道具を先に
            # 動かすと、断っても変わった物が戻らない
            raise ValueError(f"{self.name}: 結果から下見を作れるのは読み取りだけの道具です")
        if self.asks_first is not None and (not self.writes or self.irreversible):
            # 尋ねた答えを許可の代わりにするので、許可を求めない道具や、毎回別の確かめを出す
            # 取り消せない操作に付けると、確かめが 2 つになるか、尋ねる意味が無い
            raise ValueError(f"{self.name}: asks_first は取り消せる編集の道具だけです")
        if self.frames_elsewhere and Outbound.FRAMES not in self.sends:
            # 絵を外へ出さない道具に書いても意味が無い 書き違いで同意を取らずに絵を出さないよう断る
            raise ValueError(f"{self.name}: frames_elsewhere は sends に絵を書いた道具だけです")
        if not self.hidden <= self.sends & {Outbound.TEXT}:
            # 伏せ方を持っているのは字幕と文字だけ（名前と場所は道具を問わず伏せる）
            # 絵は伏せられないので、ここに書くと尋ねずに送ることになる
            raise ValueError(f"{self.name}: 伏せて送れるのは sends に書いた字幕と文字だけです")
        if not self.masked <= self.sends & {Outbound.TEXT} or self.masked & self.hidden:
            # 名前と場所はブリッジが伏せ、絵は伏せられない 尋ねない物（hidden）とは両立しない
            raise ValueError(
                f"{self.name}: 道具が伏せるのは sends に書いた、hidden でない字幕と文字だけです"
            )
        if not self.irreversible:
            return
        # 取り消せない操作は、何をどこへするかを見せずに確かめても判断できない
        # 変えない道具・質問の道具を取り消せないと書くと、確かめの窓だけが出て中身が無い
        if self.consent is None or not self.writes or self.asks:
            raise ValueError(f"{self.name}: 取り消せない操作は writes と consent が要ります")

    @property
    def asked_kinds(self) -> tuple[Outbound, ...]:
        """送る前に同意を取る物（:data:`ASKED` の順） 伏せて送る物（``hidden``）は尋ねない"""
        return tuple(kind for kind in ASKED if kind in self.sends and kind not in self.hidden)

    @property
    def returns_frames(self) -> bool:
        """AI への結果に絵を返しうる道具か 使う量の上限（#344）で、送る 1 枚を足して確かめる"""
        return Outbound.FRAMES in self.sends and not self.frames_elsewhere

    @property
    def safety(self) -> Safety:
        """道具の区分 確かめの要否がこれで決まる（:mod:`sashimono.ai.safety`）"""
        if self.irreversible:
            return Safety.IRREVERSIBLE
        return Safety.UNDOABLE if self.writes else Safety.READ_ONLY

    def start(self, host: EditorHost, arguments: dict[str, Any]) -> object:
        """初めの 1 回だけ動かす 長い道具は :class:`Continue` を返す（ブリッジが続きを呼ぶ）

        ホストは欄の Lua の本文を置かせない包み（:mod:`sashimono.ai.field_lua`）に入れて渡す
        道具ごとに見分けると、置き方の増えた所から漏れる
        """
        return self.handler(guarded(host), arguments)

    def __call__(self, host: EditorHost, arguments: dict[str, Any]) -> object:
        """終わりまで動かして結果を返す 編集画面のスレッドで、手を返さずに済む所から呼ぶ"""
        return finish(self.handler(guarded(host), arguments))


@dataclass(frozen=True, slots=True)
class FirstAsk:
    """動かす前の問い（:attr:`Operation.asks_first`）と、それで決めた対象"""

    spec: QuestionSpec
    #: 許されたら動かす引数 省いた対象（選択中など）を決めて入れた物
    arguments: dict[str, Any]
    #: 何に効くかの写し 許した後に作り直して比べ、違えば動かさない
    basis: object


@dataclass(frozen=True, slots=True)
class Choice:
    """質問の選択肢 1 つ"""

    label: str
    description: str = ""


@dataclass(frozen=True, slots=True)
class QuestionSpec:
    """AI からの質問 1 つ（ask_user の引数を確かめた物）"""

    text: str
    choices: tuple[Choice, ...]
    #: 複数を選べるか
    multiple: bool = False
    #: 選択肢に無い答えを書いてよいか
    free_text: bool = True


# --- 受け口に見せる操作の写し ---


class Gate(StrEnum):
    """動かす前に人へ何を確かめるか 値は受け口がそのまま返せる文字

    受け口はこれを見て、確かめを待つ間の見せ方（待っている印・時間切れ）を決める
    確かめそのものは受け口ではなくブリッジが出す
    """

    #: 確かめない（読み取り） 外へ送る物の同意は別に :attr:`OperationSpec.asks_to_send` で出す
    NONE = "none"
    #: 取り消せる編集 許可の窓を出す 本人が「変更を自動で承認」を入れていれば省く
    UNDOABLE = "undoable"
    #: 動かす前に人へ問う（グループを解くなど #428） 答えが許可の代わり 本人の設定で切れる
    ASK_FIRST = "ask_first"
    #: 取り消せない操作 自動で承認でも毎回確かめる（2026-10-14 利用者の決定）
    EVERY_TIME = "every_time"
    #: 人に尋ねる道具（ask_user） 動かす代わりに答えを待つ
    QUESTION = "question"


def _gate(operation: Operation) -> Gate:
    if operation.asks:
        return Gate.QUESTION
    if operation.irreversible:
        return Gate.EVERY_TIME
    if operation.asks_first is not None:
        return Gate.ASK_FIRST
    return Gate.UNDOABLE if operation.writes else Gate.NONE


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """受け口に見せる操作 1 つ ``tools/list``・``--help``・OpenAPI の 1 本の元

    中身の関数（handler・consent など）は持たない 受け口が見せてよい物だけを持たせると、
    受け口の層で操作を直に動かす書き方ができなくなる（動かすのはブリッジだけ）
    """

    name: str
    description: str
    #: 引数の JSON Schema :attr:`Operation.schema` と同じ物 受け口は書き換えずに見せる
    #: 書き換えると、AI が読む引数と受け口が受ける引数が食い違う
    input_schema: dict[str, Any]
    safety: Safety
    gate: Gate
    #: 呼ぶ前に送ってよいかを尋ねうる物（本人の設定が「尋ねる」のとき #342）
    asks_to_send: tuple[Outbound, ...]

    @property
    def writes(self) -> bool:
        """作品かファイルを変えうるか 読み取りだけを出す受け口（#559）はこれで絞る"""
        return self.safety is not Safety.READ_ONLY

    def as_json(self) -> dict[str, Any]:
        """JSON にできる形 受け口はこれを自分の一覧の形へ詰め直す"""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "safety": str(self.safety),
            "gate": str(self.gate),
            "asks_to_send": [str(kind) for kind in self.asks_to_send],
        }


def spec_of(operation: Operation) -> OperationSpec:
    return OperationSpec(
        name=operation.name,
        description=operation.description,
        input_schema=operation.schema,
        safety=operation.safety,
        gate=_gate(operation),
        asks_to_send=operation.asked_kinds,
    )


# --- 検証 ---


class ArgumentError(ToolError):
    """引数の形がスキーマに合わない 操作を動かす前に断る

    :class:`ToolError` を受け継ぐのは、前からの受け口（アプリの中の MCP）が今までどおり
    断りの文として AI へ返せるようにするため 新しい受け口は :attr:`Reply.status` で見分ける
    """


#: JSON Schema の型と、JSON を読んだ後の Python の型
_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "boolean": (bool,),
    "integer": (int,),
    "number": (int, float),
}


def check_arguments(operation: Operation, arguments: object) -> dict[str, Any]:
    """引数の形をスキーマで確かめ、そのまま渡せる辞書にして返す

    見るのは形だけ（object であること・``required``・``additionalProperties`` が偽のときの
    知らない引数） 値の型と範囲は handler が「何で渡してほしいか」を書いて断る
    （:func:`~sashimono.ai.ops.common.flag_argument` など） ここで型まで見ると、同じ誤りに
    受け口ごとに違う文が返り、AI が直し方を読み取れない
    """
    if not isinstance(arguments, dict):
        raise ArgumentError(
            fill_later(
                "{name}: 引数は名前と値の組（JSON の object）で渡してください（{kind} が来ました）",
                name=operation.name,
                kind=_json_type(arguments),
            )
        )
    schema = operation.schema
    properties = schema.get("properties", {})
    missing = [key for key in schema.get("required", ()) if key not in arguments]
    if missing:
        raise ArgumentError(
            fill_later(
                "{name}: 足りない引数があります: {names}",
                name=operation.name,
                names=", ".join(missing),
            )
        )
    if schema.get("additionalProperties") is False:
        unknown = sorted(str(key) for key in arguments if key not in properties)
        if unknown:
            if not properties:
                raise ArgumentError(
                    fill_later(
                        "{name}: 知らない引数があります: {names}（使える引数: なし）",
                        name=operation.name,
                        names=", ".join(unknown),
                    )
                )
            raise ArgumentError(
                fill_later(
                    "{name}: 知らない引数があります: {names}（使える引数: {known}）",
                    name=operation.name,
                    names=", ".join(unknown),
                    known=", ".join(properties),
                )
            )
    return dict(arguments)


def _json_type(value: object) -> str:
    """断りの文に書く JSON の型の名前 Python の型の名前（dict・NoneType）は AI に通じない"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        # 真偽値は int の仲間なので、数より先に見る 見ないと true が integer と書かれる
        return "boolean"
    for name, kinds in _JSON_TYPES.items():
        if isinstance(value, kinds):
            return name
    return type(value).__name__


# --- 実行 ---


class Invoke(Protocol):
    """操作を 1 つ動かす口 アプリでは :meth:`~sashimono.ai.bridge.EditorBridge.invoke`

    承認・送る前の同意・取り消しの段・編集画面のスレッドへの受け渡しは、この口の向こうが持つ
    断るときは :class:`ToolError` を投げる
    """

    def __call__(self, operation: Operation, arguments: dict[str, Any], /) -> object: ...


class Status(StrEnum):
    """1 回の呼び出しの終わり方 受け口はこれを自分の形（終了コード・状態の番号）へ直す"""

    #: 動いた :attr:`Reply.value` に結果
    OK = "ok"
    #: 操作が断った（引数の値の誤り・対象が無い・人が許さなかった・中断） 文は :attr:`Reply.message`
    REFUSED = "refused"
    #: 引数の形がスキーマに合わない 操作は動いていない
    INVALID = "invalid"
    #: 知らない名前か、この受け口では出していない操作 操作は動いていない
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Reply:
    """1 回の呼び出しの答え 受け口の形に依らない"""

    status: Status
    #: 結果 JSON にできる値（辞書・配列・文字・数）か :class:`ImageResult`
    value: object = None
    #: 断りの文 そのまま人か AI に見せる（直し方を書いてある）
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status is Status.OK


def run(operation: Operation, arguments: object, invoke: Invoke) -> Reply:
    """1 つの操作を契約どおりに呼ぶ 検証してから ``invoke`` に渡し、答えを :class:`Reply` にする

    断りとして返すのは :class:`ToolError` と、編集のコマンドが弾いた ``ValueError`` と
    ``KeyError``（前からの MCP の受け口と同じ） ほかの例外は作りの誤りなので包まずに上げる
    包むと、落ちるべき不具合が「断られた」に見え、受け口ごとに握りつぶされる
    """
    try:
        checked = check_arguments(operation, arguments)
    except ArgumentError as exc:
        remember_failure(reason_of(exc))
        return Reply(Status.INVALID, message=str(exc))
    try:
        value = invoke(operation, checked)
    except ToolError as exc:
        # AI の窓が人に出すときに訳せるよう、印の付いた形を控える（#583）
        remember_failure(reason_of(exc))
        return Reply(Status.REFUSED, message=str(exc))
    except (ValueError, KeyError) as exc:
        remember_failure(reason_of(exc))
        return Reply(Status.REFUSED, message=str(exc))
    return Reply(Status.OK, value=value)


# --- 登録 ---


class Registry:
    """操作の登録 名前から操作を引き、受け口ごとに出す操作を絞る

    分野ごとのモジュール（:mod:`sashimono.ai.ops`）が作った操作を 1 つの並びにまとめる
    並びは AI に見せる道具の順で、変えると AI が選ぶ道具の傾きが変わりうるので保つ
    """

    def __init__(self, operations: Iterable[Operation]) -> None:
        self._operations = tuple(operations)
        self._by_name: dict[str, Operation] = {}
        for operation in self._operations:
            if operation.name in self._by_name:
                # 同じ名前が 2 つあると、片方へはどの受け口からも届かない
                raise ValueError(f"操作の名前が重なっています: {operation.name}")
            self._by_name[operation.name] = operation

    def __iter__(self) -> Iterator[Operation]:
        return iter(self._operations)

    def __len__(self) -> int:
        return len(self._operations)

    def find(self, name: str) -> Operation | None:
        return self._by_name.get(name)

    def specs(
        self, exposed: Callable[[Operation], bool] | None = None
    ) -> tuple[OperationSpec, ...]:
        """受け口に見せる一覧 ``exposed`` で絞る（省けば全部）"""
        return tuple(
            spec_of(operation)
            for operation in self._operations
            if exposed is None or exposed(operation)
        )

    def call(
        self,
        name: str,
        arguments: object,
        invoke: Invoke,
        exposed: Callable[[Operation], bool] | None = None,
    ) -> Reply:
        """名前で 1 つ呼ぶ 受け口が名前で受ける（MCP の tools/call・CLI・HTTP の道）ときの入口

        出していない操作は知らない名前と同じ文で断る 違う文にすると、出していない操作の
        名前を外から探り当てられる
        """
        operation = self._by_name.get(name)
        if operation is None or (exposed is not None and not exposed(operation)):
            return Reply(Status.UNKNOWN, message=f"そんな操作はありません: {name}")
        return run(operation, arguments, invoke)


def read_only(operation: Operation) -> bool:
    """区分が読み取りで、人に尋ねない操作か

    外の受け口に出す物を決めるには足りない 区分の読み取りは「作品を変えない（確かめの窓が
    要らない）」だけで、選択・再生ヘッド・人と分け合うコピーの置き場（``copy_clips``）・解析の
    始まりのように、作品の外の状態を変える道具も入る 外に出すときは :func:`allowing` で、
    状態を変えないと確かめた名前に絞る
    人に尋ねる道具（ask_user）は区分が読み取りでも外す 尋ねる窓はアプリの中の会話にしか
    出せず、外から呼ぶと答えの来ない問いで待ち続ける
    """
    return operation.safety is Safety.READ_ONLY and not operation.asks


def allowing(names: Iterable[str]) -> Callable[[Operation], bool]:
    """``names`` に挙げた読み取りの操作だけを出す ``exposed`` に渡す

    区分（:func:`read_only`）も合わせて見る 挙げた名前の操作を後から変える操作に変えても、
    外の受け口へ黙って出ないように
    """
    chosen = frozenset(names)

    def exposed(operation: Operation) -> bool:
        return operation.name in chosen and read_only(operation)

    return exposed
