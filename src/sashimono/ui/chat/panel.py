"""AI チャットパネル

編集ソフトの中で Claude と話し、実際の編集をさせる 会話の見た目より、
**何をされているかが分かること**を優先している ツールの呼び出しは 1 行ずつ
出し、変更系は許可を求めてから実行する

1 つの指示で行われた編集は、まとめて 1 回の Undo で戻せる AI は 1 つの指示で
何十回も操作するので、これが無いと取り消しに同じ回数が要る
"""

from __future__ import annotations

import html
import re
import time
from collections import deque
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFocusEvent,
    QInputMethodEvent,
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.ai import AI_PACK, Approval, EditorBridge, EditorHost, Question
from sashimono.ai.bridge import BudgetRequest
from sashimono.ai.budget import (
    DailyUsageStore,
    Limits,
    Usage,
    UsageMeter,
    format_minutes,
    format_tokens,
)
from sashimono.ai.direction_plan import proposal_for
from sashimono.ai.environment import claude_cli, credentials_found, open_login_window
from sashimono.ai.fixes import fixes_closed
from sashimono.ai.handoff import CONTINUE_PROMPT, Handoff, StopReason, TurnRecord, shelf_for
from sashimono.ai.host import shown_failure
from sashimono.ai.models import EFFORTS, MODELS, effort_for, find_model
from sashimono.ai.operations import ASK_USER
from sashimono.ai.outbound import SendAnswer, SendChoice, SendRequest
from sashimono.ai.plan import RESUME_PROMPT, Stopped
from sashimono.ai.remote import EditOrder, ExternalBridge, RemoteAccess, RemoteService
from sashimono.ai.remote_clients import ClientBook, ConnectAnswer, ConnectRequest, time_text
from sashimono.ai.send_log import SendLog, SendLogStore
from sashimono.ai.session import (
    LIMIT_DETAIL,
    LOGIN_DETAIL,
    REINSTALL_HINT,
    UPDATE_PARTS_LABEL,
    AgentEvent,
    AgentSession,
    EventKind,
    OutdatedClaudeCode,
    outdated_claude_code,
    system_prompt,
)
from sashimono.core.commands import Author
from sashimono.core.i18n import fill_later, tr, tr_filled, tr_later
from sashimono.core.material_library import file_id
from sashimono.core.model import MediaItem
from sashimono.http_api.server import HttpAccess
from sashimono.ui.chat.direction_box import DirectionPlanBox
from sashimono.ui.chat.external_approval import ask_external
from sashimono.ui.chat.external_connect import ask_connect
from sashimono.ui.chat.parts_updater import PartsUpdater
from sashimono.ui.chat.plan_box import PlanBox, plan_progress
from sashimono.ui.chat.send_consent import ask_send
from sashimono.ui.disclosure import DisclosureButton
from sashimono.ui.flow_layout import FlowLayout
from sashimono.ui.setup import SetupSection
from sashimono.ui.system_clipboard import clipboard
from sashimono.ui.theme import Colors, theme_signals, themed_style
from sashimono.ui.workspace import EXTERNAL_CLIENTS_LIMIT, Preferences, config_root

__all__ = ["ChatPanel"]

#: 1 日に使った量を残すファイル（本人の設定の置き場 #344） 外へは送らない
USAGE_FILE = "ai_usage.json"
#: AI へ送った物の記録（#425 :mod:`sashimono.ai.send_log`） 置き場は設定と同じ
SEND_LOG_FILE = "ai_sends.json"

#: 上限に当たったときの箱の頭と、ボタンの文言
BUDGET_HEAD = tr_later("AI が使う量の上限に達しました 続けますか？")
BUDGET_STOP_TEXT = tr_later("ここで止める")

#: 太字と等幅だけを拾う Claude の返事は素の Markdown で来るので、
#: そのまま出すと ** が本文に混ざる 見出しや表まで組む必要は無い
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_CODE = re.compile(r"`([^`]+)`")

#: ログインがまだに見える人への案内
_LOGIN_NOT_YET = tr_later(
    "Claude へのログインがまだのようです 「ログイン…」で Claude Code を開き、"
    "案内に従ってログインしてください 済んだらそのまま指示を送れます"
    "（API キーを使う場合は環境変数 ANTHROPIC_API_KEY を設定し、ソフトを再起動します）"
)
#: ログインの失敗で止まった訳 直し方はエラーの文と案内の箱にあるので、引き継ぎには書かない
_LOGIN_STOPPED = tr_later("Claude へのログインが必要だったため、応えられませんでした")
#: AI が応えた印 これが来たらログインは通っている
_ANSWERS = frozenset({EventKind.TEXT, EventKind.THINKING, EventKind.TOOL_USE})

#: 確かめの許すボタンの文言
ALLOW_TEXT = tr_later("許可")
#: 指示 1 回分をまとめて許すボタンの文（#414）
TURN_TEXT = tr_later("この指示の間は許可")
#: 取り消せない操作（#350）の確かめの頭と、許すボタンの文言 ふだんの確かめと見分けが付き、
#: 押すと戻せないことが押す前に読めるようにする
IRREVERSIBLE_HEAD = tr_later("取り消せない操作です 「元に戻す」では戻りません 実行しますか？")
IRREVERSIBLE_ALLOW_TEXT = tr_later("実行する")

#: ワーカーからの知らせを拾う間隔（ミリ秒）
#: ここを長くすると、AI の操作が画面へ反映されるまでの間が空く
POLL_MS = 80

#: 使った量を 1 日の置き場へ足す間隔（秒 #344） 道具の前と指示の終わりにも足すので、
#: これは道具を使わない長い応答の間と、落ちたときのための物
USAGE_FLUSH_SECONDS = 10.0

#: 実行中にドックのタブの名前の頭へ付ける印 パネルが別のタブの裏にあっても動いていると分かる
RUNNING_MARK = "● "

#: 止まった指示の引き継ぎ（#346）を会話の欄に出すときの、言った人の代わりの名前
HANDOFF_WHO = tr_later("引き継ぎ")

#: 会話の欄の区切りの行（1 回の応答の終わり）を表す、言った人の代わりの印
#: 本人や Claude の発言と取り違えないよう、名前に使わない制御文字で始める
_DIVIDER = "\0divider"


