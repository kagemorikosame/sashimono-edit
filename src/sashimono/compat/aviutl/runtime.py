"""AviUtl スクリプトを走らせる Lua ランタイム

**Lua 5.1 で動かす** AviUtl 本体が 5.1 で、配布スクリプトは ``unpack`` や
``setfenv`` のような 5.1 の書き方を普通に使う 5.4 で動かすとそこで落ちるので、
lupa が同梱している LuaJIT 2.1（5.1 互換）を使い、無ければ Lua 5.1 へ落ちる

**サンドボックスを掛ける** 配布スクリプトは他人が書いたコードで、それを読み込む
だけで実行される ``io`` ``os`` ``require`` ``dofile`` を外し、ファイルにも
プロセスにも触れないようにしてある 実行時間にも上限を置き、無限ループで
編集画面ごと固まらないようにする
"""

from __future__ import annotations

import ctypes
import re
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from sashimono.compat.aviutl import native, plugin
from sashimono.compat.aviutl import snapshot as scripts_snapshot
from sashimono.compat.aviutl.control import ScriptHeader
from sashimono.compat.aviutl.embedded import EMIT, build_source, has_embedded, literal_text
from sashimono.compat.aviutl.encoding import decode_bytes
from sashimono.compat.aviutl.hlsl import shader_blocks
from sashimono.compat.aviutl.objapi import (
    LUA_ENCODING,
    DrawCall,
    LuaError,
    ObjApi,
    ObjectState,
    holding_pixels,
    hsv_to_number,
    lua_text,
    rgb_to_number,
)
from sashimono.compat.aviutl.report import (
    CompatibilityReport,
    field_lua_origin,
    from_field_lua,
    global_report,
)
from sashimono.compat.aviutl.snapshot import LookupKey, ScriptSnapshot, file_digest, read_module

__all__ = [
    "FOREIGN",
    "Dropped",
    "LuaError",
    "LuaScriptRuntime",
    "ScriptResult",
    "lua_available",
    "remap_dropped",
]

#: 1 回の実行に許す命令数 超えたら打ち切る
#:
#: 実測で、2000 回まわるスクリプトが 0.06ms この上限に当たるまで走らせても
#: 9ms なので、壊れたスクリプトを掴んでも再生が止まるのではなく重くなるだけで済む
INSTRUCTION_LIMIT = 5_000_000

#: ``obj`` を Lua のテーブルとして見せるための下準備
#: メタテーブル経由にすることで、読み書きのすべてを Python 側で受けられる
#: Python のオブジェクトをそのまま渡す手もあるが、AviUtl のスクリプトは
#: ``obj`` をテーブルとして扱う（``obj.track0`` など）ので、テーブルにしておく
_BIND_OBJ = """
function(get, set)
  obj = setmetatable({}, {
    __index = function(_, key) return get(key) end,
    __newindex = function(_, key, value) set(key, value) end,
  })
end
"""

#: モジュールとして読む拡張子 テキストの Lua を先に探す
MODULE_SUFFIXES = (".lua", ".mod", ".mod2")

#: AviUtl1 の ``require`` が ``package.cpath`` で探す C のモジュールの拡張子 読まずに見分けるだけ
C_MODULE_SUFFIX = ".dll"

#: PE の見出しの ``Machine`` のうち、32 ビットの x86 を表す値
MACHINE_I386 = 0x014C

#: DLL へ渡す表を写すときの深さの上限 配布物が渡すのは 2 段（頂点の表の表）まで
NATIVE_TABLE_DEPTH = 8

#: 書き出しの手前で Lua の中のまま長さを数える Python へ渡してから数えると、
#: Lua に許した大きさの文字列を Python 側にも丸ごと写してから断ることになる
#: 上限はバイト数（UTF-8 の 1 文字は最大 4 バイト） 文字数は Python 側でも数える
_LIMIT_EMIT = """
function(sink, limit)
    local written = 0
    return function(value)
        local text = tostring(value)
        written = written + #text
        if written > limit then
            error("書き出す文字が多すぎます")
        end
        sink(text)
    end
end
"""

#: :meth:`LuaScriptRuntime.adopt_values` が渡せない物（別のランタイムの関数など）に返す印
FOREIGN = object()

#: 別のランタイムの表を写すときに潜る深さの上限 自分を指す表は覚えで止まるが、深く入れ子に
#: した表は Python の再帰の上限に届く
_ADOPT_DEPTH = 64


class _TooDeepError(Exception):
    """写す表が :data:`_ADOPT_DEPTH` より深い"""


@dataclass(slots=True)
class Dropped:
    """別のランタイムへ表を写すときに落とした物 元のランタイムへ写し戻すときに足し直す

    落とすのは関数などを持つ対とメタテーブル（受け取る側へ渡せない） 写した表が後で元の
    ランタイムへ戻ったとき、足し直さないと配布スクリプトが置いた関数が消え、空の欄の Lua を
    挟むだけで後ろの配布スクリプトが止まる 何も落とさなかった表も、元の表へ戻すために記録する
    """

    #: 受け取った側のランタイムの写し
    copy: Any
    #: 元の表を持つランタイム
    owner: LuaScriptRuntime
    #: 落とした対（元のランタイムの物のまま）
    pairs: list[tuple[Any, Any]]
    #: 元の表のメタテーブル 無ければ ``None``
    metatable: Any
    #: 同じ写しで写した表の組（元の表・受け取った側の写し） 同じ写しの記録どうしで 1 つを使う
    #: 足し直す対やメタテーブルの中の表を、写し戻した先の表へ対応付けるのに使う 元の表のまま
    #: 足すと、``t[t]`` のように自分を指すキーや、``__index`` が指す子の表が写し戻した表と
    #: 食い違う
    links: list[tuple[Any, Any]]
    #: 写した元の表（元のランタイムの物） 写しが戻ったら、新しい表を作らずにこの表の中身を
    #: 写しの中身で置き換える（:meth:`LuaScriptRuntime.adopt_values`）
    original: Any = None


def remap_dropped(dropped: list[Dropped], mapping: Callable[[Any], Any]) -> None:
    """記録の受け取った側の写しを ``mapping`` で置き換える（止まった欄を控えへ戻したとき）

    同じ写しの記録は ``links`` を分け合うので、``links`` は一覧ごとに 1 度だけ付け替える
    記録ごとに付け替えると、記録の数と一覧の長さの積だけ引き、子の表の多い options で
    止まった欄を戻すたびに遅くなる
    """
    done: set[int] = set()
    for record in dropped:
        record.copy = mapping(record.copy)
        if id(record.links) in done:
            continue
        done.add(id(record.links))
        record.links[:] = [(original, mapping(copy)) for original, copy in record.links]


#: 表の同じさで番号を引く関数を作る関数と、メタテーブルを通さずに読み書きする関数
#:
#: lupa は同じ Lua の表を取り出すたびに別の Python の物を返すので、``id`` では同じ表と分からない
#: 自分を指す表は覚えで止まらずに深さの上限に届き、2 か所から指す表は別々の表に写る 番号は表を
#: 持つランタイムの中で表をキーにして振る（Lua の表のキーは表の同じさで引く） 使う関数は
#: スクリプトが走る前に取っておく（後で引くと差し替えた物を使う）
_IDENTITY = """
(function()
  local rawget, rawset, setmeta = rawget, rawset, debug.setmetatable
  local function numbering()
    local ids, count = {}, 0
    return function(value)
      local found = rawget(ids, value)
      if found == nil then
        count = count + 1
        found = count
        rawset(ids, value, found)
      end
      return found
    end
  end
  return numbering, rawget, rawset, setmeta
end)()
"""


#: 標準の表を用意したてへ戻す関数と、表のメタテーブルを読む関数（:meth:`LuaScriptRuntime.reset`）
#:
#: 戻すときにメタメソッドを通さない（``rawset`` ``next`` ``debug.setmetatable``） 通常の代入で
#: 戻すと、スクリプトが標準の表へ付けたメタテーブルの ``__newindex`` が呼ばれ、命令数の上限と Lua の
#: 誤りの受け口の外で例外が出る（PR #649 の CodeRabbit の指摘） 使う関数はスクリプトが走る前に
#: ここで取っておく 後で引くと差し替えた物を使う ``debug`` は上限の包み（_GUARD）が絞る前に取る
_RAW_RESTORE = """
(function()
  local rawset, rawget, next = rawset, rawget, next
  local setmeta, getmeta = debug.setmetatable, debug.getmetatable
  local function restore(target, contents, meta)
    -- 先にメタテーブルを戻す ``__metatable`` で守られていても debug の方は差し替えられる
    setmeta(target, meta)
    local stale, count = {}, 0
    for key in next, target do
      if rawget(contents, key) == nil then
        count = count + 1
        stale[count] = key
      end
    end
    for index = 1, count do rawset(target, stale[index], nil) end
    for key, value in next, contents do rawset(target, key, value) end
  end
  local type = type
  -- 表を中身ごと写す 入れ子の表もキーの表もメタテーブルも、同じ覚え（seen）で写す
  -- 同じ表を指す所は同じ写しを指すので、自分をキーにする表（t[t]）や、2 か所から指す表の
  -- 同じさ（rawequal）が写した後も保たれる 覚えは呼ぶ側が options 全体で 1 つ渡す
  -- メタテーブルも写すのは、止まった欄が中身を書き換えても戻すため 中の関数は写せないので
  -- 上値は元と共有のまま 関数の外から上値を書き換える手段（debug.setupvalue）は上限の包み
  -- （_GUARD）が隠すので、止まった欄が残せるのは関数が自分で持つ状態の書き換えだけ
  local function deep(source, seen)
    local found = seen[source]
    if found then return found end
    local copy = {}
    seen[source] = copy
    for key, value in next, source do
      if type(key) == "table" then key = deep(key, seen) end
      if type(value) == "table" then value = deep(value, seen) end
      rawset(copy, key, value)
    end
    local meta = getmeta(source)
    setmeta(copy, meta and deep(meta, seen) or nil)
    return copy
  end
  -- 写しても戻せない物（関数とコルーチン）を表の中に持つか 中の状態（上値・止まった所）は
  -- 写せないので、止まった欄が進めた状態は戻した後の options にも残る
  local function holds(source, seen)
    if seen[source] then return false end
    seen[source] = true
    for key, value in next, source do
      local kind, held = type(key), type(value)
      if kind == "function" or kind == "thread" or held == "function" or held == "thread" then
        return true
      end
      if kind == "table" and holds(key, seen) then return true end
      if held == "table" and holds(value, seen) then return true end
    end
    local meta = getmeta(source)
    return meta ~= nil and holds(meta, seen)
  end
  -- このランタイムの物か見るための何もしない関数 別のランタイムの物を渡すと lupa が断る
  local function own(value) return value end
  return restore, getmeta, deep, holds, own
end)()
"""

#: 命令数に上限を掛けて呼ぶための包み 無限ループを書いたスクリプトは実在する
#:
#: フックはコルーチンごとに掛かる スクリプトが自分で作ったコルーチンに掛けないと、
#: その中の無限ループで編集画面が戻らなくなる ``coroutine.create`` と ``wrap`` を
#: 差し替えて、実行中に作られたコルーチンにも同じフックを掛け、命令数は全体で数える
#:
#: ``debug.sethook`` はここで取っておき、スクリプトからは見えなくする 見えると
#: フックを外して上限から逃げられる
#: 写しの中身を元の表へ書き戻す前に、書く物をすべて作る（:meth:`LuaScriptRuntime.settle_tables`）
#:
#: 受け取るのは元の表 → 写しの表 返すのは写し → 元の表と、元の表ごとの段取り
#: （元の表, 書く中身, 書くメタテーブル, 消す鍵, 控えの中身, 控えのメタテーブル）
#: 中身とメタテーブルの中で写しを指す所は元の表へ付け替える 書くのは呼ぶ側が最後にまとめて行う
#: 書いている途中で落ちたら、控えで元の中身へ戻す（作る所で落ちても元の表は触っていない）
_SETTLE_PLAN = """
(function()
  local rawset, rawget, next, type = rawset, rawget, next, type
  local getmeta = debug.getmetatable
  return function(map)
    local home = {}
    for original, copy in next, map do rawset(home, copy, original) end
    local function swap(value)
      if type(value) == "table" then
        local found = rawget(home, value)
        if found ~= nil then return found end
      end
      return value
    end
    local plans, count = {}, 0
    for original, copy in next, map do
      local contents, backup, stale, gone = {}, {}, {}, 0
      for key, value in next, copy do rawset(contents, swap(key), swap(value)) end
      for key, value in next, original do
        rawset(backup, key, value)
        if rawget(contents, key) == nil then
          gone = gone + 1
          stale[gone] = key
        end
      end
      count = count + 1
      plans[count] = {original, contents, swap(getmeta(copy)), stale, backup, getmeta(original)}
    end
    return home, plans
  end
end)()
"""

