#!/usr/bin/env bash
# Linux の試験版（tar.gz #688）を、まっさらな Ubuntu で展開して確かめる
#
#   tools/check_clean_linux.sh <tar.gz> <イメージ 例 ubuntu:22.04> <結果のフォルダ>
#
# CI（.github/workflows/package.yml の clean-linux）が GitHub の Ubuntu の上で走らせる
# 画面（Xvfb・weston）と窓を操作する道具は外の機械で動かし、中（コンテナ）へは画面の口だけを
# 渡す 中に Xvfb を入れると、一緒に入る OpenGL や X の部品で、説明書きに書き忘れた部品が埋まる
#
# 中へ入れるのは、tar.gz の README.txt の「sudo apt install …」に書いてある物だけ
# Python・uv・FFmpeg は入れない 説明書きのとおりに入れた人の機械で動くかを見る
#
# 確かめること
#   1. 普通の利用者（root でない）が日本語と空白を含むフォルダへ展開し、--self-check が全部通る
#      （GL で描く・FFmpeg で書き出す・別のプロセスで書き出す を含む） X11 と Wayland の両方
#   2. 端末用の Sashimono-cli で作品を作り、素材を読み、文字を置いて割り、保存する 上書きは断る
#   3. 窓でその作品を開き、Ctrl+E から動画へ書き出す 書けた動画を CLI で読み直して長さを見る
#   4. 閉じて終了コード 0 で終わる
#   5. 3 と 4 を Wayland の画面（X11 の窓の中の weston）でも行う
#
# 実機の GPU とデスクトップ（GNOME・KDE）では確かめていない 描くのは CPU の llvmpipe
set -euo pipefail

#: 中で使う場所 日本語のユーザー名や空白を含むフォルダに置いた人と同じにする
HOME_IN="/home/利用者 テスト"

inside() {
  local step="$1"
  cd "$HOME_IN/Sashimono"
  case "$step" in
    self-check)
      ./Sashimono --self-check
      ;;
    cli)
      local work="$HOME_IN/作品"
      mkdir -p "$work"
      cp /check/素材.png /check/音.wav "$work/"
      ./Sashimono-cli new "$work/0.sme" --width 640 --height 360 --fps 30
      ./Sashimono-cli import "$work/0.sme" "$work/素材.png" "$work/音.wav" -o "$work/1.sme"
      ./Sashimono-cli run "$work/1.sme" add_text \
        --args '{"text": "確かめる", "at_frame": 0, "duration": 60}' -o "$work/2.sme"
      ./Sashimono-cli run "$work/2.sme" list_clips > /tmp/clips.json
      # 中に jq は無い 文字のクリップ（source が text）の clip_id を、その手前の行から取る
      local clip
      clip=$(awk -F'"' '/"clip_id":/ { id = $4 } /"source": "text"/ { print id; exit }' /tmp/clips.json)
      [ -n "$clip" ] || { cat /tmp/clips.json; echo "置いた文字のクリップが無い"; exit 1; }
      ./Sashimono-cli run "$work/2.sme" split_clip \
        --args "{\"clip_id\": \"$clip\", \"frame\": 30}" -o "$work/確かめ.sme"
      ./Sashimono-cli info "$work/確かめ.sme"
      # 前からある作品へは黙って書かない（3 で断る）
      local code=0
      ./Sashimono-cli new "$work/0.sme" > /dev/null || code=$?
      [ "$code" -eq 3 ] || { echo "上書きを断らない（終了コード $code）"; exit 1; }
      ;;
    window)
      exec ./Sashimono "$HOME_IN/作品/確かめ.sme"
      ;;
    exported)
      local movie
      movie=$(find "$HOME_IN" -name '*.mp4' -size +1k | head -1)
      [ -n "$movie" ] || { echo "書き出した動画が無い"; exit 1; }
      # X11 と Wayland で 2 度読み直す 前の作品が残っていると、CLI は上書きを断る
      rm -f "$HOME_IN"/読み直し*.sme
      ./Sashimono-cli new "$HOME_IN/読み直し.sme"
      ./Sashimono-cli import "$HOME_IN/読み直し.sme" "$movie" -o "$HOME_IN/読み直し-2.sme"
      ./Sashimono-cli info "$HOME_IN/読み直し-2.sme" | tee /tmp/info.json
      # 中身の無い動画を「書けた」と数えない
      grep -q '"media_count": 1' /tmp/info.json
      grep -q '"duration_frames": [1-9]' /tmp/info.json
      ;;
    *)
      echo "知らない段: $step"
      exit 2
      ;;
  esac
}

if [ "${1:-}" = "--inside" ]; then
  inside "$2"
  exit
fi

