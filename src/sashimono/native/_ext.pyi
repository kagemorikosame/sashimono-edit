# 拡張モジュール sashimono.native._ext（native/src/lib.rs）の型の写し
# mypy は拡張の中を読めないので、ここに書いた形で呼ぶ側を確かめる Rust の側で関数を足したり
# 引数を変えたりしたら、ここも直す（名前と引数の名前は tests/test_native_build.py が照らす）

from collections.abc import Buffer

def limiter_reduction(wanted: Buffer, out: Buffer, decay: float) -> None: ...
def limiter_limit(
    samples: Buffer, out: Buffer, ceiling: float, decay: float, keep: int
) -> bool: ...
