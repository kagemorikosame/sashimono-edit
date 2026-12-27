"""書き出しを別のプロセスで走らせる入口（#453 #443 の段階 2）

:func:`~sashimono.engine.worker.run_in_process` が子の中で呼ぶ 子の中で GL のコンテキストを
作るので、子で GL を作れない機械では :class:`ExportGLUnavailableError` の文で親へ返す
親はそれを見てスレッドの書き出しへ戻す（:func:`is_gl_unavailable`）

書き出し側からの知らせ（次の候補のエンコーダで書き直した #365）は、知らせの関数を管で
渡せないので、終わったときに結果と一緒に返す
互換性の記録（AviUtl スクリプトの未対応 API や失敗）も同じで、子の ``global_report`` に
溜まった物は子が終わると消える 失敗・取り消しのときも含めて写しを返し、親が自分の記録へ
足し込む
AviUtl の実行の設定（DLL を読むか・汎用プラグインを全部読んで探すか）はプロセスごとの値で、
子は spawn で起こすので既定へ戻る 親の値を写して渡し、子で描き始める前に当てる
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from sashimono.compat.aviutl import native, plugin
from sashimono.compat.aviutl.catalog import (
    builtin_script_setting,
    field_lua_allowed,
    script_catalog,
    set_builtin_script_setting,
    set_field_lua_allowed,
    set_user_shader_setting,
    user_shader_setting,
)
from sashimono.compat.aviutl.report import NO_RECORDS, ReportRecords, global_report
from sashimono.compat.aviutl.snapshot import ScriptSnapshot
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import Project
from sashimono.core.model_scope import ModelScope, scope_now, set_scope_source
from sashimono.engine.encode import exporter
from sashimono.engine.encode.exporter import (
    CANCELLED_MESSAGE,
    ExportError,
    ExportSettings,
    export_project,
    place_export,
    scratch_beside,
    write_export,
)
from sashimono.engine.encode.formats import DEFAULT_FORMAT, format_named, format_of
from sashimono.engine.encoders import (
    PRIORITY_CPU,
    ProbeMemory,
    encoder_vendor,
    probe_and_remember,
    remember,
    remembered,
)

if TYPE_CHECKING:
    from sashimono.engine.shapes3d import ModelFiles, ModelReads

from sashimono.engine.worker import (
    WorkerCrashedError,
    WorkerFailedError,
    WorkerUnavailableError,
    run_in_process,
)

__all__ = [
    "GL_UNAVAILABLE_MARK",
    "MEASURED_EXPORT_SPEED",
    "AviUtlRuntime",
    "ExportOutcome",
    "ScopeGuard",
    "export_anywhere",
    "export_job",
    "is_gl_unavailable",
]

_log = logging.getLogger(__name__)

#: 先読みを回しながら画面を操作している所で書き出した速さ（倍速）
#: アプリの中のスレッド / 別のプロセス
#: ``tools/bench_contention.py --onscreen --prefetch``（2026-11-11 1080p60 60 秒 RTX 5060 Ti
#: 先読みは 3 枚をそれぞれ別の素材として読む） 単体ではスレッド 2.5 倍速・別のプロセス 2.7 倍速
#: Python を回し続けるスレッドが重なると、
#: スレッドの書き出しは 0.1 倍速まで落ちた 子の起動（部品を読む分を含めて 1 秒前後）は
#: 書き出し 1 本に 1 回なので、長さで分けずにいつも寄せる 設定の画面がここから文言を作る
MEASURED_EXPORT_SPEED = (1.1, 2.2)

#: 子の失敗の文の頭に付く例外の名前（:mod:`sashimono.engine.worker` が ``型: 文`` で渡す）
#: 書き出しの失敗は利用者にそのまま見せる文なので、型の名前は外す
_EXPORT_ERROR_PREFIX = f"{ExportError.__name__}: "

#: 子で GL を作れなかったときの文の頭 親はこれで、スレッドへ戻してよい失敗かを見分ける
#: 例外の型は管を越えない（子の例外は文で渡す :mod:`sashimono.engine.worker`）ので、文で印を付ける
GL_UNAVAILABLE_MARK = "子のプロセスで GL を作れない"


@dataclass(frozen=True, slots=True)
class AviUtlRuntime:
    """書き出しの絵を変える値のうち、プロセスごとに持つ物の写し（子へ渡す物の一覧はここだけ）

    子は spawn で起こすので、親で設定画面から変えた値は子に届かない 届かないと、本人が
    DLL を読むのを切っていても子では読んで走らせ（既定が入）、プレビューとも絵が変わる
    書き出しの設定（:class:`ExportSettings`）に入る物と環境変数（子が起きたときに写る）は
    ここに要らない 設定の項目とモジュールの大域の値は、どれを渡すかを試験が 1 つずつ確かめる
    （``tests/engine/test_export_child_state.py``） 足したのに決めていないと落ちる
    """

    #: DLL を読むか（:func:`native.enabled`）
    native_modules: bool
    #: ``Plugin`` フォルダの汎用プラグインを全部読んで探すか（:func:`plugin.scan_all`）
    all_plugins: bool
    #: AviUtl2 本体のフォルダ 空は関連付けから探す（:func:`builtin_script_setting` #593）
    builtin_folder: str = ""
    #: 本体のシーンチェンジの台本を読むか
    builtin_scripts: bool = True
    #: 利用者の台本の obj.pixelshader を走らせるか（:func:`user_shader_setting`）
    user_shaders: bool = False
    #: AI が作品の欄の Lua を書くのを許しているか（:func:`field_lua_allowed`） 子で既定に戻ると、
    #: 許したのに AI が開いた作品の欄の Lua が書き出しでだけ止まる 止めるかは作品が子へ運ぶ
    field_lua_allowed: bool = False
    #: 外の AI が置いたモデルの MTL と絵を読んでよい場所（:func:`scope_now`） 子は画面を持たず、
    #: 渡さないと何も読めず、プレビューでは色の付いたモデルが書き出しでだけ灰色になる
    model_scope: ModelScope = field(default_factory=ModelScope)
    #: 書き出しが描く台本の写し（:func:`~sashimono.engine.encode.exporter.export_snapshot`）
    #: 子は一覧もモジュールも読み直さず、親が取ったこの写しで描く ``None`` は子で取る
    #: （作品を知らない呼び出しと、台本を描かない音声だけの書き出し）
    scripts: ScriptSnapshot | None = None
    #: 外の AI が置いたモデルの、始めた時に今の範囲で読んだ中身（欄の値 -> 中身 読めなければ
    #: ``None`` :func:`~sashimono.engine.shapes3d.freeze_models`） 子はこの写しだけで
    #: 描き、モデルのファイルを開かない（台本の写しと同じ考え #654 の CodeRabbit の講評）
    #: ``None`` は写さない（作品を知らない呼び出し）
    models: tuple[tuple[str, ModelFiles | None], ...] | None = None

    @classmethod
    def capture(cls, scripts: ScriptSnapshot | None = None) -> AviUtlRuntime:
        """このプロセスの今の値を写す ``scripts`` は親が取った台本の写し"""
        folder, enabled = builtin_script_setting()
        return cls(
            native_modules=native.enabled(),
            all_plugins=plugin.scan_all(),
            builtin_folder=folder,
            builtin_scripts=enabled,
            user_shaders=user_shader_setting(),
            field_lua_allowed=field_lua_allowed(),
            model_scope=scope_now(),
            scripts=scripts,
        )

    def apply(self) -> None:
        """このプロセスへ当てる

        スクリプトの一覧もここで読む 親は起動したときに読んでエフェクトの登録簿へ入れて
        いるが、子では一覧を初めて引いたときに入る それより先に登録簿を引く所があると、
        子だけスクリプトのエフェクトを知らないまま描く
        """
        native.set_enabled(self.native_modules)
        plugin.set_scan_all(self.all_plugins)
        # 一覧を初めて引くより前に置く 後から入れても、作った一覧は本体の台本を読まない
        set_builtin_script_setting(self.builtin_folder, enabled=self.builtin_scripts)
        set_user_shader_setting(self.user_shaders)
        set_field_lua_allowed(self.field_lua_allowed)
        scope = self.model_scope
        set_scope_source(lambda: scope)
        if self.models is not None:
            from sashimono.engine.shapes3d import freeze_outside_models

            freeze_outside_models(dict(self.models))
        script_catalog()


@dataclass(frozen=True, slots=True)
class ExportOutcome:
    """子の書き出しの結果"""

    #: 書き上げたファイル（文字）
    path: str
    #: 書き出しの間に出た知らせ 親で画面へ出す
    notes: tuple[str, ...]
    #: 子で溜まった互換性の記録の写し 親の ``global_report`` へ足し込む
    records: ReportRecords = NO_RECORDS
    #: 書き出しの失敗の文 失敗を例外で投げると管の向こうで記録の写しを返せないので、
    #: 結果として返す（例外のときの ``型: 文`` と同じ形 :class:`ExportError` だけは文のまま）
    error: str | None = None
    #: 取り消した
    cancelled: bool = False


def export_job(
    *,
    progress: Callable[[float], None],
    should_cancel: Callable[[], bool],
    project: Project,
    settings: ExportSettings,
    runtime: AviUtlRuntime,
    probes: ProbeMemory | None = None,
) -> ExportOutcome | None:
    """子のプロセスで書き出す

    失敗と取り消しも例外にせず結果で返す（:attr:`ExportOutcome.error` と
    :attr:`ExportOutcome.cancelled`） 例外で返すと互換性の記録の写しを一緒に渡せない
    書き出しの失敗（:class:`ExportError`）は文のまま親へ渡り、親が同じ文で利用者に出す
    やめたときも書き出しは :class:`ExportError` を投げる（書きかけを消してから）ので、
    ここで取り消しへ直す 直さないと、取り消しが失敗として画面に出る
    ``runtime`` は省けない 省けると、渡し忘れた呼び出しで本人が切った DLL を子が読む
    ``probes`` は親が覚えたエンコーダの確かめの答え（#464） 無ければ子が孫を起こして確かめる
    """
    runtime.apply()
    if probes is not None:
        remember(probes)
    if not _audio_only(settings):
        # GL を作れるかを先に確かめる 書き出しの途中で作れないと分かると、どこまで書いたかの
        # 後片付けまで子の中で済ませてから親が頭からやり直すことになり、時間が倍かかる
        # 音声だけの書き出し（#527）は GL を使わないので確かめない 作れない機械で
        # スレッドへ戻ると、音だけの書き出しまで画面と同じプロセスで回すことになる
        from sashimono.engine.gpu import GLContextError, OffscreenGLContext

        try:
            OffscreenGLContext().release()
        except GLContextError as exc:
            raise RuntimeError(f"{GL_UNAVAILABLE_MARK}: {exc}") from exc
    notes: list[str] = []
    try:
        # 親が決めた仮のファイルへ直に書く ここで export_project を使うと、子の中でもう 1 つ
        # 仮のファイルを作り、子が落ちたときに親の知らない書きかけが残る（PR #547 の指摘）
        path = write_export(
            project,
            settings,
            progress=progress,
            should_cancel=should_cancel,
            notice=notes.append,
            # 親が取った写しで描く 子は一覧もモジュールの名前も探し直さない
            scripts=runtime.scripts,
        )
    except Exception as exc:
        records = global_report.records()
        if isinstance(exc, ExportError):
            if should_cancel():
                return ExportOutcome(path="", notes=tuple(notes), records=records, cancelled=True)
            reason = str(exc)
        else:
            reason = f"{type(exc).__name__}: {exc}"
        return ExportOutcome(path="", notes=tuple(notes), records=records, error=reason)
    return ExportOutcome(path=str(path), notes=tuple(notes), records=global_report.records())


def _audio_only(settings: ExportSettings) -> bool:
    """音声だけの形式（#527）か 知らない拡張子は映像として扱い、書き出しの側に断らせる"""
    chosen = format_of(settings.path)
    return chosen is not None and chosen.audio_only