[ $# -eq 3 ] || { echo "使い方: $0 <tar.gz> <イメージ> <結果のフォルダ>"; exit 2; }
archive=$(readlink -f "$1")
image="$2"
mkdir -p "$3"
report=$(readlink -f "$3")
here=$(readlink -f "$0")
name="sashimono-clean-$$"
share=$(mktemp -d)
children=()
failures=0

cleanup() {
  docker rm -f "$name" > /dev/null 2>&1 || true
  local child
  for child in "${children[@]}"; do kill "$child" 2> /dev/null || true; done
}
trap cleanup EXIT

say() {
  echo "$1"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then echo "- $1" >> "$GITHUB_STEP_SUMMARY"; fi
}

fail() {
  echo "::error::$image: $1"
  say "[NG] $image: $1"
  failures=$((failures + 1))
}

wait_for() {
  # 秒数で決め打ちに待たず、起きるまで見る 1 つ目は上限の秒
  local limit="$1" waited=0
  shift
  until "$@" > /dev/null 2>&1; do
    waited=$((waited + 1))
    [ "$waited" -lt "$limit" ] || return 1
    sleep 1
  done
}

# 読むだけの素材 外の ImageMagick と printf で作る（中には作る道具が無い）
convert -size 640x360 gradient:navy-orange "$share/素材.png"
{
  printf 'RIFF\xa4\x77\x01\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00'
  printf '\x80\xbb\x00\x00\x00\x77\x01\x00\x02\x00\x10\x00data\x80\x77\x01\x00'
  head -c 96128 /dev/zero
} > "$share/音.wav"
chmod -R a+rX "$share"

export DISPLAY=:97
Xvfb "$DISPLAY" -screen 0 1600x900x24 -nolisten tcp -ac > "$report/xvfb.log" 2>&1 &
children+=($!)
wait_for 30 xdpyinfo || { fail "Xvfb が起きない"; exit 1; }
# 窓に入力の向き先を与える係 無いと Ctrl+E がどの窓にも届かない
openbox > "$report/openbox.log" 2>&1 &
children+=($!)

runtime=$(mktemp -d)
chmod 700 "$runtime"
# weston は別の X11 の画面に窓として出す 画面を持たない動かし方（headless）では、キーを送れず
# 写真も撮れない
WESTON_DISPLAY=:98
Xvfb "$WESTON_DISPLAY" -screen 0 1600x900x24 -nolisten tcp -ac > "$report/xvfb-weston.log" 2>&1 &
children+=($!)
wait_for 30 xdpyinfo -display "$WESTON_DISPLAY" || { fail "weston のための Xvfb が起きない"; exit 1; }
# 窓の管理が居ないと、weston の窓へキーの行き先（フォーカス）を移せない
DISPLAY="$WESTON_DISPLAY" openbox > "$report/openbox-weston.log" 2>&1 &
children+=($!)
DISPLAY="$WESTON_DISPLAY" XDG_RUNTIME_DIR="$runtime" weston --backend=x11 --renderer=pixman \
  --socket=wayland-check --width=1500 --height=840 --idle-time=0 > "$report/weston.log" 2>&1 &
children+=($!)
wait_for 30 test -S "$runtime/wayland-check" || { fail "weston が起きない"; exit 1; }
chmod 711 "$runtime"
chmod 777 "$runtime/wayland-check"

# --ipc=host は、外の画面と中の窓で絵を受け渡すため 分けると Qt が共有メモリに失敗する
docker run -d --name "$name" --ipc=host \
  -v /tmp/.X11-unix:/tmp/.X11-unix -v "$runtime:/wayland" -v "$share:/check:ro" \
  -v "$here:/check.sh:ro" -v "$archive:/package.tar.gz:ro" \
  "$image" sleep infinity > /dev/null

docker exec -i "$name" bash -euo pipefail -s "$HOME_IN" > "$report/install.log" 2>&1 <<'SETUP' || {
home="$1"
useradd -M -d "$home" tester
mkdir -p "$home"
tar -xzf /package.tar.gz -C "$home" --no-same-owner
chown -R tester "$home"
mkdir -p /run/tester && chown tester /run/tester && chmod 700 /run/tester
# 説明書きの「sudo apt install …」の行（行末の \ で続く）から、入れる物の名前だけを取る
packages=$(sed -n '/sudo apt install/,/[^\\]$/p' "$home/Sashimono/README.txt" \
  | tr -d '\\\n' | sed 's/.*sudo apt install//')
[ -n "$packages" ]
echo "入れる物: $packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# shellcheck disable=SC2086
apt-get install -y --no-install-recommends $packages
if command -v python3 ffmpeg; then echo "Python か FFmpeg が入った"; exit 1; fi
SETUP
  tail -20 "$report/install.log"
  fail "説明書きの部品を入れられない（install.log）"
  exit 1
}

# 環境変数は画面の口と家だけにする 外の PATH や言語を渡すと、利用者の機械と違ってしまう
# 机の名前は Ubuntu の標準の GNOME にする 終了の Ctrl+Q も、Qt が机の名前を見て割り当てる
run_inside() {
  local platform="$1" step="$2"
  docker exec -u tester -e "HOME=$HOME_IN" -e LANG=ja_JP.UTF-8 -e XDG_RUNTIME_DIR=/run/tester \
    -e "QT_QPA_PLATFORM=$platform" -e "DISPLAY=$DISPLAY" \
    -e WAYLAND_DISPLAY=/wayland/wayland-check \
    -e XDG_CURRENT_DESKTOP=GNOME \
    "$name" bash /check.sh --inside "$step"
}

for platform in xcb wayland; do
  log="$report/self-check-$platform.log"
  if run_inside "$platform" self-check > "$log" 2>&1 && grep -q '^すべて動いた$' "$log"; then
    say "[ok] $image: 自己診断（$platform）"
  else
    fail "自己診断が落ちた（$platform）"
  fi
  cat "$log"
  # 項目が消えても「すべて動いた」になる 描く・書き出すの項目があることを名前で見る
  for item in 'GL で描く' '書き出す（FFmpeg）' '別のプロセスで書き出す' 'Rust の部品' '自動更新'; do
    grep -qF "[ok] $item" "$log" || fail "自己診断に「$item」の ok が無い（$platform）"
  done
done

if run_inside xcb cli > "$report/cli.log" 2>&1; then
  say "[ok] $image: CLI で作品を作り、素材を読み、編集して保存した"
else
  fail "CLI の編集が落ちた"
  tail -40 "$report/cli.log"
fi

# キーの行き先を本体の窓へ移す 押すのは、押しても何も起きないオブジェクト設定の空いた所
# weston では、1 度目は weston の窓が前に来るだけで、中の窓まで届かないことがある
focus_window() {
  local x
  for x in 1290 1300; do
    DISPLAY="$1" xdotool mousemove "$x" 300
    sleep 1
    DISPLAY="$1" xdotool click 1
    sleep 1
  done
}

# 窓で作品を開き、Ctrl+E から書き出し、読み直して、閉じる $2 は窓の出る X11 の画面
check_window() {
  local platform="$1" screen="$2" code=0 app
  local movies="find '$HOME_IN' -name '*.mp4'"
  # 前の画面で書いた動画を、今回の物と取り違えない
  docker exec "$name" sh -c "$movies -delete"
  run_inside "$platform" window > "$report/window-$platform.log" 2>&1 &
  app=$!
  if [ "$platform" = xcb ]; then
    if ! wait_for 90 xdotool search --onlyvisible --name '確かめ.*Sashimono'; then
      DISPLAY="$screen" import -window root "$report/window-$platform-failed.png" || true
      fail "窓が出ない（$platform）"
      return
    fi
    xdotool search --onlyvisible --name '確かめ.*Sashimono' windowactivate --sync || true
  fi
  # Wayland の窓は外から名前で探せないので、起動に足りる時間を待つ
  sleep 20
  DISPLAY="$screen" import -window root "$report/window-$platform.png" || true
  focus_window "$screen"
  DISPLAY="$screen" xdotool key --clearmodifiers ctrl+e
  sleep 6
  DISPLAY="$screen" import -window root "$report/export-$platform.png" || true
  # 開いた時は「形式」の欄が選ばれていて、GNOME の Enter はその一覧を開く 1 つ前へ戻ると
  # 並びの最後の「書き出し」に着く
  DISPLAY="$screen" xdotool key shift+Tab
  sleep 1
  DISPLAY="$screen" xdotool key Return
  # 動画の名前は、書き終えてから付く
  if wait_for 120 docker exec "$name" sh -c "$movies | grep -q ."; then
    sleep 4
    DISPLAY="$screen" import -window root "$report/exported-$platform.png" || true
    if run_inside xcb exported > "$report/exported-$platform.log" 2>&1; then
      say "[ok] $image: 窓で作品を開き、書き出した動画を読み直した（$platform）"
    else
      fail "書き出した動画を読み直せない（$platform）"
      cat "$report/exported-$platform.log"
    fi
    # 「書き出しました」の知らせを閉じる
    DISPLAY="$screen" xdotool key Return
    sleep 2
  else
    fail "窓からの書き出しが終わらない（$platform）"
  fi
  # weston は、知らせを閉じた後に本体の窓へキーの行き先を戻さない
  focus_window "$screen"
  DISPLAY="$screen" xdotool key --clearmodifiers ctrl+q
  if wait_for 30 sh -c "! kill -0 $app"; then
    wait "$app" || code=$?
    if [ "$code" -eq 0 ]; then
      say "[ok] $image: 閉じて終了コード 0 で終わった（$platform）"
    else
      fail "閉じた後の終了コードが $code（$platform）"
    fi
  else
    DISPLAY="$screen" import -window root "$report/close-$platform-failed.png" || true
    fail "閉じても終わらない（$platform）"
    # 残った窓が次の確かめの邪魔をしないよう、中のプロセスを全部止める
    docker restart -t 0 "$name" > /dev/null
  fi
  cat "$report/window-$platform.log"
}

check_window xcb "$DISPLAY"
check_window wayland "$WESTON_DISPLAY"

[ "$failures" -eq 0 ]