_GUARD = """
(function()
  local sethook = debug.sethook
  local create = coroutine.create
  local resume = coroutine.resume
  local unpack = unpack or table.unpack
  local STEP = 1000
  local active = nil

  local function guarded_create(fn)
    local co = create(fn)
    if active then sethook(co, active, "", STEP) end
    return co
  end

  coroutine.create = guarded_create
  coroutine.wrap = function(fn)
    local co = guarded_create(fn)
    return function(...)
      local results = {resume(co, ...)}
      if not results[1] then error(results[2], 0) end
      return unpack(results, 2)
    end
  end
  debug = {traceback = debug.traceback, getinfo = debug.getinfo}

  -- 文字列のパターン照合は C の中で回るので、命令数のフックが掛からない
  -- ``.-`` を何個も並べたパターンは、文字列の長さの個数乗の手間になり、数百文字でも
  -- 戻らない 繰り返し記号の数から手間を見積もり、重すぎるものは照合せずに断る
  local PATTERN_BUDGET = 1e10
  local function quantifiers(pattern)
    local count, i, n = 0, 1, #pattern
    while i <= n do
      local c = pattern:sub(i, i)
      if c == "%" then
        i = i + 2
      elseif c == "[" then
        i = i + 1
        if pattern:sub(i, i) == "^" then i = i + 1 end
        if pattern:sub(i, i) == "]" then i = i + 1 end
        while i <= n and pattern:sub(i, i) ~= "]" do
          if pattern:sub(i, i) == "%" then i = i + 1 end
          i = i + 1
        end
        i = i + 1
      else
        if c == "*" or c == "+" or c == "-" or c == "?" then count = count + 1 end
        i = i + 1
      end
    end
    return count
  end
  local function checked(original, plain_at)
    return function(s, pattern, ...)
      local plain = plain_at and select(plain_at - 2, ...)
      if not plain and type(s) == "string" and type(pattern) == "string" then
        -- 先頭を決めない（``^`` で始まらない）パターンは、開始位置ごとに試すので
        -- 文字列の長さのぶんだけ手間が増える それも見積もりに入れる
        local starts = pattern:sub(1, 1) == "^" and 1 or (#s + 1)
        if starts * (#s + 1) ^ quantifiers(pattern) > PATTERN_BUDGET then
          error("文字列のパターンが重すぎます（" .. #s .. " 文字）", 2)
        end
      end
      return original(s, pattern, ...)
    end
  end
  -- xpcall の後始末の関数は、エラーを起こした場所（上限のフックの中）で呼ばれる
  -- フックの中では次のフックが掛からないので、そこで無限ループされると止められない
  -- 巻き戻してから呼ぶ形に置き換える 呼ばれる時点のスタックは変わるが、戻り値は同じ
  local protect = pcall
  xpcall = function(fn, handler, ...)
    local results = {protect(fn, ...)}
    if results[1] then return unpack(results) end
    local _, handled = protect(handler, results[2])
    return false, handled
  end

  string.find = checked(string.find, 4)
  string.match = checked(string.match)
  string.gmatch = checked(string.gmatch)
  string.gsub = checked(string.gsub)

  return function(fn, limit)
    local used, hit = 0, false
    local previous = active
    local hook
    hook = function()
      used = used + STEP
      if used > limit then
        hit = true
        -- 超えたあとは命令ごとに止める pcall でエラーを握り潰してループを続けても、
        -- pcall の外へ戻った最初の命令で止まる
        sethook(hook, "", 1)
        error("時間切れ", 2)
      end
    end
    active = hook
    local co = guarded_create(fn)
    local ok, value = resume(co)
    active = previous
    if not ok then return value, hit, nil end
    return nil, false, value
  end
end)()
"""


#: Lua が使ってよいメモリ（バイト） 命令数の上限だけでは、``string.rep`` の 1 回で
#: 巨大な文字列を作られるのを止められない 配布ファイルを開いただけで落ちないように
#: 絵の画素は Python 側に持つので、スクリプトそのものはこれで十分足りる
LUA_MEMORY_LIMIT = 256 * 1024 * 1024

#: テキストの埋め込み Lua が書き出せる文字数 書き出しは Python 側に溜まるので、Lua の
#: メモリ上限が効かない 字幕や説明文でこれを超える文字を 1 つのテキストに出すことは無い
EMBEDDED_TEXT_LIMIT = 100_000


def _attribute_filter(obj: Any, name: Any, is_setting: bool) -> Any:
    """Lua から Python の値の属性を引くときの門番 ``_`` で始まる名前は通さない

    ``register_builtins`` を切っても、Lua へ渡した関数の ``__globals__`` から
    ``__builtins__`` の ``__import__`` まで辿れる スクリプトが使う API に ``_`` で
    始まる名前は無いので、まとめて塞いでも困らない
    """
    del obj, is_setting
    if not isinstance(name, str) or name.startswith("_"):
        raise AttributeError(f"Lua からは参照できない名前です: {name}")
    return name


def _new_runtime(module: Any) -> Any:
    """メモリ上限つきでランタイムを作る

    ``register_builtins`` も切る 既定のままだと、``os`` や ``io`` を消しても
    ``python.builtins.__import__`` から Python の何でも呼べてしまい、配布ファイルを
    開いただけで手元のファイルを読み書きされうる

    上限を付けられない版（LuaJIT）は使わない 埋め込み Lua はプロジェクトの文字から
    走るので、上限の無いランタイムでは 1 回の ``string.rep`` でソフトごと落とせる
    """
    try:
        return module.LuaRuntime(
            unpack_returned_tuples=True,
            register_eval=False,
            register_builtins=False,
            attribute_filter=_attribute_filter,
            max_memory=LUA_MEMORY_LIMIT,
            # 読めないバイトを持つ文字を、どちらの向きでも落とさずに渡す（LUA_ENCODING）
            encoding=LUA_ENCODING,
        )
    except (TypeError, ValueError, RuntimeError) as exc:
        raise LuaError(f"メモリの上限を付けられない Lua です: {exc}") from exc


#: ピクセルシェーダを探した本文を覚えておく数 越えたら忘れて探し直す
_SHADER_SOURCES = 64

#: ``rotation(x0,y0,…,x3,y3,zoom,r)`` の実体
_ROTATION = """
function rotation(x0, y0, x1, y1, x2, y2, x3, y3, zoom, r)
    local angle = math.rad(r or 0)
    local c, s = math.cos(angle) * (zoom or 1), math.sin(angle) * (zoom or 1)
    return x0 * c - y0 * s, x0 * s + y0 * c,
        x1 * c - y1 * s, x1 * s + y1 * c,
        x2 * c - y2 * s, x2 * s + y2 * c,
        x3 * c - y3 * s, x3 * s + y3 * c
end
"""


@dataclass(frozen=True, slots=True)
class ScriptResult:
    """1 回の実行の結果"""

    draws: tuple[DrawCall, ...]
    #: 実行が失敗したか 失敗しても描画は元の画像で 1 回行う
    failed: bool = False
    message: str = ""
    #: 実行後の状態 値を取り出したいときに使う
    state: ObjectState | None = field(default=None, repr=False)
    #: ``obj.pixelshader`` を走らせずに飛ばしたか（:attr:`ObjApi.shader_refused`）
    shader_refused: bool = False
    #: ``obj.pixelshader`` を呼んだ順の描き方（:attr:`ObjApi.shader_trace`）
    shader_trace: tuple[str, ...] = ()

    @property
    def shader_outcome(self) -> tuple[str, ...] | None:
        """GPU の描き方の並び（呼んだ順に
        :data:`~sashimono.compat.aviutl.objapi.SHADER_GPU` か ``SHADER_FALLBACK``）
        ``obj.pixelshader`` を呼ばなければ ``None``"""
        return self.shader_trace or None


#: DLL のモジュールを読んだランタイム 手放さずに持ち続ける（``_native_module`` を参照）
_PINNED_RUNTIMES: list[LuaScriptRuntime] = []
#: 手放せないランタイムのうち、いま誰も使っていない物 次に描画係が要るときに使い回す
#: 使い回さないと、書き出し・静止画・見本の描画係を作るたびに 1 つずつ積み上がる
#: （描画係ごと握られて 1 つ 300MB 近く 書き出し 20 回で 5.9GB 増えた）
_IDLE_RUNTIMES: list[LuaScriptRuntime] = []


class _Running(threading.local):
    """スレッドごとの、いま走っているランタイムの DLL の決まり（入れ子で積む）"""

    def __init__(self) -> None:
        self.stack: list[bool] = []


#: :meth:`LuaScriptRuntime.run` の間だけ積む 描画の裏のスレッドと編集画面のスレッドで別に持つ
_RUNNING = _Running()


def _running_allows_dll() -> bool:
    """いま走っているランタイムが DLL を呼んでよいか 何も走っていなければ偽

    Lua の関数は走らせている間にしか呼ばれない 何も走っていないのに呼ばれたなら、
    どの決まりで呼ばれたかが分からないので呼ばない
    """
    return bool(_RUNNING.stack) and _RUNNING.stack[-1]


def _running_forbids_dll() -> bool:
    """いま走っている実行が DLL を読ませない物か（作品の欄の Lua）

    読み込みで見る 呼ぶとき（:func:`_running_allows_dll`）と違い、何も走っていなければ
    作ったランタイムの決まりだけで読む Python から先に読んでおく所（試験や控え）を止めない
    欄の Lua の関数は欄の実行の中でしか呼ばれないので、ここで断れる
    """
    return bool(_RUNNING.stack) and not _RUNNING.stack[-1]


_IDLE_LOCK = threading.Lock()


def _keeps_dll_table(key: tuple[Any, ...], dll_keys: Collection[tuple[Any, ...]]) -> bool:
    """使い回すときに残すモジュールの控えか DLL の関数の表だけ（:meth:`LuaScriptRuntime.reset`）

    ``.mod2`` は DLL のことも Lua のソースのこともある 残すかは読んだ時に DLL として読んだか
    （``dll_keys``）で決め、今のファイルの頭は見ない 見ると、Lua として読んだ後で DLL へ
    書き換えられた時に、古い Lua の表を DLL の表として残し、写しで描く時にも返す
    """
    kind = key[0] if key else None
    if kind == "aux2":
        return True
    return kind == "mod2" and key in dll_keys


def acquire_runtime(
    *, render_source: Any = None, apply_effects: Any = None, run_shader: Any = None
) -> LuaScriptRuntime:
    """ランタイムを借りる 手の空いている手放せないランタイムがあれば、それを使い回す

    診断の描き直し（:func:`~sashimono.compat.aviutl.snapshot.probing`）では使い回さない
    手放せないランタイムは DLL の関数の表を残したまま戻るので、前に描いた物から持ち越した値で
    描き直すことになる
    """
    idle = None
    if not scripts_snapshot.is_probing():
        with _IDLE_LOCK:
            idle = _IDLE_RUNTIMES.pop() if _IDLE_RUNTIMES else None
    if idle is None:
        return LuaScriptRuntime(
            render_source=render_source, apply_effects=apply_effects, run_shader=run_shader
        )
    idle.rebind(render_source=render_source, apply_effects=apply_effects, run_shader=run_shader)
    return idle


def release_runtime(runtime: LuaScriptRuntime) -> None:
    """借りたランタイムを返す 手放せない物は状態を消して取っておく ほかは手放す"""
    runtime.rebind()
    if not runtime.pinned:
        return
    runtime.reset()
    with _IDLE_LOCK:
        if runtime not in _IDLE_RUNTIMES:
            _IDLE_RUNTIMES.append(runtime)


def lua_available() -> bool:
    """Lua ランタイムを用意できるか"""
    return _load_module() is not None


def _load_module() -> Any:
    """lupa の中から、AviUtl に一番近い Lua を選ぶ

    素の Lua 5.1 が第一候補 AviUtl 本体が使っているのがこれで、文法も
    標準ライブラリの中身も完全に一致する

    LuaJIT を先に選ばないのには理由がある JIT が有効だと、コンパイル済みの
    ループの中で ``debug`` のフックが呼ばれない 無限ループを打ち切る仕組みが
    そこだけ効かなくなるので、使うときは JIT を切る（:meth:`_install_globals`）
    """
    from importlib import import_module

    for name in ("lua51", "luajit21", "luajit20", "lua54"):
        try:
            return import_module(f"lupa.{name}")
        except ImportError:
            continue
    return None