def is_gl_unavailable(reason: str) -> bool:
    """子の失敗の文が「子で GL を作れない」か"""
    return GL_UNAVAILABLE_MARK in reason


def _discard(path: Path) -> None:
    """子の仮のファイルを消す 消せなくても元の失敗を隠さない"""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


#: 書き出しの途中で外の AI に使わせる場所が狭まり、子の書き出しを止めた時の文
SCOPE_NARROWED_MESSAGE = tr_later(
    "書き出しの途中で外の AI に使わせる場所が狭まったので、書き出しを止めた"
    " 狭めた後の場所で、もう一度書き出してください"
)

#: 外の AI のモデルの写しが上限を越え、子を使わずに同じプロセスで書いた時の知らせ
#: 子で書くのは、読み込んだスクリプトやモデルの読み込みが落ちても画面を巻き込まないための隔離
#: 黙って同じプロセスへ戻ると、隔離されている前提で使う人に分からない（#654 の CodeRabbit）
IN_PROCESS_NOTICE = tr_later(
    "外の AI のモデルが大きく、別のプロセスへ渡せないので、このプロセスで書き出した"
    " 書き出しの途中で落ちると画面も閉じる"
)


class ScopeGuard:
    """外の AI に使わせる場所が書き出しの途中で狭まったかを、書き出しの後で写す側にも見せる物

    外の AI の書き出しは、エンジンが仮のファイルを仕上げた後に、画面の側が利用者の書き出し先へ
    写す（:mod:`sashimono.ui.ai_export`） エンジンの中の確かめだけだと、仕上げた後に狭まった時に
    画面の側が写す（#654 の CodeRabbit の講評） :func:`export_anywhere` が見張りをここへ渡し、
    写す側は写す直前に :meth:`narrowed` を見る 見張りの無い書き出しではいつも偽
    """

    def __init__(self) -> None:
        self._watch: Callable[[], bool] = lambda: False

    def watch_with(self, watch: Callable[[], bool]) -> None:
        """:func:`export_anywhere` が使う見張りを渡す"""
        self._watch = watch

    def narrowed(self) -> bool:
        """書き出しに使った外の AI のモデルの素材の場所が、今の範囲で許されなくなったか"""
        return self._watch()