class _BusyMark(QWidget):
    """実行中に回る印

    色は描くたびにテーマから読む 作ったときの色を持つと、テーマを替えたとき
    地の色に溶けて見えなくなる 回すのは見張りの時計（``POLL_MS``）に任せ、
    この部品のための時計は持たない（閉じるときに止め忘れる時計を増やさない）
    """

    #: 1 回の進みで回す角度（度） 80 ミリ秒ごとに 30 度でおよそ 1 秒に 1 周
    STEP = 30

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        side = self.fontMetrics().height()
        self.setFixedSize(side, side)
        self._angle = 0
        # 読み上げでは色も動きも伝わらないので、名前で状態を言う
        self.setAccessibleName(tr("実行中"))

    def advance(self) -> None:
        self._angle = (self._angle + self.STEP) % 360
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt の命名規約
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 線は太めにする 細いと縁がぼけて、明るいテーマの地では色が薄く見える
        width = max(3, self.width() // 5)
        half = (width + 1) // 2
        ring = self.rect().adjusted(half, half, -half, -half)
        track = QColor(Colors.TEXT_MUTED)
        track.setAlpha(80)
        painter.setPen(QPen(track, width))
        painter.drawEllipse(ring)
        arc = QPen(Colors.ACCENT, width)
        arc.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.setPen(arc)
        # Qt の角度は 1/16 度で、正が反時計回り 時計回りに進めたいので負にする
        painter.drawArc(ring, -self._angle * 16, 120 * 16)
        painter.end()


class _Input(QPlainTextEdit):
    """指示の入力欄 既定は Enter で送り、Shift+Enter で改行する

    Ctrl+Enter はどちらの設定でも送る 前の版で覚えた人の手を裏切らないため
    """

    submitted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        #: Enter だけで送るか 切ると Enter は改行になる
        self.enter_sends = True
        #: 日本語の変換の途中か 変換を確定する Enter で送らないために持つ
        self._composing = False
        #: 案内の文（変換中は隠すので、Qt の欄とは別に本来の文面を持つ #297）
        self._placeholder = ""

    @property
    def placeholder(self) -> str:
        """本来の案内の文 変換中で欄から外している間も、この文面を返す"""
        return self._placeholder

    def set_placeholder(self, text: str) -> None:
        """案内の文を変える 欄の案内の文はここからだけ変える

        ``setPlaceholderText`` を直に呼ぶと、変換中に Enter の設定を変えたとき
        隠していた案内の文が変換中の文字の上へ戻り、また重なる
        """
        self._placeholder = text
        self._show_placeholder(not self._composing)

    def _show_placeholder(self, shown: bool) -> None:
        wanted = self._placeholder if shown else ""
        if self.placeholderText() != wanted:
            self.setPlaceholderText(wanted)

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:  # noqa: N802 - Qt の命名規約
        # 変換中の文字（まだ確定していない読み）があるかどうかで判断する
        # 確定した瞬間は preedit が空になって届くので、そこで変換の終わりと見る
        self._composing = bool(event.preeditString())
        # Qt は文書が空なら案内の文を描く 変換中の文字は文書の外の層で描かれるので、
        # 隠さないと読みと変換の候補の窓に案内の文が重なって読めない（#297）
        self._show_placeholder(not self._composing)
        super().inputMethodEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt の命名規約
        # 変換中に別の所を押すと、IME によっては preedit を空にする知らせが来ないまま
        # 欄を離れる 畳まないと、案内の文が消えたままになり、戻ってきた次の Enter も
        # 変換の確定と取られて送れない
        if self._composing:
            self._composing = False
            self._show_placeholder(True)
        super().focusOutEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt の命名規約
        is_enter = event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        if not is_enter or self._composing:
            # 変換中の Enter は変換の確定 ここで送ると、確定したつもりの文が
            # 書きかけのまま飛んでいく（IME によっては keyPress も届く）
            super().keyPressEvent(event)
            return
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if modifiers & Qt.KeyboardModifier.ControlModifier:
            self.submitted.emit()
            return
        if self.enter_sends and modifiers == Qt.KeyboardModifier.NoModifier:
            self.submitted.emit()
            return
        if self.enter_sends and modifiers & Qt.KeyboardModifier.ShiftModifier:
            # Shift+Enter をそのまま渡すと、QPlainTextEdit は段落ではなく行の
            # 区切り（U+2028）を入れる 見た目は同じでも、Enter で書いた改行と
            # 違う文字になるので、ふつうの改行に揃える
            self.insertPlainText("\n")
            return
        super().keyPressEvent(event)


class ChatPanel(QWidget):
    """Claude と話しながら編集する"""

    #: ステータスバーへ出す文言
    status_message = Signal(str)
    #: 欄の上でモデルか考える深さを選び直した 引数はモデル ID とエフォート
    #: 本人の好みとして覚えるのは受け取る側（設定の置き場を 1 か所にするため）
    choices_changed = Signal(str, str)
    #: 送ってよいかの窓で「送る（次からは尋ねない）」と答えた 引数は送る物（:class:`Outbound` の値）
    #: 設定に覚えるのは受け取る側（設定の置き場を 1 か所にするため）
    send_allowed = Signal(str)
    #: 外の AI の接続を「次からも」と許した 引数は名乗りと初めて繋いだ時刻（ISO の形 #561）
    #: 設定に覚えるのは受け取る側（設定の置き場を 1 か所にするため）
    external_client_remembered = Signal(str, str)
    #: 部品の自動の入れ替えが終わった（失敗も含む） 部品の更新を待っていたアプリの入れ替えを
    #: 進めるのに使う 持っておいた指示を会話へ渡した後に出すので、受け取る側が見る
    #: :attr:`responding` には、入れ替えの後に始まった会話が入っている
    parts_settled = Signal()

    def __init__(
        self,
        host: EditorHost,
        parent: QWidget | None = None,
        *,
        updater: PartsUpdater | None = None,
    ) -> None:
        super().__init__(parent)
        self._host = host
        # 送った物の記録は、起動したときにも約束の日数より古い物を落とす 送ることも記録を
        # 見ることも無いまま使い続けると、古い記録がいつまでも残る（CodeRabbit の指摘 #450）
        send_log = SendLog(SendLogStore(config_root() / SEND_LOG_FILE))
        send_log.store.prune()
        # 1 日の量はアプリを閉じても残す（#344） 置き場は設定と同じ（試験は一時フォルダへ向く）
        self._bridge = EditorBridge(
            host,
            usage=UsageMeter(DailyUsageStore(config_root() / USAGE_FILE)),
            send_log=send_log,
        )
        #: 外の AI（``--mcp`` の子 #559）の呼び出しを運ぶブリッジ アプリの中の AI とは分ける
        #: 同じ物を使うと、アプリの中の会話を畳んだときの中断（cancel）が外の呼び出しにも
        #: 効き続け、次にアプリの中で指示を送るまで外から何も読めない 送ってよいかの答え
        #: （アプリを閉じるまで）も分ける 送る先が別の AI なので、Claude へ送ると答えた物を
        #: 黙って別の AI へも送らない 編集画面のスレッドで動かすのは同じ見張りの時計（_poll）
        #: 送った物の記録は同じ物に残す（設定画面の「送った物を見る…」で全部が見える）
        self._send_log = send_log
        #: アプリの中の AI と外の AI の編集の順番（#560） アプリの中の AI が応えている間は、
        #: 外の編集を待たせる 見張りの時計（_poll）が応えているかを当てる ブリッジを取り替えても
        #: 同じ物を渡す
        self._edit_order = EditOrder()
        self._external_bridge = self._new_external_bridge()
        #: 開けずにいた受け口を次に開き直す時刻（:meth:`_poll`）
        self._remote_retry_at = 0.0
        #: 外の AI の接続の札と許し（#561） 初めて道具を呼んだ接続は窓で尋ね、「次からも」と
        #: 許した名乗りは設定に覚える ブリッジを取り替えても同じ物を使う（覚えた許しを持つ）
        self._clients = ClientBook(remember_limit=EXTERNAL_CLIENTS_LIMIT)
        #: 設定「外の AI からの接続を受け付ける」で開け閉めする受け口 切の間はパイプが無い
        #: 答え方はブリッジに結ぶ 切るとブリッジを取り替え、次に開いてから受けた接続だけが
        #: 新しいブリッジへ渡る 前に受けた接続は古い（中断した）ブリッジのまま
        self._remote = RemoteAccess(
            RemoteService(self._external_bridge.invoke, clients=self._clients).handle
        )
        #: HTTP の API（#507）の呼び出しを運ぶブリッジ 名前付きパイプの外の AI とは分ける
        #: 同じ物だと、外の AI の接続を切ったときの中断で HTTP の待っている呼び出しとジョブまで
        #: 断られる 自動の承認も別の設定（「HTTP の API の変更を自動で承認する」） 外の AI に
        #: 任せた人が HTTP を入れただけで、合言葉を持つどのプログラムも窓無しで編集できないように
        self._http_bridge = self._new_external_bridge()
        #: 設定「HTTP の API を受け付ける」で開け閉めする HTTP の受け口 切の間はポートが無い
        #: ブリッジは切るたびに取り替わるので、呼ぶたびに今の物を読む
        self._http = HttpAccess(
            lambda: self._http_bridge.invoke, lambda: self._http_bridge.wait_seconds
        )
        #: 開けずにいた HTTP の受け口を次に開き直す時刻（:meth:`_poll`）
        self._http_retry_at = 0.0
        #: 設定で HTTP の API を入れているか 切ったときに待っている呼び出しを畳むために覚える
        self._http_on = False
        #: 最後に出した HTTP の受け口を開けなかった訳 開き直すたびに同じ訳を出さない
        self._http_problem = ""
        #: 設定で外の AI からの接続を入れているか 受け口が先に止まっていても、切るときに
        #: 受け付けた呼び出しを畳むため、受け口の様子ではなく設定で見る
        self._external_on = False
        #: 外の AI の接続を許すかを尋ねる窓（#561） 試験はここを差し替えて答える
        #: 許し方なら許す、偽なら断る（同じ接続からはもう尋ねない）、閉じた・時間切れなら ``None``
        self.ask_connect: Callable[
            [QWidget | None, ConnectRequest], ConnectAnswer | bool | None
        ] = ask_connect
        #: 状態の表示（ステータスバー）に置く「外の AI と接続中」 繋がっていない間は隠す
        #: 置くのは主の窓 パネルを畳んでいても見えるように
        self.external_indicator = QLabel()
        self.external_indicator.setVisible(False)
        #: 状態の表示に置く「HTTP の API 受付中」（#507） 受け口が閉じている間は隠す
        self.http_indicator = QLabel()
        self.http_indicator.setVisible(False)
        self._clients_seen = (
            -1
        )  #: 外の AI の編集を許すかを尋ねる窓（#560） 試験はここを差し替えて答える
        #: 許可なら真、許可しないなら偽、閉じた・時間切れなら ``None``
        self.ask_external: Callable[[QWidget | None, Approval], bool | None] = ask_external
        self._session: AgentSession | None = None
        #: 画面に出している「上限に達しました 続けますか」（#344）
        self._budget: BudgetRequest | None = None
        #: 止めると決まった後も道具を呼び続けたので、会話を止めた（同じ指示で 2 度止めない）
        self._halted = False
        #: 使った量を最後に 1 日の置き場へ足した時刻（:data:`USAGE_FLUSH_SECONDS`）
        self._flushed_at = 0.0
        #: 会話を作ったときの置き方の方式 指示の文をこの方式で書いたので、変わったら作り直す
        self._session_mode = ""
        self._approval: Approval | None = None
        #: 設定の「〔変更を自動で承認〕を入れた状態で始める」の最後に当てた値（#414）
        self._auto_default = False
        #: 画面に出している AI からの質問（#296） 出ている間は、入力欄から送った文を答えにする
        self._question: Question | None = None
        #: あいまいなときに AI に質問させるか（設定） 会話を作るときに指示の文と道具へ渡す
        self._ask_questions = True
        #: 長い作業は計画を先に示させるか（設定 #340） 質問と同じく会話を作るときに渡す
        self._plan_first = True
        #: 開いている作品の計画（#340） ブリッジと同じ物を見る
        self._plan = self._bridge.plan
        self._checkpoint_open = False
        #: 外へ送ってよいかを尋ねる窓（#342） 試験はここを差し替えて答える
        self.ask_send: Callable[[QWidget | None, SendRequest], SendAnswer | None] = ask_send
        #: 送ってよいかの窓を出している間は真 窓の間も見張りの時計は回るので、2 つ目を出さない
        self._asking_send = False
        #: 応答が 1 往復終わった回数 無人での確認に使う
        self._turns_done = 0
        #: 送ってまだ応答が終わっていない指示（送った順） 会話を繋ぎ直してよいかの
        #: 判断と、続けて送った指示の取り消しの段を、その指示の名前で開くのに使う
        self._queued: deque[str] = deque()
        #: 出した会話（言った人、文） 補足は言った人が ``None`` テーマを切り替えたときに
        #: 今の色で書き直すために持つ
        self._log: list[tuple[str | None, str]] = []
        #: 1 度でも画面に出たか 出る前の幅は置き方が決める前の仮の値で、その幅で折り返した
        #: 高さを最小に入れると、窓が出るときにその高さまで縦に伸びる（#316 :meth:`_fit_wrapped`）
        self._shown = False

        # --- いま応えている指示（状態の行と区切りの行に使う） ---
        #: 経過秒を測る時計 試験で差し替える（本物の時計だと秒の境目で揺れる）
        self._clock: Callable[[], float] = time.monotonic
        #: いまの指示に取りかかった時刻 応えている指示が無ければ ``None``
        self._turn_started: float | None = None
        #: 指示を部品の入れ替えの間持っていて、使った量（#344）をまだ数え始めていないか
        #: 数え始めるのは会話へ渡す所（:meth:`_pass_held`）
        self._usage_waiting = False
        #: いまの指示で AI が呼んだ道具の数と、そのうち失敗した数
        self._turn_tools = 0
        self._turn_failures = 0
        #: いまの指示でエラーが出たか 区切りの行を「失敗」にする
        self._turn_error = False
        #: いまの指示が Claude Code の上限（手数・費用）で止まったか 計画の止まった訳（#340）を
        #: 引き継ぎ（#346）と同じ「上限」にする エラーの訳のままだと、計画は「応え終えた」と残る
        self._turn_limited = False
        #: 中断を頼んだか 区切りの行を「中断」にし、状態の行で中断の途中だと見せる
        self._stopping = False
        #: いま使っている道具の名前
        self._tool = ""
        #: 会話が Claude Code に繋がったか 繋がるまでは「接続しています…」と出す
        self._connected = False
        #: 実行中に回る印を出すか（設定） 切っても文字の状態は出す
        self._animate = True
        #: 指示がすべて終わったらタスクバーで知らせるか（設定）
        self._alert_when_done = False

        # --- 止まった指示の引き継ぎ（#346） ---
        #: いまの指示で起きたこと（呼んだ道具・失敗・許されなかった物・止まった訳）
        self._record = TurnRecord()
        #: いまの指示の取り消しの段の名前 引き継ぎの「Ctrl+Z で〜を戻す」に書く
        self._checkpoint_label = ""
        #: 欄に出している引き継ぎ
        self._handoff: Handoff | None = None
        #: 止まったときに引き継ぎを欄に出すか（設定） 切っても作って置き、AI は読める
        self._show_handoffs = True
        #: ログインの失敗を見て、まだ AI が応えていない（#412）
        self._login_failed = False
        #: ログインの失敗の後、まだ〔ログイン…〕を押していない 続きを頼むのはその後
        self._login_waiting = False

        # --- 部品が古くて断られたとき ---
        #: いまの指示で「Claude Code が古くて、このモデルを使えない」と断られた
        self._outdated: OutdatedClaudeCode | None = None
        #: 部品を新しくしてから、いまの指示を送り直すところ
        self._retrying = False
        #: いまの指示は 1 度送り直した 送り直しても断られたら、もう送り直さず案内を出す
        self._retried = False
        #: 部品を裏で新しくする物 自動の更新（設定で切れる）と、断られたときの立て直しに使う
        self._updater = updater if updater is not None else PartsUpdater(AI_PACK, self)
        self._updater.prepare = self._release_session
        self._updater.finished.connect(self._on_parts_updated)
        # 後に繋ぐ Qt は繋いだ順に呼ぶので、_on_parts_updated が指示を渡し終えてから知らせが出る
        self._updater.finished.connect(lambda *_: self.parts_settled.emit())
        #: AI 連携の環境が使えるか（:meth:`_refresh_availability` で覚える） 計画の欄は見張りの
        #: 時計（80 ミリ秒）ごとに合わせるので、そのたびに部品の版・PATH・ファイルを調べ直さない
        self._ready = False

        self._build()
        # 導入の欄から入れるときも、会話を先に畳ませて畳み終わるのを裏で待つ
        self._setup.prepare = self._release_session
        theme_signals().changed.connect(self._redraw_log)
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self._poll)
        self._timer.start()
        self._refresh_availability()
        self._refresh_status()
        self._updater.schedule()

    # --- 組み立て ---

    def _build(self) -> None:
        self._setup = SetupSection(AI_PACK, self)
        self._setup.finished.connect(self._on_setup_finished)

        # 今どのモデルで話しているかが、いつも見えるように欄の一番上へ置く
        self._model = QComboBox(self)
        for model in MODELS:
            self._model.addItem(tr(model.label), model.id)
        self._model.setToolTip(tr("「既定」は Claude Code がアカウントに合わせて選ぶモデル"))
        self._effort = QComboBox(self)
        for effort in EFFORTS:
            self._effort.addItem(tr(effort.label), effort.value)
        self._effort.setToolTip(
            tr("考える深さ 高くするほどよく考えてから答える代わりに、遅く、使う量も増える")
        )
        self._model.currentIndexChanged.connect(self._on_choice_changed)
        self._effort.currentIndexChanged.connect(self._on_choice_changed)

        # 名前と欄の組ごとに折り返す 1 列に並べると、モデルの名前の欄と深さの欄の幅の和が
        # AI のパネルの最小の幅になり、設定パネルと重ねた右の列が 1366 の画面で広がりすぎた
        # 組を崩さないのは、欄だけが次の行へ落ちると、どの名前の欄か読めなくなるため
        # 並びは部品に入れて、AI の部品が入っていない間は隠す 入れる前はモデルを選んでも
        # 送れず、導入の欄と並びの両方が開いていると、窓の最小の高さが 1280x720 の画面で
        # 大きい書体の余白を食う（並びは狭い所で折り返し、その行の分まで高さを取る）
        self._choices = QWidget(self)
        choices = FlowLayout(self._choices)
        choices.setContentsMargins(0, 0, 0, 0)
        for text, box in ((tr("モデル"), self._model), (tr("考える深さ"), self._effort)):
            pair = QWidget(self)
            pair_layout = QHBoxLayout(pair)
            pair_layout.setContentsMargins(0, 0, 0, 0)
            pair_layout.addWidget(QLabel(text, pair))
            pair_layout.addWidget(box)
            choices.addWidget(pair)
        # 使える間は導入の欄を隠しているので、手で更新を確かめる入口をここに置く
        # 組と同じく折り返すので、狭い窓でもパネルの最小の幅は広がらない
        # 開け閉めのボタンだと分かる見た目にする（押し込まれた見た目・▸ ▾ の印）
        self._parts_button = DisclosureButton(
            tr("AI の部品"), tr("AI の部品の版と更新を開く / 閉じる"), self
        )
        self._parts_button.toggled.connect(self._on_parts_toggled)
        choices.addWidget(self._parts_button)

        # 導入の欄を「AI の部品」のまとまりとして枠で囲み、見出しと閉じる印を付ける
        # 枠が無いと、開いた欄がどのボタンの物か・どこまでが欄かが分からない
        self._parts_box = QFrame(self)
        self._parts_box.setObjectName("ai_parts_box")
        themed_style(
            self._parts_box,
            lambda: (
                f"QFrame#ai_parts_box {{ border: 1px solid {Colors.BORDER.name()};"
                " border-radius: 3px; }"
            ),
        )
        parts_title = QLabel(tr("AI の部品"), self._parts_box)
        title_font = parts_title.font()
        title_font.setBold(True)
        parts_title.setFont(title_font)
        self._parts_close = QToolButton(self._parts_box)
        self._parts_close.setText(tr("×"))
        self._parts_close.setToolTip(tr("閉じる"))
        self._parts_close.setAccessibleName(tr("AI の部品を閉じる"))
        self._parts_close.setAutoRaise(True)
        self._parts_close.clicked.connect(lambda: self._show_parts(False))
        parts_header = QHBoxLayout()
        parts_header.setContentsMargins(0, 0, 0, 0)
        parts_header.addWidget(parts_title)
        parts_header.addStretch(1)
        parts_header.addWidget(self._parts_close)
        # 導入の欄は巻物に入れる 未導入の間は欄が開いたままで、説明の行とボタンの全部の
        # 高さが窓の最小の高さに足され、1280x720 の画面で大きい書体の余白を食った（CI で
        # 窓の最小が 556 画素） 広い所では全部が見え、狭い所ではボタン 1 行分まで縮んで巻ける
        self._parts_scroll = QScrollArea(self._parts_box)
        self._parts_scroll.setWidgetResizable(True)
        self._parts_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._parts_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._parts_scroll.setWidget(self._setup)
        self._parts_scroll.setMinimumHeight(self._parts_close.sizeHint().height())
        parts_layout = QVBoxLayout(self._parts_box)
        parts_layout.setContentsMargins(6, 2, 6, 4)
        parts_layout.setSpacing(2)
        parts_layout.addLayout(parts_header)
        parts_layout.addWidget(self._parts_scroll)
        # 開け閉めは覚えない 毎回閉じた状態で始める（使えない間だけは開いたまま）
        self._parts_box.setVisible(False)

        # ログインは Claude Code 自身の画面で済ませてもらう 鍵やパスワードを
        # このソフトの入力欄で受け取らない
        self._login_box = QFrame(self)
        self._login_text = QLabel(tr(_LOGIN_NOT_YET), self._login_box)
        self._login_text.setWordWrap(True)
        themed_style(self._login_text, lambda: f"color: {Colors.TEXT_MUTED.name()};")
        self._login_button = QPushButton(tr("ログイン…"), self._login_box)
        self._login_button.clicked.connect(self.open_login)
        login_layout = QHBoxLayout(self._login_box)
        login_layout.setContentsMargins(0, 0, 0, 0)
        login_layout.addWidget(self._login_text, 1)
        login_layout.addWidget(self._login_button)

        self._view = QTextBrowser(self)
        self._view.setOpenExternalLinks(False)
        themed_style(
            self._view,
            lambda: (
                f"background-color: {Colors.PANEL_ALT.name()};"
                f"border: 1px solid {Colors.BORDER.name()};"
            ),
        )

        self._approval_box = QFrame(self)
        self._approval_box.setFrameShape(QFrame.Shape.StyledPanel)
        self._approval_box.setVisible(False)
        self._approval_text = QLabel(self._approval_box)
        self._approval_text.setWordWrap(True)

        self._approval_allow = QPushButton(tr(ALLOW_TEXT), self._approval_box)
        self._approval_allow.clicked.connect(lambda: self._answer(True))
        self._approval_always = QPushButton(tr("以降は確認しない"), self._approval_box)
        self._approval_always.clicked.connect(lambda: self._answer(True, always=True))
        # 1 本の編集で確かめが 41〜75 回出た（#414） 道具ごとの「以降は確認しない」では
        # 道具の種類の数だけ押すことになるので、指示 1 回分をまとめて許す口も置く
        self._approval_turn = QPushButton(tr(TURN_TEXT), self._approval_box)
        self._approval_turn.setToolTip(
            tr(
                "この指示が終わるまで、取り消せる編集を確かめずに進める 保存・書き出しなど"
                "取り消せない操作と、AI へ送る物の確かめは出る 次の指示ではまた確かめる"
            )
        )
        self._approval_turn.clicked.connect(lambda: self._answer(True, turn=True))
        deny = QPushButton(tr("拒否"), self._approval_box)
        deny.clicked.connect(lambda: self._answer(False))

        approval_buttons = QHBoxLayout()
        approval_buttons.setContentsMargins(0, 0, 0, 0)
        approval_buttons.addStretch(1)
        approval_buttons.addWidget(deny)
        approval_buttons.addWidget(self._approval_always)
        approval_buttons.addWidget(self._approval_turn)
        approval_buttons.addWidget(self._approval_allow)

        approval_layout = QVBoxLayout(self._approval_box)
        approval_layout.setContentsMargins(8, 6, 8, 6)
        approval_layout.addWidget(self._approval_text)
        approval_layout.addLayout(approval_buttons)

        # 上限に当たったとき（#344） 許可の箱と同じ形で、パネルの中に出す 窓にすると、
        # 任せて別の作業をしている人の前に急に割り込む
        self._budget_box = QFrame(self)
        self._budget_box.setFrameShape(QFrame.Shape.StyledPanel)
        self._budget_box.setVisible(False)
        self._budget_text = QLabel(self._budget_box)
        self._budget_text.setWordWrap(True)
        self._budget_go = QPushButton(self._budget_box)
        self._budget_go.clicked.connect(lambda: self._reply_budget(True))
        self._budget_stop = QPushButton(tr(BUDGET_STOP_TEXT), self._budget_box)
        self._budget_stop.clicked.connect(lambda: self._reply_budget(False))
        budget_buttons = QHBoxLayout()
        budget_buttons.setContentsMargins(0, 0, 0, 0)
        budget_buttons.addStretch(1)
        budget_buttons.addWidget(self._budget_stop)
        budget_buttons.addWidget(self._budget_go)
        budget_layout = QVBoxLayout(self._budget_box)
        budget_layout.setContentsMargins(8, 6, 8, 6)
        budget_layout.addWidget(self._budget_text)
        budget_layout.addLayout(budget_buttons)

        self._build_question_box()

        # 長い作業の計画と進み具合（#340） 会話の欄の真下に置く 確かめの箱や質問の箱より上に
        # 置くのは、それらが出ている間も、どの手順の中で止まっているかが読めるように
        self._plan_box = PlanBox(self)
        self._plan_box.pause_requested.connect(self.pause_plan)
        self._plan_box.resume_requested.connect(self.resume_plan)
        self._plan_box.close_requested.connect(self.close_plan)
        # 演出の計画（#479） 計画の欄の真下に置く 人が外して〔付ける〕を押すまで残る
        self._direction_box = DirectionPlanBox(self)
        self._direction_box.toggled.connect(self._toggle_direction)
        self._direction_box.apply_requested.connect(self.apply_direction)
        self._direction_box.cancel_requested.connect(self.cancel_direction)
        self._direction_box.close_requested.connect(self.close_direction)

        # 部品が古くて断られたときの案内 その場で押せる更新のボタンを添える
        # 案内の文だけだと、どこで更新するのかを探させることになる
        self._update_box = QFrame(self)
        self._update_box.setFrameShape(QFrame.Shape.StyledPanel)
        self._update_box.setVisible(False)
        self._update_text = QLabel(self._update_box)
        self._update_text.setWordWrap(True)
        self._update_button = QPushButton(tr(UPDATE_PARTS_LABEL), self._update_box)
        self._update_button.clicked.connect(self.update_parts)
        update_layout = QHBoxLayout(self._update_box)
        update_layout.setContentsMargins(8, 6, 8, 6)
        update_layout.addWidget(self._update_text, 1)
        update_layout.addWidget(self._update_button)

        self._build_handoff_box()

        self._input = _Input(self)
        self._describe_send_key()
        self._input.setMaximumHeight(96)
        # 最小は行の数で決める Qt の既定（巻物の欄の最小）は会話の欄と合わせて 140 画素あり、
        # 設定パネルと重ねた右の列の最小の高さになって、1280x720 の画面に窓が収まらなかった
        # 書体で行の高さが変わっても、会話は 2 行・入力は 1 行が必ず見える
        areas: tuple[tuple[QTextBrowser | QPlainTextEdit, int], ...] = (
            (self._view, 2),
            (self._input, 1),
        )
        for area, lines in areas:
            frame = 2 * area.frameWidth()
            margin = round(2 * area.document().documentMargin())
            area.setMinimumHeight(lines * area.fontMetrics().lineSpacing() + frame + margin)
        self._input.submitted.connect(self.send)

        # 状態の行 文字で出し、色だけに頼らない 秒が進むたびに書き換えるのはこの
        # 行の文字だけで、ほかの部品は作り直さない（#251 のように入力の途中で
        # 打っている位置が飛ばないように）
        self._busy_mark = _BusyMark(self)
        self._busy_mark.setVisible(False)
        self._status_text = QLabel(self)
        # 幅は文字に合わせて広げない 長い道具の名前で右の列の最小の幅が広がり、
        # 1366 の画面で窓に収まらなくなる 収まらない分は切れて見えるだけにする
        self._status_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        themed_style(self._status_text, lambda: f"color: {Colors.TEXT_MUTED.name()};")
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(6)
        status_row.addWidget(self._busy_mark)
        status_row.addWidget(self._status_text, 1)

        # 使った量（#344） 状態の行と同じく幅を文字に合わせて広げない 収まらない分は切れる
        # ので、全部はツールチップで読めるようにする
        self._usage_text = QLabel(self)
        self._usage_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        themed_style(self._usage_text, lambda: f"color: {Colors.TEXT_MUTED.name()};")

        self._auto = QCheckBox(tr("変更を自動で承認"), self)
        # 入れても止まる所があると先に分かるようにする 知らないと、任せて席を外した後に
        # 確かめの窓が出たまま待っていたことに、戻ってから気付く
        self._auto.setToolTip(
            tr(
                "取り消せる編集を確かめずに進めます 保存・書き出しなど取り消せない操作は、"
                "入れていても毎回確かめます"
            )
        )
        self._auto.toggled.connect(self._set_auto_approve)
        self._send_button = QPushButton(tr("送信"), self)
        self._send_button.clicked.connect(self.send)
        self._stop_button = QPushButton(tr("中断"), self)
        self._stop_button.clicked.connect(self.interrupt)
        self._stop_button.setEnabled(False)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(self._auto)
        controls.addStretch(1)
        controls.addWidget(self._stop_button)
        controls.addWidget(self._send_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)
        layout.addWidget(self._choices)
        layout.addWidget(self._parts_box)
        layout.addWidget(self._login_box)
        layout.addWidget(self._view, 1)
        layout.addWidget(self._plan_box)
        layout.addWidget(self._direction_box)
        layout.addWidget(self._approval_box)
        layout.addWidget(self._budget_box)
        layout.addWidget(self._question_box)
        layout.addWidget(self._update_box)
        layout.addWidget(self._handoff_box)
        layout.addLayout(status_row)
        layout.addWidget(self._usage_text)
        layout.addWidget(self._input)
        layout.addLayout(controls)

    def _build_question_box(self) -> None:
        """AI からの質問の箱（#296） 承認の箱のすぐ下に出す

        箱ごと巻物にする 選択肢 4 つに説明を付けると 10 行を超え、そのまま足すと
        1280x720 の画面で入力欄と会話の欄が潰れる 広い所では全部が見え、狭い所では
        2 行まで縮んで巻ける
        """
        self._question_box = QScrollArea(self)
        self._question_box.setFrameShape(QFrame.Shape.StyledPanel)
        self._question_box.setWidgetResizable(True)
        self._question_box.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # 巻物の既定は縦にも広がりたがり、会話の欄から高さを奪う 中身の高さまでにする
        self._question_box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        # 最小は 2 行 3 行にすると、狭い窓では AI のパネルの最小の高さが窓の最小の高さを
        # 決めるようになり、行の高い書体の機械で 1280x720 の画面の中身を超えうる
        lines = 2 * self.fontMetrics().lineSpacing()
        self._question_box.setMinimumHeight(lines + 2 * self._question_box.frameWidth())
        self._question_box.setVisible(False)

        inner = QWidget(self._question_box)
        self._question_text = QLabel(inner)
        self._question_text.setWordWrap(True)
        bold = self._question_text.font()
        bold.setBold(True)
        self._question_text.setFont(bold)
        # 選択肢は質問ごとに作り直す 入れ物だけを持つ
        self._question_choices = QWidget(inner)
        #: 複数選べる質問の、選択肢の名前とチェック 名前はボタンの文字から読み戻さない
        #: （& を印の文字に変えて出すので、読み戻すと AI が書いた名前と食い違う）
        self._question_checks: list[tuple[str, QCheckBox]] = []
        choices_layout = QVBoxLayout(self._question_choices)
        choices_layout.setContentsMargins(0, 0, 0, 0)
        choices_layout.setSpacing(4)
        self._question_note = QLabel(inner)
        self._question_note.setWordWrap(True)
        themed_style(self._question_note, lambda: f"color: {Colors.TEXT_MUTED.name()};")

        self._question_other = QPushButton(tr("その他（入力欄に書く）"), inner)
        self._question_other.setToolTip(tr("選択肢に無い答えを、下の入力欄に書いて送る"))
        self._question_other.clicked.connect(lambda: self._input.setFocus())
        self._question_send = QPushButton(tr("選んだ物で答える"), inner)
        self._question_send.clicked.connect(self._reply_checked)
        # 狭いパネルでも 2 つのボタンが欠けないように折り返す
        buttons = QWidget(inner)
        buttons_layout = FlowLayout(buttons)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.addWidget(self._question_other)
        buttons_layout.addWidget(self._question_send)

        inner_layout = QVBoxLayout(inner)
        inner_layout.setContentsMargins(8, 6, 8, 6)
        inner_layout.addWidget(self._question_text)
        inner_layout.addWidget(self._question_choices)
        inner_layout.addWidget(self._question_note)
        inner_layout.addWidget(buttons)
        self._question_box.setWidget(inner)

    def _build_handoff_box(self) -> None:
        """止まった指示の引き継ぎの欄（#346） 要約の全文は会話の欄に残し、ここは頭の 1 行と操作だけ

        全文を欄に出すと、狭い窓で会話の欄と入力欄が潰れる 全文は会話の欄にあるので巻き戻せば
        読め、〔要約をコピー〕は全文を写す 〔続きを頼む〕は入力欄に指示を入れるだけで送らない
        送る前に人が書き足せるように 要約の中身は入力欄に写さず、AI に道具で読ませる
        （外へ送る物の同意 #342 を通す 写すと、伏せるはずの素材の名前が指示の文として出る）
        """
        self._handoff_box = QFrame(self)
        self._handoff_box.setFrameShape(QFrame.Shape.StyledPanel)
        self._handoff_box.setVisible(False)
        self._handoff_text = QLabel(self._handoff_box)
        self._handoff_text.setWordWrap(True)
        self._handoff_close = QToolButton(self._handoff_box)
        self._handoff_close.setText(tr("×"))
        self._handoff_close.setToolTip(tr("閉じる（要約は会話の欄に残ります）"))
        self._handoff_close.setAccessibleName(tr("引き継ぎを閉じる"))
        self._handoff_close.setAutoRaise(True)
        self._handoff_close.clicked.connect(self._hide_handoff)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(self._handoff_text, 1)
        header.addWidget(self._handoff_close, 0, Qt.AlignmentFlag.AlignTop)

        self._handoff_copy = QPushButton(tr("要約をコピー"), self._handoff_box)
        self._handoff_copy.setToolTip(tr("何をやって・どこで止まったかの要約を、全文コピーする"))
        self._handoff_copy.clicked.connect(self.copy_handoff)
        self._handoff_continue = QPushButton(tr("続きを頼む"), self._handoff_box)
        self._handoff_continue.setToolTip(
            tr("要約を読んで続けるよう頼む指示を入力欄に入れる（送るのは〔送信〕で）")
        )
        self._handoff_continue.clicked.connect(self.continue_from_handoff)
        # 狭いパネルでも 2 つのボタンが欠けないように折り返す
        buttons = QWidget(self._handoff_box)
        buttons_layout = FlowLayout(buttons)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.addWidget(self._handoff_copy)
        buttons_layout.addWidget(self._handoff_continue)

        layout = QVBoxLayout(self._handoff_box)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.addLayout(header)
        layout.addWidget(buttons)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt の命名規約
        super().resizeEvent(event)
        self._fit_wrapped()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt の命名規約
        super().showEvent(event)
        # 出る前に溜まっていた大きさの知らせは、出る印が付く前に配られて数えずに終わる
        # ここで置き方が決めた幅で数え直さないと、狭いパネルの折り返しが最小の高さに入らない
        self._shown = True
        self._fit_wrapped()

    def _fit_wrapped(self) -> None:
        """折り返す部品の、今の幅での高さを、パネルの最小の高さに入れる

        モデルの並び（FlowLayout）と、文を折り返す箱（ログインの案内・承認・部品の更新）は、
        幅が狭いと行が増えるのに、最小の高さは 1 行のまま数えられる パネルが最小の高さ
        まで縮められると（質問の箱を出した狭い窓など）、増えた行の分だけ下の部品が重なる
        並びだけを見ていたときは、ログインの済んでいない機械（CI）で案内の箱が並びに重なった
        箱の文は出し入れのたびに変わるので、状態を当て直す所（_refresh_status）からも呼ぶ

        1 度も出ていない間は数えない 出る前の幅は作ったときの仮の幅（100 画素など）で、
        そこで折り返すとログインの案内だけで 460 画素を超える その最小が窓の最小に足され、
        窓が出るときに頼んだ大きさ（覚えている大きさ・既定の大きさ）より縦に伸びて、
        落ち着いて最小が下がっても伸びたまま残った（#316 タイムラインが狭くなる）
        """
        if not self._shown:
            return
        width = self.width()
        layout = self.layout()
        if layout is not None:
            margins = layout.contentsMargins()
            width -= margins.left() + margins.right()
        parts = (
            self._choices,
            self._login_box,
            self._approval_box,
            self._update_box,
            self._handoff_box,
        )
        for part in parts:
            # isVisible ではなく isHidden で見る 別のタブの裏にいる間に窓を縮められても、
            # 前に出したときの高さが合っているように
            if part.isHidden():
                continue
            need = part.heightForWidth(width)
            if need > 0 and part.minimumHeight() != need:
                part.setMinimumHeight(need)

    # --- 状態 ---

    def _refresh_availability(self) -> None:
        status = self._setup.status
        ready = status.ready
        self._ready = ready
        # 使えない間は導入の欄が入口なので開いたままにし、閉じられないようにする
        self._parts_close.setVisible(ready)
        self._parts_button.setEnabled(ready)
        self._choices.setVisible(ready)
        self._show_parts(not ready)
        self._input.setEnabled(ready)
        self._send_button.setEnabled(ready)
        # 入っていない間はログインの話をしない 導入の案内と重なって読みにくい
        self._refresh_login()
        if not ready:
            self._say(tr_later("案内"), tr_filled(status.summary()))

    def _on_setup_finished(self, succeeded: bool) -> None:
        self._refresh_availability()
        if not succeeded:
            # 使える状態のまま失敗すると欄ごと隠れ、何が起きたかのログが読めなくなる
            self._show_parts(True)
        elif self._setup.note:
            # 使える状態になると導入欄ごと隠れるので、再起動の要る・要らないの
            # 案内は会話の欄へ写す 写さないと、読めないまま消える
            self._say(tr_later("案内"), tr_filled(self._setup.note))
        if self._setup.status.ready:
            # 入れている間に送って持っておいた指示を、入れ終えた部品の会話へ渡す
            self._pass_held()
        elif self._queued:
            # 入れ直しに失敗して使えなくなった 持っておいた指示は渡せないので、送れなかったと
            # 言って終える 持ったままだと、状態の行が実行中のまま待ち続ける
            self._note(tr("AI 連携の環境が使えないため、待っていた指示は送りませんでした"))
            self._record.stop(
                StopReason.ERROR, tr_later("AI 連携の環境を入れ直せず、使えなくなりました")
            )
            self._record_dropped(list(self._queued)[1:])
            self._finish_turn()
            self._close_checkpoint()
            self._queued.clear()
            self._stop_button.setEnabled(False)
        self._refresh_status()

    def _on_parts_toggled(self, opened: bool) -> None:
        """〔AI の部品〕を押した 使える間も、版を見て更新を確かめられるように欄を出し入れする"""
        if not opened and not self._setup.status.ready:
            # 使えない間は導入の欄が入口なので閉じさせない
            self._show_parts(True)
            return
        self._parts_box.setVisible(opened)

    def _show_parts(self, opened: bool) -> None:
        """「AI の部品」の欄を開く・閉じる ボタンの押下の見た目と印も合わせる"""
        self._parts_box.setVisible(opened)
        self._parts_button.set_open(opened)

    def update_parts(self) -> None:
        """AI の部品を新しい版へ入れ替える（手で押した〔AI の部品を更新〕）

        導入の欄の pip（配布版では同じプロセスの pip）で入れ、ログを見せる 走っている
        会話は先に畳む Windows では動いている claude.exe を書き換えられず、pip が失敗する
        """
        if self._hold_reason():
            # 自動の入れ替えの最中・AI が応えている最中は入れない ボタンも押せなくしてある
            # （同じ導入先へ同時に書く・動いている Claude Code を置き換えられない）
            return
        self._retrying = False
        self._stop_button.setEnabled(False)
        self._update_box.setVisible(False)
        self._show_parts(True)
        # 会話は導入の欄が畳む（prepare = _release_session） 畳み終わるのを待つのは裏のスレッド
        # 入れている間に送った指示は会話へ渡さずに持ち、終わってから渡す（_holding）
        # 入力欄は閉じない 導入の欄の〔環境を更新〕を直に押したときと同じにする
        self._setup.start(upgrade=True)
        self._refresh_status()

    def open_login(self) -> None:
        """Claude Code を別の窓で開き、そこでログインしてもらう"""
        cli = claude_cli()
        if cli is None:
            self.status_message.emit(tr("Claude Code が見つかりません 先に環境を導入してください"))
            return
        try:
            open_login_window(cli)
        except OSError as exc:
            self._say(tr_later("エラー"), tr("Claude Code を開けませんでした: {exc}", exc=exc))
            return
        self._note(
            tr(
                "Claude Code を別の窓で開きました 案内に従ってログインしてください"
                " ログインが切れている場合は、開いた窓で /login と打ちます"
            )
        )
        # 窓でログインし直せば、止まった指示の続きを頼める 済んだかはこちらから確かめられない
        # ので、押した所で戻す 押さないうちは、頼んでも同じ失敗を繰り返すだけなので出さない
        # 計画の〔続ける〕も同じ
        self._login_waiting = False
        self._handoff_continue.setVisible(True)
        self._refresh_plan()

    def _refresh_login(self) -> None:
        """ログインの案内を出し入れする

        置き場に鍵があっても切れていることがあるので、ログインの失敗を見た後は、
        AI が応えるまで出したままにする
        """
        self._login_box.setVisible(
            self._setup.status.ready and (self._login_failed or not credentials_found())
        )

    def _set_login_failed(self, guide: str = "") -> None:
        """ログインの失敗の案内を箱に出す 空なら下げる

        文は会話が選んだ物をそのまま使う ここで決めると、初めての人にも「切れた」と出る
        """
        self._login_failed = bool(guide)
        self._login_waiting = bool(guide)
        self._login_text.setText(tr_filled(guide) if guide else tr(_LOGIN_NOT_YET))
        self._refresh_login()

    # --- モデルと考える深さ ---

    @property
    def model(self) -> str:
        return str(self._model.currentData())

    @property
    def effort(self) -> str:
        return str(self._effort.currentData())

    @property
    def send_log(self) -> SendLog:
        """AI へ送った物の記録（#425） 設定画面の「送った物を見る…」が読む"""
        return self._bridge.send_log

    def apply_preferences(self, preferences: Preferences) -> None:
        """本人の好み（設定画面か、前に欄の上で選んだもの）を当てる"""
        self._input.enter_sends = preferences.chat_enter_sends
        self._describe_send_key()
        # 選び直しの当て直し（_select_choices の中の _restart_when_idle）より先に持つ
        # 後にすると、切り替えた設定で会話を作り直す機会を逃す
        self._ask_questions = preferences.ai_ask_questions
        self._plan_first = preferences.ai_plan_first
        self._select_choices(preferences.ai_model, preferences.ai_effort)
        self._animate = preferences.ai_busy_animation
        self._alert_when_done = preferences.ai_done_alert
        self._show_handoffs = preferences.ai_handoff
        if not self._show_handoffs:
            self._hide_handoff()
        self._updater.set_enabled(preferences.ai_auto_update)
        self._updater.schedule()
        self._bridge.set_send_choices(preferences.send_choices())
        self._bridge.ask_each_call = preferences.ai_send_ask_each_call
        self._bridge.send_log.keep = preferences.ai_send_log
        self._bridge.ask_first = preferences.ai_ask_before_ungroup
        if preferences.ai_auto_approve != self._auto_default:
            # 設定が変わったときだけ合わせる 毎回入れ直すと、パネルで切った人の選びを
            # 関係の無い設定の変更が戻してしまう
            self._auto_default = preferences.ai_auto_approve
            self._auto.setChecked(preferences.ai_auto_approve)
        # 上限は次の道具の前から効く 応えている途中で変えても、会話を作り直さずに済む
        self._bridge.usage.limits = preferences.budget_limits()
        # 外の AI のブリッジにも、送る物の設定を同じく当てる 当てないと、設定で「尋ねずに
        # 送る」にした物まで外の AI の分だけ毎回尋ねる（ブリッジの既定は尋ねる）
        external = self._external_bridge
        external.set_send_choices(preferences.send_choices())
        external.ask_each_call = preferences.ai_send_ask_each_call
        # 自動の承認はアプリの中の AI の〔変更を自動で承認〕と別の値（#560） 同じにすると、
        # アプリの中で任せた人の作品を、外から黙って変えられる
        external.auto_approve = preferences.ai_external_auto_approve
        external.wait_seconds = float(preferences.ai_external_wait_seconds)
        self._clients.wait_seconds = float(preferences.ai_external_wait_seconds)
        # 設定の一覧から消した名乗りは取り消し 繋がっている接続も切る（帳面が切る）
        self._clients.set_remembered(preferences.ai_external_clients)
        if (
            self._external_on and not preferences.ai_external_access
        ):  # 受け付けた呼び出しと送る前の確かめを畳んでから閉じる 畳まないと、切った後に
            # 画面のスレッドで動いて答えが外へ出たり、送ってよいかの窓が出たりする 積まれた仕事は
            # ここ（画面のスレッド）で中断として返す ブリッジは取り替え、古い物は中断したまま
            # 捨てる 同じ物の中断を解くと、中断を見た後で積む途中だった古い仕事が、入れ直した
            # 後に動きうる
            external.cancel()
            external.pump()
            fresh = self._new_external_bridge()
            fresh.set_send_choices(preferences.send_choices())
            fresh.ask_each_call = preferences.ai_send_ask_each_call
            fresh.auto_approve = preferences.ai_external_auto_approve
            fresh.wait_seconds = float(preferences.ai_external_wait_seconds)
            # 「アプリを閉じるまで」の答えは受け継ぐ（アプリの中の AI の答えとは混ぜない）
            fresh.carry_send_answers(external)
            self._external_bridge = fresh
            self._remote.set_handle(RemoteService(fresh.invoke, clients=self._clients).handle)
        self._external_on = preferences.ai_external_access
        problem = self._remote.set_enabled(preferences.ai_external_access)
        if not preferences.ai_external_access:
            # 受け口を閉じると開けたままの 1 本も切れるが、帳面の接続と待っている問いもここで畳む
            # 畳まないと、切った後も状態の表示に「接続中」が残り、許すかの窓が出る
            self._clients.end_all()
        if problem:
            # 開けなかった訳を出す 黙ると、設定を入れたのに外の AI から繋がらない訳が分からない
            self.status_message.emit(problem)
        self._apply_http(preferences)
        self._refresh_status()

    def _apply_http(self, preferences: Preferences) -> None:
        """HTTP の API（#507）の設定を当てる 送る物と待つ長さは外の AI と同じ、自動の承認は別"""
        http = self._http_bridge
        if self._http_on and not preferences.http_api_enabled:
            # 外の AI と同じく、待っている呼び出しと確かめを畳んでからブリッジを取り替える
            http.cancel()
            http.pump()
            fresh = self._new_external_bridge()
            fresh.carry_send_answers(http)
            self._http_bridge = http = fresh
        http.set_send_choices(preferences.send_choices())
        http.ask_each_call = preferences.ai_send_ask_each_call
        http.auto_approve = preferences.http_api_auto_approve
        http.wait_seconds = float(preferences.ai_external_wait_seconds)
        self._http_on = preferences.http_api_enabled
        problem = self._http.set_enabled(
            preferences.http_api_enabled,
            port=preferences.http_api_port,
            token=preferences.http_api_token,
        )
        self._http_problem = problem
        if problem:
            self.status_message.emit(problem)
        self._refresh_http_indicator()

    def _refresh_http_indicator(self) -> None:
        """状態の表示の「HTTP の API 受付中」 受け口が開いていることを設定を開かずに分かるように"""
        port = self._http.port if self._http.listening else None
        indicator = self.http_indicator
        if port is None:
            indicator.setVisible(False)
            return
        text = tr("HTTP の API 受付中（127.0.0.1:{port}）", port=port)
        if indicator.text() != text:
            indicator.setText(text)
            indicator.setToolTip(
                tr(
                    "同じ PC の中の、合言葉を知るプログラムが作品を読み、"
                    "許可の窓で許した編集を行える 止めるときは 表示 → 設定… の"
                    "「HTTP の API を受け付ける」を切る"
                )
            )
        indicator.setVisible(True)

    @property
    def http_listening(self) -> bool:
        """HTTP の API を受け付けているか（#507）"""
        return self._http.listening

    def _new_external_bridge(self) -> ExternalBridge:
        """外の AI のブリッジを作る 切るたびに取り替えるので、作り方を 1 か所にする

        窓の答えは画面が覚える（待っている呼び出しは覚えない :meth:`_check_send`） 編集の順番
        （#560 アプリの中の AI が応えている間は待たせる）は取り替えても同じ物を見る
        送ってよいかの窓の名乗りは呼び出しごとの出し所（#560 外の AI の名前）から作る
        """
        bridge = ExternalBridge(self._host, send_log=self._send_log, order=self._edit_order)
        bridge.screen_keeps_answers = True
        return bridge

    @property
    def external_listening(self) -> bool:
        """外の AI からの接続を受け付けているか（#559）"""
        return self._remote.listening

    def _select_choices(self, model: str, effort: str) -> None:
        # 当てるだけで「選び直した」と知らせない 知らせると、設定を読んだだけで
        # 保存と会話の張り直しが走る
        for box, value in ((self._model, model), (self._effort, effort)):
            box.blockSignals(True)
            box.setCurrentIndex(max(0, box.findData(value)))
            box.blockSignals(False)
        self._on_choice_changed(notify=False)

    def _on_choice_changed(self, _index: int = -1, *, notify: bool = True) -> None:
        choice = find_model(self.model)
        # 受け付けないモデルでは選べなくする 選べたままだと、選んだのに効いていない
        self._effort.setEnabled(choice is None or choice.effort)
        self._restart_when_idle()
        if notify:
            self.choices_changed.emit(self.model, self.effort)

    def _restart_when_idle(self) -> None:
        """選び直した組を、送った指示がすべて終わっていれば当てる

        SDK は会話の途中でエフォートを変えられないので、繋ぎ直す 指示が残って
        いる間は待ち、最後の応答が終わった所（_handle）でもう一度呼ばれる
        ``session.busy`` だけでは見ない 送った直後（Claude Code の起動と接続の
        数秒）は busy が立っておらず、その間に畳むと送った指示が消える
        """
        session = self._session
        if session is None or self._queued or session.busy:
            return
        if (session.model, session.effort) != self._wanted():
            self._restart_session()
        elif self._session_mode != self._host.project.settings.layer_mode:
            # 置き方の方式が会話の途中で変わった 指示の文（system_prompt）は会話を
            # 作るときにしか渡せないので、繋ぎ直して今の方式の説明を当てる 古い説明の
            # ままだと、混合にした作品で AI が無いはずの組の片方を探し回る
            self._restart_session(
                tr(
                    "置き方の方式が変わったので、次の指示から新しい会話を始めます"
                    "（それまでのやり取りは引き継ぎません）"
                )
            )
        elif session.ask != self._ask_questions:
            # 聞き返す基準と質問の道具も、会話を作るときにしか渡せない 繋ぎ直さないと、
            # 切った人がまだ質問され、入れた人は聞き返されない
            self._restart_session(
                tr(
                    "AI が質問するかの設定が変わったので、次の指示から新しい会話を始めます"
                    "（それまでのやり取りは引き継ぎません）"
                )
            )
        elif session.plan != self._plan_first:
            # 計画の決まりと道具も同じ（#340） 繋ぎ直さないと、切った人の会話でまだ計画を書く
            # 計画そのものは作品に付けて持つので、繋ぎ直しても〔続ける〕で続きから頼める
            self._restart_session(
                tr(
                    "AI が計画を示すかの設定が変わったので、次の指示から新しい会話を始めます"
                    "（それまでのやり取りは引き継ぎません）"
                )
            )

    def _settings_changed(self, session: AgentSession) -> bool:
        """会話を作るときにしか渡せない設定（質問と計画）が、会話を作った後に変わったか"""
        return session.ask != self._ask_questions or session.plan != self._plan_first

    def _wanted(self) -> tuple[str | None, str | None]:
        """いま選んでいる組を、会話が持つ形（空は None）で"""
        return self.model or None, effort_for(self.model, self.effort)

    def _restart_session(self, note: str = "") -> None:
        session = self._session
        if session is None:
            return
        self._session = None
        self._queued.clear()
        self._turn_started = None
        self._refresh_status()
        session.close(wait=False)
        label = self._model.currentText()
        self._note(
            note
            or tr(
                "次の指示から {label_text} "
                "で新しい会話を始めます（それまでのやり取りは引き継ぎません）",
                label_text=label,
            )
        )

    def _carry_over_queue(self) -> None:
        """待ちの指示を残したまま会話を作り直し、待ちを新しい会話へ渡す

        :meth:`_restart_session` は待ちを消すので使わない 今の会話は区切りを付け終える
        知らせ（acknowledge_turn）を待って止まっている 畳むときに、受け取ったまま始めて
        いない指示は捨てられる（AgentSession.close）ので、同じ指示が 2 回走ることは無い
        """
        session = self._session
        if session is None:
            return
        self._session = None
        session.close(wait=False)
        self._note(
            tr(
                "AI の進め方の設定（質問・計画）が変わったので、残りの指示は新しい会話で始めます"
                "（それまでのやり取りは引き継ぎません）"
            )
        )
        self._pass_held()

    def _describe_send_key(self) -> None:
        key = (
            tr("Enter で送信 Shift+Enter で改行")
            if self._input.enter_sends
            else tr("Ctrl+Enter で送信")
        )
        self._input.set_placeholder(
            tr("編集の指示を書いて {key}（例: 冒頭 10 秒を切って）", key=key)
        )

    def _set_auto_approve(self, enabled: bool) -> None:
        self._bridge.auto_approve = enabled
        if not enabled:
            self._bridge.forget_always()

    # --- 送受信 ---

    def send(self) -> None:
        """入力欄の内容を送る"""
        prompt = self._input.toPlainText().strip()
        if not prompt:
            return
        if self._question is not None:
            # 質問が出ている間に送った文は答え（自由な記述）にする 新しい指示として並べると、
            # 返事を待って止まっている今の指示が終わらず、並べた指示もいつまでも始まらない
            # 複数選べる質問なら、チェックした物も一緒に渡す
            if not self._question.spec.free_text:
                # 選択肢に無い答えを断った質問 渡すと、AI が決めた答えの形の外の文が届く
                # 書いた文は消さずに残す 答えた後に新しい指示として送れるように
                self._note(tr("この質問には選択肢から答えてください（入力欄の文は送っていません）"))
                return
            self._input.clear()
            self._reply_question(self._checked_labels(), prompt)
            return
        if not self._setup.status.ready:
            self.status_message.emit(tr("AI 連携の環境が入っていません"))
            return
        self._input.clear()
        self._submit(prompt)

    def _submit(self, prompt: str) -> None:
        """指示を並べて会話へ渡す 入力欄から送った指示も、計画の〔続ける〕も同じ道を通る"""
        # 「ログイン…」から済ませたかもしれない 済んでいれば案内を下げる
        self._refresh_login()
        # 方式を変えても知らせは来ない 送る前に確かめ、前の指示がすべて終わっていれば
        # 今の方式の説明で会話を作り直す（指示が残っている間は、終わった所で当てる）
        self._restart_when_idle()
        # 人が次の指示を送ったら引き継ぎの欄は下ろす 要約は会話の欄に残り、AI は get_handoff で
        # 読める 出したままだと、新しい指示も止まったように見える 続けて送ってあった指示が
        # 始まるだけのときは下ろさない（止まった指示の要約をコピーできなくなる）
        self._hide_handoff()
        self._say(tr_later("あなた"), prompt)
        self._queued.append(prompt)
        # 受け付けたらすぐ外の編集を待たせる 見張りの時計の次の回まで待つと、その間に外の編集が動く
        self._note_inside_working()
        if len(self._queued) == 1:
            # 応答待ちの指示が他に無いときだけ段を開く 残っているときは、前の
            # 指示が終わった所（_handle）で、この指示の段を開く
            self._open_checkpoint(prompt)
            self._begin_turn()

        self._stop_button.setEnabled(True)
        if not self._holding:
            self._dispatch(prompt)
        # 送った直後に「接続しています…」へ変える Claude Code の起動に数秒かかり、
        # その間に何も変わらないと、送れたのか分からない 部品を入れ替えている間は
        # 「更新しています…」と待ちの件数を出す
        self._refresh_status()

    @property
    def _holding(self) -> bool:
        """指示を会話へ渡さずに持っておく間か（部品を入れ替えている・入れ替えを待っている）

        入れ替えの最中に会話を始めると、入れ替える途中の Claude Code を起動してしまう
        導入の欄の〔環境を更新〕も同じ 数分かかる pip の間に会話を始めると、同じ導入先から
        SDK と claude.exe を読み始め、使用中の exe を置き換えられずに pip が失敗するか、
        書き換えている途中の部品を import する（PR #265 の Codex の指摘）
        持っておいた指示は、入れ替えが終わった所（:meth:`_on_parts_updated` と
        :meth:`_on_setup_finished`）で順に渡す（:meth:`_pass_held`）
        """
        return self._retrying or self._updater.installing or self._setup.busy

    def _pass_held(self) -> None:
        """持っておいた指示を会話へ渡す まだ持っておく間なら何もしない

        自動の入れ替えと導入の欄の終わりはどちらが先に来るか分からない 先に終わった方で
        渡すと、まだ入れている方の途中で会話を始めてしまう
        """
        if self._holding:
            return
        if self._usage_waiting and self._queued:
            # 持っておいた先頭の指示は、ここで初めて AI へ渡る 時間もここから数える
            self._usage_waiting = False
            self._bridge.begin_turn()
        for prompt in self._queued:
            self._dispatch(prompt)

    def _dispatch(self, prompt: str) -> None:
        """指示を会話へ渡す 会話がまだ無ければ作る"""
        if self._session is None:
            self._connected = False
            model, effort = self._wanted()
            # 会話を始めた時点の方式で指示を書く 分ける方式の説明のまま混合の作品を
            # 触らせると、リンクした音声クリップを探し回る
            layer_mode = self._host.project.settings.layer_mode
            self._session_mode = layer_mode
            self._session = AgentSession(
                self._bridge,
                model=model,
                effort=effort,
                system_prompt=system_prompt(
                    layer_mode, ask=self._ask_questions, plan=self._plan_first
                ),
                ask=self._ask_questions,
                plan=self._plan_first,
            )
        self._session.send(prompt)

    def _release_session(self) -> Callable[[], None]:
        """部品を入れ替える前に会話を畳む 戻り値は、畳み終わるのを待つ物（裏のスレッドで呼ぶ）

        ここで待つと画面が固まる（Claude Code が終わるまで数秒かかる）ので、待つのは
        入れ替えの直前、裏のスレッドで行う
        """
        session = self._session
        self._session = None
        if session is None:
            return _nothing
        session.close(wait=False)
        return session.wait_closed

    def _on_parts_updated(self, succeeded: bool, installed: str) -> None:
        """部品の入れ替えが終わった 持っておいた指示を新しい会話へ渡す"""
        retrying = self._retrying
        self._retrying = False
        # 入れ替えた部品で使えるかが変わる 覚えた値を合わせないと計画の欄の〔続ける〕が古いまま
        self._ready = self._setup.status.ready
        if succeeded and installed:
            self.status_message.emit(
                tr("AI の部品を新しくしました（{installed}）", installed=installed)
            )
        if retrying:
            if succeeded:
                self._note(tr("AI の部品を更新して送り直しました"))
                # 送り直しの応答で、もう一度断られたかどうかを見分けられるように
                # 断られた分の「失敗」も持ち越さない 送り直しが通れば「完了」と出す
                self._outdated = None
                self._turn_error = False
                self._record.forget(StopReason.ERROR)
            else:
                # 自動では直せなかった ここで初めて、何が起きたかと手での直し方を見せる
                # 入れ替えをやめた（設定で切った）ときも同じ 送り直しはやめ、続けて送って
                # 持っていた指示は今の版の会話へ渡す（持ったままだと、いつまでも応えない）
                self._show_outdated(self._outdated or OutdatedClaudeCode())
                self._give_up_turn()
                self._refresh_status()
                return
        self._pass_held()
        self._refresh_status()

    def _show_outdated(self, found: OutdatedClaudeCode) -> None:
        message = found.message()
        # 文は日本語で持ち（引き継ぎにも書く）、会話の欄と窓に出す所でだけ訳す
        self._say(tr_later("エラー"), tr_filled(message))
        self._update_text.setText(tr_filled(message))
        self._update_box.setVisible(True)

    def interrupt(self) -> None:
        if self._session is not None:
            self._session.interrupt()
            self._note(tr("中断しています…"))
            if self._queued:
                self._stopping = True
                self._refresh_status()

    # AI の側の作業は 3 つに分けて見せる 更新のための再起動を断るときに、どれが理由かで
    # 言い方と待ち方を変える（1 つの真偽にまとめると、本人が何も頼んでいない部品の自動更新でも
    # 「AI アシスタントが作業しています」と出て、何を待てばよいか分からない #528）

    @property
    def responding(self) -> bool:
        """本人が頼んだ指示に応えている最中か

        送った直後（Claude Code の起動と接続の数秒）は ``session.busy`` が立っていないので、
        残っている指示も見る
        """
        session = self._session
        return bool(self._queued) or (session is not None and session.busy)

    @property
    def setting_up(self) -> bool:
        """導入の欄から AI 連携の環境を入れている最中か"""
        return self._setup.busy

    @property
    def updating_parts(self) -> bool:
        """AI の部品を裏で自動で入れ替えている最中か 終わると :attr:`parts_settled` が出る"""
        return self._updater.installing

    def close_session(self) -> None:
        """会話を畳む ウィンドウを閉じるときに呼ぶ"""
        self._timer.stop()
        # 外の AI の受け口を閉じ、答えを待っている呼び出しを放す 窓が消えた後に、見張りの
        # 時計の止まったブリッジで外の呼び出しが待ち続けないように
        # 先に中断する 確かめを待つ呼び出しに答えを返させてから受け口を閉じる
        self._external_bridge.cancel()
        # 積まれた仕事も中断として返す 見張りの時計を止めた後なので、残すと呼び出しが待つ上限まで
        # 答えを待ち続ける
        self._external_bridge.pump()
        self._remote.close()
        # HTTP の受け口も閉じる 待っている要求は切れた合図で断りになる（閉じ終えるのは待たない）
        self._http_bridge.cancel()
        self._http_bridge.pump()
        self._http.set_enabled(False, port=0, token="")
        # 開けたままの 1 本（attach）は受け口を止めた合図で返る 帳面の接続と待っている問いも畳む
        self._clients.end_all()
        self._updater.stop()
        self._setup.cancel()
        if self._session is not None:
            self._session.close()
            self._session = None
        # 応えている途中で閉じた指示も、使った量を 1 日の置き場へ足す（#344） 足さないと、
        # 起動し直した後にその分だけ 1 日の上限を越えて使える 会話を畳んだ後に締めるのは、
        # 畳むまでに届いた知らせも数えるため
        self._bridge.end_turn()
        self._close_checkpoint()

    # --- 1 プロンプト = 1 Undo ---

    def _open_checkpoint(self, prompt: str) -> None:
        """この指示による編集をまとめて戻せるようにする"""
        if self._checkpoint_open:
            return
        label = prompt.strip().splitlines()[0]
        if len(label) > 24:
            label = label[:23] + tr("…")
        self._checkpoint_label = f"AI: {label}"
        self._host.document.begin_checkpoint(self._checkpoint_label, by=Author.AI)
        self._checkpoint_open = True

    def _close_checkpoint(self) -> None:
        if not self._checkpoint_open:
            return
        # 閉じると段の中の小さな段は 1 段にまとまり、何を変えたかの名前が読めなくなる
        # 引き継ぎ（#346）に載せる変えた手は、閉じる前に履歴から写す
        self._record.capture(self._host.document)
        self._checkpoint_open = False
        self._host.document.end_checkpoint()

    # --- ワーカーの見張り ---

    def _note_inside_working(self) -> None:
        """アプリの中の AI が指示に応えているかを、外の AI の編集の順番（#560）へ当てる

        指示を受け付けた所と、見張りの時計の頭と、AI の知らせを読んだ後に呼ぶ 時計の次の回まで
        遅らせると、その間に来た外の編集が待たずに動くか、待たずに断られる
        """
        session = self._session
        self._edit_order.set_inside_working(
            bool(self._queued) or (session is not None and session.busy)
        )

    def _poll(self) -> None:
        # 外の AI の呼び出しより先に、アプリの中の AI が応えているかを当てる
        self._note_inside_working()
        # まず AI からの依頼を実行する ここが UI スレッド
        self._bridge.pump()
        # 外の AI（#559）の呼び出しも同じ画面のスレッドで、アプリの中の AI の後に動かす
        self._external_bridge.pump()
        if self._remote.waiting_to_open and time.monotonic() >= self._remote_retry_at:
            # 前の接続が残っていて開けずにいた 1 秒おきに開き直してみる
            self._remote_retry_at = time.monotonic() + 1.0
            self._remote.retry()
        self._http_bridge.pump()
        if self._http.waiting_to_open and time.monotonic() >= self._http_retry_at:
            # 前の HTTP の受け口が閉じ終えていないか、ポートが塞がっていた 1 秒おきに開き直す
            self._http_retry_at = time.monotonic() + 1.0
            problem = self._http.retry()
            if problem and problem != self._http_problem:
                # 開けなかった訳が変わったときだけ出す 1 秒ごとに同じ訳を出さない
                self.status_message.emit(problem)
            if problem is not None:
                self._http_problem = problem
        self._refresh_http_indicator()
        self._check_approval()
        self._check_question()
        self._check_send()
        self._check_external_connect()
        self._check_send(external=True)
        self._check_send(external=True, outside=self._http_bridge)
        self._check_external_approval(self._http_bridge)
        self._check_external_approval()
        self._refresh_external_indicator()
        self._check_budget()
        now = self._clock()
        if now - self._flushed_at >= USAGE_FLUSH_SECONDS:
            # 道具を使わずに長く書いている間の量も時々足す アプリが落ちても失うのはこの間の分だけ
            self._flushed_at = now
            self._bridge.usage.flush()

        session = self._session
        if session is not None:
            for event in session.poll():
                self._handle(event)
        # 部品の入れ替えは AI が応えていない間だけ 送り直しを待っている間は、前の会話は
        # 次の指示を始めずに止まっている（区切りを付け終えるのを待っている）ので暇と見る
        session = self._session
        self._note_inside_working()
        idle = self._retrying or session is None or not (self._queued or session.busy)
        # 導入の欄が入れている間も入れ替えない 同じ導入先へ同時に書くと新旧が混ざる
        # （導入先へ書く所は runtime.writing_runtime の錠でも並べてある）
        self._updater.tick(idle and not self._setup.busy)
        # 自動の入れ替えの間と AI が応えている間は、導入の欄からも〔AI の部品を更新〕からも
        # 入れられないようにする わけはツールチップで言う
        reason = self._hold_reason()
        self._setup.hold(reason)
        if self._update_button.isEnabled() == bool(reason):
            self._update_button.setEnabled(not reason)
            self._update_button.setToolTip(reason)
        # 秒の進みと承認の箱の出入りを拾う 変わった所だけを書き換えるので、毎回呼んでも軽い
        self._refresh_status()
        if not self._busy_mark.isHidden():
            self._busy_mark.advance()

    def _handle(self, event: AgentEvent) -> None:
        was_working = bool(self._queued)
        if event.kind is EventKind.CLOSED:
            # 次に送るときは Claude Code の起動からやり直す
            self._connected = False
        elif event.kind is not EventKind.ERROR:
            # 何か返ってきたら繋がっている 起動の失敗はエラーで来るので数えない
            self._connected = True

        if self._login_failed and event.kind in _ANSWERS:
            # AI が応えたのでログインは直った 次の失敗まで案内を下げる
            self._set_login_failed()

        if event.kind in (EventKind.TEXT, EventKind.ERROR):
            found = outdated_claude_code(event.text)
            if found is not None:
                # 部品が古くて選んだモデルを使えない 英語の文面は出さない（「claude update を
                # 打て」と言うが、同梱の物はそれでは上がらない） 自動で直せるなら黙って直し、
                # 直せないときだけ案内とボタンを出す
                self._turn_error = True
                # 送り直しが通れば完了に戻す（_on_parts_updated で記録ごと数え直す）
                # 訳は短く書く 直し方の案内（found.message）はエラーと更新の箱で出すので、
                # 引き継ぎにも全文を写すと同じ案内が会話の欄に 2 度並ぶ
                self._record.stop(
                    StopReason.ERROR, tr_later("Claude Code が古く、選んだモデルを使えませんでした")
                )
                if self._outdated is None and not self._can_retry():
                    self._show_outdated(found)
                self._outdated = found
                self._refresh_status()
                return

        if event.kind is EventKind.TURN_DONE and self._outdated is not None and self._can_retry():
            self._retry_after_update()
        elif event.kind is EventKind.TEXT:
            self._say("Claude", event.text)
            self._record.said(event.text)
        elif event.kind is EventKind.TOOL_USE:
            self._turn_tools += 1
            self._tool = event.tool
            self._record.tool(event.tool)
            if event.tool != ASK_USER:
                # 質問は箱と会話の欄の「質問」で見せる 引数の 1 行（choices=[{...}]）を
                # 並べても読めず、同じ質問が 2 回出るように見える
                self._note(tr("▸ {tool} {detail}", tool=event.tool, detail=event.detail))
        elif event.kind is EventKind.TOOL_RESULT:
            if event.text == "失敗":
                self._turn_failures += 1
                self._note(tr("　× {shown_failure}", shown_failure=shown_failure(event.detail)))
                self._record.failed(event.detail)
        elif event.kind is EventKind.ERROR:
            self._turn_error = True
            # 上限（手数・費用）で止まったのは、エラーと分けて引き継ぐ 送り直せば続く
            limited = event.detail == LIMIT_DETAIL
            self._turn_limited = self._turn_limited or limited
            login = event.detail == LOGIN_DETAIL
            if login:
                self._set_login_failed(event.text)
            # ログインの案内は長い エラーの文に全文があるので、引き継ぎには訳だけを書く
            detail = _LOGIN_STOPPED if login else event.text
            self._record.stop(StopReason.LIMIT if limited else StopReason.ERROR, detail)
            self._say(tr_later("エラー"), tr_filled(event.text))
            if REINSTALL_HINT in event.text:
                # 入れ直す所（環境の導入の欄）は、導入済みのときは隠している 出さないと、
                # 案内された「環境を更新」がどこにも無い
                self._show_parts(True)
        elif event.kind is EventKind.TURN_DONE or event.kind is EventKind.CLOSED:
            self._turns_done += 1
            if event.kind is EventKind.CLOSED and self._turn_started is not None:
                # 応えている途中で会話が閉じた 続けて送ってあった指示も、もう返ってこない
                self._turn_error = True
                self._record.stop(
                    StopReason.DISCONNECTED,
                    tr_later("応えている途中で Claude Code との会話が閉じました"),
                )
                self._record_dropped(list(self._queued)[1:])
            self._close_checkpoint()
            # 終わった印を会話の欄に残す 中断ボタンが灰色に戻るだけだと気付かない
            self._finish_turn()
            if event.kind is EventKind.TURN_DONE:
                if self._queued:
                    self._queued.popleft()
                if self._queued:
                    # 続けて送った指示の段を、その指示が始まる前に開く
                    self._open_checkpoint(self._queued[0])
                    self._begin_turn()
                session = self._session
                if session is not None and self._queued and self._settings_changed(session):
                    # 応えている間に「AI が質問する」か「計画を示す」を変えた 残りの指示を今の
                    # 会話で続けると、切った後も質問され（計画を書かれ）、入れた後も聞き返されない
                    # 会話を作り直して渡し直す
                    self._carry_over_queue()
                elif session is not None:
                    # 段を付け替え終えてから次の指示を始めさせる 先に始めると、
                    # 次の指示の編集が前の段へ混ざる
                    session.acknowledge_turn()
            else:
                # 会話が終わった 残っていた指示はもう返ってこない
                self._queued.clear()
            if not self._queued:
                # 続けて送った指示がまだ残っているなら、中断ボタンは生かしておく
                self._stop_button.setEnabled(False)
            # 応答の途中で選び直した分を、送った指示が全部終わった所で当てる
            self._restart_when_idle()
        self._refresh_status()
        if was_working and not self._queued:
            self._alert_done()

    def _hold_reason(self) -> str:
        """今は部品を手で入れ替えさせないわけ 入れ替えてよければ空

        応えている間に入れると、会話を畳む所で画面が止まり、終わりきらない Claude Code の
        claude.exe を置き換えられずに pip が失敗する（PR #265 の Codex の指摘） 自動の更新と
        同じく、応え終わるのを待ってもらう
        """
        if self._updater.installing:
            return tr("AI の部品を入れ替えています 終わると押せます")
        session = self._session
        if self._queued or (session is not None and session.busy):
            return tr("AI が応えている間は更新できません 応え終わると押せます")
        return ""

    def _can_retry(self) -> bool:
        """部品を自動で新しくして、いまの指示を送り直せるか 送り直すのは 1 度だけ"""
        return not self._retried and self._updater.available

    def _retry_after_update(self) -> None:
        """部品が古くて断られた指示を、部品を新しくしてから送り直す

        区切りの行も段（取り消しの 1 回分）も閉じない 送り直した応答までを 1 つの
        指示として数える 前の会話は区切りを付け終える知らせ（acknowledge_turn）を
        待って止まっているので、続けて送った指示を先に始めてしまうことも無い
        """
        self._retried = True
        self._retrying = True
        if not self._updater.request_now():
            self._retrying = False
            self._show_outdated(self._outdated or OutdatedClaudeCode())
            self._give_up_turn()

    def _give_up_turn(self) -> None:
        """断られた指示を失敗として終え、続けて送ってあった指示は今の版の会話へ渡し直す

        前の会話は区切りを付け終える知らせを待って止まっているので畳み、新しい会話を作る
        続けて送った指示まで捨てると、送ったのに何も起きない指示が残る
        """
        self._release_session()
        self._finish_turn()
        self._close_checkpoint()
        if self._queued:
            self._queued.popleft()
        if not self._queued:
            self._stop_button.setEnabled(False)
            return
        self._open_checkpoint(self._queued[0])
        self._begin_turn()
        self._pass_held()

    def _alert_done(self) -> None:
        """送った指示がすべて終わった 頼まれていれば、別の窓を触っている人に知らせる"""
        if not self._alert_when_done:
            return
        window = self.window()
        if window.isActiveWindow():
            # 見ている人のタスクバーを光らせても、気が散るだけ
            return
        QApplication.alert(window)

    def _check_approval(self) -> None:
        """ブリッジに積まれた確かめを画面へ出す

        出している確かめを、ブリッジ側が中断や時間切れで畳んだら画面からも下げる 下げないと、
        押しても効かない許可のボタンが残る
        """
        showing = self._approval
        if showing is not None:
            # 中断でブリッジ側が畳んだ確認は、画面からも下げる
            if showing.done.is_set():
                self._approval = None
                self._approval_box.setVisible(False)
                if not showing.allowed:
                    # 時間切れか中断で、人が答える前に断られた 許さなかった物として引き継ぐ
                    self._record.refused(
                        fill_later("{tool}（{reason}）", tool=showing.tool, reason=showing.reason)
                    )
            return
        approval = self._bridge.take_approval()
        if approval is None:
            return
        self._approval = approval
        irreversible = approval.irreversible
        head = tr(IRREVERSIBLE_HEAD) if irreversible else tr("この操作を許可しますか？")
        self._approval_text.setText(f"{head}\n{approval.summary}")
        # 取り消せない操作は毎回確かめる（2026-10-14 利用者の決定） 「以降は確認しない」を
        # 出すと、押しても効かないボタンになる 許すボタンも、何が起きるかの言葉にする
        self._approval_always.setVisible(not irreversible)
        self._approval_turn.setVisible(not irreversible)
        self._approval_allow.setText(tr(IRREVERSIBLE_ALLOW_TEXT if irreversible else ALLOW_TEXT))
        self._approval_box.setVisible(True)
        if irreversible:
            # 「変更を自動で承認」に任せて別の窓にいる人は、ここで止まっていることに
            # 気付かない ステータスバーとタスクバーで知らせる
            self.status_message.emit(
                tr("取り消せない操作の確かめを待っています（AI アシスタント）")
            )
            window = self.window()
            if not window.isActiveWindow():
                QApplication.alert(window)

    def _answer(self, allowed: bool, *, always: bool = False, turn: bool = False) -> None:
        """画面の確かめへの答えをブリッジへ渡す

        以降を許す印は、許すのが決まった所で AI を起こす前に付ける 時間切れで畳んだ確かめに印だけが
        付くと次の指示の編集が確かめずに通り、起こした後に付けると次の編集をもう 1 度尋ねる
        """
        approval = self._approval
        if approval is None:
            return
        self._approval = None
        self._approval_box.setVisible(False)
        if allowed:

            def granted() -> None:
                if always and not approval.irreversible:
                    self._bridge.allow_always(approval.tool)
                if turn and not approval.irreversible:
                    self._bridge.allow_turn()

            approval.allow(granted)
        elif approval.deny():
            self._record.refused(fill_later("{tool}（許可しませんでした）", tool=approval.tool))
        self._refresh_status()

    # --- 外の AI の接続（#561） ---

    @property
    def external_clients(self) -> ClientBook:
        """外の AI の接続の帳面 設定画面と試験が読む"""
        return self._clients

    def flush_external_clients(self) -> None:
        """「次からも」と許して、まだ設定へ書いていない名乗りを今すぐ知らせる

        主の窓が設定の窓の OK を当てる前に呼ぶ 見張りの時計を待つと、その間に押した OK が
        許したばかりの名乗りを知らないまま設定を書く
        """
        for name, stamp in self._clients.take_remembered():
            self.external_client_remembered.emit(name, stamp)

    def _check_external_connect(self) -> None:
        """外の AI の接続を許すかの問いがあれば、窓を出して答える 「次からも」は設定へ覚える"""
        self.flush_external_clients()
        for note in self._clients.take_notes():
            self._note(note)
            self.status_message.emit(note)
        if self._asking_send:
            return
        request = self._clients.take_request()
        if request is None:
            return
        source = _client_label(request.name, request.version, request.pid)
        if request.done.is_set():
            # 画面が取り出す前に、切れたか時間切れで畳まれていた
            self._note(
                tr(
                    "外の AI（{source}）の接続を断りました（{reason}）",
                    source=source,
                    reason=tr_filled(request.reason),
                )
            )
            return
        self._note(
            tr("外の AI（{source}）が、このアプリに繋いでよいかを尋ねています", source=source)
        )
        self._asking_send = True
        try:
            window = self.window()
            if not window.isActiveWindow():
                QApplication.alert(window)
            self.status_message.emit(
                tr("外の AI（{source}）からの接続の確かめを待っています", source=source)
            )
            answer = self.ask_connect(self, request)
        finally:
            self._asking_send = False
        if isinstance(answer, ConnectAnswer):
            if request.allow(answer):
                how = tr("次からも") if answer is ConnectAnswer.ALWAYS else tr("この接続の間だけ")
                self._note(tr("外の AI（{source}）の接続を{how}許しました", source=source, how=how))
                # 「次からも」は帳面が覚えた所で取り出せる 次の見張りの時計を待たずに設定へ書く
                for name, stamp in self._clients.take_remembered():
                    self.external_client_remembered.emit(name, stamp)
                return
        elif answer is False:
            if request.refuse("", by_user=True):
                self._note(tr("外の AI（{source}）の接続を断りました", source=source))
                return
        elif request.refuse(tr_later("窓を閉じました 次に呼んだときにもう 1 度尋ねます")):
            self._note(tr("外の AI（{source}）の接続を断りました（窓を閉じました）", source=source))
            return
        self._note(
            tr(
                "外の AI（{source}）の接続を断りました（{reason}）",
                source=source,
                reason=tr_filled(request.reason),
            )
        )

    def _refresh_external_indicator(self) -> None:
        """状態の表示の「外の AI と接続中（名乗り）」を、帳面が変わったときだけ書き直す"""
        revision = self._clients.revision
        if revision == self._clients_seen:
            return
        self._clients_seen = revision
        sessions = self._clients.connected()
        indicator = self.external_indicator
        if not sessions:
            indicator.setVisible(False)
            indicator.clear()
            return
        names = [session.name or tr("名乗り無し") for session in sessions]
        shown = tr("・").join(dict.fromkeys(names[:2]))
        if len(sessions) > 2:
            shown += tr(" ほか {value} つ", value=len(sessions) - 2)
        indicator.setText(tr("外の AI と接続中（{shown}）", shown=shown))
        lines = [
            tr(
                "{label_text} {time_text} から {permission_text}",
                label_text=_client_label(session.name, session.version, session.pid),
                time_text=time_text(session.started),
                permission_text=tr(session.permission_text),
            )
            for session in sessions
        ]
        lines.append(tr("名乗りは外の AI が自分で書く名前で、確かな見分けにはなりません"))
        lines.append(tr("切るときは 表示 → 設定… の「外の AI からの接続を受け付ける」を切る"))
        indicator.setToolTip("\n".join(lines))
        indicator.setVisible(True)

    # --- 外の AI の編集の許可（#560） ---

    def _check_external_approval(self, outside: ExternalBridge | None = None) -> None:
        """外の AI の許可の頼みがあれば、窓を出して答える

        アプリの中の AI の箱（AI のパネルの中）は使わない パネルを畳んでいる人には見えず、
        「以降は確認しない」「この指示の間は許可」も外の頼みには当たらない 窓は閉じるまで待つ
        （モーダル） 待つ間も見張りの時計は回るので、送ってよいかの窓と同じ印で 2 つ目を出さない
        """
        if self._asking_send:
            return
        # 名前付きパイプの外の AI と HTTP の API（#507）でブリッジが別 どちらも同じ窓で尋ねる
        approval = (outside or self._external_bridge).take_approval()
        if approval is None:
            return
        source = approval.source or tr("名乗り無し")
        if approval.done.is_set():
            # 画面が取り出す前に、切れたか時間切れで畳まれていた 出すと押しても届かない窓が残る
            self._note(
                tr(
                    "外の AI（{source}）の {tool} を断りました（{reason}）",
                    source=source,
                    tool=approval.tool,
                    reason=tr_filled(approval.reason),
                )
            )
            return
        self._note(
            tr(
                "外の AI（{source}）が {tool} で作品を変えてよいかを尋ねています",
                source=source,
                tool=approval.tool,
            )
        )
        self._asking_send = True
        try:
            window = self.window()
            if not window.isActiveWindow():
                # 外の AI に頼んで別の窓にいる人は、アプリが止まって待っていることに気付かない
                QApplication.alert(window)
            self.status_message.emit(
                tr("外の AI（{source}）からの変更の確かめを待っています", source=source)
            )
            allowed = self.ask_external(self, approval)
        finally:
            self._asking_send = False
        if allowed is True and approval.allow():
            self._note(
                tr("外の AI（{source}）の {tool} を許可しました", source=source, tool=approval.tool)
            )
            return
        if allowed is None:
            reason = tr("窓を閉じました")
        elif allowed:
            reason = ""
        else:
            reason = tr("許可しませんでした")
        if reason and approval.deny(tr_later("ユーザーが許可しませんでした")):
            self._note(
                tr(
                    "外の AI（{source}）の {tool} を断りました（{reason}）",
                    source=source,
                    tool=approval.tool,
                    reason=reason,
                )
            )
            return
        # 窓を出している間に、切れたか時間切れで畳まれた 答えは届かない
        self._note(
            tr(
                "外の AI（{source}）の {tool} を断りました（{reason}）",
                source=source,
                tool=approval.tool,
                reason=tr_filled(approval.reason),
            )
        )

    # --- 外へ送ってよいか（#342） ---

    def _check_send(self, *, external: bool = False, outside: ExternalBridge | None = None) -> None:
        """送ってよいかの確かめがあれば、窓を出して答える

        窓は閉じるまで待つ（モーダル） 待つ間も見張りの時計は回るので、2 つ目を出さない
        AI のスレッドは答えが出るまで止まっているので、窓の間に新しい仕事は来ない
        ``external`` は外の AI（#559）の確かめ 何が尋ねているかを先に欄へ書き、アプリの中の
        指示の引き継ぎ（#346）には載せない（外の呼び出しはアプリの中の指示ではない）
        """
        if self._asking_send:
            return
        # ``outside`` は HTTP の API（#507）のブリッジ 外の AI と同じ窓で尋ねる
        bridge = outside or (self._external_bridge if external else self._bridge)
        request = bridge.take_send_request()
        if request is None:
            return
        if request.done.is_set():
            # 画面が取り出す前に、中断か時間切れで畳まれていた 出すと押しても何も起きない窓が
            # 残る 送れずに終わったことは引き継ぎ（#346）に残す 残さないと、AI が断りを聞いて
            # 普通に終えたとき、止まった訳が無くなり引き継ぎが作られない（Codex の指摘 #396）
            if not external:
                self._refuse_folded_send(request)
            return
        if external:
            # 先に積まれた問いの間に、同じ物へ答えが出ていれば尋ねない（「送らない」と答えた物を
            # アプリを閉じるまで尋ねない約束） 窓を出す直前の今の答えと設定で読み直す
            known = [bridge.answered(kind) for kind in request.kinds]
            if None not in known:
                request.reply(SendAnswer.UNTIL_CLOSE if all(known) else SendAnswer.DENY)
                return
            # 窓だけでは、アプリの中の AI が尋ねているのと見分けが付かない
            source = request.source or "MCP"
            self._note(
                tr(
                    "外の AI（{source}）が {tool} で送ってよいかを尋ねています",
                    source=source,
                    tool=request.tool,
                )
            )
        self._asking_send = True
        try:
            window = self.window()
            if not window.isActiveWindow():
                # 別の窓を触っている人は、AI が止まっている訳に気付かない
                QApplication.alert(window)
            answer = self.ask_send(self, request)
        finally:
            self._asking_send = False
        # 会話の欄に出す名前は訳し、引き継ぎの記録（AI へも返す）は日本語で持つ
        names = tr("・").join(tr(kind.label) for kind in request.kinds)
        kinds = "・".join(kind.label for kind in request.kinds)
        if answer is None and external and request.done.is_set():
            # 外の AI の窓は、切れた・時間切れで畳まれると自分で閉じる（#560） 閉じた訳は本人の
            # 操作ではないので、「窓を閉じました」と書かない
            self._note(
                tr(
                    "{names} を送りませんでした（{reason}）",
                    names=names,
                    reason=tr_filled(request.reason),
                )
            )
            return
        if answer is None:
            request.give_up(tr_later("ユーザーが送らずに窓を閉じました"))
            self._note(
                tr(
                    "{names} を送りませんでした（窓を閉じました 次に送るときにまた尋ねます）",
                    names=names,
                )
            )
            if not external:
                self._record.refused(
                    fill_later(
                        "{tool}（{names} を送るかの窓を閉じました）", tool=request.tool, names=kinds
                    )
                )
            return
        # 外の AI の答えは画面が覚え、覚え終えてから待っている呼び出しを放す（answer_send）
        # 放してから覚えると、呼び出しが前の答えを読んで、今断った物を送りうる 答えた直後に
        # 切ってブリッジを取り替えても、受け継ぐ答えから漏れない
        delivered = bridge.answer_send(request, answer) if external else request.reply(answer)
        if not delivered:
            # 窓を出している間に、中断か時間切れで畳まれた 答えは AI へ届かない
            if not external:
                self._refuse_folded_send(request)
            return
        if answer is SendAnswer.ALWAYS:
            choices = dict(bridge.send_choices)
            for kind in request.kinds:
                choices[kind] = SendChoice.ALLOW
                self.send_allowed.emit(kind.value)
            # 「次からは尋ねない」は設定の「AI へ送る物」を変える 設定は両方のブリッジに当てて
            # いるので、片方だけ変えると次に設定を開くまで食い違う
            self._bridge.set_send_choices(choices)
            self._external_bridge.set_send_choices(choices)
            self._http_bridge.set_send_choices(choices)
            self._note(
                tr(
                    "{names} を送ります（次からは尋ねません 表示 → 設定… で変えられます）",
                    names=names,
                )
            )
        elif answer is SendAnswer.UNTIL_CLOSE and request.each_call:
            self._note(tr("{names} を今回は送ります（次に使うときにまた尋ねます）", names=names))
        elif answer is SendAnswer.UNTIL_CLOSE:
            self._note(tr("{names} をアプリを閉じるまで送ります", names=names))
        else:
            self._note(
                tr(
                    "{names} を送りません（アプリを閉じるまで 表示 → 設定… で変えられます）",
                    names=names,
                )
            )
            if not external:
                self._record.refused(
                    fill_later(
                        "{tool}（{names} を送らないと答えました）", tool=request.tool, names=kinds
                    )
                )

    # --- 使う量の上限（#344） ---

    def _check_budget(self) -> None:
        """上限に当たった知らせと「続けますか」を拾う"""
        notice = self._bridge.take_budget_notice()
        if notice is not None:
            # 設定が「尋ねずに止める」 止めた訳を残さないと、AI が途中で投げ出したように見える
            self._say(
                tr_later("上限"),
                tr(
                    "{text} ここで止めました {CHANGE_LIMITS}",
                    text=tr_filled(notice.text()),
                    CHANGE_LIMITS=tr(_CHANGE_LIMITS),
                ),
            )
            self._alert_when_away()
        if self._bridge.wants_halt and not self._halted and self._session is not None:
            # 断った訳を返しても道具を呼び続けている 呼ぶたびに API を使うので、会話ごと止める
            self._halted = True
            self._note(tr("上限で止めた後も道具を呼び続けたので、会話を止めました"))
            self.interrupt()
        showing = self._budget
        if showing is not None:
            if showing.done.is_set():
                # 時間切れか中断でブリッジ側が畳んだ 画面からも下げ、止めたことを残す
                self._hide_budget()
                if showing.reason:
                    self._note(
                        tr("上限の確かめを閉じました（{reason}）", reason=tr_filled(showing.reason))
                    )
            return
        request = self._bridge.take_budget_request()
        if request is None:
            return
        if request.done.is_set():
            # 取り出す前に畳まれていた 出すと、押しても何も起きない箱が残る
            return
        self._budget = request
        overrun = request.overrun
        self._budget_text.setText(f"{tr(BUDGET_HEAD)}\n{tr_filled(overrun.text())}")
        self._budget_go.setText(
            tr("続ける（{extended} まで）", extended=tr_filled(overrun.extended()))
        )
        self._budget_box.setVisible(True)
        self._alert_when_away()

    def _alert_when_away(self) -> None:
        """別の窓を触っている人に、AI が止まっていることをタスクバーで知らせる"""
        window = self.window()
        if not window.isActiveWindow():
            QApplication.alert(window)

    def _reply_budget(self, proceed: bool) -> None:
        request = self._budget
        if request is None:
            return
        self._hide_budget()
        if not request.reply(proceed):
            # 押す前に中断か時間切れで畳まれていた 答えは AI へ届かない
            return
        overrun = request.overrun
        if proceed:
            self._note(
                tr(
                    "続けます（{label_text}の上限を {extended} まで広げました）",
                    label_text=tr(overrun.kind.label),
                    extended=tr_filled(overrun.extended()),
                )
            )
        else:
            self._say(
                tr_later("上限"),
                tr(
                    "{text} ここで止めました {CHANGE_LIMITS}",
                    text=tr_filled(overrun.text()),
                    CHANGE_LIMITS=tr(_CHANGE_LIMITS),
                ),
            )
        self._refresh_status()

    def _hide_budget(self) -> None:
        self._budget = None
        self._budget_box.setVisible(False)

    def _usage_line(self) -> tuple[str, str]:
        """使った量の行（短い文, ツールチップの全文）

        応えている間はこの指示の量、待機中は今日の量を出す 両方を 1 行に並べると、AI の
        パネルの幅に収まらず肝心の所が切れる 全文はツールチップで読める
        """
        meter = self._bridge.usage
        limits = meter.limits
        turn = meter.turn_usage()
        today = _usage_text(meter.day_usage(), limits, daily=True)
        if turn is None:
            return tr("今日: {today}", today=today), tr("今日 AI が使った量: {today}", today=today)
        now = _usage_text(turn, limits, daily=False)
        return tr("この指示: {now}", now=now), tr(
            "この指示: {now}\n今日: {today}", now=now, today=today
        )

    def _refuse_folded_send(self, request: SendRequest) -> None:
        """答えずに畳まれた送ってよいかの確かめを、引き継ぎの許されなかった物に書く"""
        # 引き継ぎの記録は AI へも返すので日本語で持つ
        names = "・".join(kind.label for kind in request.kinds)
        reason = request.reason or tr_later("答えずに閉じました")
        self._record.refused(
            fill_later(
                "{tool}（{names} を送るか: {reason}）",
                tool=request.tool,
                names=names,
                reason=reason,
            )
        )

    # --- AI からの質問（#296） ---

    def _check_question(self) -> None:
        showing = self._question
        if showing is not None:
            if showing.done.is_set():
                # 時間切れか中断でブリッジ側が畳んだ 画面からも下げ、答えずに終わったと残す
                self._hide_question()
                if not showing.answered:
                    self._note_folded(showing)
            return
        question = self._bridge.take_question()
        if question is None:
            return
        if question.done.is_set():
            # 画面が取り出す前に畳まれていた（中断の直後に積まれた・画面が塞がって時間が
            # 切れた） 出すと、押しても「もう閉じていた」になる箱が残る 出さずに訳だけ残す
            self._note_folded(question)
            return
        self._show_question(question)

    def _note_folded(self, question: Question) -> None:
        """答えずに畳まれた質問の訳を、会話の欄に残す"""
        reason = question.reason.split(" ")[0] or tr_later("答えずに終わりました")
        # 欄には訳を全文で出す 空白で切った頭だけでは、印の付いた形が崩れて訳せない
        # （引き継ぎの記録には今までどおり短い頭を書く AI へ返す文は変えない）
        shown = tr_filled(question.reason) if question.reason else tr(reason)
        self._note(tr("質問を閉じました（{reason}）", reason=shown))
        self._record.refused(
            fill_later(
                "質問「{text}」に答えていません（{reason}）", text=question.spec.text, reason=reason
            )
        )

    def _show_question(self, question: Question) -> None:
        self._question = question
        spec = question.spec
        self._question_text.setText(spec.text)
        layout = self._question_choices.layout()
        assert layout is not None  # 組み立てで必ず付けてある
        while layout.count():
            item = layout.takeAt(0)
            old = item.widget() if item is not None else None
            if old is not None:
                old.deleteLater()
        self._question_checks = []
        for choice in spec.choices:
            if spec.multiple:
                check = QCheckBox(_button_text(choice.label), self._question_choices)
                check.toggled.connect(self._refresh_question_send)
                self._question_checks.append((choice.label, check))
                picker: QWidget = check
            else:
                button = QPushButton(_button_text(choice.label), self._question_choices)
                button.clicked.connect(
                    lambda _checked=False, label=choice.label: self._reply_question((label,))
                )
                picker = button
            picker.setToolTip(choice.description)
            layout.addWidget(picker)
            if choice.description:
                # 説明はツールチップだけにしない 選択肢の違いは、押す前に読めないと選べない
                detail = QLabel(choice.description, self._question_choices)
                detail.setWordWrap(True)
                detail.setContentsMargins(16, 0, 0, 0)
                themed_style(detail, lambda: f"color: {Colors.TEXT_MUTED.name()};")
                layout.addWidget(detail)
        # 入力欄から送った文は、新しい指示ではなくこの質問への答えにする 新しい指示として
        # 扱うと、前の指示が終わるまで待たされ、その前の指示は返事を待ったまま止まる
        # 選択肢だけで答える質問では、入力欄の文を答えにしない（send で断る）
        if spec.free_text:
            note = tr(
                "選択肢に無い答えは、下の入力欄に書いて送ってください"
                " 質問が出ている間に入力欄から送った文は、この質問への答えになります"
            )
        else:
            note = tr("選択肢から選んでください この質問には入力欄からは答えられません")
        self._question_note.setText(note)
        self._question_other.setVisible(spec.free_text)
        self._question_send.setVisible(spec.multiple)
        self._refresh_question_send()
        self._question_box.setVisible(True)
        lines = [spec.text] + [
            tr("・{label_text}", label_text=choice.label)
            + (f": {choice.description}" if choice.description else "")
            for choice in spec.choices
        ]
        self._say(tr_later("質問"), "\n".join(lines))
        self._refresh_status()

    def _refresh_question_send(self, _checked: bool = False) -> None:
        """複数選べる質問は、1 つも選んでいない間は答えられなくする"""
        self._question_send.setEnabled(any(check.isChecked() for _, check in self._question_checks))

    def _checked_labels(self) -> tuple[str, ...]:
        if self._question is None or not self._question.spec.multiple:
            return ()
        return tuple(label for label, check in self._question_checks if check.isChecked())

    def _reply_checked(self) -> None:
        self._reply_question(self._checked_labels())

    def _reply_question(self, selected: tuple[str, ...], free_text: str = "") -> None:
        """質問に答える 押したボタン・選んだ物・入力欄から送った文のどれからも来る"""
        question = self._question
        if question is None:
            return
        self._hide_question()
        if not question.reply(selected, free_text):
            # 押すのと同時に時間切れか中断で畳まれた AI にはもう届かない
            self._note(tr("質問はもう閉じていたので、答えは届きませんでした"))
            self._refresh_status()
            return
        parts = list(question.selected)
        if question.free_text:
            parts.append(question.free_text)
        self._say(tr_later("答え"), "\n".join(parts))
        go = question.spec.choices[0].label
        if question.gate and go not in question.selected:
            # 動かす前の問いを断ったのは許可を断ったのと同じ 失敗にだけ数えると、止まった後の
            # 引き継ぎに残らず、続きを頼まれた AI が同じ操作をまた試す（CodeRabbit の指摘 #435）
            answer = tr("・").join(parts) or tr("答えなし")
            self._record.refused(
                fill_later(
                    "{gate}（{go} を選ばず: {answer}）", gate=question.gate, go=go, answer=answer
                )
            )
        self._refresh_status()

    def _hide_question(self) -> None:
        self._question = None
        self._question_box.setVisible(False)

    # --- 長い作業の計画（#340） ---

    def _refresh_plan(self) -> None:
        """計画の欄を今の計画に合わせる 別の作品を開いていたら、前の作品の計画を閉じる"""
        if self._plan.follow(self._host.document.generation):
            # 前の作品の計画を次の作品で続けると、別の作品のクリップを手順どおりに変えかねない
            self._note(tr("別の作品を開いたので、前の作品の計画を閉じました"))
        self._plan_box.show_plan(
            self._plan.view(),
            working=bool(self._queued),
            ready=self._ready and not self._login_waiting,
            plan_on=self._plan_first,
        )
        self._direction_box.show_proposal(
            proposal_for(self._host.document).view(), working=bool(self._queued)
        )

    # --- 演出の計画（#479） ---

    @property
    def direction_box(self) -> DirectionPlanBox:
        return self._direction_box

    def _toggle_direction(self, number: int, excluded: bool) -> None:
        proposal_for(self._host.document).exclude(number, excluded)
        self._refresh_plan()

    def apply_direction(self) -> None:
        """〔付ける〕 外していない項目を取り消し 1 回で戻せるまとまりとして付ける

        AI が応えている間は付けない AI の 1 回の指示は取り消し 1 回にまとまっているので、
        その最中に付けると演出が AI の段に混ざり、計画だけを取り消せなくなる
        """
        if self._queued:
            return
        library = self._host.material_library
        before = {media.id for media in self._host.document.project.media}
        # 登録したフォルダから取り込む効果音は、付ける今の設定でも AI に使ってよい物だけ
        # 見て回らずに覚えた印で確かめ、同じ音は 1 回だけ確かめる（画面のスレッドで、項目の数だけ
        # 登録先を全部見て回らない 計画の音は search_library で覚えた物）
        checked: dict[str, bool] = {}

        def allowed(media: MediaItem) -> bool:
            key = file_id(media.path)
            if key not in checked:
                checked[key] = library.find_for_ai(key, scan=False) is not None
            return checked[key]

        result = proposal_for(self._host.document).apply(self._host.document, allowed=allowed)
        # 計画から取り込んだ素材にも解析（波形と絵の並び）を頼む ほかの読み込みの道と同じ
        # 頼まないと、取り込んだ効果音の波形がタイムラインに出ない
        for media in self._host.document.project.media:
            if media.id not in before:
                self._host.analyze(media)
        if result is not None:
            note = tr(
                "演出を {count} 個付けました（取り消し 1 回で全部戻ります）",
                count=len(result.applied),
            )
            if result.skipped:
                note += tr(" 付けられなかった物 {count} 個", count=len(result.skipped))
            self._note(note)
        self._refresh_plan()

    def cancel_direction(self) -> None:
        """〔やめる〕 何も付けずに計画を閉じる"""
        proposal_for(self._host.document).cancel()
        self._refresh_plan()

    def close_direction(self) -> None:
        """〔×〕 付けた後・やめた後の計画を閉じる"""
        proposal_for(self._host.document).discard()
        self._refresh_plan()

    def pause_plan(self) -> None:
        """〔区切りで止める〕 今の手順を終えた所で止める（すぐ止めるのは〔中断〕）"""
        if not self._queued or not self._plan.request_pause():
            return
        self._note(
            tr(
                "今の手順を終えた所で止めます（すぐに止めるなら〔中断〕 止めた後は〔続ける〕で"
                "続きを頼めます）"
            )
        )
        self._refresh_status()

    def resume_plan(self) -> None:
        """〔続ける〕 止めた所から残りの手順を頼む 応えている間は並べない"""
        view = self._plan.view()
        if (
            self._queued
            or view is None
            or view.finished
            or not self._setup.status.ready
            # 設定で計画を切った会話には計画の道具が無く、「計画の続きから」と頼んでも
            # AI は get_plan を呼べない（ボタンは押せなくしてあり、ここは押し漏れの守り）
            or not self._plan_first
        ):
            # 応えている間に並べると、今の指示の後ろで「続けて」が走り、止めた所が分からなくなる
            return
        self._submit(RESUME_PROMPT)

    def close_plan(self) -> None:
        """計画の欄の〔×〕 応えている間は閉じない（AI が手順の印を書けずに失敗が並ぶ）"""
        if self._queued:
            return
        self._plan.discard()
        self._refresh_status()

    # --- 状態の行 ---

    def _begin_turn(self) -> None:
        """次の指示に取りかかった 秒と数を数え直す 計画を止めていたら外す（#340）
        引き継ぎ（#346）の記録も始め直す
        """
        instruction = self._queued[0] if self._queued else ""
        self._plan.begin_turn(instruction)
        self._record.begin(instruction)
        self._turn_started = self._clock()
        # 使った量（#344）も指示ごとに数え直す 前の指示の量で次の指示が止まらないように
        # 部品を入れ替えている間は、渡す所まで数え始めない 先に時計を回すと、更新に数分
        # かかったとき、AI が指示を受け取る前の待ちだけで 1 回の時間の上限に当たって止まる
        self._usage_waiting = self._holding
        if not self._usage_waiting:
            self._bridge.begin_turn()
        self._halted = False
        self._turn_tools = 0
        self._turn_failures = 0
        self._turn_error = False
        self._turn_limited = False
        self._stopping = False
        self._tool = ""
        self._outdated = None
        self._retried = False

    def _finish_turn(self) -> None:
        """1 回の応答が終わった 会話の欄へ区切りの行を足す

        送っていないのに終わりの知らせが来たとき（会話だけが閉じたときなど）は足さない
        何かが終わったように見えて紛らわしい
        """
        started = self._turn_started
        if started is None:
            return
        self._turn_started = None
        if self._stopping:
            outcome = tr_later("中断")
        elif self._turn_error:
            outcome = tr_later("失敗")
        else:
            outcome = tr_later("完了")
        self._bridge.end_turn()
        # 渡す前に終わった指示は数え始めていない 残すと、続けて持っておいた次の指示を渡す所
        # （_pass_held）で、終わった指示の数えを始めてしまう
        self._usage_waiting = False
        used = self._bridge.usage.last
        stopped = self._bridge.usage.last_stop
        if stopped is not None:
            # 上限で止めた指示を「完了」と書くと、頼んだことが全部済んだと読める
            # 止めた後も道具を呼び続けて会話ごと止めた（中断）ときも、止めた訳は上限
            outcome = tr_later("上限で停止")
            # 引き継ぎ（#346）にも上限の訳で渡す AI は止めた訳を聞いて言葉で締めるだけなので、
            # ここで書かないと「完了」扱いになり、何をやり残したかの要約が人に届かない
            self._record.stop(StopReason.LIMIT, stopped.text())
        if self._checkpoint_open:
            # 段を閉じる前に区切りの行を足す道もある 写すと直す回数の上限（#339）も読める
            self._record.capture(self._host.document)
        if outcome == "完了" and self._record.reason is StopReason.LIMIT:
            # 検査の後に直す回数の上限で止めた（#339 写したときに訳を書く） AI は言葉で締めて
            # 終わるので、そのままだと直せる問題を残したまま「完了」と読める
            outcome = tr_later("上限で停止")
        counts = tr("操作 {turn_tools} 件", turn_tools=self._turn_tools)
        if self._turn_failures:
            counts += tr("・失敗 {turn_failures} 件", turn_failures=self._turn_failures)
        elapsed = _duration(self._clock() - started)
        # 使った量も残す（#344） 終わった後に、どの指示が重かったかを見返せる
        # 知らせが来なかった物（繋がる前に落ちた指示など）は 0 と書かない 使わなかったと読める
        if used.tokens:
            counts += tr(
                "・{format_tokens} トークン", format_tokens=tr_filled(format_tokens(used.tokens))
            )
        if used.images:
            counts += tr("・絵 {images} 枚", images=used.images)
        self._append(
            _DIVIDER,
            tr(
                "{outcome}（{elapsed}・{counts}）",
                outcome=tr(outcome),
                elapsed=elapsed,
                counts=counts,
            ),
        )
        # 止まった訳は引き継ぎ（#346）の記録で 1 つに決め、同じ訳を計画（#340）へ渡してから
        # 要約を作る
        self._settle_record()
        self._end_plan(usage_limited=stopped is not None)
        self._hand_off()
        self._stopping = False

    def _settle_record(self) -> None:
        """引き継ぎの記録を締める 計画と引き継ぎは、ここで決まった訳を使う"""
        if self._stopping and not self._halted:
            # 上限で止めた後も道具を呼び続けたのでアプリが会話を止めた（#344）ときは、人の中断と
            # 書かない 中断は訳の中で一番強く、上限の訳を隠して人が止めたように読める
            self._record.stop(StopReason.INTERRUPTED, tr_later("人が〔中断〕を押しました"))
        if self._checkpoint_open:
            # 段がまだ開いていれば（区切りの行を先に足す道）、変えた手と直しの回数の上限を写す
            self._record.capture(self._host.document)

    def _end_plan(self, *, usage_limited: bool) -> None:
        """計画（#340）に止まった訳を残す 手順が残っていれば欄が〔続ける〕を出す

        訳は引き継ぎ（#346）の記録（:meth:`_settle_record` で締めた物）をそのまま渡す 計画が
        自分で決めると、エラーや接続の切れで止まった指示が計画では「応え終えた」と残る
        直しの回数の上限で手順が残り、引き継ぎに訳が無いときは、引き継ぎにも上限の訳を書く
        直し切っていても手順が残れば頼まれたことは済んでおらず、計画は「直しの回数の上限」と
        言うのに引き継ぎが何も出さないと、どちらを信じればよいか分からない
        検査の直しの回数の上限（#339）は、この指示の段の番号が変わるまで残るので、終えた後に読める
        """
        document = self._host.document
        self._plan.end_turn(
            reason=self._record.reason,
            usage_limited=usage_limited,
            agent_limited=self._turn_limited,
            fixed=fixes_closed(document),
        )
        view = self._plan.view()
        if view is None or view.stopped is None:
            return
        if view.stopped is Stopped.PAUSED:
            # 欄だけだと、区切りで止まったのか自分で終えたのかが会話の欄から読めない
            # 人が止めたので引き継ぎは作らない（続きは計画の欄の〔続ける〕から頼める）
            self._note(
                tr("計画を区切りで止めました（{plan_progress}）", plan_progress=plan_progress(view))
            )
            return
        if view.stopped is Stopped.FIX_LIMIT and self._record.reason is None:
            # 直せる問題が残った・編集を断ったときは、段を写したときに引き継ぎが詳しい訳を
            # 書いている 訳が無いのは、直し切ったが手順が残ったときだけ
            self._record.stop(
                StopReason.LIMIT,
                tr_later("検査の後に直す回数の上限（本人の設定）に達し、計画の手順が残りました"),
            )
        left = len(view.steps) - view.done
        # 手順の文は写さない 計画は get_plan で読め、写すと同じ文が引き継ぎと計画の 2 か所に出る
        self._record.remain(
            fill_later("計画の手順が {left} 個残っています（get_plan で読めます）", left=left)
        )

    # --- 止まった指示の引き継ぎ（#346） ---

    def _record_dropped(self, prompts: list[str]) -> None:
        """続けて送ってあったのに始まらずに捨てる指示を、引き継ぎの残りに書く"""
        for prompt in prompts:
            self._record.remain(fill_later("始まらなかった指示: {prompt}", prompt=prompt))

    def _hand_off(self) -> None:
        """止まった指示なら引き継ぎを作り、棚に置いて欄に出す 止まらずに終えたなら何もしない

        区切りの行（_finish_turn）から呼ぶ 止まる道（例外・中断・上限・断られた・接続が
        切れた・部品が古い・環境が使えない）はどれも区切りの行を通るので、ここ 1 か所で拾える
        段がまだ開いていれば（区切りの行を先に足す道）、変えた手をここで履歴から写す
        """
        self._settle_record()
        document = self._host.document
        handoff = self._record.handoff(document, self._checkpoint_label)
        shelf = shelf_for(document)
        if handoff is None:
            shelf.turn_finished()
            return
        shelf.put(handoff)
        if not self._show_handoffs:
            return
        self._handoff = handoff
        self._say(HANDOFF_WHO, handoff.text(self._host.document))
        self._handoff_text.setText(tr("引き継ぎ: {headline}", headline=handoff.shown_headline()))
        # ログインが切れたままでは続きを頼んでも同じ失敗になる 先に〔ログイン…〕へ向かわせる
        self._handoff_continue.setVisible(not self._login_waiting)
        self._handoff_box.setVisible(True)

    def _hide_handoff(self) -> None:
        self._handoff = None
        self._handoff_box.setVisible(False)

    def copy_handoff(self) -> None:
        """〔要約をコピー〕 欄に出している引き継ぎの全文を写す"""
        handoff = self._handoff
        if handoff is None:
            return
        # アプリのクリップボードの口を通す 試験で偽物へ差し替えられ、本人のコピーを消さない
        clipboard().setText(handoff.text(self._host.document))
        self.status_message.emit(tr("引き継ぎの要約をコピーしました"))

    def continue_from_handoff(self) -> None:
        """〔続きを頼む〕 引き継ぎを読んで続けるよう頼む指示を、入力欄に入れる（送らない）

        書きかけの文があれば消さずに後ろへ足す 消すと、打っていた指示が黙って失われる
        """
        if self._handoff is None:
            return
        written = self._input.toPlainText().strip()
        self._input.setPlainText(f"{CONTINUE_PROMPT}\n{written}" if written else CONTINUE_PROMPT)
        cursor = self._input.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self._input.setTextCursor(cursor)
        self._input.setFocus()

    @property
    def _updating(self) -> bool:
        """部品を入れ替えている（手で押した更新・自動の更新・断られた後の立て直し）"""
        return self._setup.busy or self._updater.installing or self._retrying

    def _status_line(self) -> str:
        """状態の行の文 色だけに頼らず、文字で今の状態を言う"""
        if self._updating:
            # 送った指示は入れ替えが終わってから渡す 待たされている理由をここで言う
            line = tr("AI の部品を更新しています…")
            if self._queued:
                line += tr("・待ち {count} 件", count=len(self._queued))
            return line
        approval = self._approval
        question = self._question
        if not self._queued and approval is None and question is None and self._budget is None:
            if self._updater.struggling:
                # 1 回ごとには言わない（たまたま繋がらなかっただけの人を驚かせない）
                return tr(
                    "待機中（AI の部品の自動の更新がうまくいっていません"
                    " 〔AI の部品…〕から手で更新できます）"
                )
            return tr("待機中")
        session = self._session
        if self._stopping:
            head = tr("中断しています…")
        elif question is not None:
            # 答えるまで AI は先へ進まない 「実行中」のままだと、待たされているのが
            # こちらの返事だと気付かない
            head = tr("質問待ち")
        elif self._budget is not None:
            # 上限で止まっている 「実行中」のままだと、まだ動いていると思って待ち続ける
            head = tr("上限の確かめ待ち")
        elif approval is not None:
            head = tr("許可待ち: {tool}", tool=approval.tool)
        elif not self._connected and not (session is not None and session.busy):
            head = tr("接続しています…")
        elif self._tool:
            head = tr("実行中: {tool}", tool=self._tool)
        else:
            head = tr("実行中")
        started = self._turn_started
        line = (
            head
            if started is None
            else tr(
                "{head_text}（{duration}）",
                head_text=head,
                duration=_duration(self._clock() - started),
            )
        )
        plan = self._plan.view()
        if plan is not None and not plan.finished:
            # 長い作業のどこにいるかを、欄を巻き戻さなくても読めるようにする（#340）
            line += tr("・{plan_progress}", plan_progress=plan_progress(plan))
            if plan.pause_requested:
                line += tr("・区切りで止めます")
        waiting = len(self._queued) - 1
        if waiting > 0:
            line += tr("・待ち {waiting} 件", waiting=waiting)
        return line

    def _refresh_status(self) -> None:
        """状態の行・回る印・送信ボタン・ドックの名前を今の状態に合わせる

        見張りの時計から 80 ミリ秒ごとに呼ばれるので、変わった所だけを書き換える
        同じ文を書き直すだけでも、文字の欄は大きさを測り直して窓の配置をやり直す
        計画の欄（#340）もここで合わせる AI が道具で書いた進み具合も、指示の始めと終わりも、
        この後の状態の行と同じ回で欄に出る
        """
        self._refresh_plan()
        line = self._status_line()
        if self._status_text.text() != line:
            self._status_text.setText(line)
        usage, full = self._usage_line()
        if self._usage_text.text() != usage:
            self._usage_text.setText(usage)
            self._usage_text.setToolTip(full)
        working = bool(self._queued)
        show_mark = (working or self._updating) and self._animate
        if self._busy_mark.isHidden() == show_mark:
            self._busy_mark.setVisible(show_mark)
        # 前の指示が終わるまで待たされることを、押す前に分かるようにする
        # 質問が出ている間は、送った文が答えになることもボタンで言う
        label = tr("追加で送る") if working else tr("送信")
        if self._question is not None:
            # 選択肢だけで答える質問では、押しても送らない それをボタンの名前でも言う
            label = tr("答えを送る") if self._question.spec.free_text else tr("選択肢から答える")
        if self._send_button.text() != label:
            self._send_button.setText(label)
        self._mark_dock(working)
        # 承認の箱やログインの案内を出し入れした後も、折り返した高さを最小に入れておく
        self._fit_wrapped()

    def _mark_dock(self, working: bool) -> None:
        """入れてあるドックのタブの名前に、実行中だけ印を付ける

        パネルが別のタブの裏に隠れていても、動いているかどうかが分かる ドックは
        窓の側が作るので、親をたどって探す（パネルの外に作り方を知らせずに済む）
        """
        parent = self.parentWidget()
        while parent is not None and not isinstance(parent, QDockWidget):
            parent = parent.parentWidget()
        if parent is None:
            return
        title = parent.windowTitle()
        plain = title.removeprefix(RUNNING_MARK)
        wanted = RUNNING_MARK + plain if working else plain
        if title != wanted:
            parent.setWindowTitle(wanted)

    # --- 表示 ---

    def _say(self, who: str, text: str) -> None:
        self._append(who, text)

    def _note(self, text: str) -> None:
        """ツールの呼び出しなど、会話の本体ではないもの"""
        self._append(None, text)

    def _append(self, who: str | None, text: str) -> None:
        self._log.append((who, text))
        self._view.append(_message_html(who, text))
        self._scroll_to_end()

    def _redraw_log(self) -> None:
        """テーマが変わった 会話を今の色で書き直す

        色は HTML に焼き込んであるので、描き直すだけでは前のテーマの色のまま残る
        暗いテーマの白に近い文字が、明るい地の上で読めなくなる
        """
        self._view.clear()
        for who, text in self._log:
            self._view.append(_message_html(who, text))
        self._scroll_to_end()

    def _scroll_to_end(self) -> None:
        bar = self._view.verticalScrollBar()
        if bar is not None:
            bar.setValue(bar.maximum())