class LuaScriptRuntime:
    """スクリプトを走らせる係

    1 つのランタイムを使い回す 作り直すと標準ライブラリの用意だけで数ミリ秒
    かかり、フレームごとに走らせる用途では効いてくる

    スレッドセーフではない 描画系統ごとに 1 つ持つこと
    """

    def __init__(
        self,
        *,
        report: CompatibilityReport | None = None,
        render_source: Any = None,
        instruction_limit: int = INSTRUCTION_LIMIT,
        apply_effects: Any = None,
        allow_dll: bool = True,
        isolate_runs: bool = False,
        run_shader: Any = None,
    ) -> None:
        """``allow_dll`` が偽なら DLL のモジュールと汎用プラグインを読まず、呼ばない
        ``isolate_runs`` が真なら、走り終えた ``obj`` とその関数を使えなくし、大域変数を
        用意したてに戻す（:meth:`run`）

        作品の欄に書いた Lua（スクリプト制御 #594）はこれを偽にした別のランタイムで走らせる
        作品のファイルは人から受け取る物で、開いただけで手元の DLL を走らせる先を選べてしまう
        同じランタイムで走る間だけ止めても、標準の表や大域変数へ置いた関数を後の配布
        スクリプトが呼べば DLL へ届く ランタイムごと分けて、置いた物が届かないようにする
        """
        module = _load_module()
        if module is None:  # pragma: no cover - lupa は既定で入っている
            raise LuaError("Lua ランタイム（lupa）が見つかりません")

        self._report = report if report is not None else global_report
        self._render_source = render_source
        #: 積んだ効果をその場で掛ける関数（:meth:`ObjApi._settle_effects`） GPU を持つ描画側が渡す
        self._apply_effects = apply_effects
        #: ``obj.pixelshader`` を GPU で走らせる関数（#593） GPU を持つ描画側が渡す
        self._run_shader = run_shader
        #: 本文ごとのピクセルシェーダ（:func:`shader_blocks`） 毎コマ探し直さない
        self._shaders: dict[str, dict[str, str]] = {}
        self._instruction_limit = instruction_limit
        self._lua = _new_runtime(module)
        #: 値の種類を Lua の見方で調べる（表かどうか） DLL へ渡す前に写すため
        self._lua_type = module.lua_type
        # 入れ子で取れる錠にする テキストの展開は、大域変数の差し替えと実行を
        # 1 つの錠の中で行い、その中から run を呼ぶ
        self._lock = threading.RLock()
        self._install_globals()
        # どちらも 1 度だけ組み立てる フレームごとに作り直すと、
        # コンパイルの時間がそのまま描画の遅れになる
        self._bind_obj = self._lua.eval(_BIND_OBJ)
        (
            self._raw_restore,
            get_metatable,
            self._raw_copy,
            self._raw_holds,
            self._raw_own,
        ) = self._lua.eval(_RAW_RESTORE)
        self._get_metatable = get_metatable
        (
            self._numbering,
            self._raw_get,
            self._raw_set,
            self._set_metatable,
        ) = self._lua.eval(_IDENTITY)
        self._settle_plan = self._lua.eval(_SETTLE_PLAN)
        self._guard = self._lua.eval(_GUARD)
        self._limit_emit = self._lua.eval(_LIMIT_EMIT)
        #: Lua の ``tostring`` いま取っておく スクリプトが差し替えたあとに引くと、
        #: 差し替えた方で文字にしてしまう（書き出しは本体の決まりに従わせる）
        self._tostring = self._lua.eval("tostring")
        #: 前回置いた大域変数 次の実行で消すために覚えておく
        self._injected: set[str] = set()
        #: 作品の欄の Lua の出どころの中で走ったことがあるか 走った台本は読んだ画素から作った値を
        #: 大域やモジュールに残せ、ランタイムは次の実行へ持ち越されるので、それを消すまで
        #: （:meth:`reset`）後の実行の記録も欄の Lua の出どころにする
        self._carries_field_lua = False
        #: いま走らせているスクリプトのフォルダ モジュールの探索に使う
        self._folder: Path | None = None
        #: DLL のモジュールと汎用プラグインを読んで呼んでよいランタイムか（作品の欄の Lua 用は偽）
        self._allow_dll = allow_dll
        self._spoiled = False
        #: 実行ごとに ``obj`` と大域変数を区切るか（作品の欄の Lua 用は真）
        self._isolate_runs = isolate_runs
        #: いま走らせている台本の種類 プレビューで見たモジュールを台本ごとに覚えるのに使う
        self._kind = ""
        #: いま走らせている台本の一覧を取った時の記録の世代（:meth:`run` の ``epoch``）
        self._epoch: int | None = None
        #: DLL として読んだ表の控えの鍵 写しへ切り替える時と使い回す時に残すのはこれだけ
        #: 今のファイルの頭で決めると、Lua として読んだ後で DLL へ書き換えられた時に古い Lua の
        #: 表を DLL の表として残す
        self._dll_keys: set[tuple[Any, ...]] = set()
        #: DLL として読もうとして読めなかった（``None`` を控えた）``.mod2`` の控えの鍵
        #: 控えから返す時も、今の台本のプレビューで読めたかと照らす（:meth:`_cached_dll_agrees`）
        #: ``None`` の控えは使い回す時と写しへ切り替える時に捨てるので、この印も一緒に捨てる
        self._dll_failed: set[tuple[Any, ...]] = set()
        #: 書き出しの写し（:mod:`sashimono.compat.aviutl.snapshot`） あればモジュールの場所と
        #: 本文、DLL の要約、設定をここから取り、ファイルを読み直さない
        self._snapshot: ScriptSnapshot | None = None
        #: 初めて読んだ時に、そのモジュールが探して読んだ物（控えから返す時に、今の台本の物として
        #: 覚え直す 覚え直さないと、間に挟んだモジュールの先の書き換えに気付かない）
        self._deps: dict[Path, tuple[tuple[Any, ...], ...]] = {}
        #: いま読んでいる最中のモジュールが探して読んだ物（入れ子になる 重ねずに順を保つ）
        self._loading: list[dict[tuple[Any, ...], None]] = []
        #: 汎用プラグインの DLL の要約 毎コマ読み直さない
        self._plugin_digests: dict[Path, str] = {}
        #: モジュールを探すフォルダ
        self._roots: tuple[Path, ...] = ()
        #: 読み込み済みのモジュール 名前ごとに 1 度だけ実行する
        #: 読んだモジュール **見つけたファイルの場所**で引く 名前で引くと、
        #: 別の配布物の同じ名前のモジュール（DLL を含む）を、後から走った
        #: スクリプトにも渡してしまう
        self._modules: dict[tuple[object, ...], Any] = {}
        #: どこで見つかったか スクリプトのフォルダと名前ごとに 1 度だけ探す
        #: 毎コマ呼ばれる所なので、毎回フォルダを探し直すと重くなる
        self._found: dict[tuple[object, ...], Path | None] = {}
        #: 置き場ごとの深い所のモジュールの索引（:meth:`_deep_index`）
        self._deep: dict[Path, dict[tuple[str, str], Path]] = {}
        #: 用意したての大域変数 使い回すとき（:meth:`reset`）にここへ戻す
        self._baseline: dict[Any, Any] = dict(self._lua.globals().items())
        # 用意したての標準の表（``string`` ``math`` など _G も入る） スクリプトが標準の表へ
        # 関数を足すと、大域変数を戻すだけでは次の描画に残る 文字列のメタテーブル
        # （``getmetatable("")`` の ``__index``）も、書き換えると後の実行のすべての文字列に
        # 効くので戻す
        tables = [value for value in self._baseline.values() if self._lua_type(value) == "table"]
        strings = get_metatable("")
        if self._lua_type(strings) == "table":
            tables.append(strings)
        #: 戻す表と、用意したての中身（Lua の表）とメタテーブル（:data:`_RAW_RESTORE`）
        self._raw_baseline: list[tuple[Any, Any, Any]] = [
            (table, self._lua.table_from(dict(table.items())), get_metatable(table))
            for table in tables
        ]

    # --- 使い回し ---

    @property
    def pinned(self) -> bool:
        """DLL のモジュールを読み、手放せなくなったか（:meth:`_native_module`）"""
        return self in _PINNED_RUNTIMES

    def rebind(
        self,
        *,
        render_source: Any = None,
        apply_effects: Any = None,
        report: CompatibilityReport | None = None,
        run_shader: Any = None,
    ) -> None:
        """描く側の手を付け替える 使い回すときに、前の描画係を握ったままにしない"""
        self._render_source = render_source
        self._apply_effects = apply_effects
        self._run_shader = run_shader
        self._report = report if report is not None else global_report

    def reset(self) -> None:
        """前の描画の状態を消す スクリプトが置いた大域変数と、標準の表へ足した物を捨てる

        使い回したランタイムで、前の書き出しのスクリプトが残した値が次の描画に見えると、
        同じプロジェクトでも描くたびに絵が変わる 読んだモジュールは DLL の関数の表だけを
        残し、Lua のソースのモジュールは次の require で走り直させる
        """
        with self._lock:
            # 大域変数の表そのもの（_G）も用意したての表に入っているので、足された
            # 大域変数もここで消える メタメソッドを通さずに戻し、メタテーブルも戻す（_RAW_RESTORE）
            for table, contents, metatable in self._raw_baseline:
                self._raw_restore(table, contents, metatable)
            # 中身を足された package は作り直す（:meth:`_install_globals` と同じ形）
            self._lua.execute("package = { loaded = {} }")
            self._injected.clear()
            self._folder = None
            # 残すのは DLL の関数の表（.mod2 の DLL と汎用プラグインの控え）だけ 手放して
            # Lua に片付けさせると落ちる（手放せない理由と同じ） DLL は Lua の大域変数に
            # 触れない（表の関数で値を受け取って返すだけ）ので、残しても大域を消した後と
            # 食い違わない
            # Lua のソースのモジュール（require の .lua と、DLL ではない .mod2）は捨てて、
            # 次の require で走り直させる 読み込むときに大域へ関数を置くモジュールがあり、
            # 控えの値だけを返すと、上で消した大域の関数が無いままになる
            # 見つからない・探さなかった印も捨てる（記録は描画係ごとに 1 度に戻る）
            self._modules = {
                key: value
                for key, value in self._modules.items()
                if _keeps_dll_table(key, self._dll_keys)
            }
            self._dll_failed.clear()
            self._found.clear()
            self._deep.clear()
            # 残した値を消したので、欄の Lua の出どころも外す ただし DLL の関数の表を残した
            # ランタイムは外さない DLL は渡した値を自分の中に持ちうるが、それは消せない
            if not self._modules:
                self._carries_field_lua = False
            # 走り直すモジュールは読み直した時の物で覚え直す 残す DLL は読んだ時の物のまま
            kept = {key[1] for key in self._modules if len(key) > 1}
            self._deps = {path: deps for path, deps in self._deps.items() if path in kept}
            self._loading.clear()
            self._kind = ""
            self._snapshot = None

    # --- 準備 ---

    def _install_globals(self) -> None:
        """標準の環境を整え、危ないものを外す"""
        # LuaJIT に落ちた場合は JIT を切る 切らないと、コンパイルされた
        # ループの中で命令数のフックが呼ばれず、実行時間の上限が効かない
        self._lua.execute("if jit then jit.off() end")
        globals_table = self._lua.globals()

        # ファイルとプロセスへの入口を閉じる 配布スクリプトは読み込むだけで
        # 走るので、ここを開けたままにはできない ``debug`` は上限の包み（_GUARD）が
        # ``sethook`` を取っておいてから、中身を絞る
        for name in ("io", "os", "package", "require", "dofile", "loadfile", "load", "loadstring"):
            globals_table[name] = None
        # ``package`` は中身の無い ``loaded`` だけを戻す sigma のスクリプトは読み込みの
        # 頭で ``package.loaded.bit or pcall(require,"bit")`` と書いており、``package`` が
        # nil だとそこで落ちて、効果が 1 本も動かなかった（ffi の要らない配布物 26 本） 本物の
        # ``package`` は探索先（``path`` ``cpath``）とローダーを持つので戻さない
        self._lua.execute("package = { loaded = {} }")

        globals_table["RGB"] = rgb_to_number
        globals_table["HSV"] = hsv_to_number
        globals_table["OR"] = lambda a, b: int(a) | int(b)
        globals_table["AND"] = lambda a, b: int(a) & int(b)
        globals_table["XOR"] = lambda a, b: int(a) ^ int(b)
        globals_table["NOT"] = lambda a: ~int(a)
        globals_table["SHIFT"] = _shift
        # 四隅を原点の周りで拡大・回転する本体の関数（lua.txt の ``rotation``） 本体の
        # 図形ワイプ(シーンチェンジ) がこれで図形の四隅を回す 値を 8 つ返すので Lua で書く
        # 回る向きは ``obj.rz`` と同じ（画面の下が正の座標で時計回り）と読んだ 確かめたのは
        # 回さない（角度 0）ときだけ
        self._lua.execute(_ROTATION)
        globals_table["debug_print"] = self._debug_print
        # 配布スクリプトは共通処理を別ファイルへ切り出している 読めないと
        # 本体の 1 行目で落ちるので、スクリプトフォルダの中だけを許して通す
        globals_table["require"] = self.load_module

    def _debug_print(self, *args: Any) -> None:
        """``debug_print`` の行き先 互換性の記録に混ぜておく"""
        text = " ".join(str(value) for value in args)
        self._report.note_missing(f"debug_print: {text[:80]}")

    # --- 実行 ---

    def run(
        self,
        source: str,
        state: ObjectState,
        *,
        header: ScriptHeader | None = None,
        script: str = "",
        folder: Path | None = None,
        emit: Any = None,
        allow_shaders: bool = True,
        kind: str = "",
        epoch: int | None = None,
        builtin: bool = False,
    ) -> ScriptResult:
        """スクリプトを 1 回走らせる

        失敗しても例外にしない 1 つのスクリプトの失敗でフレーム全体が真っ黒に
        なるより、そのオブジェクトだけ素通しで出る方が編集を続けられる

        ``emit`` を渡すと ``obj.mes`` が絵ではなく本文を書き出す
        テキスト欄に埋め込んだ Lua（:meth:`expand_text`）だけが使う
        ``allow_shaders`` が偽なら ``obj.pixelshader`` を GPU で走らせない（利用者の台本で
        設定が切のとき :func:`~sashimono.compat.aviutl.catalog.set_user_shader_setting`）
        ``kind`` は台本の種類 読んだモジュールをその台本の物としてプレビューの記録へ覚える
        ``epoch`` は台本の一覧を取った時の記録の世代（:func:`snapshot.run_epoch`） 一覧を
        読み直した後は、古い一覧で走らせた物を記録しない 省けば走らせ始めた時の世代
        ``builtin`` は AviUtl2 本体の台本か ``obj.effect`` を AviUtl2 と同じ効き方と省略値で
        写すのは本体の台本だけ（前からある台本は前の写し方のまま）
        """
        # 作品の欄の Lua の実行の中で書く記録は、すべて欄の Lua の出どころにする 配布スクリプトが
        # 置いた関数やローダーを欄の Lua から呼んで書かれた記録も、ここで印が付く
        if from_field_lua():
            self._carries_field_lua = True
        with (
            field_lua_origin(self._isolate_runs or self._carries_field_lua),
            holding_pixels(self._isolate_runs),
        ):
            return self._run(
                source,
                state,
                header=header,
                script=script,
                folder=folder,
                emit=emit,
                allow_shaders=allow_shaders,
                kind=kind,
                epoch=epoch,
                builtin=builtin,
            )

    def _run(
        self,
        source: str,
        state: ObjectState,
        *,
        header: ScriptHeader | None,
        script: str,
        folder: Path | None,
        emit: Any,
        allow_shaders: bool,
        kind: str,
        epoch: int | None,
        builtin: bool,
    ) -> ScriptResult:
        """:meth:`run` の中身"""
        shaders_on = allow_shaders and emit is None
        api = ObjApi(
            state,
            report=self._report,
            script=script,
            render_source=self._render_source,
            load_module=self.load_module,
            load_script_module=self.load_script_module,
            emit=emit,
            apply_effects=self._apply_effects,
            expires=self._isolate_runs,
            # 作品の欄の Lua のランタイムだけが isolate_runs で走る
            aviutl_manner=self._isolate_runs,
            keep=self.kept_value,
            # テキスト欄に埋め込んだ Lua には GPU を渡さない 作品の文字の中に書けるので、
            # 開いただけの作品が GPU を使う道を増やさない 本体と配布の台本だけが使う
            run_shader=self._run_shader if shaders_on else None,
            shaders=self._shader_blocks(source) if emit is None else {},
            shader_refusal=(
                "GPU で走らせる係が無い" if shaders_on else "利用者の台本のシェーダを走らせない設定"
            ),
            builtin=builtin,
        )
        with self._lock:
            self._folder = folder
            self._kind = kind
            self._epoch = epoch if epoch is not None else scripts_snapshot.run_epoch()
            _RUNNING.stack.append(self._allow_dll)
            failure: str | None = None
            try:
                self._prepare(api, header, state)
                function = self._compile(self._with_locals(source, state, header), script)
                self._call_guarded(function)
            except LuaError as exc:
                self._report.note_failure(script or "スクリプト", str(exc))
                failure = str(exc)
            finally:
                _RUNNING.stack.pop()
                if self._isolate_runs:
                    # 作品の欄の Lua は人から受け取った作品が持つ台本で、画面（frm）の画素を
                    # 読める 取っておいた ``obj`` や関数（``saved = obj`` ``f = obj.getpixel``）は
                    # 別のクリップや別の時刻の状態と画面を読む口を握っている 成功でも失敗でも、
                    # 走り終えたら使えなくする
                    api.expire()
                    # 読んだ画素や絵の写しを大域変数に残すと、後の欄や後のコマが使え、描画係が
                    # 閉じるまで溜まる（Lua のメモリの上限は Python の配列を数えない） 実行ごとに
                    # 用意したての大域へ戻す AviUtl2 は大域を次のコマへ持ち越すので、持ち越しに
                    # 頼る欄の Lua は AviUtl2 と違う絵になる（決めた理由は docs の 6 回目）
                    cleanup = self._reset_after_field_lua()
                    if cleanup is not None:
                        self._report.note_failure(script or "スクリプト", cleanup)
                        failure = failure or cleanup
        if failure is not None:
            # 途中で止まった時も、それまでのシェーダの描き方を渡す 渡さないと、プレビューは
            # GPU で描いて通り、書き出しはシェーダを飛ばした後の assert で止まった時に、
            # 比べずに代わりの描き方で書き上げる（PR #646 の CodeRabbit の指摘）
            return ScriptResult(
                draws=(state.snapshot(),),
                failed=True,
                message=failure,
                state=state,
                shader_refused=api.shader_refused,
                shader_trace=tuple(api.shader_trace),
            )
        return ScriptResult(
            draws=state.result(),
            state=state,
            shader_refused=api.shader_refused,
            shader_trace=tuple(api.shader_trace),
        )

    def _reset_after_field_lua(self) -> str | None:
        """欄の Lua が走り終えた後に大域を戻す 戻せなければ理由を返し、このランタイムを捨てさせる

        戻す途中で Lua のメモリの上限（LuaMemoryError）などに当たると、大域の一部だけが戻った
        ランタイムが残る 例外のまま投げると、:meth:`run` は失敗の結果を返せず、呼ぶ側
        （:class:`~sashimono.engine.render.scripts.ScriptStage`）が走らせる前の控えへ戻す所も
        飛ばす（PR #649 の 34 回目） 中途半端に戻ったランタイムで次の欄を走らせると、前の欄の
        大域や読んだ画素が見えるので、使い回さず捨てる（:attr:`spoiled`）
        """
        try:
            self.reset()
        except Exception as exc:
            self._spoiled = True
            return f"走り終えた後に大域を戻せない: {exc}"
        return None

    @property
    def spoiled(self) -> bool:
        """走り終えた後の片付けに失敗し、もう走らせてはいけないか（:meth:`_reset_after_field_lua`）"""
        return self._spoiled

    def _shader_blocks(self, source: str) -> dict[str, str]:
        """本文の頭のピクセルシェーダ 本文ごとに 1 度だけ探す"""
        found = self._shaders.get(source)
        if found is None:
            found = shader_blocks(source)
            if len(self._shaders) >= _SHADER_SOURCES:
                self._shaders.clear()
            self._shaders[source] = found
        return found

    def kept_value(self, value: Any) -> Any:
        """台本から受けた Lua の値を、走り終えた後も持てる物にする（Lua の値でなければそのまま）

        lupa は Python へ渡した Lua の値に、渡したときの Lua の状態（スレッド）を覚えさせる 台本は
        命令数の上限を掛けるためにコルーチンの中で走る（:data:`_GUARD`）ので、``obj.setoption``
        で受けた表はそのコルーチンの状態を指す 走り終えてコルーチンが Lua のごみ集めで片付くと、
        その値の中を読む・値を手放すときに片付いた状態を触って落ちる（Linux で表が多いと落ちた）
        元の状態で作った関数に通して返させると、元の状態を指す値になる 同じ表のまま変わらない
        """
        if self._lua_type(value) is None:
            return value
        try:
            return self._raw_own(value)
        except Exception:
            # 別のランタイムの物 引き直せないので受けたまま持つ
            return value

    @property
    def carries_field_lua(self) -> bool:
        """作品の欄の Lua の出どころを持ち越しているか（:meth:`reset` まで後の実行に印を付ける）"""
        return self._carries_field_lua

    def copy_tables(self, values: list[Any], seens: list[Any] | None = None) -> list[Any] | None:
        """このランタイムの Lua の表を中身ごと写した並び ほかはそのまま（:data:`_RAW_RESTORE`）

        すべてを 1 つの覚えで写すので、2 つの値が同じ表を指していれば写しも同じ表を指す
        値ごとに写すと、``obj.setoption("a", t)`` と ``("b", t)`` が別の表に分かれる
        メタメソッドを通さずに写すので、スクリプトの関数は走らない 別のランタイムの表は
        写せないので、そのまま返す

        途中で写せなかった（Lua のメモリや深さの上限）ら ``None`` 覚えには写しかけの表が
        残るので、そのまま続けると同じ表を指す後の値がその欠けた写しを受け取る

        ``seens`` を渡すと、元の表から写しを引ける覚え（Lua の表）を足す 写しを options へ
        戻したときに、元の表を指していた記録（:class:`Dropped`）を写しへ付け替えるため
        """
        copied = list(values)
        with self._lock:
            seen = self._lua.table()
            if seens is not None:
                seens.append(seen)
            for index, value in enumerate(values):
                if not self._owns_table(value):
                    continue
                try:
                    copied[index] = self._raw_copy(value, seen)
                except Exception:
                    return None
        return copied

    def adopt_values(
        self, values: list[Any], source: LuaScriptRuntime, dropped: list[Dropped]
    ) -> list[Any] | None:
        """``source`` の Lua の表を、このランタイムの表へ中身ごと写した並び

        lupa はランタイムをまたいで表や関数を渡すと断る 配布スクリプトが ``obj.setoption`` へ
        置いた表を欄の Lua が読むと、読んだ所で止まる（逆も同じ） ランタイムは分けたまま、
        受け取る側の表へ写して渡す 関数・コルーチン・ユーザーデータは渡さない（ランタイムを
        分けた理由そのもので、DLL の口や配布スクリプトの上値を欄の Lua へ渡さない）
        表の中の物は対ごと落とし、そのものは :data:`FOREIGN` にする メタテーブルも写さない
        （中の関数を渡せない）

        落とした物は ``dropped`` に足す 前にこのランタイムから ``source`` へ写した表が戻って
        きたら、そのとき落とした物を写しへ足し直し、``dropped`` から外す（走った側が同じ
        キーへ置き直した物はそちらを残す） 戻ってきた表は新しい表にせず、写した元の表の中身を
        戻ってきた中身で置き換える（:meth:`_settle_home`）

        同じ表かは ``source`` の中の表の同じさで見るので、同じ表を指す 2 つの値は写しでも
        同じ表を指し、自分を指す表も写せる このランタイムの物と Lua の値でない物はそのまま
        写せなかった（深さやメモリの上限）ら ``None``
        """
        with self._lock, source._lock:
            memo: dict[int, Any] = {}
            numbering = source._numbering()
            found: list[Dropped] = []
            links: list[tuple[Any, Any]] = []
            try:
                adopted = [
                    self._adopt(value, source, numbering, memo, found, links, 0) for value in values
                ]
                returned = [record for record in dropped if record.owner is self]
                own = self._numbering()
                resolve = self._resolver(numbering, memo, own)
                #: 付け替えたメタテーブル（元のメタテーブルの番号ごと） 同じメタテーブルを
                #: 分け合う表どうしは、付け替えた後も 1 つのメタテーブルを分け合う
                metatables: dict[int, Any] = {}
                for record in returned:
                    self._refill(record, numbering, memo, resolve, (own, metatables))
                homes = []
                for record in returned:
                    if record.original is None:
                        continue
                    try:
                        fresh = memo.get(numbering(record.copy))
                    except Exception:
                        # 写しを持つランタイムがもう違う（作り直した）
                        continue
                    if fresh is not None:
                        homes.append((fresh, record.original))
                if homes:
                    adopted = self._settle_home(homes, own, adopted, metatables, found)
            except Exception:
                # 深さ（:class:`_TooDeepError`）や Lua のメモリの上限 欠けた写しは渡さない
                return None
        dropped[:] = [record for record in dropped if record.owner is not self]
        dropped.extend(found)
        return adopted

    def settle_tables(self, pairs: list[tuple[Any, Any]]) -> Any:
        """写し（``pairs`` の 2 つ目）の中身を元の表（1 つ目）へ書き戻す 写し → 元の表の覚えを返す

        元の表を残して中身だけを替える（消えた鍵も消す メタテーブルも） 中身とメタテーブルの
        中で写しを指す所は元の表へ付け替える 入れ子の表も ``pairs`` に入っていれば同じ
        新しい表を渡すと、元の表を捕まえた関数（上値）が元の表を見続け、受け取った表と別の
        状態を見る（PR #649 の 25 回目と 27 回目のレビュー）

        書く物（付け替えた中身・消す鍵・元の中身の控え）を先にすべて作ってから、置き換えだけを
        最後にまとめて行う 置き換えの途中で落ちたら（Lua のメモリの上限など）、書いた表を控えの
        中身へ戻してから投げ直す 途中までの書き換えを元の表に残さない（27 回目）
        """
        with self._lock:
            home, steps = self.plan_settle(pairs)
            self.commit_settle(steps)
            return home

    def plan_settle(self, pairs: list[tuple[Any, Any]]) -> tuple[Any, list[Any]]:
        """書き戻しの段取りを作る（:data:`_SETTLE_PLAN`） 元の表はまだ触らない
        返すのは写し → 元の表の覚えと段取り 段取りは :meth:`commit_settle` へ渡す
        """
        with self._lock:
            return self._plan_settle_locked(pairs)

    def _plan_settle_locked(self, pairs: list[tuple[Any, Any]]) -> tuple[Any, list[Any]]:
        mapping = self._lua.table()
        for original, copy in pairs:
            self._raw_set(mapping, original, copy)
        home, plans = self._settle_plan(mapping)
        # 段取りの中身（書く中身・消す鍵・控え）もここで Python の並びへ引いておく 書く途中で
        # 読み出しに失敗すると、書きかけのまま戻す物も分からない
        steps = []
        for index in range(1, len(plans) + 1):
            plan = plans[index]
            stale = plan[4]
            steps.append(
                (
                    plan[1],
                    list(plan[2].items()),
                    plan[3],
                    [stale[number] for number in range(1, len(stale) + 1)],
                    list(plan[5].items()),
                    plan[6],
                )
            )
        return home, steps

    def commit_settle(self, steps: list[Any]) -> None:
        """段取りどおりに元の表を書き換える 途中で落ちたら、書いた表を控えの中身へ戻して投げ直す"""
        with self._lock:
            self._commit_settle_locked(steps)

    def _commit_settle_locked(self, steps: list[Any]) -> None:
        written: list[Any] = []
        try:
            for step in steps:
                original, contents, metatable, stale, _, _ = step
                written.append(step)
                self._set_metatable(original, metatable)
                for key in stale:
                    self._raw_set(original, key, None)
                for key, value in contents:
                    self._raw_set(original, key, value)
        except BaseException:
            self.undo_settle(written)
            raise

    def undo_settle(self, steps: list[Any]) -> None:
        """書いた表を控えの中身へ戻す 後に書いた物から戻す 確定した後でも、別のランタイムの
        確定が落ちたときに一緒に戻すのに使う
        """
        with self._lock:
            for step in reversed(steps):
                self._put_back(step)

    def _put_back(self, step: Any) -> None:
        """書きかけた元の表を控えの中身へ戻す（:meth:`settle_tables`） 戻すのも落ちうるので、
        1 つの表で落ちても残りの表は戻す
        """
        original, contents, _, _, backup, metatable = step
        try:
            self._set_metatable(original, metatable)
            kept = self._lua.table()
            for key, value in backup:
                self._raw_set(kept, key, value)
            for key, _ in contents:
                if self._raw_get(kept, key) is None:
                    self._raw_set(original, key, None)
            for key, value in backup:
                self._raw_set(original, key, value)
        except Exception:
            # 戻すのに要る物は作ってあるので、ここで落ちるのはメモリの上限だけ 他の表を戻し続ける
            return

    def _settle_home(
        self,
        homes: list[tuple[Any, Any]],
        own: Any,
        adopted: list[Any],
        metatables: dict[int, Any],
        found: list[Dropped],
    ) -> list[Any]:
        """戻ってきた表（新しく作った写し）の中身を、写した元の表へ書き戻し
        （:meth:`settle_tables`）、写しを指す所を元の表へ付け替える

        元の表を捕まえた関数（上値）がそのまま戻るので、新しい表を渡すと、受け取った表と関数が
        別の状態を見る（欄の Lua の書き換えが関数に見えない PR #649 の 25 回目のレビュー）
        関数を相手のランタイムへ見せない決まりは変わらない（移すのは戻ってきた中身だけ）
        付け替えたメタテーブル（:meth:`_remapped_metatable` が作った物）も写しを指すので、
        自分を元の表として同じく書き戻す
        """
        homed = {own(fresh) for fresh, _ in homes}
        pairs = [(original, fresh) for fresh, original in homes]
        pairs.extend(
            (metatable, metatable)
            for metatable in {own(table): table for table in metatables.values()}.values()
            if self._lua_type(metatable) == "table" and own(metatable) not in homed
        )
        home, steps = self.plan_settle(pairs)

        def swap(value: Any) -> Any:
            if self._lua_type(value) != "table":
                return value
            original = self._raw_get(home, value)
            return value if original is None else original

        # 付け替えと結果の並びは書く前に作り終える 書いた後に落ちると、受け取る側は写しを
        # 飛ばすのに元の表だけが書き換わって残る（PR #649 の 28 回目のレビュー）
        copies = [swap(record.copy) for record in found]
        shared = {id(record.links): record.links for record in found}
        links = {
            key: [(original, swap(copy)) for original, copy in record_links]
            for key, record_links in shared.items()
        }
        result = [swap(value) for value in adopted]
        # 書くのが最後の 1 歩 後は Python の値を置き換えるだけで落ちない
        self.commit_settle(steps)
        for record, copy in zip(found, copies, strict=True):
            record.copy = copy
        for key, record_links in shared.items():
            record_links[:] = links[key]
        return result

    def _resolver(
        self, numbering: Any, memo: dict[int, Any], own: Any
    ) -> Callable[[Any, list[tuple[Any, Any]]], Any]:
        """元の表を、いま写し戻した先の表へ引く関数 写し戻していない物は元のまま返す

        元の表 → 前に写した写し（``links``） → いまの写しの覚え（``memo``）の順に引く
        ``own`` はこのランタイムの表に番号を振る関数（:data:`_IDENTITY`）
        """
        tables: dict[int, dict[int, Any]] = {}

        def resolve(value: Any, links: list[tuple[Any, Any]]) -> Any:
            if self._lua_type(value) != "table":
                return value
            known = tables.get(id(links))
            if known is None:
                known = {own(original): copy for original, copy in links}
                tables[id(links)] = known
            try:
                copy = known.get(own(value))
            except Exception:
                # このランタイムの表でない（足し直す物は元のランタイムの物だけのはず）
                return value
            if copy is None:
                return value
            try:
                found = memo.get(numbering(copy))
            except Exception:
                # 写しがもうこのとき写したランタイムの物でない
                return value
            return value if found is None else found

        return resolve

    def _refill(
        self,
        record: Dropped,
        numbering: Any,
        memo: dict[int, Any],
        resolve: Callable[[Any, list[tuple[Any, Any]]], Any],
        metatables: tuple[Any, dict[int, Any]],
    ) -> None:
        """前に落とした物を、写し戻した表へ足し直す 写し戻していない表なら何もしない

        対のキーと値、メタテーブルの中の表は、写し戻した先の表へ付け替える ``metatables`` は
        このランタイムの表に番号を振る関数と、付け替えたメタテーブルの覚え
        """
        try:
            number = numbering(record.copy)
        except Exception:
            # 写しを持つランタイムがもう違う（作り直した）
            return
        target = memo.get(number)
        if target is None:
            return
        for key, item in record.pairs:
            key = resolve(key, record.links)
            if self._raw_get(target, key) is None:
                self._raw_set(target, key, resolve(item, record.links))
        if record.metatable is not None and self._get_metatable(target) is None:
            own, remapped = metatables
            number = own(record.metatable)
            metatable = remapped.get(number)
            if metatable is None:
                # 普通の欄にも置いたメタテーブルは、その欄と一緒に写し戻した表を使う 別に作ると
                # ``t.m`` と ``getmetatable(t.a)`` が別の表になり、片方を替えても他方が古い
                moved = resolve(record.metatable, record.links)
                if moved is not record.metatable:
                    metatable = moved
                    remapped[number] = metatable
            if metatable is None:
                metatable = self._remapped_metatable(record, resolve)
                remapped[number] = metatable
            self._set_metatable(target, metatable)

    def _remapped_metatable(
        self, record: Dropped, resolve: Callable[[Any, list[tuple[Any, Any]]], Any]
    ) -> Any:
        """メタテーブルの中で写し戻した表を指す所を付け替えたメタテーブル

        付け替える物が無ければ元のメタテーブルのまま（ほかの表と分け合うメタテーブルの同じさを
        保つ） 付け替えるときは浅く写した新しい表にする 元を書き換えると、同じメタテーブルを
        持つ写し戻していない表まで指す先が変わる 付け替えるのはメタテーブルの直下だけ
        同じ元のメタテーブルは 1 度だけ付け替え、結果を分け合う（:meth:`_refill`）
        """
        metatable = record.metatable
        entries = [
            (key, item, resolve(key, record.links), resolve(item, record.links))
            for key, item in list(metatable.items())
        ]
        if all(key is moved and item is placed for key, item, moved, placed in entries):
            return metatable
        remapped = self._lua.table()
        for _, _, moved, placed in entries:
            self._raw_set(remapped, moved, placed)
        self._set_metatable(remapped, self._get_metatable(metatable))
        return remapped

    def _adopt(
        self,
        value: Any,
        source: LuaScriptRuntime,
        numbering: Any,
        memo: dict[int, Any],
        found: list[Dropped],
        links: list[tuple[Any, Any]],
        depth: int,
    ) -> Any:
        kind = self._lua_type(value)
        if kind is None:
            return value
        if kind == "table":
            if self._owns_table(value):
                return value
        else:
            try:
                self._raw_own(value)
            except Exception:
                return FOREIGN
            return value
        number = numbering(value)
        copy = memo.get(number)
        if copy is not None:
            return copy
        if depth >= _ADOPT_DEPTH:
            raise _TooDeepError
        copy = self._lua.table()
        memo[number] = copy
        links.append((value, copy))
        lost: list[tuple[Any, Any]] = []
        for key, item in list(value.items()):
            moved = self._adopt(key, source, numbering, memo, found, links, depth + 1)
            placed = self._adopt(item, source, numbering, memo, found, links, depth + 1)
            if moved is FOREIGN or placed is FOREIGN:
                lost.append((key, item))
                continue
            copy[moved] = placed
        metatable = source._get_metatable(value)
        # 何も落とさなかった表も、戻ったときに元の表へ戻すために記録する
        found.append(
            Dropped(
                copy=copy,
                owner=source,
                pairs=lost,
                metatable=metatable,
                links=links,
                original=value,
            )
        )
        return copy

    def holds_state(self, values: list[Any]) -> bool:
        """このランタイムの値に、写しても戻せない物（関数・コルーチン）があるか

        表の中（キー・値・メタテーブル）まで見る 見られなかったら有ると答える
        """
        with self._lock:
            seen = self._lua.table()
            for value in values:
                kind = self._lua_type(value)
                if kind in ("function", "thread"):
                    return True
                if not self._owns_table(value):
                    continue
                try:
                    if self._raw_holds(value, seen):
                        return True
                except Exception:
                    return True
        return False

    def table_mapping(self, pairs: list[tuple[Any, Any]]) -> Callable[[Any], Any]:
        """``pairs``（このランタイムの表, 写した先の値）から、このランタイムの表を写した先へ引く関数

        覚えに無い物と、このランタイムの表でない物はそのまま返す lupa は同じ表を取り出すたびに
        別の Python の物を返すので、表の同じさで番号を振って引く（:data:`_IDENTITY`）
        """
        with self._lock:
            numbering = self._numbering()
            table: dict[int, Any] = {}
            for original, copy in pairs:
                if self._owns_table(original):
                    table[numbering(original)] = copy

        def mapping(value: Any) -> Any:
            if not self._owns_table(value):
                return value
            with self._lock:
                return table.get(numbering(value), value)

        return mapping

    def owns(self, value: Any) -> bool:
        """このランタイムの Lua の値か（表・関数・コルーチンなど）

        別のランタイムの物と、Lua の値でない物は偽
        """
        if self._lua_type(value) is None:
            return False
        try:
            self._raw_own(value)
        except Exception:
            return False
        return True

    def _owns_table(self, value: Any) -> bool:
        """このランタイムの Lua の表か 別のランタイムの表は lupa が渡すときに断る"""
        if self._lua_type(value) != "table":
            return False
        try:
            self._raw_own(value)
        except Exception:
            return False
        return True

    def _dll_allowed(self) -> bool:
        """DLL のモジュールを読んで呼んでよいか 設定で切っていず、作品の欄の Lua 用でない"""
        return self._native_enabled() and self._allow_dll

    def expand_text(self, text: str, state: ObjectState, *, script: str = "テキスト") -> str:
        """テキスト欄に埋め込んだ Lua（``<?…?>``）を走らせ、画面に出す文字を返す

        ``obj`` はスクリプトと同じように使える（``obj.time`` で数え上げるなど）
        失敗したら Lua の部分を除いた文字を返す 理由は記録に残る
        """
        if not has_embedded(text):
            return text
        output: list[str] = []
        # 差し替えから戻すまでを錠の中で行う 外で差し替えると、その間に別のスレッドの
        # 描画が走ったとき、書き出しが別のテキストへ混ざる
        with self._lock:
            globals_table = self._lua.globals()
            written = 0

            def emit(value: Any) -> None:
                nonlocal written
                piece = str(value)
                written += len(piece)
                if written > EMBEDDED_TEXT_LIMIT:
                    raise LuaError(f"書き出す文字が多すぎます（{EMBEDDED_TEXT_LIMIT} 文字まで）")
                output.append(piece)

            def emit_value(value: Any) -> None:
                """``obj.mes`` の値を Lua の決まりで文字にしてから書き出す

                ``mes``（:func:`~sashimono.compat.aviutl.embedded.build_source` が
                作る方）は Lua の ``tostring`` を通る 同じテキスト欄の中で
                ``obj.mes`` だけ Python の ``str`` を通すと、``true`` が
                ``True``、``nil`` が ``None`` と出て、書き方で結果が変わる
                """
                emit(self._tostring(value))

            globals_table[EMIT] = self._limit_emit(emit, EMBEDDED_TEXT_LIMIT * 4)
            # 埋め込みの Lua にも本文ごとの名前を付け、読んだモジュールをプレビューの記録と
            # 書き出しの写しへ入れる 付けないと、プレビューの後に書き換えたモジュールで書き出す
            kind = scripts_snapshot.embedded_kind(text)
            epoch = scripts_snapshot.run_epoch()
            if self._snapshot is not None and self._snapshot.note_drawn(kind):
                # 書き出しを断る台本は走らせない（DLL の初期化などの副作用を起こさない
                # :meth:`ScriptSnapshot.note_drawn`）
                globals_table[EMIT] = None
                return literal_text(text)
            try:
                result = self.run(
                    build_source(text),
                    state,
                    script=script,
                    emit=emit_value,
                    kind=kind,
                    epoch=epoch,
                )
                if self._snapshot is None:
                    scripts_snapshot.note_seen(kind, epoch)
            finally:
                # 残すと、次に走るスクリプトの ``mes`` がテキストの書き出しを呼ぶ
                globals_table[EMIT] = None
                globals_table["mes"] = None
        if result.failed:
            return literal_text(text)
        return "".join(output)

    def _prepare(self, api: ObjApi, header: ScriptHeader | None, state: ObjectState) -> None:
        """``obj`` を繋ぎ、名前付きの値を大域変数へ置き、``--param`` を流し込む"""
        # ``package`` はスクリプトごとに空の物へ戻す 同じランタイムでエフェクトを順に走らせる
        # ので、戻さないと前のスクリプトが ``package.loaded`` に置いた物が後のスクリプトに見え、
        # 積んだ順で結果が変わる 読み込んだモジュールは ``require`` の側がパスごとに覚えている
        # （``package.loaded`` を使わない）ので、戻しても読み込みの速さは変わらない
        self._lua.execute("package = { loaded = {} }")
        self._bind_obj(api.get, api.set)
        self._install_values(state)
        if header is None or not header.setup:
            return
        try:
            self._lua.execute(header.setup)
        except Exception as exc:
            raise LuaError(f"--param の実行に失敗: {exc}") from exc

    def _install_values(self, state: ObjectState) -> None:
        """名前付きパラメータを大域変数として置く

        ``--track@offset_x:…`` と書いたスクリプトは、``obj.offset_x`` ではなく
        **素の ``offset_x``** を読む 実際に配布されているスクリプトはどれも
        この書き方なので、ここを用意しないと ``nil`` との演算で必ず落ちる

        前回置いた分は消す 残っていると、別のスクリプトが自分では設定して
        いない値を読めてしまい、動いたり動かなかったりする
        """
        globals_table = self._lua.globals()
        # ``local 名前`` の欄は大域変数にしない（:meth:`_with_locals`）
        values = {name: value for name, value in state.values.items() if not _is_local(name)}
        for name in self._injected - set(values):
            globals_table[name] = None
        self._injected = set(values)
        for name, value in values.items():
            # バイトに戻せない代用符号だけを置き換える（lua_text を参照）
            globals_table[name] = lua_text(value, self._report)

    def _with_locals(
        self, source: str, state: ObjectState, header: ScriptHeader | None = None
    ) -> str:
        """``--dialog`` の ``local 名前=初期値`` を、本文の頭で宣言するローカル変数にした本文

        AviUtl はこの形の欄を本文の頭の ``local`` 宣言として渡す（PSDToolKit の 吹き出し の
        ``local mlr=24``） 値は 1 つの表を通して渡し、宣言は 1 行目の頭に並べる 行を足すと、
        失敗したときの行番号が 1 つずつずれる


        値の無い欄（初期値が nil で設定欄を作らない物、値が ``None`` の物）も宣言して nil にする
        宣言しないと、同じランタイムで前に走ったスクリプトが残した同じ名前の大域変数を読む
        """
        values = {
            bare: value
            for name, value in state.values.items()
            if _is_local(name) and _LUA_NAME.fullmatch(bare := name[6:].strip())
        }
        names = [name for name in (header.locals if header else ()) if _LUA_NAME.fullmatch(name)]
        names = list(dict.fromkeys([*names, *values]))
        globals_table = self._lua.globals()
        if not names:
            globals_table[_DIALOG_LOCALS] = None
            return source
        given = {
            name: lua_text(value, self._report)
            for name, value in values.items()
            if value is not None
        }
        globals_table[_DIALOG_LOCALS] = self._lua.table_from(given)
        declared = " ".join(f'local {name} = {_DIALOG_LOCALS}["{name}"]' for name in names)
        # 宣言と本文の間は ; で区切る 括弧で始まる本文が、直前の値の呼び出しに読まれる
        return f"{declared}; {_strip_bom(source)}"

    # --- モジュール ---

    def set_roots(self, roots: tuple[Path, ...]) -> None:
        """モジュールを探すフォルダ スクリプトの置き場と同じ"""
        self._roots = roots
        # 探す場所が変わったので、見つけた場所の控えは使えない
        self._found.clear()
        self._deep.clear()

    def use_snapshot(self, snapshot: ScriptSnapshot | None) -> None:
        """書き出しの写しで走らせる（``None`` で戻す） 探した場所と本文を写しから取る

        Lua のモジュールの控えと探した場所の控えは捨てる 残すと、写しを取る前に共有のファイルから
        読んだ物を写しの代わりに使う DLL の表は残す（手放せない :meth:`reset` と同じ）
        """
        with self._lock:
            self._snapshot = snapshot
            self._modules = {
                key: value
                for key, value in self._modules.items()
                if _keeps_dll_table(key, self._dll_keys)
            }
            self._dll_failed.clear()
            self._found.clear()
            self._deep.clear()

    def _native_enabled(self) -> bool:
        """DLL のモジュールを読むか 写しがあれば写しを取った時の設定

        写しでは読むのに今の設定が切ってあれば、読み込み（:func:`native.load`）は今の設定で断る
        DLL の関数が無いまま黙って描き上げないよう、ここで写しを断る

        見た設定は、今の台本がそれで描いた物として覚える（:func:`snapshot.note_native`）
        覚えないと、DLL を読まない設定で確かめたプレビューの後に読む設定へ変えた時、確かめて
        いない DLL の絵を書き出す（読まない時は読んだ DLL の記録が残らないので、ほかの照らしでは
        気付けない PR #646 の CodeRabbit の講評）
        """
        snapshot = self._snapshot
        if snapshot is None:
            enabled = native.enabled()
        elif snapshot.native_modules and not native.enabled():
            snapshot.refuse("DLL のモジュールを読む設定が書き出しの始めと違う")
            enabled = False
        else:
            enabled = snapshot.native_modules
        self._record(("native", enabled))
        return enabled

    def _module_is_native(self, path: Path) -> bool:
        """モジュールのファイルが DLL か 写しにある物は写しの形式で決め、今のファイルを見ない

        写しの後に Lua の物を DLL へ（または逆へ）書き換えられても、写した本文で描くか、DLL なら
        比べて断る 今のファイルの頭で決めると、写した本文を使わずに nil で描き上げる
        """
        if self._snapshot is not None:
            return self._snapshot.module(path, lambda: _is_native(path)).native
        return _is_native(path)

    def _record(self, event: tuple[Any, ...]) -> None:
        """モジュールの場所・中身・汎用プラグインを使ったことを、今の台本の物として覚える

        読んでいる最中のモジュールの控えにも入れる（写しで走らせている時も 書き出しの後に同じ
        ランタイムで DLL の表を使い回すプレビューが、控えから覚え直せるように）
        控えは同じ物を 2 度入れない 入れると、入れ子のモジュールが前の物を何度も require した時に
        控えが段の数だけ倍々に増える 共有の記録（プレビューの記録）へは写しで走らせている間は
        書かない（写しが同じ物を持っている）
        """
        for deps in self._loading:
            deps.setdefault(event, None)
        if self._snapshot is not None:
            return
        kind = self._kind
        epoch = self._epoch
        match event:
            case ("lookup", key, path):
                scripts_snapshot.note_lookup(kind, key, path, epoch)
            case ("file", path, digest, is_native):
                scripts_snapshot.note_file(kind, path, digest, native=is_native, epoch=epoch)
            case ("plugin", name, path, digest):
                scripts_snapshot.note_plugin(kind, name, path, digest, epoch)
            case ("native", enabled):
                scripts_snapshot.note_native(kind, enabled, epoch)
            case ("unloadable", path, failed):
                scripts_snapshot.note_unloadable(kind, path, failed=failed, epoch=epoch)

    def _replay(self, path: Path) -> bool:
        """控えから返すモジュールが初めて読んだ時に見た物を、今の台本の物として覚え直す

        写しで走らせている時は、覚え直す DLL の成否（``unloadable``）を今の台本のプレビューと
        照らし、食い違えば書き出しを断って偽を返す（呼ぶ側は控えを返さない） ``require`` した
        Lua のモジュールや Lua の ``.mod2`` の控えは、中で読んだ DLL の成否で値を変えうる
        （``obj.module("dll") and 0.5 or 0.9``） 最初に読んだ台本の成否で決まった値を、
        プレビューでは成否が逆だった台本へ返すと、確かめていない絵を書き出す（PR #646 の
        CodeRabbit の講評 DLL の ``.mod2`` そのものの照らし :meth:`_cached_dll_agrees` と同じ）
        """
        snapshot = self._snapshot
        agrees = True
        for event in self._deps.get(path, ()):
            self._record(event)
            match event:
                case ("unloadable", loaded_path, failed) if snapshot is not None and agrees:
                    if snapshot.unloadable_in_preview(self._kind, Path(loaded_path)) != failed:
                        name = Path(loaded_path).name
                        snapshot.refuse(
                            f"DLL のモジュール {name} を読めたかが、使い回したモジュール"
                            f" {path.name} を読んだ時とこの台本のプレビューで違う"
                        )
                        agrees = False
        return agrees

    def _first_load(self, path: Path, load: Callable[[], Any]) -> Any:
        """モジュールを初めて読む 読む間に探して読んだ物を控える（:meth:`_replay`）"""
        deps: dict[tuple[Any, ...], None] = {}
        self._loading.append(deps)
        try:
            return load()
        finally:
            self._loading.pop()
            self._deps[path] = tuple(deps)

    def _locate(self, name: str, suffixes: tuple[str, ...]) -> Path | None:
        """モジュールの場所 スクリプトのフォルダと名前ごとに 1 度だけ探す

        写しがあれば写しの場所を使い、名前を探し直さない（子がプレビューと別の物を選ばない）
        """
        key: LookupKey = (str(self._folder) if self._folder is not None else "", name, suffixes)
        if self._snapshot is not None:
            path = self._snapshot.lookup(key, lambda: self._resolved_module(name, suffixes))
        else:
            cached = (self._folder, name, suffixes)
            if cached not in self._found:
                self._found[cached] = self._resolved_module(name, suffixes)
            path = self._found[cached]
        self._record(("lookup", key, path))
        return path

    def _resolved_module(self, name: str, suffixes: tuple[str, ...]) -> Path | None:
        """モジュールを探し、見つけた所を実パス（リンクをたどった先）で返す

        探した結果と本文の鍵（写しの ``files``）を同じ実パスで持つ 探した結果をリンクのまま
        持つと、写しの後にリンクを付け替えた時、書き出しが写した本文の代わりに付け替えた先を読む
        """
        found = self._find_module(name, suffixes=suffixes)
        return found.resolve() if found is not None else None

    def load_module(self, name: str = "") -> Any:
        """``obj.module`` と ``require`` の実体

        探すのは**スクリプトフォルダの中だけ** 任意のパスを開けるようにすると、
        配布スクリプトを読み込んだだけでディスクの中身を読まれうる

        読むのは Lua のソースだけ AviUtl2 の ``.mod2`` は中身が Windows の DLL
        であることがある それは AviUtl2 の Lua に合わせて作られた native
        モジュールで、こちらでは動かせない 黙って ``nil`` を返すと「なぜか
        動かない」で終わるので、理由を記録に残す
        """
        key = str(name)
        path = self._locate(key, MODULE_SUFFIXES)
        if path is None:
            missing = ("missing", self._folder, key)
            if missing not in self._modules:
                # 1 度だけ記録する 毎コマ記録すると、1 本の不足が何百回にも数えられる
                self._report.note_missing(self._unloadable(key))
                self._modules[missing] = None
            return None

        # 探した場所（:meth:`_locate`）はもう実パスなので、ここで解き直さない 写しの後に
        # ファイルをリンクへ替えられると、解き直した先を写しに無い別のファイルとして読み、
        # 写した本文の代わりに替えた後の本文で描く（PR #646 の CodeRabbit の講評）
        resolved = path
        cache = ("lua", resolved)
        if cache in self._modules:
            if not self._replay(resolved):
                return None
            return self._modules[cache]

        value = None
        if self._module_is_native(resolved):
            # DLL は ``obj.module`` で読む（``load_script_module``） ``require`` は Lua の
            # ファイルを読む物で、DLL を渡されても Lua として走らせられない
            self._report.note_missing(
                f'モジュール "{key}" は DLL（{path.name}）なので require では読めない'
                "（obj.module で読む）"
            )
        else:
            value = self._first_load(resolved, lambda: self._run_file(resolved))
        self._modules[cache] = value
        return value

    def _unloadable(self, name: str) -> str:
        """``require`` で読めなかったモジュールの記録の文

        AviUtl1 の ``require`` は ``package.cpath`` の C の DLL（``名前.dll``）も読む
        PSDToolKit の ``PSDToolKitBridge`` がそれで、配布物は 32 ビットの AviUtl1 に合わせた
        32 ビットの DLL 64 ビットの Sashimono の中へは読み込めない 置いてあるのに
        「見つかりません」と残すと、置き場を探し直すことになる
        C の DLL は Lua の C の窓口を呼ぶ物なので、64 ビットでも読まない（:mod:`native` は
        AviUtl2 の ``.mod2`` の作法しか知らない）
        """
        library = self._locate(name, (C_MODULE_SUFFIX,))
        if library is None:
            return f'モジュール "{name}" が見つかりません'
        machine = _machine(library)
        if machine is None:
            # 開けないか PE の見出しが壊れている 読めない理由を C のモジュールだからと決めつけると、
            # 壊れたファイルを置き直せば済む所で探す向きを誤らせる
            return (
                f'モジュール "{name}" は DLL（{library.name}）だが、形式か CPU の種類を'
                "読み取れなかったので読まない"
            )
        if machine == MACHINE_I386:
            return (
                f'モジュール "{name}" は 32 ビットの DLL（{library.name}）で、'
                "64 ビットの Sashimono では読めない"
            )
        return f'モジュール "{name}" は Lua の C モジュールの DLL（{library.name}）で、読めない'

    def _run_file(self, path: Path) -> Any:
        """Lua のモジュールのファイルを走らせ、返した値を受け取る 読めなければ ``nil``

        本文は写し（あれば）か、今 1 度だけ読んだバイト列から取り、要約も同じバイト列で作る
        走らせた後に読み直して要約を作ると、間に保存された別の本文の要約が付く
        """
        if self._snapshot is not None:
            copied = self._snapshot.module(path, lambda: False)
        else:
            copied = read_module(path, native=False)
        self._record(("file", str(path), copied.digest, False))
        if copied.data is None:
            # 上限（64 MiB）を超えたか開けない 今までどおり読まずに記録する
            self._report.note_failure(path.name, "モジュールを読めない: 開けないか大きすぎる")
            return None
        try:
            text, _ = decode_bytes(copied.data)
            # 上限の包みの中で走らせる Python から直に実行すると命令数のフックが
            # 掛からず、モジュールの無限ループで固まる
            return self._call_guarded(self._compile(text, path.name))
        except LuaError as exc:
            self._report.note_failure(path.name, f"モジュールを読めない: {exc}")
        except Exception as exc:
            self._report.note_failure(path.name, f"モジュールを読めない: {exc}")
        return None

    def load_script_module(self, name: str = "") -> Any:
        """``obj.module`` の実体 スクリプトモジュール（``.mod2``）を読む

        ``require`` とは探す物が違う 仕様書（lua.txt）では ``obj.module`` は
        ``.mod2`` の関数を取り出す物 同じ名前の ``.lua`` も置いてある配布物が
        あり（テレビ字幕は ``TVSubtitle.lua`` と ``TVSubtitle.mod2``）、``require``
        と同じく ``.lua`` を先に拾うと、``obj.module`` に Lua の方が返って
        DLL の関数（``scan``）が nil になる

        ``.mod2`` が無ければ ``require`` と同じ探し方に戻す これまで ``obj.module``
        で ``.lua`` を読んでいたスクリプトを壊さない
        """
        key = str(name)
        provided = self._plugin_module(key)
        if provided is not None:
            return provided
        path = self._locate(key, (".mod2",))
        if path is None:
            self._note_unsearched_plugins(key)
            return self.load_module(key)

        # 設定の入り切りも鍵に入れる 入れないと、切ったあとも読んであった DLL の
        # 関数が返り続け、切った意味が無い いま走っている実行の決まりも入れる 作品の欄の Lua が
        # 置かれたローダーを通して読んで断った印を、後の配布スクリプトに返さないため
        # 探した場所は実パス 解き直さない（:meth:`load_module` と同じ）
        resolved = path
        cache = ("mod2", resolved, self._dll_allowed() and not _running_forbids_dll())
        if cache in self._modules:
            # 前の描画で読んだ DLL の表を使い回す時も、写しと同じファイルかを見る
            # （1 度同じと分かれば読み直さない）
            snapshot = self._snapshot
            if (
                snapshot is not None
                and cache in self._dll_keys
                and not snapshot.check_native(resolved)
            ):
                return None
            if not self._cached_dll_agrees(cache, resolved):
                return None
            if not self._replay(resolved):
                return None
            return self._modules[cache]

        # 見つけた .mod2 そのものを読む 名前で探し直すと、同じ名前の .lua を拾う
        if self._module_is_native(resolved):
            value = self._first_load(resolved, lambda: self._native_module(resolved, key))
            if value is not None:
                # 読めた表だけを DLL の表として残す 断った・読めなかった物（None）まで残すと、
                # 写しへ切り替えた後も読まずに None を返し続け、写しで読み直す機会が無い
                self._dll_keys.add(cache)
            elif cache[2]:
                self._dll_failed.add(cache)
        else:
            value = self._first_load(resolved, lambda: self._run_file(resolved))
        self._modules[cache] = value
        return value

    def _cached_dll_agrees(self, cache: tuple[Any, ...], path: Path) -> bool:
        """控えた DLL の ``.mod2`` を返す時に、読めたかが今の台本のプレビューと同じか

        控えは台本をまたいで使い回すので、読む時の照らし（:meth:`_native_module`）は最初に読んだ
        台本の分しか通らない 台本 A がプレビューで読めずに控えた ``None`` を、プレビューで読めた
        台本 B へ返すと B は値なしで描き、A が読めた表を、プレビューで読めなかった台本へ返すと
        確かめていない DLL の値で描く（PR #646 の 25f0c8f5 への CodeRabbit の指摘） 食い違えば
        書き出しを断る どちらも読めた・どちらも読めなかった時と、プレビュー（写しが無い）は通す
        """
        snapshot = self._snapshot
        if snapshot is None:
            return True
        loaded = cache in self._dll_keys
        if not loaded and cache not in self._dll_failed:
            # Lua のソースの .mod2 か、読まない設定で読まなかった物
            return True
        if snapshot.unloadable_in_preview(self._kind, path) != loaded:
            return True
        if loaded:
            snapshot.refuse(
                f"DLL のモジュール {path.name} をプレビューで読めなかったのに書き出しで読めた"
            )
        else:
            snapshot.refuse(f"DLL のモジュール {path.name} を書き出しで読めない")
        return False

    def _note_unsearched_plugins(self, name: str) -> None:
        """読まずにおいた汎用プラグインが出しているかもしれない、と 1 度だけ記録する

        既定では表に載ったプラグインしか読まない 載っていない物が出すモジュールを
        使うスクリプトは「見つかりません」で止まるので、設定で探せることを残す
        書かないと、AviUtl2 では動くのに Sashimono では動かない理由に辿り着けない
        """
        marker = ("unsearched", self._folder, name)
        if marker in self._modules:
            return
        self._modules[marker] = None
        # 読まないランタイム（作品の欄の Lua）では設定を入れても探さないので、探せるとは書かない
        if not self._dll_allowed() or self._locate(name, MODULE_SUFFIXES) is not None:
            return
        if plugin.may_provide(name):
            self._report.note_missing(
                f'モジュール "{name}" は、読まずにおいた AviUtl2 の汎用プラグインが'
                "出しているかもしれない（設定の「汎用プラグインを全部読んで探す」で探せる）"
            )

    def _plugin_module(self, name: str) -> Any:
        """汎用プラグイン（``.aux2``）が名前を付けて登録したモジュール

        ファイルとしては存在しないので、先にここを見ないと
        「見つかりません」で終わる（合成フォントの ``compositefont``）
        プラグインを読まない設定のときと、AviUtl2 が入っていないときは ``None``
        で、ファイルを探す従来の道へ落ちる 作品の欄に書いた Lua からも読まない
        """
        # 作ったランタイムに加えて、いま走っている実行の決まりも見る 配布スクリプトが
        # ``obj.module`` を ``obj.setoption`` へ置くと、作品の欄の Lua がそれを通して読める
        # 読む時に DLL は初期化まで走るので、呼ぶ時（:meth:`_native_function`）に断っても遅い
        if not self._dll_allowed() or _running_forbids_dll():
            return None
        if scripts_snapshot.is_probing():
            # 診断の描き直しでは汎用プラグインも読まない（:meth:`_native_module` と同じ理由）
            # 引けば読みに行く名前だけを、読まずにおいた物として残す
            if name in plugin.KNOWN_PROVIDERS or plugin.scan_all():
                scripts_snapshot.note_probe_skipped_dll(name)
            return None
        snapshot = self._snapshot
        known, recorded = snapshot.plugin(name) if snapshot is not None else (False, None)
        try:
            if snapshot is not None and known:
                # 写しにある名前は名前で探さず、記録した場所の DLL だけを読む 探すと、記録に
                # 無い別のプラグインまで初期化する（その副作用は書き出しを断っても戻らない）
                # 写しで「出すプラグインが無かった」名前は、後から置かれても読まない
                if recorded is None or not snapshot.check_plugin(name):
                    return None
                module = plugin.script_module_at(Path(recorded[0]), name, report=self._report)
                if module is None:
                    snapshot.refuse(f"モジュール {name} を出す汎用プラグインを書き出しで読めない")
                    return None
            else:
                # 名前を渡して、その名前を出すプラグインだけを読ませる 全部を読むと、
                # テレビ字幕（中身は .mod2 のファイル）を描くだけで関係の無い
                # プラグインが初期化され、本人の AviUtl2 の置き場へ書く（Issue #135）
                module = plugin.script_module(
                    name,
                    report=self._report,
                    # 写しがあれば、写しを取った時の「全部を読んで探す」の設定で探す
                    all_plugins=snapshot.all_plugins if snapshot is not None else None,
                )
        except Exception as exc:  # pragma: no cover - 読み込みは実物が要る
            # プラグインの読み込みは他人の DLL を走らせる 何が出てくるか
            # 分からないので、ここで止めてスクリプト側は素の道へ進ませる
            self._report.note_missing(f"汎用プラグインを読めない: {exc}")
            return None
        if module is None:
            if snapshot is not None:
                snapshot.keep_plugin(name, None)
            self._record(("plugin", name, None, ""))
            return None
        resolved = module.path.resolve()
        if snapshot is not None:
            if not snapshot.keep_plugin(name, resolved):
                return None
            _, kept = snapshot.plugin(name)
            digest = kept[1] if kept is not None else ""
        else:
            # 読み込み済みの中身の要約を使う 今のファイルの要約を付けると、差し替えた後に別の
            # 描画係が同じ DLL を使った時、前の中身で描いた結果に新しい中身の要約が付く
            digest = native.loaded_digest(resolved) or self._plugin_digests.get(resolved, "")
            if not digest:
                digest = self._plugin_digests[resolved] = file_digest(resolved)
        self._record(("plugin", name, str(resolved), digest))
        cache = ("aux2", resolved, name)
        if cache not in self._modules:
            functions = {
                function: self._native_function(module, function) for function in module.names
            }
            self._modules[cache] = self._lua.table_from(functions)
        return self._modules[cache]

    def _native_module(self, path: Path, name: str) -> Any:
        """DLL のモジュールを読み、Lua から呼べる表にする 読めなければ ``nil``

        写しがあれば、読む前に今のファイルが写しの要約と同じかを見る 違えば読まずに書き出しを
        断る（DLL は写せないので、場所と中身の要約だけを持つ）
        """
        # いま走っている実行の決まりも見る（:meth:`_plugin_module` と同じ理由）
        if not self._allow_dll or _running_forbids_dll():
            self._report.note_missing(
                f'モジュール "{name}" は DLL（{path.name}）で、作品の欄に書いた Lua からは読まない'
            )
            return None
        if not self._native_enabled():
            self._report.note_missing(
                f'モジュール "{name}" は DLL（{path.name}）で、読まない設定になっている'
            )
            return None
        if scripts_snapshot.is_probing():
            # AI へ返す記録を取る診断の描き直しでは DLL を読まない 読んだランタイムは手放せず
            # （下の _PINNED_RUNTIMES）、描き直しは手の空いた物を使い回さないので、診断を読む
            # たびに DLL を持ったランタイムが 1 つずつ溜まり、プロセスが終わるまで返らない
            # 短命の子のプロセスで描き直す道は、作品の読み直しと描き手の用意を診断ごとに払う
            # 割に、欄の Lua 自身は元から DLL を読まない（AI が要るのは欄の Lua の記録）
            # 読まなかった事は呼ぶ側が記録に残し、AI に DLL の部分は走らせていないと分からせる
            scripts_snapshot.note_probe_skipped_dll(name)
            return None
        if self._snapshot is not None:
            if not self._snapshot.check_native(path):
                return None
            # 写しで読んだ DLL の表も、読んだ時の場所と要約を控えに残す 表はランタイムに残り、
            # 後のプレビューが使い回す時に控えから覚え直す（残さないと、その DLL の差し替えに
            # 書き出しの始めで気付けない）
            digest = self._snapshot.module(path, lambda: True).digest
        else:
            digest = ""
        try:
            module = native.load(path)
        except (native.NativeModuleError, OSError, ValueError, ctypes.ArgumentError) as exc:
            # 関数の一覧が壊れている DLL もある 投げ返すとスクリプトごと落ちるので、
            # 読めなかったこととして記録して nil を返す
            self._record(("file", str(path), digest or file_digest(path), True))
            self._record(("unloadable", str(path), True))
            self._report.note_missing(f'モジュール "{name}" を読めない: {exc}')
            # 書き出しで読めなかった DLL は、同じ台本がプレビューでも読めなかった物でなければ書き
            # 出しを断る 値なしのまま描き続けると、代わりの描き方で描ける台本はプレビューと違う
            # 絵を完成品として渡す（Windows は読み込みに写しの照らしの外の共有の条件が要る PR #646
            # の CodeRabbit の講評） 台本を見ないと、別の台本が読めなかっただけで通す
            if self._snapshot is not None and not self._snapshot.unloadable_in_preview(
                self._kind, path
            ):
                self._snapshot.refuse(f"DLL のモジュール {path.name} を書き出しで読めない: {exc}")
            return None
        # 写しで描く時は、読み込んだ中身（読み込む間に留めた実体の要約）も写しと比べる 読む前の
        # 照らし（check_native）から読み込むまでの間に差し替えられると、照らした物と違う DLL で
        # 描く（PR #646 の CodeRabbit の講評） 読み込んだ DLL は放せないので、ここで描くのを断る
        if self._snapshot is not None and not self._snapshot.check_loaded(path):
            return None
        # 同じ台本がプレビューで読めなかった DLL が書き出しで読めた時も断る プレビューは値なしで
        # 描いたので、DLL の値で描くと確かめた絵と違う（PR #646 の 787abf7f への CodeRabbit の指摘）
        if self._snapshot is not None and self._snapshot.unloadable_in_preview(self._kind, path):
            self._snapshot.refuse(
                f"DLL のモジュール {path.name} をプレビューで読めなかったのに書き出しで読めた"
            )
            return None
        # プレビューは読み込み済みの中身の要約を記録する 今のファイルの要約を付けると、差し替えた
        # 後に別の描画係が同じ DLL を使った時、前の中身で描いた結果に新しい中身の要約が付く
        if not digest:
            digest = native.loaded_digest(path) or file_digest(path)
        self._record(("file", str(path), digest, True))
        self._record(("unloadable", str(path), False))
        functions = {function: self._native_function(module, function) for function in module.names}
        # DLL のモジュールを読んだランタイムは、プロセスが終わるまで手放さない
        # 手放すと Lua の片付けの中で落ちる（アクセス違反 描画係を閉じた後のごみ集めで
        # 起きた #277 棚の見本で AviUtl2 のエイリアスを続けて描いたとき） DLL の側が
        # 片付けの順を前提にしているらしく、Python の側では順を決められない
        # 持ち続けるのは DLL を読んだランタイムだけ（描画係 1 つに 1 つ）
        if self not in _PINNED_RUNTIMES:
            _PINNED_RUNTIMES.append(self)
            # 一覧に入れるだけでは、プロセスの終わりの片付けで一覧ごと手放されて落ちる
            # 参照を 1 つ余分に持たせ、終わりの片付けでも壊させない（OS が後で全部返す）
            ctypes.pythonapi.Py_IncRef(ctypes.py_object(self))
        return self._lua.table_from(functions)

    def _native_function(self, module: native.NativeModule, name: str) -> Any:
        """DLL の関数 1 つを、Lua から呼べる形にする"""

        def call(*args: Any) -> Any:
            # 呼ぶたびに設定を見る スクリプトが関数の表を大域変数へ取っておくと、
            # 設定を切ったあとも同じ表から DLL を呼べてしまう
            if not self._native_enabled():
                raise LuaError(f"{module.path.name} の {name}: DLL のモジュールを読まない設定")
            # 作ったランタイムではなく、いま走っているランタイムの決まりで見る 配布スクリプトが
            # 関数を ``obj.setoption`` へ置くと、作品の欄の Lua（DLL を読まないランタイム）が
            # ``obj.getoption`` で受け取って呼べる 呼ぶ側を見ないと、読まない決まりを回って届く
            if not _running_allows_dll():
                raise LuaError(
                    f"{module.path.name} の {name}: 作品の欄に書いた Lua からは DLL を呼ばない"
                )
            converted = [self._from_lua(value) for value in args]
            try:
                results = module.call(name, converted)
            except native.NativeModuleError as exc:
                # Lua のエラーにする スクリプトの失敗として記録され、
                # そのオブジェクトだけ素通しで出る（フレーム全体は落とさない）
                raise LuaError(str(exc)) from exc
            values = tuple(self._to_lua(value) for value in results)
            if not values:
                return None
            return values[0] if len(values) == 1 else values

        return call

    def _from_lua(self, value: Any, depth: int = 0) -> Any:
        """Lua の値を、DLL へ渡せる形へ写す 表は辞書にする（配列は 1 から）

        深さに上限を掛ける 自分自身を指す表を渡されると、写しきれずに固まる
        """
        if self._lua_type(value) != "table":
            return value
        if depth >= NATIVE_TABLE_DEPTH:
            # 黙って空の表にすると、DLL は切れた引数を正しい値として読む
            # 呼ぶのをやめて、スクリプトの失敗として記録する
            raise LuaError(
                f"DLL へ渡す表が深すぎる（{NATIVE_TABLE_DEPTH} 段まで）"
                " 自分自身を指す表かもしれない"
            )
        return {key: self._from_lua(item, depth + 1) for key, item in value.items()}

    def _to_lua(self, value: Any) -> Any:
        """DLL の戻り値を Lua の値にする 配列は 1 から数える表"""
        if isinstance(value, list | dict):
            return self._lua.table_from(value)
        return value

    def _find_module(
        self, name: str, *, suffixes: tuple[str, ...] = MODULE_SUFFIXES
    ) -> Path | None:
        """モジュールのファイルを探す

        AviUtl2 の配布物では ``.mod2``、素の Lua では ``.lua`` が使われる
        スクリプト自身のフォルダを先に見るのは、同じ名前のモジュールが別の
        配布物にもありうるため
        """
        separators = ("..", ":", chr(92), "/")
        if not name or any(part in name for part in separators):
            return None

        folders = [self._folder] if self._folder is not None else []
        folders.extend(self._roots)
        for folder in folders:
            if folder is None:
                continue
            # ``require`` は ``.lua`` を先に見る 同じ名前で ``.mod2``（DLL）と
            # ``.lua`` の両方が置かれている配布物があり、``require`` が読むのは後者
            for suffix in suffixes:
                candidate = folder / f"{name}{suffix}"
                if candidate.exists():
                    return candidate
            # 1 段下も見る 配布物はフォルダごと置かれることが多い
            for suffix in suffixes:
                found = next(folder.glob(f"*/{name}{suffix}"), None)
                if found is not None:
                    return found
        # 浅い所に無ければ、置き場の深い所まで探す テキスト欄の Lua はスクリプト自身の
        # フォルダを持たず、PSDToolKit を配布のまま置く（src/lua の下）と require("PSDToolKit")
        # が見つからずに字幕表示が subobj を作れない 浅い所を先に見終えてから探すので、
        # 同じ名前が浅い所にあればそちらを読む（今まで読んでいた物を変えない）
        for root in self._roots:
            index = self._deep_index(root)
            for suffix in suffixes:
                found = index.get((name.casefold(), suffix.casefold()))
                if found is not None:
                    return found
        return None

    def _deep_index(self, root: Path) -> dict[tuple[str, str], Path]:
        """置き場の 2 段より下にあるモジュールの索引 置き場ごとに 1 度だけ歩いて作る

        名前ごとに置き場を歩くと、毎回違う無い名前を require するスクリプトが、Lua の命令数の
        上限の外で置き場全体の走査を繰り返し、描画を止められる 名前と拡張子は大文字小文字を
        区別しない（Windows のファイル名と同じ） 同じ名前が何か所にもあれば浅い物を取る
        """
        index = self._deep.get(root)
        if index is not None:
            return index
        index = {}
        # C の DLL も索引に入れる 引くときは呼ぶ側が頼んだ拡張子だけを見るので、require が
        # DLL を読むことにはならない 入れないと、深い所に置いた 32 ビットの DLL が
        # 「見つかりません」と記録される（:meth:`_unloadable`）
        suffixes = {suffix.casefold() for suffix in (*MODULE_SUFFIXES, C_MODULE_SUFFIX)}
        for path in sorted(root.glob("*/*/**/*"), key=_shallow_first):
            if path.suffix.casefold() in suffixes and path.is_file():
                index.setdefault((path.stem.casefold(), path.suffix.casefold()), path)
        self._deep[root] = index
        return index

    def _compile(self, source: str, script: str) -> Any:
        try:
            return self._lua.eval(f"function() {_strip_bom(source)} end")
        except Exception as exc:
            raise LuaError(f"{script or 'スクリプト'} を読めません: {exc}") from exc

    def _call_guarded(self, function: Any) -> Any:
        """命令数に上限を掛けて呼ぶ

        無限ループを書いたスクリプトは実在する 掛けておかないと、編集画面が
        戻ってこなくなる
        """
        try:
            message, timed_out, value = self._guard(function, self._instruction_limit)
        except Exception as exc:
            raise LuaError(str(exc)) from exc
        if message is not None:
            raise LuaError("実行が長すぎます" if timed_out else str(message))
        return value