def _allowed_now(place: Path, now: ModelScope) -> bool:
    """実体の場所 ``place`` を今の範囲 ``now`` で外の AI に使わせてよいか

    場所は読んだ時に解いた実体なので解き直さない 書き方で外と分かれば問い合わせない
    """
    return now.written_allows(place) and now.allows(place)


def _outside_models(
    project: Project, scope: ModelScope, should_cancel: Callable[[], bool] | None
) -> tuple[tuple[str, ModelFiles | None], ...] | None:
    """作品の外の AI が置いたモデルすべてを、範囲 ``scope`` で今読んだ写し

    :attr:`AviUtlRuntime.models` へ入れる 書き出す範囲や場面で絞らない 場面切り替えが前の
    コマを描き直す時や、シーンの一部だけを描く時に、写しに無くて消えるモデルを作らない（#654 の
    CodeRabbit） 合わせた量が上限を越えれば ``None``（呼ぶ側は子を使わず、同じプロセスで書く
    絵を落として続けると、完成した動画だけ白い材質になる） OBJ ごとの境界で、取り消し（読んだ物の
    許しが失われた）と中止を見て止める
    """
    from sashimono.engine.package.plan import model_files_used
    from sashimono.engine.shapes3d import (
        ModelFreezeError,
        ModelFreezeStoppedError,
        freeze_models,
    )

    values = [value for value, origins in model_files_used(project).items() if True in origins]
    stopped: list[str] = []

    def should_stop(places: tuple[Path, ...]) -> bool:
        if should_cancel is not None and should_cancel():
            stopped.append(CANCELLED_MESSAGE)
            return True
        now = scope_now()
        if not all(_allowed_now(place, now) for place in places):
            stopped.append(SCOPE_NARROWED_MESSAGE)
            return True
        return False

    try:
        return freeze_models(values, scope, should_stop=should_stop)
    except ModelFreezeError as exc:
        # 上限は合わせたバイト数か解いた材質の数（:class:`ModelFreezeError`）
        _log.warning(
            "外の AI のモデルの写しが上限 %s を越える（%s）ので、子を使わずに書き出す",
            exc.limit,
            exc.place,
        )
        return None
    except ModelFreezeStoppedError as exc:
        raise ExportError(stopped[0]) from exc