def _message_html(who: str | None, text: str) -> str:
    """会話の 1 件を HTML へ ``who`` が ``None`` なら会話の本体ではない補足

    Claude の返事だけ太字と等幅を組む 本人の指示やエラーの文に ``**`` が
    あっても、書いたとおりに見せる
    """
    if who is None:
        return f'<span style="color:{Colors.TEXT_MUTED.name()}">{html.escape(text)}</span>'
    if who == _DIVIDER:
        # 線の文字で挟み、色を落としても区切りだと読めるようにする
        muted = Colors.TEXT_MUTED.name()
        return f'<p align="center" style="color:{muted}">──── {html.escape(text)} ────</p>'
    color = {
        "あなた": Colors.TEXT.name(),
        "Claude": Colors.ACCENT.name(),
        # 質問は Claude から、答えは本人から 言った人と同じ色にする
        "質問": Colors.ACCENT.name(),
        "答え": Colors.TEXT.name(),
        "エラー": Colors.PLAYHEAD.name(),
        # 引き継ぎは人が読んで次の手を決める物 補足の色だと読み飛ばされる
        HANDOFF_WHO: Colors.TEXT.name(),
    }.get(who, Colors.TEXT_MUTED.name())
    body = _to_html(text) if who == "Claude" else html.escape(text).replace("\n", "<br>")
    # 言った人の名前は色を引く鍵なので日本語で持ち、描く所でだけ訳す
    return f'<b style="color:{color}">{html.escape(tr(who))}</b><br>{body}<br>'


