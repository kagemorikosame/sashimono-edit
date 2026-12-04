r"""リポジトリの入口（見に来た人・参照元・ダウンロード）を手元に積み、週ごとの増え方を出す（#576）

    .venv\Scripts\python.exe tools\entrance_history.py record          （今の値を取って足す）
    .venv\Scripts\python.exe tools\entrance_history.py weekly          （週ごとの表を出す）
    .venv\Scripts\python.exe tools\entrance_history.py weekly --weeks 8

GitHub の traffic（見た回数・clone・参照元・人気のページ）は持ち主にしか見えず、14 日で消える
入口を直す前の値を取っておかないと、後で効き目を比べられない 手で週 1 回、入口の改善を 1 つ
終えるたびに 1 回打つ（定期実行にすると、持ち主の権限の鍵を置く所が要る）

取る物は gh api で読む次の 5 つ 読むだけで何も書き換えない

- ``traffic/views`` と ``traffic/clones`` 日ごとの回数と人数 日付で積み、14 日より前も残す
- ``traffic/popular/referrers`` と ``traffic/popular/paths`` 14 日分のまとめ 取った日ごとに残す
- ``releases`` 版ごとの配る zip のダウンロード数（数は積み上がる値なので、取った日ごとに残す）
  自動更新が落とす分も入るので、新しく来た人の数そのものではない 増え方を比べるのに使う

記録は本人の退避の置き場（``userdirs.state_root()`` の下の ``entrance-history``
環境変数 ``SASHIMONO_ENTRANCE_HISTORY`` で変えられる）の ``history.json`` 1 つ 参照元には
他のサイトの名前が入るので、リポジトリには入れない 消えると 14 日より前の値は取り直せない

同じ日に 2 回取っても重ねない 日ごとの回数は日付で 1 つにまとめ（大きい方を残す）、取った日の
まとめは同じ日の物を置き換える
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sashimono.core import userdirs  # noqa: E402
from sashimono.core.io.atomic import write_atomic  # noqa: E402
from sashimono.links import REPOSITORY_URL  # noqa: E402

#: 記録の形 中身の意味を変えたら数を上げる
SCHEMA = "sashimono-entrance-history/1"
ENV_HISTORY = "SASHIMONO_ENTRANCE_HISTORY"
#: 退避の置き場の中のフォルダの名前 作り直せない物なので、消してよいキャッシュの下に置かない
HISTORY_FOLDER = "entrance-history"
HISTORY_NAME = "history.json"
#: 配る zip の名前 SBOM・目録・ソースのダウンロードは、入口から来た人の数と関わらないので数えない
ZIP_NAME = re.compile(r"^SashimonoEdit-.+-windows-x64\.zip$")
#: 日ごとに返る traffic（API の道 → 記録の欄の頭）
DAILY = {"traffic/views": "views", "traffic/clones": "clones"}
#: 週の表に出す参照元の数
TOP_REFERRERS = 3
DEFAULT_WEEKS = 12

#: 権限の無い鍵で traffic を読んだときの案内 GitHub は「push の権限が要る」としか返さず、
#: どの鍵を直せばよいかが分からない
NO_ACCESS = (
    "traffic はリポジトリに push できる人の鍵でしか読めない（GitHub の決まり） 今の gh の鍵では"
    "読めなかった gh auth status で使っている鍵を確かめ、classic の鍵なら repo、fine-grained の"
    "鍵ならこのリポジトリの Administration（読み取り）を付けて gh auth login し直す"
    " 記録は書いていない"
)

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class HistoryError(Exception):
    """取れない・記録が読めない 記録は書かずに止まる"""


def run_command(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    # 引数は固定の道と決まった名前だけ shell は通さない
    return subprocess.run(
        list(arguments), capture_output=True, text=True, encoding="utf-8", check=False
    )


def default_history() -> Path:
    """記録の置き場 置き場の名前は userdirs から取る（各所で組み立てると改名で食い違う）"""
    configured = os.environ.get(ENV_HISTORY)
    if configured:
        return Path(configured)
    return userdirs.state_root() / HISTORY_FOLDER


def repository_name() -> str:
    """``owner/name`` 案内する URL を 1 か所に集めた ``links`` から作る"""
    return REPOSITORY_URL.removeprefix("https://github.com/")


def _api_text(run: Runner, path: str, *extra: str) -> str:
    result = run(["gh", "api", *extra, path])
    if result.returncode == 0:
        return result.stdout
    detail = (result.stderr or result.stdout).strip()
    if "HTTP 404" in detail:
        # 公開のリポジトリで 404 なのは名前の違い 鍵の権限を探し回らせない
        raise HistoryError(
            f"リポジトリ {path.split('/')[1]}/{path.split('/')[2]} が見つからない"
            "（名前の打ち間違いか、src/sashimono/links.py の REPOSITORY_URL が移る前の名前のまま"
            " 非公開なら鍵に読む権限が要る） 記録は書いていない"
            f"\n  {path}: {detail}"
        )
    if "HTTP 403" in detail or "push access" in detail:
        # 公開のリポジトリでも、traffic は権限が無いと 403 を返す 鍵の権限が足りない
        raise HistoryError(f"{NO_ACCESS}\n  {path}: {detail}")
    if "gh auth login" in detail:
        raise HistoryError(
            f"gh にログインしていない（gh auth login） 記録は書いていない\n  {detail}"
        )
    raise HistoryError(f"gh api {path} に失敗した 記録は書いていない\n  {detail}")


def _api(run: Runner, path: str) -> Any:
    text = _api_text(run, path)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise HistoryError(f"gh api {path} の返りを読めない: {exc}") from exc


def _pages(text: str) -> list[Any]:
    """``--paginate`` の返り ページごとの配列がつながって並ぶので、1 つずつ読んでつなぐ"""
    decoder = json.JSONDecoder()
    items: list[Any] = []
    position = 0
    text = text.strip()
    while position < len(text):
        page, position = decoder.raw_decode(text, position)
        if not isinstance(page, list):
            raise ValueError("配列でないページがある")
        items.extend(page)
        while position < len(text) and text[position].isspace():
            position += 1
    return items


def _count(item: Any) -> dict[str, int]:
    return {"count": int(item.get("count", 0)), "uniques": int(item.get("uniques", 0))}


def fetch(run: Runner, repository: str, taken: datetime.datetime) -> dict[str, Any]:
    """今の値を全部取る 1 つでも取れなければ止まる（半端な日を記録に混ぜない）"""
    base = f"repos/{repository}"
    daily: dict[str, dict[str, int]] = {}
    totals: dict[str, dict[str, int]] = {}
    for path, key in DAILY.items():
        data = _api(run, f"{base}/{path}")
        totals[key] = _count(data)
        for item in data.get(key, []):
            day = str(item["timestamp"])[:10]
            counted = _count(item)
            entry = daily.setdefault(day, {})
            entry[key] = counted["count"]
            entry[f"{key}_uniques"] = counted["uniques"]
    referrers = [
        {"referrer": str(item["referrer"]), **_count(item)}
        for item in _api(run, f"{base}/traffic/popular/referrers")
    ]
    paths = [
        {"path": str(item["path"]), "title": str(item.get("title", "")), **_count(item)}
        for item in _api(run, f"{base}/traffic/popular/paths")
    ]
    text = _api_text(run, f"{base}/releases?per_page=100", "--paginate")
    try:
        releases = _pages(text)
    except ValueError as exc:
        raise HistoryError(f"releases の返りを読めない: {exc}") from exc
    downloads: dict[str, dict[str, int]] = {}
    for release in releases:
        # 下書きは持ち主にしか見えず、数は 0 のまま 載せると版の列が公開前から増える
        if release.get("draft"):
            continue
        zips = {
            str(asset["name"]): int(asset.get("download_count", 0))
            for asset in release.get("assets", [])
            if ZIP_NAME.match(str(asset.get("name", "")))
        }
        if zips:
            downloads[str(release["tag_name"])] = zips
    snapshot = {
        # 秒で切らない 同じ秒に始まった 2 つの record の前後が分からなくなり、同じ日のまとめを
        # 先に取った方で置き換える 前の秒までの記録も fromisoformat でそのまま読める
        "taken_at": taken.isoformat(timespec="microseconds"),
        "views_14d": totals["views"],
        "clones_14d": totals["clones"],
        "referrers": referrers,
        "paths": paths,
        "downloads": downloads,
    }
    return {"daily": daily, "snapshot": snapshot}


def empty_history(repository: str) -> dict[str, Any]:
    return {"schema": SCHEMA, "repository": repository, "daily": {}, "snapshots": {}}


def read_history(path: Path, repository: str) -> dict[str, Any]:
    """記録を読む 無ければ空 読めない・別の形なら止まる

    読めないまま空として書き直すと、取り直せない 14 日より前の値を消してしまう
    """
    if not path.exists():
        return empty_history(repository)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HistoryError(f"記録を読めない（書き直さずに止めた）: {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        found = data.get("schema") if isinstance(data, dict) else type(data).__name__
        raise HistoryError(f"記録の形が {found} で {SCHEMA} でない（書き直さずに止めた）: {path}")
    if data.get("repository") != repository:
        raise HistoryError(
            f"記録は {data.get('repository')} の物で {repository} の物でない: {path}"
        )
    data.setdefault("daily", {})
    data.setdefault("snapshots", {})
    return data


def _taken(snapshot: dict[str, Any]) -> datetime.datetime:
    """まとめを取った時刻 読めなければいちばん古い時刻（新しく取った方を残す側に倒す）"""
    try:
        moment = datetime.datetime.fromisoformat(str(snapshot.get("taken_at", "")))
    except ValueError:
        return datetime.datetime.min.replace(tzinfo=datetime.UTC)
    # 時差の無い時刻は UTC と見る 時差のある時刻と比べると TypeError になる
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.UTC)


def merge(history: dict[str, Any], fetched: dict[str, Any], day: str) -> tuple[int, bool]:
    """取った値を記録へ足す 戻り値は（新しく足した日の数, 同じ日のまとめを置き換えたか）

    日ごとの値は大きい方を残す 今日の値は取るたびに増え、窓の端の日は 14 日の切れ目で
    途中までしか数えられていないことがある どちらも大きい方が正しい
    """
    added = 0
    daily: dict[str, dict[str, int]] = history["daily"]
    for date, values in fetched["daily"].items():
        entry = daily.get(date)
        if entry is None:
            daily[date] = dict(values)
            added += 1
            continue
        for key, value in values.items():
            entry[key] = max(int(entry.get(key, 0)), int(value))
    history["daily"] = dict(sorted(daily.items()))
    snapshots: dict[str, Any] = history["snapshots"]
    held = snapshots.get(day)
    replaced = held is not None
    # 同じ日に先に取った値が後から書かれることがある（取るのは鍵の外） 後で取った方を残す
    # 古い方で置き換えると、ダウンロードの合計が減り、次の週の増えが実際より大きく出る
    if held is not None and _taken(held) > _taken(fetched["snapshot"]):
        replaced = False
    else:
        snapshots[day] = fetched["snapshot"]
    history["snapshots"] = dict(sorted(snapshots.items()))
    return added, replaced


def zip_total(snapshot: dict[str, Any]) -> int:
    return sum(sum(assets.values()) for assets in snapshot.get("downloads", {}).values())


def zip_growth(before: dict[str, Any], after: dict[str, Any]) -> int | None:
    """2 回の取りの間に増えた配る zip のダウンロード数 比べられなければ None

    前にあった zip が消えた・数が減った（消して上げ直すと数は 0 から数え直す）ときは比べない
    合計の差を出すと、消えた zip の数を減りとして数え、ほかの zip の増えまで隠す
    """
    grown = 0
    later: dict[str, dict[str, int]] = after.get("downloads", {})
    for tag, assets in before.get("downloads", {}).items():
        for name, count in assets.items():
            now = later.get(tag, {}).get(name)
            if now is None or now < count:
                return None
            grown += now - count
    for tag, assets in later.items():
        for name, count in assets.items():
            if name not in before.get("downloads", {}).get(tag, {}):
                grown += count
    return grown


def _monday(day: datetime.date) -> datetime.date:
    return day - datetime.timedelta(days=day.weekday())


def weekly_rows(history: dict[str, Any], weeks: int) -> list[dict[str, str]]:
    """週（月曜から日曜）ごとの増え方 新しい週を下にして、終わりの ``weeks`` 週だけ

    ダウンロードは積み上がる値なので、その週の最後に取った値と、前の週までの最後に取った値の
    差を出す 取った日の間の増えは、後で取った日の週に数える（週 1 回取れば、ほぼその週の分）
    """
    daily: dict[str, dict[str, int]] = history.get("daily", {})
    snapshots: dict[str, dict[str, Any]] = history.get("snapshots", {})
    dates = [datetime.date.fromisoformat(day) for day in (*daily, *snapshots)]
    if not dates:
        return []
    first, last = _monday(min(dates)), _monday(max(dates))
    starts: list[datetime.date] = []
    start = first
    while start <= last:
        starts.append(start)
        start += datetime.timedelta(days=7)
    ordered = sorted(snapshots.items())
    rows = []
    for start in starts[-weeks:]:
        end = start + datetime.timedelta(days=6)
        days = [
            values
            for day, values in daily.items()
            if start <= datetime.date.fromisoformat(day) <= end
        ]

        def total(key: str, days: list[dict[str, int]] = days) -> str:
            return str(sum(int(values.get(key, 0)) for values in days)) if days else "—"

        before = [shot for day, shot in ordered if datetime.date.fromisoformat(day) < start]
        within = [shot for day, shot in ordered if start <= datetime.date.fromisoformat(day) <= end]
        grown = "—"
        if before and within:
            growth = zip_growth(before[-1], within[-1])
            # 比べられない週は「—」 消えた zip の分を減りとして出さない
            grown = "—" if growth is None else str(growth)
        # 合計も出す 取り始めの週は増えが出せないが、そこからの起点として後で比べられる
        held = str(zip_total(within[-1])) if within else "—"
        referrers = "—"
        if within:
            top = sorted(within[-1].get("referrers", []), key=lambda r: -int(r.get("count", 0)))
            named = [f"{item['referrer']} {item['count']}" for item in top[:TOP_REFERRERS]]
            referrers = "・".join(named) or "—"
        rows.append(
            {
                "週": f"{start.isoformat()}〜{end.strftime('%m-%d')}",
                "日数": str(len(days)),
                "見た回数": total("views"),
                "見た人（日ごとの和）": total("views_uniques"),
                "clone": total("clones"),
                "clone の人（日ごとの和）": total("clones_uniques"),
                "zip の合計": held,
                "zip の増え": grown,
                "参照元（14 日分）": referrers,
            }
        )
    return rows


def table(rows: list[dict[str, str]]) -> str:
    """Markdown の表 Issue や PR にそのまま貼れる形にする"""
    head = list(rows[0])
    lines = [
        "| " + " | ".join(head) + " |",
        "| " + " | ".join("---" for _ in head) + " |",
    ]
    lines += ["| " + " | ".join(row[key] for key in head) + " |" for row in rows]
    return "\n".join(lines)


#: 書く間だけ持つ鍵のファイル 記録の隣に置く
LOCK_NAME = "history.lock"


@contextmanager
def held(folder: Path) -> Iterator[None]:
    """記録を読み直して書く間だけ、ほかの record を待たせる

    鍵は OS のファイルの鍵で持つ 止まった実行の鍵はプロセスが終わると OS が外すので、
    ファイルの有無で鍵を表す作りと違い、鍵が残って次の週に打てなくなることが無い
    待っても取れなければ（別の record が 10 秒より長く書いている）HistoryError で止める
    """
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / LOCK_NAME).open("a+b") as handle:
        try:
            _lock(handle.fileno())
        except OSError as exc:
            raise HistoryError(
                f"ほかの record が記録を書いている途中で、待っても終わらなかった（{exc}）"
                " 少し待ってから打ち直す"
            ) from exc
        try:
            yield
        finally:
            _unlock(handle.fileno())


def _lock(fileno: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        # 頭の 1 バイトに鍵を掛ける LK_LOCK は取れるまで 1 秒おきに 10 回試し、
        # 取れなければ OSError を投げる
        os.lseek(fileno, 0, os.SEEK_SET)
        msvcrt.locking(fileno, msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        import time

        # Windows の LK_LOCK と同じく 10 秒で諦める 待つ長さに上限が無いと、書いている途中で
        # 固まった record があるときに、後から打った record も黙って固まる
        for _ in range(10):
            try:
                fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(1)
        fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fileno: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fileno, 0, os.SEEK_SET)
        msvcrt.locking(fileno, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fileno, fcntl.LOCK_UN)


def record(
    folder: Path,
    *,
    run: Runner = run_command,
    now: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.UTC),
    repository: str | None = None,
) -> int:
    name = repository or repository_name()
    path = folder / HISTORY_NAME
    try:
        # 先に読む 記録が壊れていれば、取りに行く前に止める
        history = read_history(path, name)
        taken = now()
        fetched = fetch(run, name, taken)
    except HistoryError as exc:
        print(f"[止めた] {exc}")
        return 1
    # traffic の日付は UTC で区切られている 取った日も UTC にそろえ、日をまたいだ所で
    # 同じ日のまとめを 2 つに割らない
    day = taken.astimezone(datetime.UTC).date().isoformat()
    try:
        # 書く直前に鍵を取って読み直し、足して書き終わるまで離さない 取っている間に別の
        # record が書いた日を、読んだ時の記録で上書きして消さない 鍵は取りに行く間（数秒）は
        # 持たず、読み直しから書き終わりまでの短い間だけ持つ
        with held(folder):
            history = read_history(path, name)
            added, replaced = merge(history, fetched, day)
            # 取り直せない 14 日より前の値を持つので、電源が落ちても中身の無いファイルに
            # 置き換わらないよう、ディスクへ書き終えてから置き換える
            write_atomic(
                path, json.dumps(history, ensure_ascii=False, indent=2) + "\n", durable=True
            )
    except HistoryError as exc:
        print(f"[止めた] {exc}")
        return 1
    # 書いた方を出す merge が古い取得を採らなかったとき、取った値を出すと記録と違う数を見せる
    snapshot = history["snapshots"][day]
    note = "（同じ日のまとめを置き換えた）" if replaced else ""
    print(f"{day} の値を足した{note}: 新しい日 {added} 日 記録は {len(history['daily'])} 日分")
    views, clones = snapshot["views_14d"], snapshot["clones_14d"]
    print(
        f"  14 日の見た回数 {views['count']}（{views['uniques']} 人） clone {clones['count']}"
        f" 配る zip のダウンロードの合計 {zip_total(snapshot)}"
    )
    print(f"残した: {path}")
    return 0


def weekly(folder: Path, weeks: int, *, repository: str | None = None) -> int:
    path = folder / HISTORY_NAME
    try:
        history = read_history(path, repository or repository_name())
    except HistoryError as exc:
        print(f"[止めた] {exc}")
        return 1
    rows = weekly_rows(history, weeks)
    if not rows:
        print(f"記録が無い（{path}） 先に record を打つ")
        return 1
    print(table(rows))
    print()
    print(
        "見た人と clone の人は日ごとの人数の和（同じ人が 2 日来れば 2）"
        " zip の増えは自動更新の分も入る"
    )
    return 0


def main(argv: list[str] | None = None, *, run: Runner = run_command) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--history", type=Path, default=None, help="記録の置き場（フォルダ）")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("record", help="今の traffic とダウンロード数を取って記録へ足す")
    showing = commands.add_parser("weekly", help="週ごとの増え方を Markdown の表で出す")
    showing.add_argument("--weeks", type=int, default=DEFAULT_WEEKS, help="出す週の数")
    args = parser.parse_args(argv)
    folder = args.history or default_history()
    if args.command == "record":
        return record(folder, run=run)
    if args.weeks < 1:
        parser.error("--weeks は 1 以上にする")
    return weekly(folder, args.weeks)


if __name__ == "__main__":
    raise SystemExit(main())