def _reads_watch(reads: ModelReads) -> Callable[[], bool]:
    """同じプロセスの書き出しが描くのに使った物（``reads``）のどれかの許しが、今の範囲で失われたら
    真を返す物

    描く側は読むたびに今の範囲で確かめるが、描き終えたコマから素材を抜くことはできない 描いた
    後に取り消されたら、書いた物を置かない（画面の側が写す前も :class:`ScopeGuard`） 範囲か
    読んだ物が変わった時だけ確かめる（取り消しの見張りは何度も呼ばれる）
    """
    seen: tuple[ModelScope, int] | None = None
    narrowed = False

    def watch() -> bool:
        nonlocal seen, narrowed
        if narrowed:
            return True
        places = reads.places()
        now = scope_now()
        if seen == (now, len(places)):
            return False
        seen = (now, len(places))
        narrowed = not all(_allowed_now(place, now) for place in places)
        return narrowed

    return watch


def _export_here(
    project: Project,
    settings: ExportSettings,
    *,
    progress: Callable[[float], None] | None,
    should_cancel: Callable[[], bool] | None,
    notice: Callable[[str], None] | None,
    scripts: ScriptSnapshot | None,
    guard: ScopeGuard | None,
) -> Path:
    """このプロセス（呼んだスレッド）で書き出す 描くのに使った外の AI のモデルの物を覚え、描いた
    後に許しが失われたら置かない（置く直前の中止の確かめ :func:`place_export` に混ぜる）
    """
    from sashimono.engine.shapes3d import ModelReads, recording_model_reads

    reads = ModelReads()
    watch = _reads_watch(reads)
    if guard is not None:
        guard.watch_with(watch)

    def stop() -> bool:
        return watch() or (should_cancel is not None and should_cancel())

    try:
        with recording_model_reads(reads):
            return export_project(
                project,
                settings,
                progress=progress,
                should_cancel=stop,
                notice=notice,
                scripts=scripts,
            )
    except ExportError:
        if watch():
            raise ExportError(SCOPE_NARROWED_MESSAGE) from None
        raise


