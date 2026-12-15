"""このプロセスのメモリの使い方を測る（#454 #455 測り方は #612 で Rust の部品へ移した）

止まりの記録（:mod:`sashimono.stall_watch`）と、メモリの内訳の測り（``tools/bench_memory.py``）が
使う 外の部品（psutil）は足さない 配る zip が大きくなり、読むのは 2 つの数だけで済む

OS ごとの呼び方は Rust の側（``native/src/memory.rs``）にまとめ、3 つの OS で同じ意味の値を出す

- 載っている分（:attr:`MemoryUsage.resident_mb`） 今この時点で物理メモリに載っている分
  Windows は作業セット Linux は ``VmRSS`` macOS は ``resident_size``
  見張りのソフトや OS の都合で上下する
- 自分だけの分（:attr:`MemoryUsage.private_mb`） ほかのプロセスと分け合わず、このプロセスだけが
  確保した分 物理に載っているか退避されているかを問わない 増え続けているかを見るのはこちら
  Windows はコミット（Private Bytes） Linux は ``RssAnon`` と ``VmSwap`` の和 macOS は
  ``phys_footprint``（アクティビティモニタの「メモリ」と同じ） Windows だけは確保して 1 度も
  触っていない頁まで数えるので、同じ使い方でもほかの OS より大きく出る

前は Windows 以外で起動からの山（``ru_maxrss``）を出していた 山は減らないので、ごみ集めの後に
減ったかを読めず、自分だけの分は空のままだった Windows でタスクマネージャーの「メモリ」
（専用の作業セット）を出さないのは、作業セットが OS の都合で上下するため
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["MemoryUsage", "process_memory"]

_MB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class MemoryUsage:
    """ある時点のメモリ（MB）"""

    #: 今この時点で物理メモリに載っている分
    resident_mb: float
    #: このプロセスだけが確保した分（退避された分も入る）
    private_mb: float


def process_memory() -> MemoryUsage | None:
    """今のメモリ 測れない環境では ``None``（診断のための値なので、測れなくても止めない）

    Rust の部品が無いときも ``None`` にする 止まりの記録は画面の係の見張りから呼ばれ、
    ここで例外を投げると記録そのものが止まる 部品の積み忘れは自己診断（Rust の部品）が落とす
    """
    from sashimono import native

    try:
        measured = native.memory_usage()
    except ImportError:
        # 無いとき（ExtensionMissingError）だけでなく、ファイルはあるが壊れて読めないときの
        # ImportError も捕まえる 捕まえないと止まりの記録の見張りの糸が落ち、以後の止まりが残らない
        return None
    if measured is None:
        return None
    resident, private = measured
    return MemoryUsage(resident_mb=resident / _MB, private_mb=private / _MB)