def _button_text(label: str) -> str:
    """ボタンに出す文字 Qt は & の次の文字を押し下げの印（Alt+文字）にして & を消す

    AI が「BGM & 効果音」と書いた選択肢が「BGM  効果音」に見えないように重ねて逃がす
    """
    return label.replace("&", "&&")


def _nothing() -> None:
    """待つ物が無いときの、待つ物"""


#: 上限で止めたときに、続け方と変え方を添える文
_CHANGE_LIMITS = tr_later(
    "続けるなら、もう 1 度指示を送ってください（上限は 表示 → 設定… の「AI の上限」で変えられます）"
)


def _usage_text(usage: Usage, limits: Limits, *, daily: bool) -> str:
    """使った量を「3.2 万 / 100 万トークン・絵 2 / 30 枚・1 分 5 秒 / 30 分」の形で

    上限が 0（無し）の物は量だけを出す 1 日の量は時間を出さない（時間の上限は指示ごと）
    """
    tokens_limit = limits.day_tokens if daily else limits.turn_tokens
    images_limit = limits.day_images if daily else limits.turn_images
    # 量の書き方（「万」や「分」）は日本語で持つ値なので、ここで今の言語にする
    tokens = _with_limit(
        tr_filled(format_tokens(usage.tokens)), tokens_limit, tr_filled(format_tokens(tokens_limit))
    )
    images = _with_limit(str(usage.images), images_limit, str(images_limit))
    parts = [tr("{tokens} トークン", tokens=tokens), tr("絵 {images} 枚", images=images)]
    if not daily:
        seconds = limits.turn_seconds
        parts.append(
            _with_limit(
                tr_filled(format_minutes(usage.seconds)),
                seconds,
                tr_filled(format_minutes(seconds)),
            )
        )
    return tr("・").join(parts)