def _scope_watch(
    models: tuple[tuple[str, ModelFiles | None], ...], started: ModelScope
) -> Callable[[], bool]:
    """書き出しの子へ渡した外の AI のモデルの写し ``models`` のどれかの実体の場所が、今の範囲で
    許されなくなったら真を返す物 ``started`` は写しを読む前に取った範囲

    子は別のプロセスで、範囲は始めた時の写しを持つ 走っている子へ範囲を送り直す道（子と親の
    管）は進み具合と取り消しの印だけを運ぶ作りで、描いている途中の子が受け取れる所が無い 送り
    直す道を足すより、狭まった時に止めて理由を出す方が、取り消した後のコマに素材が入らない事を
    確かに守れる（#654 の CodeRabbit の講評） 外の AI のモデルを使わない作品は見ない 範囲が
    変わった時だけ確かめる（取り消しの見張りは何度も呼ばれる） 広がっただけなら止めない
    """
    from sashimono.engine.shapes3d import frozen_places

    # 子が描くのは始めた時に読んで固めた物だけ（子はファイルを開かない） 狭まったかは、固めた物の
    # 実体の場所のどれかの許しが失われたかで決める 断った物の差で決めると、範囲が広がって新しく
    # 見えた MTL の中の別の物が断られるだけで止める（#654 の CodeRabbit） 始めた後に足された
    # 依存や後から現れた OBJ は子が開かないので、見張る物に入らない
    places = frozen_places(models)
    if not places:
        return lambda: False
    # 比べる基準は写しを読む前に取った範囲 読んだ後の今の範囲を基準にすると、読んでいる間に
    # 狭めた範囲が基準になり、その後は範囲が変わらない限り確かめず、取り消した素材を置く
    # （#654 の CodeRabbit） 初めの 1 度は、基準と同じでも必ず確かめる
    seen = started
    checked = False
    narrowed = False

    def watch() -> bool:
        nonlocal seen, narrowed, checked
        if narrowed:
            return True
        now = scope_now()
        if checked and now == seen:
            return False
        seen = now
        checked = True
        narrowed = not all(_allowed_now(place, now) for place in places)
        return narrowed

    return watch


