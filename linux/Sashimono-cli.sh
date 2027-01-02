#!/bin/sh
# 画面を出さずに作品を作り編集する（Sashimono --cli の短い書き方）
# リンクから起こされても、隣の Sashimono を探せるように実体を辿る
exec "$(dirname -- "$(readlink -f -- "$0")")/Sashimono" --cli "$@"