def _with_limit(used: str, limit: int, shown: str) -> str:
    return f"{used} / {shown}" if limit > 0 else used


def _duration(seconds: float) -> str:
    """経過した時間を読みやすく 1 分を超えたら分も出す（125 秒より 2 分 5 秒の方が掴みやすい）"""
    whole = max(0, int(seconds))
    minutes, rest = divmod(whole, 60)
    return (
        tr("{minutes} 分 {rest} 秒", minutes=minutes, rest=rest)
        if minutes
        else tr("{rest} 秒", rest=rest)
    )


def _to_html(text: str) -> str:
    """本文を表示用の HTML へ

    先に文字実体へ逃がしてから太字と等幅を当てる 順番を逆にすると、本文に
    書かれた ``<b>`` がそのまま効いてしまう
    """
    escaped = html.escape(text)
    escaped = _BOLD.sub(r"<b>\1</b>", escaped)
    code = rf'<code style="color:{Colors.WAVEFORM.name()}">\1</code>'
    escaped = _CODE.sub(code, escaped)
    return escaped.replace("\n", "<br>")


def _client_label(name: str, version: str, pid: int | None) -> str:
    """外の AI の出し所を会話の欄に書く形 名乗りと版は外の AI が書いた物なので訳さず、
    アプリが足す言葉（「プロセス n」「名乗り無し」）だけを訳す

    接続の ``label`` は日本語のまま覚えて記録にも書く値なので、出す所で組み直す
    """
    parts = [name or tr("名乗り無し")]
    if version:
        parts.append(version)
    if pid is not None:
        parts.append(tr("プロセス {pid}", pid=pid))
    return " ".join(parts)