#: ``--dialog`` の ``local`` の欄の値を本文へ渡す表の大域変数名 配布物と名前がぶつからない綴り
_DIALOG_LOCALS = "__sashimono_dialog_locals"

#: Lua の変数名として書ける綴り ほかの物を宣言へ書くと、本文ごと読めなくなる
_LUA_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _is_local(name: str) -> bool:
    """``--dialog`` の欄の名前が ``local 名前`` の形か"""
    return name.startswith("local ")


def _shallow_first(path: Path) -> tuple[int, str]:
    """深く探して見つけた物の並べ方 浅い物から、同じ深さなら名前の順 探すたびに変わらない"""
    return (len(path.parts), str(path))


def _is_native(path: Path) -> bool:
    """中身が実行ファイルか、コンパイル済みの Lua か

    AviUtl2 の ``.mod2`` は Windows の DLL であることがある テキストとして
    読むと文字化けした塊を Lua に食わせることになり、意味の分からない
    構文エラーが出る 先に見分ける
    """
    try:
        head = path.open("rb").read(4)
    except OSError:
        return False
    return head[:2] == b"MZ" or head[:4] == b"" + bytes([0x1B]) + b"Lua"


def _machine(path: Path) -> int | None:
    """DLL の PE の見出しに書かれた CPU の種類 読めなければ ``None``

    読み込まずに見出しだけを読む 32 ビットの DLL を 64 ビットの中へ読もうとすると
    ``OSError`` で落ちるだけで、なぜ読めないのかが記録に残らない
    """
    try:
        with path.open("rb") as file:
            head = file.read(64)
            if len(head) < 64 or head[:2] != b"MZ":
                return None
            file.seek(int.from_bytes(head[60:64], "little"))
            signature = file.read(6)
    except OSError:
        return None
    if len(signature) < 6 or signature[:4] != b"PE\0\0":
        return None
    return int.from_bytes(signature[4:6], "little")


def _shift(value: Any, amount: Any) -> int:
    """``SHIFT()`` 正で左、負で右へ算術シフト"""
    number = int(value)
    count = int(amount)
    return number << count if count >= 0 else number >> -count


def _strip_bom(source: str) -> str:
    return source.lstrip("﻿")


def blank_image(width: int, height: int) -> np.ndarray:
    """透明な画像 スクリプトが自分で中身を作る場合の出発点"""
    return np.zeros((max(1, height), max(1, width), 4), dtype=np.uint8)