def export_anywhere(
    project: Project,
    settings: ExportSettings,
    *,
    separate_process: bool,
    progress: Callable[[float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    notice: Callable[[str], None] | None = None,
    guard: ScopeGuard | None = None,
) -> Path:
    """書き出す ``separate_process`` なら別のプロセスで（:func:`export_project` と同じ約束）

    ``guard`` を渡すと、外の AI に使わせる場所の見張りを渡す 書き出した物を別の所へ写す呼び出し
    （外の AI の書き出し）が、写す直前にも狭まったかを見るため（:class:`ScopeGuard`）

    子を起こせない・子で GL を作れない機械では、このプロセス（呼んだスレッド）で書き出し直す
    子が書き出しの途中で落ちたときは戻さない（素材のせいで FFmpeg が落ちたのなら、今度は
    アプリごと落ちる）
    """
    if separate_process:
        # 使う候補を親で確かめておく（#464） 書き出しの子は daemon なので孫を起こせず、
        # 答えを知らない物は子の中で試すことになる 壊れた駆動ならそこで子ごと落ち、
        # CPU へ戻れずに書き出しが失敗する 覚えた物は試し直さないので、普通は待たない
        # 確かめと写しは同じ錠の中で取る 間に確かめ直しが割り込むと空の写しが子に渡る
        # 名指しの GPU の物が落ちると子は自動の候補へ移るので、自動の候補もいつも確かめる
        # 並びはモジュールから引く 試験が並びを差し替えたときも同じ物を確かめる
        # CPU を名指ししたときは GPU を確かめない 確かめの子を起こせない機械ではこの中で
        # GPU を開くことになり、CPU を選んだのに壊れた駆動でアプリごと落ちうる
        # 子の書き出しも CPU の名指しなら GPU を試さない（export_candidates）
        # 音声だけの書き出し（#527）は映像のエンコーダを開かないので確かめない
        # 自動の候補は形式で変わる（WebM は VP9） 書かない形式の候補を確かめても待つだけ
        named = settings.video_codec
        chosen = format_of(settings.path) or format_named(DEFAULT_FORMAT)
        if (named and encoder_vendor(named) == PRIORITY_CPU) or chosen.audio_only:
            probes = remembered()
        else:
            names = list(exporter.automatic_codecs(chosen))
            if named:
                names.append(named)
            probes = probe_and_remember(names)
        # 描く台本の写しは親が取って子へ渡す 子が自分の一覧とファイルから取ると、プレビューの後に
        # 書き換わった物や、子が別に選んだモジュールで描く 子へ渡せずにスレッドで書くときも同じ
        # 写しを使う 音声だけの書き出しは台本を描かないので取らない
        scripts = (
            None if chosen.audio_only else exporter.export_snapshot(project, settings.frame_range)
        )
        target = settings.path
        # 子は書き出し先へ直には書かない 子が落ちた・取り消しの猶予を過ぎて止めたときは子の中の
        # 後片付けが走らないので、直に書くと途中で切れた動画が利用者の選んだ場所に残る 親が
        # 仮の名前を決めて子に書かせ、終わったときだけ置き換える 子が落ちても親が消せる
        scratch = scratch_beside(target)
        runtime = AviUtlRuntime.capture(scripts)
        # 外の AI が置いたモデルは、始めた時の範囲で親が読んで子へ渡す 子は書き出しの間ファイルを
        # 読み直さない（:func:`~sashimono.engine.shapes3d.freeze_outside_models`） 作品の中の物
        # すべてを読む 音声だけの書き出しはモデルを描かないので読まず、空の写しを渡す（子は何も
        # 開かない 台本の写しを取らないのと同じ） 写しが上限を越える時は子を使わず、同じプロセスで
        # 書く（``None``） 始める前に断ると、子の要らない書き出しまで断る
        models = (
            ()
            if chosen.audio_only
            else _outside_models(project, runtime.model_scope, should_cancel)
        )
        if models is None and notice is not None:
            notice(IN_PROCESS_NOTICE)
        if models is not None:
            target_written = _export_in_child(
                project,
                settings,
                runtime=dataclasses.replace(runtime, models=models),
                probes=probes,
                scratch=scratch,
                progress=progress,
                should_cancel=should_cancel,
                notice=notice,
                guard=guard,
            )
            if target_written is not None:
                return target_written
    else:
        scripts = None
    return _export_here(
        project,
        settings,
        progress=progress,
        should_cancel=should_cancel,
        notice=notice,
        scripts=scripts,
        guard=guard,
    )


def _export_in_child(
    project: Project,
    settings: ExportSettings,
    *,
    runtime: AviUtlRuntime,
    probes: ProbeMemory,
    scratch: Path,
    progress: Callable[[float], None] | None,
    should_cancel: Callable[[], bool] | None,
    notice: Callable[[str], None] | None,
    guard: ScopeGuard | None,
) -> Path | None:
    """別のプロセスで書き出して ``settings.path`` へ置く 子を起こせない・子で GL を作れない時は
    ``None``（呼ぶ側が同じプロセスで書き直す）
    """
    target = settings.path
    models = runtime.models or ()
    # 外の AI に使わせる場所が書き出しの途中で狭まったら子を止める（:func:`_scope_watch`）
    # 同じプロセスで書く時は、描くのに使った物を見張る（:func:`_export_here`）
    watch = _scope_watch(models, runtime.model_scope)
    if guard is not None:
        guard.watch_with(watch)
    if watch():
        # 写しを読んでいる間に狭まった 子を起こさずに止める
        raise ExportError(SCOPE_NARROWED_MESSAGE)
    narrowed = False

    def stop() -> bool:
        nonlocal narrowed
        if watch():
            narrowed = True
            return True
        return should_cancel is not None and should_cancel()

    try:
        outcome = run_in_process(
            export_job,
            {
                "project": project,
                "settings": dataclasses.replace(settings, path=scratch),
                "runtime": runtime,
                "probes": probes,
            },
            progress=progress,
            should_cancel=stop,
            name="sashimono-export",
        )
    except WorkerUnavailableError as exc:
        _discard(scratch)
        _log.warning("書き出しを別のプロセスで走らせられないので、スレッドで書く: %s", exc)
    except WorkerFailedError as exc:
        _discard(scratch)
        reason = str(exc)
        if not is_gl_unavailable(reason):
            raise ExportError(reason.removeprefix(_EXPORT_ERROR_PREFIX)) from exc
        _log.warning("子のプロセスで GL を作れないので、スレッドで書き出す: %s", reason)
    except WorkerCrashedError as exc:
        _discard(scratch)
        raise ExportError(
            fill_later("書き出しの途中で別のプロセスが落ちた: {error}", error=exc)
        ) from exc
    except BaseException:
        _discard(scratch)
        raise
    else:
        if outcome is not None:
            # 成否より先に足し込む 失敗した書き出しこそ、どの効果で躓いたかを見たい
            global_report.merge(outcome.records)
        if narrowed:
            # 止めた後に書き終えて返ってきても置かない 狭まる前の範囲で描いたコマを含みうる
            _discard(scratch)
            raise ExportError(SCOPE_NARROWED_MESSAGE)
        if outcome is None or outcome.cancelled:
            _discard(scratch)
            # 取り消した 同じプロセスで書いたときと同じ文で返す（呼ぶ側は中止の印で見分ける）
            # None は猶予を過ぎて子を止めたとき（記録の写しは返ってこない）
            raise ExportError(CANCELLED_MESSAGE)
        if outcome.error is not None:
            _discard(scratch)
            raise ExportError(outcome.error)
        try:
            # run_in_process は子が終わるまで待ってから戻るので、子はもうファイルを掴んでいない
            # 付け替える直前の中止も見る（同じプロセスの書き出しと同じ place_export）
            # 置く直前にも範囲を見る（``stop``） 最後に見た後に狭まると、狭まる前の範囲で描いた
            # 物を書き終えた物として置く（#654 の CodeRabbit）
            place_export(scratch, target, stop)
        except ExportError:
            _discard(scratch)
            if narrowed:
                raise ExportError(SCOPE_NARROWED_MESSAGE) from None
            raise
        if notice is not None:
            for note in outcome.notes:
                notice(note)
        return target
    return None
