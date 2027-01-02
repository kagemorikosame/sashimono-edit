"""リリースを 1 コマンドで終える道具（tools/release.py）

git と gh は偽物に差し替える 本物の GitHub へは何も書かない 鍵は試験の中で作る使い捨て
確かめるのは、済んだ段を飛ばすこと・落ちたら公開しないこと・人が y と答えなければ
公開しないこと・公開済みや別の commit を指すタグで止まること
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sashimono.update.signing import encrypt_private_key, public_key_text
from tests.fake_python_dll import just_below, minimum_python, python_dll_bytes

ROOT = Path(__file__).resolve().parent.parent

VERSION = "1.2.3"
TAG = f"v{VERSION}"
#: ソースを置く別のリリース（#571 tools/collect_sources.py の release_tag）
SOURCES_TAG = f"sources-{VERSION}"
ZIP = f"SashimonoEdit-{VERSION}-windows-x64.zip"
HEAD = "a" * 40
OLD = "b" * 40
STRANGER = "c" * 40
PASSPHRASE = "試験の合言葉はこれですよね"
INDEXES = ("sources-manifest.json", "sources-SHA256SUMS.txt")
BODIES = {
    "ffmpeg-8.1.2.tar.xz": b"ffmpeg source " * 10,
    "qtbase-everywhere-src-6.11.2.tar.xz": b"qtbase source " * 10,
}


def _sources(bodies: dict[str, bytes] = BODIES) -> dict[str, bytes]:
    """collect_sources.py が書くのと同じ形（本体・sha256 の一覧・索引）"""
    entries = [
        {"file": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in bodies.items()
    ]
    sums = "".join(f"{entry['sha256']}  {entry['file']}\n" for entry in entries)
    return {
        **bodies,
        INDEXES[0]: json.dumps(entries).encode(),
        INDEXES[1]: sums.encode(),
    }


SOURCES = _sources()

#: 部品の一覧（SBOM）の資産の名前（tools/sbom.py の BOM_NAME）
BOM = "SashimonoEdit-windows-x64.cdx.json"
#: Linux の試験版（#688）と、その部品の一覧
TAR = f"SashimonoEdit-{VERSION}-linux-x64.tar.gz"
LINUX_BOM = "SashimonoEdit-linux-x64.cdx.json"
TAR_BYTES = b"linux archive"


def _bill(data: bytes) -> bytes:
    """zip から作る部品の一覧の偽物 本物と同じく zip の SHA-256 を頭に書き、zip で決まる

    本物の一覧は zip の使用許諾の一覧と DLL を読む（tests/test_sbom_tool.py が見る） ここで
    見たいのは、下書きの一覧と作り直した物の照らし方なので、zip ごとに違う最小の形にする
    """
    digest = hashlib.sha256(data).hexdigest()
    bill = {
        "metadata": {
            "component": {"version": VERSION, "hashes": [{"alg": "SHA-256", "content": digest}]}
        },
        "components": [{"name": "部品", "version": digest[:8]}],
    }
    return json.dumps(bill).encode()


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release", ROOT / "tools" / "release.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _zip_bytes(
    version: str = VERSION,
    abi: str = "cp314",
    build: int = 0,
    python: tuple[int, int, int] | None = None,
) -> bytes:
    """``build`` は組み直した回数 組み直すと exe の中身が変わり、zip の SHA-256 も変わる

    ``python`` は zip に入れる Python の版 既定は下限ちょうど（下限を上げても試験の zip が割らない）
    """
    path_like = io.BytesIO()
    with zipfile.ZipFile(path_like, "w") as archive:
        archive.writestr("Sashimono/Sashimono.exe", b"MZ" + bytes([build]))
        archive.writestr(
            "Sashimono/build-info.json", json.dumps({"version": version, "python_abi": abi})
        )
        archive.writestr("Sashimono/_internal/PySide6/Qt6Core.dll", b"dll")
        archive.writestr(
            "Sashimono/_internal/python314.dll", python_dll_bytes(python or minimum_python())
        )
    return path_like.getvalue()


def _asset(name: str, data: bytes) -> dict[str, Any]:
    return {
        "name": name,
        "size": len(data),
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
    }


@dataclass
class FakeGitHub:
    """git と gh の偽物 書き込みは ``writes`` に残し、資産は ``files`` に持つ"""

    branch: str = "main"
    dirty: str = ""
    head: str = HEAD
    remote_main: str = HEAD
    remote_tag: str | None = OLD
    local_tag: str | None = None
    ancestors: set[str] = field(default_factory=lambda: {OLD})
    tag_version: str = VERSION
    auth: bool = True
    runs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    draft: bool | None = True
    prerelease: bool = False
    beta_release: bool = False
    files: dict[str, bytes] = field(default_factory=dict)
    #: ソースのリリース（``sources-<版>``）が下書きか None なら無い
    sources_draft: bool | None = True
    #: ソースのリリースの下書きが指す commit（``--target``） 空ならタグの commit
    sources_target: str = ""
    #: origin に残っている ``sources-<版>`` のタグが指す commit None なら無い（注釈付きで返す）
    sources_remote_tag: str | None = None
    #: ``gh release view`` が落ちたときの標準エラー 空なら「release not found」
    view_error: str = ""
    #: ソースのリリースを見るのを断る回数（通信が一時的に落ちた形）
    sources_view_failures: int = 0
    sources_files: dict[str, bytes] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)
    writes: list[list[str]] = field(default_factory=list)
    #: workflow ごとに、何回目の ``gh run list`` までは run が無い・走っている途中か（待つ試験）
    appear_after: dict[str, int] = field(default_factory=dict)
    finish_after: dict[str, int] = field(default_factory=dict)
    listed: dict[str, int] = field(default_factory=dict)
    #: 上げるのを断る先（リリースのタグかファイルの名前）
    fail_uploads: set[str] = field(default_factory=set)
    #: 落とすのを断るファイルの名前
    fail_downloads: set[str] = field(default_factory=set)
    #: ``gh release edit`` の結果（GitHub の側で公開まで済んだか, 終了コード）
    edit_result: tuple[bool, int] = (True, 0)
    #: Release の run の何回目の試みか ``gh run rerun`` で 1 つ進み、下書きの zip が入れ替わる
    attempt: int = 1
    rerun_conclusion: str = "success"
    #: Release の run と同じく、下書きの zip の隣にその zip の一覧があるか
    #: 偽なら ``files`` のまま（一覧の無い下書きや、別の zip の一覧を試す）
    bill_follows_zip: bool = True

    def assets_now(self) -> dict[str, bytes]:
        """下書きの資産 一覧は Release の run が zip と一緒に上げるので、zip に合わせて置く"""
        found = dict(self.files)
        if self.bill_follows_zip:
            for archive, bom in ((ZIP, BOM), (TAR, LINUX_BOM)):
                if archive in found and bom not in found:
                    found[bom] = _bill(found[archive])
        return found

    def __post_init__(self) -> None:
        if not self.runs:
            commit = self.remote_tag or self.head
            self.runs = {name: [_run(commit, name)] for name in ("CI", "Package", "release.yml")}

    def __call__(self, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(arguments)
        self.calls.append(args)
        out, code = self.answer(args)
        error = "" if code == 0 else "偽物の失敗"
        if code != 0 and args[:3] == ["gh", "release", "view"]:
            # 本物の gh は無いリリースにこう返す 道具はこれだけを「無い」と見る
            error = self.view_error or "release not found"
        return subprocess.CompletedProcess(args, code, out, error)

    def answer(self, args: list[str]) -> tuple[str, int]:
        match args:
            case ["gh", "auth", "status"]:
                return "", 0 if self.auth else 1
            case ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
                return self.branch + "\n", 0
            case ["git", "status", *_]:
                return self.dirty, 0
            case ["git", "rev-parse", "HEAD"]:
                return self.head + "\n", 0
            case ["git", "ls-remote", "origin", ref, *_] if ref == f"refs/tags/{SOURCES_TAG}":
                if self.sources_remote_tag is None:
                    return "", 0
                return (
                    f"{'e' * 40}\t{ref}\n{self.sources_remote_tag}\t{ref}^{{}}\n",
                    0,
                )
            case ["git", "ls-remote", *_]:
                lines = [f"{self.remote_main}\trefs/heads/main"]
                if self.remote_tag:
                    lines += [
                        f"{'d' * 40}\trefs/tags/{TAG}",
                        f"{self.remote_tag}\trefs/tags/{TAG}^{{}}",
                    ]
                return "\n".join(lines) + "\n", 0
            case ["git", "rev-parse", "-q", "--verify", _]:
                return (self.local_tag + "\n", 0) if self.local_tag else ("", 1)
            case ["git", "merge-base", "--is-ancestor", commit, "HEAD"]:
                return "", 0 if commit in self.ancestors else 1
            case ["git", "show", _]:
                return f'__version__ = "{self.tag_version}"\n', 0
            case ["git", "tag", *_]:
                self.writes.append(args)
                self.local_tag = self.head
                return "", 0
            case ["git", "push", *_]:
                self.writes.append(args)
                self.remote_tag = self.local_tag
                return "", 0
            case ["gh", "run", "list", *rest]:
                name = rest[rest.index("--workflow") + 1]
                count = self.listed[name] = self.listed.get(name, 0) + 1
                runs = self.runs.get(name, [])
                if count <= self.appear_after.get(name, 0):
                    runs = []
                elif count <= self.finish_after.get(name, 0):
                    runs = [{**run, "status": "in_progress", "conclusion": ""} for run in runs]
                if name == "release.yml":
                    runs = [{**run, "attempt": self.attempt} for run in runs]
                return json.dumps(runs), 0
            case ["gh", "run", "rerun", _]:
                self.writes.append(args)
                self.attempt += 1
                self.files[ZIP] = _zip_bytes(build=self.attempt)
                return "", 0
            case ["gh", "run", "view", _, "--json", _]:
                view = {
                    "status": "completed",
                    "conclusion": self.rerun_conclusion,
                    "attempt": self.attempt,
                    "url": "https://example.invalid/rerun",
                }
                return json.dumps(view), 0
            case ["gh", "release", "delete-asset", tag, name, "-y"]:
                self.writes.append(args)
                (self.sources_files if tag == SOURCES_TAG else self.files).pop(name, None)
                return "", 0
            case ["gh", "release", "view", "beta"]:
                return "", 0 if self.beta_release else 1
            case ["gh", "release", "view", tag, *_] if tag == TAG:
                if self.draft is None:
                    return "", 1
                assets = [_asset(name, data) for name, data in self.assets_now().items()]
                info = {
                    "isDraft": self.draft,
                    "isPrerelease": self.prerelease,
                    "assets": assets,
                    "url": "https://example.invalid/release",
                }
                return json.dumps(info), 0
            case ["gh", "release", "view", tag, *_] if tag == SOURCES_TAG:
                if self.sources_view_failures > 0:
                    self.sources_view_failures -= 1
                    self.view_error = "Get https://api.github.com/...: connection reset"
                    return "", 1
                self.view_error = ""
                if self.sources_draft is None:
                    return "", 1
                info = {
                    "isDraft": self.sources_draft,
                    "targetCommitish": self.sources_target or self.remote_tag or self.head,
                    "isPrerelease": True,
                    "assets": [_asset(name, data) for name, data in self.sources_files.items()],
                    "url": "https://example.invalid/sources",
                }
                return json.dumps(info), 0
            case ["gh", "release", "create", tag, *_] if tag == SOURCES_TAG:
                self.writes.append(args)
                self.sources_draft = True
                self.sources_files = {}
                self.sources_target = args[args.index("--target") + 1]
                return "", 0
            case ["gh", "release", "download", tag, "--pattern", name, "--output", "-"]:
                held = self.sources_files if tag == SOURCES_TAG else self.assets_now()
                if name not in held:
                    return "", 1
                return held[name].decode("utf-8"), 0
            case ["gh", "release", "download", _, "--pattern", name, "--dir", folder, *_]:
                if name in self.fail_downloads:
                    return "", 1
                Path(folder).mkdir(parents=True, exist_ok=True)
                (Path(folder) / name).write_bytes(self.files[name])
                return "", 0
            case ["gh", "release", "upload", tag, *paths]:
                self.writes.append(args)
                if tag in self.fail_uploads or any(
                    Path(path).name in self.fail_uploads for path in paths
                ):
                    return "", 1
                target = {TAG: self.files, SOURCES_TAG: self.sources_files}.get(tag)
                if target is not None:
                    for path in paths:
                        if not path.startswith("--"):
                            target[Path(path).name] = Path(path).read_bytes()
                return "", 0
            case ["gh", "release", "edit", tag, *_] if tag == SOURCES_TAG:
                self.writes.append(args)
                self.sources_draft = False
                return "", 0
            case ["gh", "release", "edit", *_]:
                self.writes.append(args)
                published, code = self.edit_result
                if published:
                    self.draft = False
                return "", code
        raise AssertionError(f"偽物が知らない呼び方: {args}")


def tool_exe() -> str:
    return "Sashimono.exe"


def _run(commit: str, name: str, conclusion: str = "success") -> dict[str, Any]:
    return {
        "databaseId": 1,
        "workflowName": name,
        "status": "completed",
        "conclusion": conclusion,
        "headSha": commit,
        "url": f"https://example.invalid/{name}",
        "event": "push",
    }


@dataclass
class World:
    """1 回のリリースの周り 偽の GitHub・手元の木・鍵・人の答え"""

    root: Path
    github: FakeGitHub
    key: Path
    public: str
    answers: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    smoked: list[Path] = field(default_factory=list)
    launched: list[Path] = field(default_factory=list)
    collected: list[Path] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    #: ソースの入手先の確かめで届かなかった物と、確かめた回数
    unreachable: list[str] = field(default_factory=list)
    reached: int = 0
    smoke_result: int = 0
    latest: bytes = b""
    passphrase: str = PASSPHRASE
    #: Defender の検出の記録（読むだけの偽物） ``detect`` の順に、確かめのたびに増やす
    defender: list[dict[str, Any]] = field(default_factory=list)
    detect: list[bool] = field(default_factory=list)
    #: 前に公開した版の部品の一覧 None なら読めない（初めて一覧を添付する版）
    previous: bytes | None = None
    #: 展開した zip の部品から決まる、添付するはずのソースの名前
    expected: list[str] = field(default_factory=lambda: list(BODIES))
    #: 展開した zip の部品と一覧の版の食い違い（偽の zip は本物の部品を持たないので差し替える）
    mismatches: list[str] = field(default_factory=list)
    #: collect_sources.py が集める物（本体・一覧・索引）
    gathered: dict[str, bytes] = field(default_factory=lambda: dict(SOURCES))

    def ask(self, prompt: str) -> str:
        return self.answers.pop(0) if self.answers else ""

    def secret(self, prompt: str) -> str:
        self.secrets.append(prompt)
        return self.passphrase

    def smoke(self, archive: Path, home: Path) -> int:
        self.smoked.append(archive)
        if self.detect and self.detect.pop(0):
            self.defender.append(
                {
                    "id": f"{{{len(self.defender)}}}",
                    "threat_id": "2147731250",
                    "threat": "Trojan:Win32/Bearfoos.A!ml",
                    "time": "2026-10-07T07:48:03+09:00",
                    "resources": [
                        f"file:_C:\\temp\\sashimono-zip-check-x\\Sashimono\\{tool_exe()}"
                    ],
                }
            )
            return 1
        return self.smoke_result

    def detections(self) -> list[dict[str, Any]]:
        return list(self.defender)

    def launch(self, executable: Path) -> int:
        self.launched.append(executable)
        return 0

    def collect(self, dist: Path) -> int:
        self.collected.append(dist)
        folder = dist / "sources"
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in self.gathered.items():
            (folder / name).write_bytes(data)
        return 0

    def reach(self) -> list[str]:
        self.reached += 1
        return list(self.unreachable)

    def previous_bill(self) -> bytes:
        if self.previous is None:
            raise OSError("前の一覧は無い")
        return self.previous

    def fetch(self, url: str) -> bytes:
        self.fetched.append(url)
        return self.latest or self.github.files["update.json"]

    def main(self, tool: ModuleType, *extra: str, key: bool = True, **overrides: Any) -> int:
        argv = [VERSION, *extra]
        if key:
            argv += ["--key", str(self.key)]
        parts: dict[str, Any] = {
            "root": self.root,
            "run": self.github,
            "ask": self.ask,
            "secret": self.secret,
            "sleep": lambda _seconds: None,
            "fetch": self.fetch,
            "smoke": self.smoke,
            "launch": self.launch,
            "collect": self.collect,
            # 本物の入手先へは行かない
            "reach": self.reach,
            # 本物の Defender の記録は読まない
            "detections": self.detections,
            "bill": lambda archive: _bill(archive.read_bytes()),
            # 本物の公開版の一覧は読みに行かない
            "previous_bill": self.previous_bill,
            # 展開した偽の zip は本物の部品を持たない 偽のソース一式と同じ名前を返す
            "expected_sources": lambda _extracted: list(self.expected),
            "version_mismatches": lambda _extracted: list(self.mismatches),
        }
        code: int = tool.main(argv, **{**parts, **overrides})
        return code

    @property
    def published(self) -> bool:
        # 版のリリースの公開だけを数える ソースのリリースは版の前に公開する
        return any(args[:4] == ["gh", "release", "edit", TAG] for args in self.github.writes)


@pytest.fixture
def world(tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """タグと下書き（zip）と、下書きのソースのリリース（ソース一式）はあり、目録と署名はまだ"""
    root = tmp_path / "木"
    (root / "src" / "sashimono").mkdir(parents=True)
    (root / "src" / "sashimono" / "__init__.py").write_text(
        f'__version__ = "{VERSION}"\n', encoding="utf-8"
    )
    secret = Ed25519PrivateKey.generate()
    key = tmp_path / "鍵" / "sashimono-update-current.key"
    key.parent.mkdir()
    key.write_bytes(encrypt_private_key(secret, PASSPHRASE, n=2**10))
    public = public_key_text(secret.public_key())
    spare = public_key_text(Ed25519PrivateKey.generate().public_key())
    monkeypatch.setattr(tool, "TRUSTED_PUBLIC_KEYS", (public, spare))
    monkeypatch.setattr(tool.update_sign, "trusted_keys", lambda: (secret.public_key(),))
    github = FakeGitHub(
        head=HEAD,
        remote_main=HEAD,
        remote_tag=HEAD,
        ancestors=set(),
        files={ZIP: _zip_bytes(), TAR: TAR_BYTES},
        sources_files=dict(SOURCES),
    )
    yield World(root=root, github=github, key=key, public=public)


def _signed(world: World, tool: ModuleType, tmp_path: Path, **options: str) -> None:
    """下書きに目録と署名を上げた後の形にする ``options`` は目録を作るときの引数"""
    archive = tmp_path / ZIP
    archive.write_bytes(world.github.files[ZIP])
    manifest = tmp_path / "update.json"
    # 道具が --minimum の既定で作る目録と同じにする 違えば道具は作り直しを求めて止まる
    options = {"minimum": tool.OLDEST_SWAPPABLE, **options}
    manifest.write_bytes(tool.update_sign.build_manifest(archive, **options))
    tool.update_sign.sign_file(manifest, world.key, lambda _prompt: PASSPHRASE)
    world.github.files["update.json"] = manifest.read_bytes()
    world.github.files["update.json.sig"] = (tmp_path / "update.json.sig").read_bytes()


class TestTheWholeRun:
    def test_from_the_draft_it_signs_and_publishes_only_after_yes(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """0.1.0 の形 タグ・組み立て・ソースは飛ばし、確かめて署名し、y で公開する"""
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        writes = world.github.writes
        assert not any(args[:2] == ["git", "tag"] for args in writes)
        assert not any(args[:2] == ["git", "push"] for args in writes)
        uploads = [args for args in writes if args[:3] == ["gh", "release", "upload"]]
        assert len(uploads) == 1
        assert [Path(p).name for p in uploads[0][4:6]] == ["update.json", "update.json.sig"]
        assert writes[-1] == ["gh", "release", "edit", TAG, "--draft=false", "--latest"]
        assert world.collected == []
        assert world.smoked and world.launched
        assert len(world.secrets) == 1
        assert "TRUSTED_PUBLIC_KEYS の 1 本目" in out
        # 版のリリースは zip と tar.gz・それぞれの部品の一覧・目録・署名の 6 つだけ
        # ソースは別のリリース（#571）
        assert "資産      6 個" in out
        assert f"ソース    {SOURCES_TAG}（4 個 下書き この版の前に公開する）" in out
        edits = [args for args in writes if args[:3] == ["gh", "release", "edit"]]
        assert edits == [
            ["gh", "release", "edit", SOURCES_TAG, "--draft=false", "--prerelease"],
            ["gh", "release", "edit", TAG, "--draft=false", "--latest"],
        ]
        # 1 回目は公開の前に、前の版から Python が変わるかを見る 2 回目は公開した後の確かめ
        assert world.fetched == [tool.STABLE_MANIFEST_URL, tool.STABLE_MANIFEST_URL]
        assert "Python が変わる" not in out
        # 合言葉は画面に出さない
        assert PASSPHRASE not in out

    def test_anything_but_yes_keeps_the_draft(self, tool: ModuleType, world: World) -> None:
        """公開は人が y と答えたときだけ 空・n・ほかの文字では下書きのまま"""
        # 2 回目からは GL を見終えた印があるので、尋ねるのは公開だけ
        for answers in (["y", ""], ["n"], ["はい"], ["yes please"]):
            world.answers = answers
            assert world.main(tool) == 0
            assert world.answers == []
            assert not world.published

    def test_a_second_run_skips_what_is_done(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """2 回目は確かめと署名を飛ばし、合言葉も尋ねず、公開の所から尋ねる"""
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        capsys.readouterr()
        smoked, launched = len(world.smoked), len(world.launched)
        world.answers = ["n"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert len(world.smoked) == smoked and len(world.launched) == launched
        assert len(world.secrets) == 1
        assert "下書きの目録と署名が通った" in out
        uploads = [a for a in world.github.writes if a[:3] == ["gh", "release", "upload"]]
        assert len(uploads) == 1

    def test_a_folder_given_to_key_uses_the_current_key_inside(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # フォルダから今使う鍵を選ばないと、鍵を入れたフォルダを --key に渡しただけで止まる
        world.key = world.key.parent
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert "中の今使う鍵を使う" in capsys.readouterr().out

    def test_a_folder_without_the_current_key_stops_before_anything(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 今使う鍵の名前を挙げずに止まると、渡したフォルダに何が足りないのかが分からない
        # 書き込みの前に止めないと、鍵の渡し間違いのままタグだけが push される
        empty = tmp_path / "空"
        empty.mkdir()
        world.key = empty
        assert world.main(tool) == 1
        assert "sashimono-update-current.key が無い" in capsys.readouterr().out
        assert world.github.writes == []

    def test_an_untrusted_key_stops_before_tagging(
        self, tool: ModuleType, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """埋め込んでいない鍵で署名しても配った版は信じない タグを打つ前に止める"""
        monkeypatch.setattr(tool, "TRUSTED_PUBLIC_KEYS", ("sashimono-ed25519:別",))
        world.github.remote_tag = None
        assert world.main(tool) == 1
        assert world.github.writes == []


class TestPrerequisites:
    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"branch": "phase/x"}, "main でない"),
            ({"dirty": " M src/x.py\n"}, "commit していない変更"),
            ({"remote_main": "e" * 40}, "origin/main"),
            ({"auth": False}, "gh が使えない"),
        ],
    )
    def test_a_missing_prerequisite_stops_without_writing(
        self,
        tool: ModuleType,
        world: World,
        capsys: pytest.CaptureFixture[str],
        change: dict[str, Any],
        message: str,
    ) -> None:
        # 前提が欠けたまま進むと、main でない枝や commit していない変更の上でタグを打って push する
        for name, value in change.items():
            setattr(world.github, name, value)
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert message in out and "公開はしていない" in out
        assert world.github.writes == []

    def test_the_version_must_match_the_source(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 引数の版と __version__ が違うまま進むと、v<版> のタグを中身が別の版を名乗る commit に打つ
        (world.root / "src" / "sashimono" / "__init__.py").write_text(
            '__version__ = "9.9.9"\n', encoding="utf-8"
        )
        assert world.main(tool) == 1
        assert "__version__ 9.9.9" in capsys.readouterr().out
        assert world.github.writes == []

    @pytest.mark.parametrize("workflow", ["CI", "Package"])
    def test_a_failed_ci_run_stops(self, tool: ModuleType, world: World, workflow: str) -> None:
        # CI か Package が落ちた commit で止まらないと、試験や組み立てが通っていない
        # commit にタグを打つ
        world.github.runs[workflow] = [_run(HEAD, workflow, "failure")]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert world.github.writes == []


class TestTheSourcesCanBeReached:
    def test_an_unreachable_source_stops_before_tagging(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """0.2.4 で上流の pyav-ffmpeg が消え、タグを打って組み立てを待った後の 5 で止まった

        打つ前に止めないと、出せないタグが残り、直した後は組み立てを待ち直す
        """
        world.github.remote_tag = None
        world.unreachable = ["届かない: pyav-ffmpeg https://example.invalid/8.1.2-1.tar.gz"]
        assert world.main(tool) == 1
        assert "届かない: pyav-ffmpeg" in capsys.readouterr().out
        assert world.github.writes == []

    def test_a_dry_run_names_the_unreachable_source(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # dry-run で見えないと、本番を打つまで気付けない
        world.github.remote_tag = None
        world.unreachable = ["届かない: pyav-ffmpeg https://example.invalid/8.1.2-1.tar.gz"]
        assert world.main(tool, "--dry-run") == 1
        out = capsys.readouterr().out
        assert "[NG] 届かない: pyav-ffmpeg" in out
        assert "SOURCES の取得元を直す" in out
        assert world.github.writes == []

    def test_after_the_tag_it_does_not_look_again(self, tool: ModuleType, world: World) -> None:
        # タグの後は 5 が実際に落とす 入手先を見に行くと、ソースを上げ終えた後の
        # 公開まで、上流の都合で止まる
        world.unreachable = ["届かない: pyav-ffmpeg https://example.invalid/8.1.2-1.tar.gz"]
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert world.reached == 0

    def test_qt_modules_are_left_to_the_sources_step(
        self, tool: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Qt はどのモジュールを積むかが組み立てるまで分からない 全部を見ると、積まない
        # モジュールの置き場の都合で、出せる版のタグを打てなくなる
        seen: list[str] = []

        def check(sources: Any) -> list[str]:
            seen.extend(source.name for source in sources)
            return []

        monkeypatch.setattr(tool.collect_sources, "check_urls", check)
        assert tool.Release(version=VERSION).reach() == []
        assert "pyav-ffmpeg" in seen and "FFmpeg" in seen
        # PySide6 はどの組み立てにも積むので見る
        assert "PySide6 / shiboken6" in seen
        assert not any(name.startswith("Qt ") for name in seen)

    def test_without_a_tag_it_looks_once(self, tool: ModuleType, world: World) -> None:
        # 見ないままだと、上流が消えた入手先にタグを打ってから気付く 2 度見ると打つたびに
        # 1 分ほど余計に待つ
        world.github.remote_tag = None
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert world.reached == 1


class TestTheTag:
    def test_a_missing_tag_is_made_and_pushed(self, tool: ModuleType, world: World) -> None:
        # タグが無いときに打って push しないと Release の run が始まらず、
        # 3 の段で run が見つからずに止まる
        world.github.remote_tag = None
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        writes = world.github.writes
        assert writes[0][:4] == ["git", "tag", "-a", TAG] and writes[0][-1] == HEAD
        assert writes[1] == ["git", "push", "origin", f"refs/tags/{TAG}"]

    def test_a_tag_on_a_commit_outside_main_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """打ち間違えたタグの zip は、出したい物と違う 公開せず、何も上げない"""
        world.github.remote_tag = STRANGER
        world.github.runs = {n: [_run(STRANGER, n)] for n in ("CI", "Package", "release.yml")}
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "main に無い commit" in capsys.readouterr().out
        assert world.github.writes == []

    def test_a_tag_whose_version_differs_stops(self, tool: ModuleType, world: World) -> None:
        # 版の違う commit を指すタグで止まらないと、前の版の中身を新しい版の名前で確かめて署名する
        world.github.remote_tag = OLD
        world.github.ancestors = {OLD}
        world.github.tag_version = "1.2.2"
        world.github.runs = {n: [_run(OLD, n)] for n in ("CI", "Package", "release.yml")}
        assert world.main(tool) == 1
        assert world.github.writes == []

    def test_a_tag_behind_main_with_the_same_version_is_used(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """タグの後に main へ文書の直しが入るのは普通 組み立てたのはタグの commit"""
        world.github.remote_tag = OLD
        world.github.ancestors = {OLD}
        world.github.runs = {n: [_run(OLD, n)] for n in ("CI", "Package", "release.yml")}
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert "手元の HEAD より前の bbbbbbb" in capsys.readouterr().out

    def test_a_local_tag_on_another_commit_stops(self, tool: ModuleType, world: World) -> None:
        # HEAD と違う commit を指す手元のタグをそのまま push すると、
        # 打ち間違えた commit で zip が組まれる
        world.github.remote_tag = None
        world.github.local_tag = STRANGER
        assert world.main(tool) == 1
        assert world.github.writes == []


class TestTheReleaseWorkflow:
    def test_it_waits_until_the_run_appears_and_finishes(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """タグを push した直後は run がまだ無く、現れても走っている途中 終わるまで待つ"""
        world.github.appear_after = {"release.yml": 2}
        world.github.finish_after = {"release.yml": 5}
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert world.github.listed["release.yml"] == 6
        # CI と Package は 1 回で済んでいる 待ったのは Release の分だけ
        assert world.github.listed["CI"] == 1 and world.github.listed["Package"] == 1
        assert "待つ: Release（v1.2.3） まだ無い" in out
        assert "待つ: Release（v1.2.3） in_progress" in out
        assert "[済] Release（v1.2.3） が success" in out

    def test_it_waits_for_ci_that_is_still_running(self, tool: ModuleType, world: World) -> None:
        # 走っている途中の CI を待たないと、main へ入れた直後に打っただけで落ちたと見て止まる
        world.github.finish_after = {"CI": 3}
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert world.github.listed["CI"] == 4
        assert world.github.listed["release.yml"] == 1

    def test_a_release_run_that_never_appears_stops(self, tool: ModuleType, world: World) -> None:
        """待つのには限りがある 現れない run を待ち続けず、公開もしない"""
        world.github.runs["release.yml"] = []
        ticks = iter(range(0, 10**6, 60))
        world.answers = ["y", "y"]
        assert world.main(tool, clock=lambda: float(next(ticks))) == 1
        assert world.github.listed["release.yml"] > 1
        assert not world.published

    def test_a_failed_run_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 落ちた Release の run で止まらないと、まっさらな Windows の確かめを
        # 通っていない下書きへ進む
        world.github.runs["release.yml"] = [_run(HEAD, "release.yml", "failure")]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "Release（v1.2.3） が failure" in capsys.readouterr().out
        assert not world.published


class TestTheDraft:
    def test_a_published_release_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """公開した後の zip や目録は差し替えない 直すなら版を上げる"""
        world.github.draft = False
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "公開済み" in out and "公開はしていない" not in out
        # 目録の無い公開に、beta へ上げる手順を出しても上げる物が無い
        assert "gh release upload beta" not in out
        assert world.github.writes == []

    def test_a_zip_that_differs_from_github_stops(self, tool: ModuleType, world: World) -> None:
        """落とした物が GitHub の digest と合わなければ、それを確かめて署名しない"""

        original = world.github.answer

        def corrupt(args: list[str]) -> tuple[str, int]:
            out, code = original(args)
            if args[:3] == ["gh", "release", "download"] and args[5] == ZIP:
                (Path(args[7]) / ZIP).write_bytes(b"broken")
            return out, code

        world.github.answer = corrupt  # type: ignore[method-assign]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert not world.published and world.smoked == []

    def test_missing_sources_are_collected_and_uploaded(
        self, tool: ModuleType, world: World
    ) -> None:
        """本体を上げ終えてから、別の呼び出しで索引を上げる 上げる先はソースのリリースだけ"""
        world.github.sources_files.clear()
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert len(world.collected) == 1
        uploads = _uploads(world, SOURCES_TAG)
        assert sorted(uploads[0]) == sorted(BODIES)
        assert sorted(uploads[1]) == sorted(INDEXES)
        # 版のリリースへソースを上げると、配る zip の隣に tarball が並んで初めて来た人が迷う（#571）
        assert not any(name in world.github.files for name in SOURCES)

    def test_a_missing_sources_release_is_made_as_a_draft_prerelease(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """ソースのリリースが無ければ、集め終えてから下書きのプレリリースで作って上げる

        公開した物で作ると版より先にソースだけが一覧に出る プレリリースでないと latest に
        選ばれ、自動更新の固定の URL がソースのリリースを指して全員の更新が止まる
        出す commit を指さないと、タグが main の先の別の commit に打たれ、配った zip と
        ソースの組み合わせが崩れる
        """
        world.github.sources_draft = None
        world.github.sources_files = {}
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        creates = [a for a in world.github.writes if a[:3] == ["gh", "release", "create"]]
        assert len(creates) == 1
        create = creates[0]
        assert create[3] == SOURCES_TAG
        assert "--draft" in create and "--prerelease" in create
        assert create[create.index("--target") + 1] == HEAD
        notes = create[create.index("--notes") + 1]
        # 迷って来た人がここから配る zip へ戻れる
        assert f"releases/tag/{TAG}" in notes and ZIP in notes
        # 作るのは集め終えた後、上げるのは作った後
        assert world.github.writes.index(create) < world.github.writes.index(
            next(
                a for a in world.github.writes if a[:4] == ["gh", "release", "upload", SOURCES_TAG]
            )
        )
        assert sorted(world.github.sources_files) == sorted(SOURCES)
        assert f"ソースのリリース {SOURCES_TAG} を下書きで作った" in capsys.readouterr().out

    def test_no_empty_sources_release_is_left_when_collecting_fails(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 集める前に作ると、上流が消えて止まったときに空のソースのリリースが残る
        world.github.sources_draft = None
        world.github.sources_files = {}
        world.answers = ["y", "y"]
        assert world.main(tool, collect=lambda _dist: 1) == 1
        assert "ソースを集められなかった" in capsys.readouterr().out
        assert not any(a[:3] == ["gh", "release", "create"] for a in world.github.writes)
        assert not world.published

    def test_indexes_without_a_body_are_not_taken_as_done(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """前に上げる途中で落ちて索引だけがある 揃ったと見ると GPL のソースが欠けたまま出る"""
        del world.github.sources_files["qtbase-everywhere-src-6.11.2.tar.xz"]
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert "足りない物: qtbase-everywhere-src-6.11.2.tar.xz" in capsys.readouterr().out
        uploads = _uploads(world, SOURCES_TAG)
        # 上げ直すのは足りない分だけ その後で索引
        assert uploads[0] == ["qtbase-everywhere-src-6.11.2.tar.xz"]
        assert sorted(uploads[1]) == sorted(INDEXES)
        assert (
            world.github.sources_files["qtbase-everywhere-src-6.11.2.tar.xz"]
            == SOURCES["qtbase-everywhere-src-6.11.2.tar.xz"]
        )

    def test_a_body_of_the_wrong_size_is_uploaded_again(
        self, tool: ModuleType, world: World
    ) -> None:
        # 大きさの違うソースを揃ったと見ると、途中で切れた ffmpeg のソースのまま GPL の部品を配る
        world.github.sources_files["ffmpeg-8.1.2.tar.xz"] = b"half"
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert _uploads(world, SOURCES_TAG)[0] == ["ffmpeg-8.1.2.tar.xz"]

    def test_indexes_are_not_uploaded_when_the_bodies_fail(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """本体が上がらなかったのに索引を上げると、次に打ったとき揃ったと見る"""
        world.github.sources_files.clear()
        world.github.fail_uploads = {"ffmpeg-8.1.2.tar.xz"}
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "公開はしていない" in capsys.readouterr().out
        assert not any(name in world.github.sources_files for name in INDEXES)
        assert len(_uploads(world, SOURCES_TAG)) == 1 and not world.published

    def test_dry_run_names_the_missing_sources_without_writing(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # --dry-run で集めたり上げたりすると、試しに見ただけで下書きと dist が書き換わる
        # 足りない物を名指さないと、本番で何を落として上げるのかが前もって分からない
        del world.github.sources_files["ffmpeg-8.1.2.tar.xz"]
        assert world.main(tool, "--dry-run") == 0
        out = capsys.readouterr().out
        assert (
            f"[残] ソースを集めて {SOURCES_TAG} へ上げる（足りない物: ffmpeg-8.1.2.tar.xz）" in out
        )
        assert world.github.writes == [] and world.collected == []
        assert not (world.root / "dist").exists()

    def test_dry_run_names_a_missing_sources_release_without_making_it(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 試しに見ただけでリリースを作ると、版を出す前に空のソースのリリースが残る
        world.github.sources_draft = None
        world.github.sources_files = {}
        assert world.main(tool, "--dry-run") == 0
        out = capsys.readouterr().out
        assert f"足りない物: リリース {SOURCES_TAG}" in out
        assert world.github.writes == []


class TestAStaleSourcesRelease:
    """版のリリースを作り直したときに残る、前の commit・前の部品のソースのリリース"""

    def test_a_draft_for_another_commit_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """タグを直した commit に打ち直すと、前の commit を指す下書きがソースの揃ったまま残る

        飛ばして公開すると sources-<版> のタグが出していない commit に打たれる
        """
        world.github.sources_target = OLD
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"でなく {OLD[:7]} を指す" in out
        assert f"gh release delete {SOURCES_TAG} -y" in out
        assert not world.published and world.smoked == []
        assert not any(a[:4] == ["gh", "release", "edit", SOURCES_TAG] for a in world.github.writes)

    def test_a_dry_run_reports_the_other_commit(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # dry-run で黙ると、本番を打つまで前の下書きの残りに気付けない
        world.github.sources_target = OLD
        assert world.main(tool, "--dry-run") == 1
        assert f"[NG] ソースのリリース {SOURCES_TAG} の下書きが" in capsys.readouterr().out
        assert world.github.writes == []

    def test_sources_of_other_parts_are_gathered_again(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """前の zip（Qt の版が違う）の索引が揃っていても、今の zip の部品と合わなければ集め直す

        「全部ある」で飛ばすと、配る zip と違う版の Qt のソースを公開する 前の版の tarball も
        外す 残すと、どれが対応するソースかが分からない
        """
        new_qt = "qtbase-everywhere-src-6.12.0.tar.xz"
        bodies = {"ffmpeg-8.1.2.tar.xz": BODIES["ffmpeg-8.1.2.tar.xz"], new_qt: b"new qt " * 10}
        world.expected = list(bodies)
        world.gathered = _sources(bodies)
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert f"今の zip の部品と合わない 足りない {new_qt}" in out
        assert len(world.collected) == 1
        assert sorted(world.github.sources_files) == sorted(_sources(bodies))
        assert "qtbase-everywhere-src-6.11.2.tar.xz" not in world.github.sources_files
        assert [
            a[4]
            for a in world.github.writes
            if a[:4] == ["gh", "release", "delete-asset", SOURCES_TAG]
        ] == ["qtbase-everywhere-src-6.11.2.tar.xz"]

    def test_a_leftover_sources_tag_on_another_commit_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """公開したソースのリリースを消してもタグは残る タグがあると GitHub は --target を使わない

        作ってしまうと、配った zip と違う commit にソースのタグが付いたまま公開する
        集める前に止める（100 MB ほど落としてから止めない）
        """
        world.github.sources_draft = None
        world.github.sources_files = {}
        world.github.sources_remote_tag = OLD
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"タグ {SOURCES_TAG} が出す commit（{HEAD[:7]}）でなく {OLD[:7]} に残っている" in out
        assert f"git push origin :refs/tags/{SOURCES_TAG}" in out
        assert not any(a[:3] == ["gh", "release", "create"] for a in world.github.writes)
        assert world.collected == [] and not world.published

    def test_a_leftover_sources_tag_on_the_released_commit_is_kept(
        self, tool: ModuleType, world: World
    ) -> None:
        # 同じ commit を指すタグで止めると、消す必要の無いタグを消させる
        world.github.sources_draft = None
        world.github.sources_files = {}
        world.github.sources_remote_tag = HEAD
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert any(a[:4] == ["gh", "release", "create", SOURCES_TAG] for a in world.github.writes)

    def test_reused_sources_are_checked_against_the_bundled_versions(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """zip の Qt だけが上がり、一覧と索引は前の版のまま 名前は揃うので集めずに使い回す

        そのとき collect_sources の版の照らしは掛からない 照らさないと、違う版の Qt の
        ソースのまま公開する
        """
        world.mismatches = ["Qt: 一覧は 6.11.2 積んだのは 6.12.0"]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "版が合わない: Qt: 一覧は 6.11.2 積んだのは 6.12.0" in out
        assert world.collected == [] and not world.published
        assert not any(a[:4] == ["gh", "release", "edit", SOURCES_TAG] for a in world.github.writes)

    def test_bundled_versions_are_compared_on_the_extracted_zip(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        # 展開していない（--dry-run）なら照らせないので None
        # 空の一覧と取り違えると、照らしたことになる
        assert tool.bundled_version_mismatches(tmp_path) is None

    def test_a_draft_with_a_tag_on_another_commit_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """下書きの後から別の commit にタグが打たれた 下書きの --target は合っていても、
        公開すると GitHub はタグの commit を使う

        消す順は下書きが先 タグを先に消しても、下書きを公開すればまたタグが打たれる
        """
        world.github.sources_remote_tag = OLD
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"ソースのリリース {SOURCES_TAG} は下書きなのに" in out
        assert "ソースのリリースは無いのに" not in out
        assert out.index(f"gh release delete {SOURCES_TAG} -y") < out.index(
            f"git push origin :refs/tags/{SOURCES_TAG}"
        )
        assert not world.published
        assert not any(a[:4] == ["gh", "release", "edit", SOURCES_TAG] for a in world.github.writes)

    def test_a_published_sources_release_does_not_look_at_the_tag(
        self, tool: ModuleType, world: World
    ) -> None:
        # 公開済みならタグはもう打たれている 見て止めると、出し終えたソースのまま版を出せない
        world.github.sources_draft = False
        world.github.sources_remote_tag = OLD
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert not any(
            a[:3] == ["git", "ls-remote", "origin"] and a[3] == f"refs/tags/{SOURCES_TAG}"
            for a in world.github.calls
        )

    def test_stale_assets_left_by_a_failed_removal_are_removed_again(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """前に外す途中で落ちた 索引に載った物だけを見て揃ったと見ると、前の版の tarball を
        残して公開する

        集め直しはしない 外すだけで済む
        """
        old_qt = "qtbase-everywhere-src-6.10.0.tar.xz"
        world.github.sources_files[old_qt] = b"old qt"
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert old_qt not in world.github.sources_files
        assert [
            a[4]
            for a in world.github.writes
            if a[:4] == ["gh", "release", "delete-asset", SOURCES_TAG]
        ] == [old_qt]
        assert world.collected == [] and _uploads(world, SOURCES_TAG) == []
        assert f"今の zip の部品でないソースを外した: {old_qt}" in capsys.readouterr().out

    def test_a_dry_run_names_stale_assets_without_removing(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 試しに見ただけで外すと、--dry-run が下書きを書き換える
        old_qt = "qtbase-everywhere-src-6.10.0.tar.xz"
        world.github.sources_files[old_qt] = b"old qt"
        assert world.main(tool, "--dry-run") == 0
        assert f"[残] {SOURCES_TAG} から今の zip の部品でないソースを外す: {old_qt}" in (
            capsys.readouterr().out
        )
        assert world.github.writes == []

    def test_a_dropped_connection_is_not_taken_as_missing(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """通信が一時的に落ちたのを「無い」と見ると、同じ名前の下書きをもう 1 つ作る"""
        world.github.sources_view_failures = 1
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"ソースのリリース {SOURCES_TAG} の様子を読めない" in out
        assert "connection reset" in out
        assert not any(a[:3] == ["gh", "release", "create"] for a in world.github.writes)
        assert world.collected == []

    def test_the_bundled_parts_decide_the_expected_sources(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        # collect_sources.py と別の決め方をすると、集めた物と照らす物が食い違って毎回集め直す
        # 展開していない（--dry-run）ときに照らすと、無い部品を「足りない」と言う
        assert tool.expected_source_files(tmp_path) is None
        pyside = tmp_path / "Sashimono" / "_internal" / "PySide6"
        pyside.mkdir(parents=True)
        (pyside / "Qt6Core.dll").write_bytes(b"dll")
        names = tool.expected_source_files(tmp_path)
        assert names is not None
        assert f"qtbase-everywhere-src-{tool.collect_sources.QT_VERSION}.tar.xz" in names
        assert not any("qtsvg" in name for name in names)
        assert "pyav-ffmpeg-8.1.2-1.tar.gz" in names

    @pytest.mark.parametrize(
        ("change", "where"),
        [({"remote_tag": STRANGER}, "main に無い commit"), ({}, "zip からの確かめが通らない")],
    )
    def test_redo_hints_mention_the_sources_draft(
        self,
        tool: ModuleType,
        world: World,
        capsys: pytest.CaptureFixture[str],
        change: dict[str, Any],
        where: str,
    ) -> None:
        # 版の下書きとタグだけを消して打ち直すと、前の commit のソースの下書きが残って 5 で止まる
        for name, value in change.items():
            setattr(world.github, name, value)
        if change:
            # タグの commit で CI と組み立てが通った形 通っていないと 1 で先に止まる
            world.github.runs = {n: [_run(STRANGER, n)] for n in ("CI", "Package", "release.yml")}
        else:
            world.smoke_result = 1
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert where in out
        assert f"ソースのリリース {SOURCES_TAG} の下書きも消す" in out


class TestOnlyTheZipOnTheReleasePage:
    """版のリリースの Assets は配る zip と、自動更新と確かめに要る物だけ（#571）"""

    def test_other_assets_stop_before_asking(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """前の作り方の下書き（版のリリースにソースを並べた物）のまま公開すると、tarball が
        11 個並んだページが残り、公開した後は Assets を書き換えないので直せない
        """
        world.github.files["ffmpeg-8.1.2.tar.xz"] = BODIES["ffmpeg-8.1.2.tar.xz"]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"{TAG} に配る物でない資産がある: ffmpeg-8.1.2.tar.xz" in out
        assert f"gh release delete-asset {TAG} <名前> -y" in out
        # 尋ねる前に止める 尋ねた答えは使われない
        assert world.answers == ["y"]
        assert not world.published
        assert not any(a[:4] == ["gh", "release", "edit", SOURCES_TAG] for a in world.github.writes)

    def test_a_dry_run_names_other_assets(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # dry-run で出ないと、本番の 8 で止まるまで気付けず、署名の後に打ち直すことになる
        world.github.files["ffmpeg-8.1.2.tar.xz"] = BODIES["ffmpeg-8.1.2.tar.xz"]
        assert world.main(tool, "--dry-run") == 1
        out = capsys.readouterr().out
        assert f"[NG] {TAG} に配る物でない資産がある: ffmpeg-8.1.2.tar.xz" in out
        assert world.github.writes == []

    def test_the_kept_assets_are_the_ones_updates_need(self, tool: ModuleType) -> None:
        # 署名か目録か部品の一覧を外すと、配った版の自動更新か、部品の照合が止まる
        assert set(tool.distributed_names(VERSION)) == {
            ZIP,
            BOM,
            TAR,
            LINUX_BOM,
            "update.json",
            "update.json.sig",
        }

    def test_a_failed_sources_publish_keeps_the_version_a_draft(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """ソースを公開できないまま版を公開すると、ノートのソースへのリンクが 404 になる"""
        original = world.github.answer

        def refuse(args: list[str]) -> tuple[str, int]:
            if args[:4] == ["gh", "release", "edit", SOURCES_TAG]:
                return "", 1
            return original(args)

        world.github.answer = refuse  # type: ignore[method-assign]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "公開はしていない" in capsys.readouterr().out
        assert not world.published

    def test_a_published_sources_release_is_not_edited_again(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 前の打ち直しで公開済みのソースのリリースを編集し直すと、プレリリースの印などを
        # 人が直していたときに戻してしまう
        world.github.sources_draft = False
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert f"ソース    {SOURCES_TAG}（4 個 公開済み）" in capsys.readouterr().out
        assert not any(a[:4] == ["gh", "release", "edit", SOURCES_TAG] for a in world.github.writes)
        assert world.published


class TestAfterPublishing:
    @pytest.fixture
    def half_done(self, tool: ModuleType, world: World) -> World:
        """公開した直後に beta へ目録を上げる所で落ちた形"""
        world.github.beta_release = True
        world.github.fail_uploads = {"beta"}
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert world.published
        world.github.fail_uploads = set()
        return world

    def test_a_failure_after_publishing_says_it_is_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """公開した後で落ちたのに「公開はしていない」と出すと、残りが放っておかれる"""
        world.github.beta_release = True
        world.github.fail_uploads = {"beta"}
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "公開はしていない" not in out
        assert f"{TAG} の公開は済んでいる" in out
        assert "gh release upload beta " in out and "update.json.sig --clobber" in out

    def test_a_second_run_finishes_only_the_rest(
        self, tool: ModuleType, half_done: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """公開済みでも、目録が下書きのときと同じなら、beta と固定の URL の確かめだけ続ける"""
        capsys.readouterr()
        edits = [a for a in half_done.github.writes if a[:3] == ["gh", "release", "edit"]]
        half_done.answers = ["y"]
        assert half_done.main(tool) == 0
        out = capsys.readouterr().out
        assert "目録と署名は下書きのときと同じ" in out
        assert [a for a in half_done.github.writes if a[:3] == ["gh", "release", "edit"]] == edits
        assert _uploads(half_done, "beta")[-1] == ["update.json", "update.json.sig"]
        assert len(_uploads(half_done)) == 1
        assert len(half_done.secrets) == 1

    def test_the_rest_is_not_done_without_yes(self, tool: ModuleType, half_done: World) -> None:
        # y を待たずに続けると、公開済みの版の beta の目録を人が確かめないまま上げ直す
        writes = list(half_done.github.writes)
        half_done.answers = ["n"]
        assert half_done.main(tool) == 0
        assert half_done.github.writes == writes

    def test_a_replaced_manifest_on_the_published_release_stops(
        self,
        tool: ModuleType,
        half_done: World,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """公開した後に差し替えられた目録は、署名が通っても beta へ広げない"""
        other = tmp_path / "other"
        other.mkdir()
        archive = other / ZIP
        archive.write_bytes(half_done.github.files[ZIP])
        manifest = other / "update.json"
        manifest.write_bytes(tool.update_sign.build_manifest(archive, minimum="0.0.1"))
        tool.update_sign.sign_file(manifest, half_done.key, lambda _prompt: PASSPHRASE)
        half_done.github.files["update.json"] = manifest.read_bytes()
        half_done.github.files["update.json.sig"] = (other / "update.json.sig").read_bytes()
        writes = list(half_done.github.writes)
        capsys.readouterr()
        half_done.answers = ["y"]
        assert half_done.main(tool) == 1
        assert half_done.github.writes == writes
        out = capsys.readouterr().out
        assert "公開はしていない" not in out
        assert f"{TAG} の公開は済んでいる 上の理由を確かめるまで" in out
        # 差し替えられた目録を beta へ広げる手順は出さない
        assert "gh release upload beta" not in out

    def test_without_the_checked_copy_it_prints_what_to_do_by_hand(
        self, tool: ModuleType, half_done: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 手元に写しが無いと打ち直しても同じ所で止まる 手で打つ beta への上げ直しを出さないと、
        # 公開した版の beta の目録が古いまま残る
        for path in (half_done.root / "dist" / "release").rglob("update.json"):
            path.unlink()
        capsys.readouterr()
        writes = list(half_done.github.writes)
        half_done.answers = ["y"]
        assert half_done.main(tool) == 1
        out = capsys.readouterr().out
        assert "公開はしていない" not in out
        assert f"{TAG} の公開は済んでいる 残りは手で次を行う" in out
        assert "gh release upload beta" in out
        assert half_done.github.writes == writes

    def test_a_failed_download_of_the_published_manifest_says_it_is_published(
        self, tool: ModuleType, half_done: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 公開済みの目録を落とせずに止まったとき「公開はしていない」と出すと、リリースする人が
        # 公開済みと気付かず、beta の目録の上げ直しが放っておかれる
        half_done.github.fail_downloads = {"update.json.sig"}
        capsys.readouterr()
        writes = list(half_done.github.writes)
        half_done.answers = ["y"]
        assert half_done.main(tool) == 1
        out = capsys.readouterr().out
        assert "公開はしていない" not in out
        assert f"{TAG} の公開は済んでいる 残りは同じコマンドを打ち直すか" in out
        assert half_done.github.writes == writes

    def test_a_publish_call_that_fails_after_github_published_says_so(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """通信が切れても GitHub の側で公開まで済んでいれば、公開済みとして残りを出す"""
        world.github.edit_result = (True, 1)
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "公開はしていない" not in out
        assert f"{TAG} の公開は済んでいる" in out

    def test_a_publish_call_that_fails_keeps_the_draft_message(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # GitHub の側でも公開されていないのに「公開は済んでいる」と出すと、下書きのままの版を
        # 公開したと思い込み、打ち直さない
        world.github.edit_result = (False, 1)
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "公開はしていない" in out and "公開は済んでいる" not in out

    def test_dry_run_on_a_published_release_writes_nothing(
        self, tool: ModuleType, half_done: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 公開済みの版に --dry-run を打っただけで beta へ目録を上げると、
        # 試しに見たつもりで公開した後の残りが進む
        capsys.readouterr()
        writes = list(half_done.github.writes)
        assert half_done.main(tool, "--dry-run") == 0
        out = capsys.readouterr().out
        assert "[済] v1.2.3 は公開済み" in out and "[残] 公開した後の残り" in out
        assert half_done.github.writes == writes


def _uploads(world: World, tag: str = TAG) -> list[list[str]]:
    """``gh release upload`` で上げたファイルの名前 呼び出しごと"""
    return [
        [Path(path).name for path in args[4:] if not path.startswith("--")]
        for args in world.github.writes
        if args[:4] == ["gh", "release", "upload", tag]
    ]


def _rebuilds(world: World) -> list[list[str]]:
    return [args for args in world.github.writes if args[:3] == ["gh", "run", "rerun"]]


class TestAFalseDetectionByDefender:
    """6 の確かめで Defender に誤検出されたら、普通の失敗と分け、y なら組み直して 4 から続ける

    利用者の機械（見本を送る既定の設定）で通った exe は、ほかの人の機械でも通る見込みが高い
    0.1.3 と 0.1.4 の作り直しの 1 つは、ここで Bearfoos.A!ml として消された
    """

    def test_a_detection_is_rebuilt_on_yes_and_the_clean_build_is_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 誤検出された zip を残して記録しないと Microsoft へ報告する物が無い
        # 組み直した後も前の zip に署名すると、目録の sha256 が下書きの zip と食い違う
        first = world.github.files[ZIP]
        world.detect = [True, False]
        # 組み直す・GL で描けた・公開する
        world.answers = ["y", "y", "y"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert "[誤検出] Defender に誤検出された（1 回目）: Trojan:Win32/Bearfoos.A!ml" in out
        writes = world.github.writes
        assert ["gh", "release", "delete-asset", TAG, ZIP, "-y"] in writes
        assert len(_rebuilds(world)) == 1
        assert len(world.smoked) == 2
        assert world.published
        # 署名したのは組み直した zip
        manifest = json.loads(world.github.files["update.json"])
        assert manifest["package"]["sha256"] == hashlib.sha256(world.github.files[ZIP]).hexdigest()
        assert world.github.files[ZIP] != first
        # 検出された zip は消さずに残し、場所と SHA-256 を記録に書く（Microsoft への報告に使う）
        record = json.loads(
            (world.root / "dist" / "release" / tool.DETECTIONS_NAME).read_text(encoding="utf-8")
        )
        assert record[0]["sha256"] == hashlib.sha256(first).hexdigest()
        assert Path(record[0]["zip"]).read_bytes() == first
        assert record[0]["threats"] == ["Trojan:Win32/Bearfoos.A!ml"]
        assert record[0]["sha256"] in out

    def test_no_to_the_rebuild_question_stops_without_publishing(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # n と答えても止まらないと、誤検出された zip のまま合言葉を尋ねて署名し、公開まで進む
        world.detect = [True]
        world.answers = ["n", "y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "組み直さずに止めた" in out
        assert _rebuilds(world) == [] and not world.published and world.secrets == []

    def test_it_stops_after_the_limit_and_points_to_the_report(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """組み直しても通らない exe はコード署名か報告でしか直らない 上限で尋ねずに止める"""
        folder = world.root / "dist" / "release"
        folder.mkdir(parents=True)
        earlier = [{"version": VERSION, "sha256": str(n)} for n in range(tool.REBUILD_LIMIT)]
        (folder / tool.DETECTIONS_NAME).write_text(json.dumps(earlier), encoding="utf-8")
        world.detect = [True]
        world.answers = ["y", "y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"{tool.REBUILD_LIMIT} 回組み直しても誤検出された" in out
        assert tool.SUBMISSION_URL in out
        assert world.answers == ["y", "y", "y"]
        assert _rebuilds(world) == [] and not world.published

    def test_an_ordinary_failure_does_not_offer_a_rebuild(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """自己診断の [NG] は組み直しても直らない 組み直しを勧めずに止める"""
        world.smoke_result = 1
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "誤検出" not in out and "zip からの確かめが通らない" in out
        assert world.answers == ["y", "y"]
        assert _rebuilds(world) == []

    def test_a_signed_draft_is_not_rebuilt(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """署名した目録が上がった下書きは組み直さない 組み直すと署名と SHA-256 が食い違う"""
        _signed(world, tool, tmp_path)
        world.detect = [True]
        world.answers = ["y", "y", "y"]
        assert world.main(tool, key=False) == 1
        out = capsys.readouterr().out
        assert "署名した目録がある" in out
        assert _rebuilds(world) == []
        assert not any(
            args[:3] == ["gh", "release", "delete-asset"] for args in world.github.writes
        )
        assert not world.published

    @pytest.mark.skipif(sys.platform != "win32", reason="WinError は Windows だけ")
    def test_an_exe_windows_refuses_to_start_is_a_detection(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """隔離された exe を起こすと WinError 225 検出の記録が読めなくても誤検出と見る"""

        def refused(archive: Path, home: Path) -> int:
            raise OSError(22, "ウイルスが含まれている", str(home), tool.VIRUS_WINERROR)

        world.answers = ["n"]
        assert world.main(tool, smoke=refused) == 1
        out = capsys.readouterr().out
        assert "[誤検出]" in out and "exe を起こせない" in out

    def test_an_exe_that_disappeared_is_a_detection(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 隔離されて消えた exe を普通の [NG] と見ると、組み直しを勧めず、
        # 誤検出された zip も記録に残らない
        def quarantined(archive: Path, home: Path) -> int:
            (home / tool_exe()).unlink()
            return 1

        world.answers = ["n"]
        assert world.main(tool, smoke=quarantined) == 1
        assert "展開した exe が消えた" in capsys.readouterr().out

    def test_a_detection_after_a_passing_check_still_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """確かめが通った直後に隔離されることがある 通っても記録が増えていれば出さない"""

        def passes_then_detected(archive: Path, home: Path) -> int:
            world.detect = [True]
            world.smoke(archive, home)
            return 0

        world.answers = ["n", "y", "y"]
        assert world.main(tool, smoke=passes_then_detected) == 1
        assert "[誤検出]" in capsys.readouterr().out
        assert not world.published

    def test_other_detections_are_not_taken_for_ours(self, tool: ModuleType) -> None:
        """前からある・ほかのファイルの検出の記録は数えない"""
        assert tool.ours({"resources": ["file:_C:\\x\\Sashimono\\Sashimono.exe"]})
        assert not tool.ours({"resources": ["file:_C:\\Downloads\\crack.exe"]})
        assert not tool.ours({})


class TestTheCheckAndSignature:
    def test_a_failed_self_check_stops_before_signing(self, tool: ModuleType, world: World) -> None:
        # 確かめが落ちても止まらないと、自己診断の通らない zip に合言葉を尋ねて署名し、公開を尋ねる
        world.smoke_result = 1
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert world.secrets == [] and not world.published

    def test_no_to_the_gl_question_stops(self, tool: ModuleType, world: World) -> None:
        # GL で描けていないと答えても進むと、プレビューに絵が出ない zip に署名して公開を尋ねる
        world.answers = ["n", "y"]
        assert world.main(tool) == 1
        assert world.secrets == [] and not world.published

    def test_skip_launch_does_not_start_the_app(self, tool: ModuleType, world: World) -> None:
        # --skip-launch でもアプリを起こすと、窓を閉じるまで道具が先へ進まない
        world.answers = ["n"]
        assert world.main(tool, "--skip-launch") == 0
        assert world.launched == [] and world.smoked

    def test_a_signed_draft_is_verified_and_not_signed_again(
        self, tool: ModuleType, world: World, tmp_path: Path
    ) -> None:
        # 上げ終えた目録を確かめずに作り直すと、打ち直すたびに合言葉を尋ね、--key を外した打ち直しは
        # 「署名する鍵が要る」で止まる
        _signed(world, tool, tmp_path)
        world.answers = ["y", "y"]
        assert world.main(tool, key=False) == 0
        assert world.secrets == []
        assert world.published

    def test_a_bad_signature_on_the_draft_stops(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 下書きの壊れた署名を通すと、配った版がどれも信じない目録を公開し、全員の自動更新が止まる
        _signed(world, tool, tmp_path)
        world.github.files["update.json.sig"] = b"AAAA\n"
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "下書きの目録が通らない" in capsys.readouterr().out
        assert not world.published

    def test_a_wrong_passphrase_stops_without_uploading(
        self, tool: ModuleType, world: World
    ) -> None:
        # 合言葉を打ち間違えたときに止まらないと、署名できていない目録を下書きへ上げようとする
        world.passphrase = "違う合言葉"
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert world.github.writes == []

    def test_publish_checks_the_stable_url(
        self, tool: ModuleType, world: World, tmp_path: Path
    ) -> None:
        """公開しても固定の URL が古い版のままなら、知らせて非 0 で終わる"""
        old = tmp_path / "old"
        old.mkdir()
        archive = old / "SashimonoEdit-1.0.0-windows-x64.zip"
        archive.write_bytes(_zip_bytes("1.0.0"))
        world.latest = tool.update_sign.build_manifest(archive)
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert world.published
        # 公開の前に前の版を 1 回読み、公開した後は決めた回数だけ見直す
        assert len(world.fetched) == 1 + tool.LATEST_TRIES


class TestAPythonChange:
    """前に公開した版から Python が変わる版は、公開を尋ねる前に目立つ注意を出す

    変わる版では字幕起こしと AI 連携を入れた人が全員入れ直しになる 道具はリリースノートを
    書かないので、先頭に書いたかを人に確かめさせる 出さないと、知らせずに配ってしまう
    """

    def _published_before(self, tool: ModuleType, world: World, tmp_path: Path, abi: str) -> None:
        """固定の URL が、``abi`` で組んだ 1.0.0 の目録を返す形にする"""
        old = tmp_path / "old"
        old.mkdir()
        archive = old / "SashimonoEdit-1.0.0-windows-x64.zip"
        archive.write_bytes(_zip_bytes("1.0.0", abi=abi))
        world.latest = tool.update_sign.build_manifest(archive)

    def test_a_changed_python_is_warned_before_the_question(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Python が変わる版で注意を出さないと、字幕起こしと AI 連携を入れた人の入れ直し（合わせて
        # 2 GB を超える）をリリースノートに書かないまま公開する
        self._published_before(tool, world, tmp_path, "cp313")
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert "[注意] Python が変わる cp313（1.0.0）→ cp314（1.2.3）" in out
        assert "リリースノートの先頭" in out
        assert not world.published

    def test_the_same_python_says_nothing(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Python が同じ版にも注意を出すと、入れ直しの要らない版でも
        # リリースノートに入れ直しの案内を書かせる
        self._published_before(tool, world, tmp_path, "cp314")
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        assert "Python が変わる" not in capsys.readouterr().out

    def test_an_unreadable_previous_release_is_said(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """初めての公開などで前の目録が読めないときも黙らない 変わる版を確かめずに出さない"""

        def unreachable(url: str) -> bytes:
            world.fetched.append(url)
            raise OSError("404")

        world.fetch = unreachable  # type: ignore[method-assign]
        world.answers = ["y", "n"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert "Python が変わるかを確かめられない" in out
        assert not world.published

    def _manifest(self, tool: ModuleType, folder: Path, version: str, abi: str) -> bytes:
        folder.mkdir(parents=True, exist_ok=True)
        archive = folder / f"SashimonoEdit-{version}-windows-x64.zip"
        archive.write_bytes(_zip_bytes(version, abi=abi))
        data: bytes = tool.update_sign.build_manifest(archive)
        return data

    @pytest.mark.parametrize(
        ("beta_abi", "expected"),
        [("cp315", ""), ("cp314", "cp314（1.3.0b1）→ cp315（1.3.0b2）"), (None, "cp313（1.2.3）")],
    )
    def test_a_beta_compares_with_the_beta_first(
        self, tool: ModuleType, tmp_path: Path, beta_abi: str | None, expected: str
    ) -> None:
        """ベータを受け取る人が持っているのは beta の版 正式版と比べると、ベータで既に上げた
        Python を毎回「変わる」と言い、ベータで初めて上げる時は黙る beta が無ければ正式版と比べる
        """
        pages = {tool.STABLE_MANIFEST_URL: self._manifest(tool, tmp_path / "s", "1.2.3", "cp313")}
        if beta_abi is not None:
            pages[tool.BETA_MANIFEST_URL] = self._manifest(
                tool, tmp_path / "b", "1.3.0b1", beta_abi
            )
        asked: list[str] = []

        def fetch(url: str) -> bytes:
            asked.append(url)
            if url not in pages:
                raise OSError("404")
            return pages[url]

        mine = tmp_path / "mine" / "update.json"
        mine.parent.mkdir()
        mine.write_bytes(self._manifest(tool, tmp_path / "m", "1.3.0b2", "cp315"))
        release = tool.Release(version="1.3.0b2", fetch=fetch, manifest=mine)
        text = release.python_change()
        assert asked[0] == tool.BETA_MANIFEST_URL
        if expected:
            assert expected in text
        else:
            assert text == ""

    def test_a_release_compares_only_with_the_stable_one(self, tool: ModuleType) -> None:
        # 正式版を beta の目録とも比べると、ベータで既に上げた Python と比べて黙り、
        # 正式版の人が入れ直しになる版に注意が出ない
        assert tool.previous_manifest_urls(False) == (tool.STABLE_MANIFEST_URL,)
        assert tool.previous_manifest_urls(True) == (
            tool.BETA_MANIFEST_URL,
            tool.STABLE_MANIFEST_URL,
        )

    def test_the_draft_notes_use_the_same_order(self, tool: ModuleType) -> None:
        """下書きの本文（release.yml）は依存を入れないジョブで作るので、この道具を呼べない
        比べる目録の順が食い違うと、道具は黙るのに本文には注意が出る（またはその逆）
        """
        from sashimono.links import REPOSITORY_URL

        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        base = r'"https://github\.com/\$GH_REPO/([^"]+)"'
        stable = re.search(rf"previous=\({base}\)", workflow)
        beta = re.search(rf'previous=\({base} "\$\{{previous\[@\]\}}"\)', workflow)
        assert stable is not None and beta is not None
        # ベータのときだけ前へ足す
        guard = workflow.rfind('if [ "${#pre[@]}" -gt 0 ]; then', 0, beta.start())
        assert guard >= 0 and stable.end() < guard
        in_workflow_beta = (
            f"{REPOSITORY_URL}/{beta.group(1)}",
            f"{REPOSITORY_URL}/{stable.group(1)}",
        )
        assert tool.previous_manifest_urls(True) == in_workflow_beta
        assert tool.previous_manifest_urls(False) == (f"{REPOSITORY_URL}/{stable.group(1)}",)


class TestReusedManifestsFollowTheArguments:
    """前に作った目録を使い回すときは、今の引数で作り直した物と全部の項目を比べる

    版と zip だけを見ると、--minimum を変えて打ち直したときに古い minimum の目録を通す
    """

    def test_a_draft_manifest_with_another_minimum_stops(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # --minimum を変えて打ち直したのに前の目録を通すと、古い minimum で署名した目録を公開する
        _signed(world, tool, tmp_path)
        world.answers = ["y", "y"]
        assert world.main(tool, "--minimum", "0.3.0") == 1
        out = capsys.readouterr().out
        assert "minimum が 0.2.1（今は 0.3.0）" in out
        assert f"gh release delete-asset {TAG} update.json -y" in out
        assert f"gh release delete-asset {TAG} update.json.sig -y" in out
        assert "公開はしていない" in out
        # 道具は消さない・上げない・公開しない
        assert world.github.writes == [] and world.secrets == []

    def test_other_items_are_compared_too(
        self, tool: ModuleType, world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # minimum のほかの項目（notes_url など）の違いを見逃すと、今の引数と違う目録を公開する
        _signed(world, tool, tmp_path, notes_url="https://example.invalid/notes")
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "notes_url が https://example.invalid/notes" in capsys.readouterr().out
        assert not world.published

    def test_a_local_signed_copy_with_another_minimum_is_signed_again(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """上げる所で落ちて手元に残った目録も、引数が変われば作り直して署名し直す"""
        world.github.fail_uploads = {"update.json"}
        world.answers = ["y"]
        assert world.main(tool) == 1
        assert len(world.secrets) == 1
        world.github.fail_uploads = set()
        world.answers = ["n"]
        assert world.main(tool, "--minimum", "0.3.0") == 0
        assert len(world.secrets) == 2
        uploaded = tool.parse_manifest(world.github.files["update.json"])
        assert uploaded.minimum == "0.3.0"

    def test_resuming_with_another_minimum_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 引数の違いを言わずに止まると、前と同じ引数で打ち直せば続けられることが分からない
        # 手で打つ beta への上げ直しを出すと、今の引数で確かめていない目録を広げる
        world.github.beta_release = True
        world.github.fail_uploads = {"beta"}
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        world.github.fail_uploads = set()
        writes = list(world.github.writes)
        capsys.readouterr()
        world.answers = ["y"]
        assert world.main(tool, "--minimum", "0.3.0") == 1
        out = capsys.readouterr().out
        assert "前と同じ引数で打ち直す" in out and "minimum が 0.2.1（今は 0.3.0）" in out
        assert "公開はしていない" not in out and "gh release upload beta" not in out
        assert world.github.writes == writes

    def test_the_minimum_defaults_to_the_oldest_swappable_version(
        self, tool: ModuleType, world: World
    ) -> None:
        """--minimum を付け忘れても、0.2.0 以前の版に失敗する入れ替えを試させない（#279）"""
        world.answers = ["y"]
        assert world.main(tool) == 0
        uploaded = tool.parse_manifest(world.github.files["update.json"])
        assert uploaded.minimum == tool.OLDEST_SWAPPABLE == "0.2.1"

    @pytest.mark.parametrize("minimum", ["0.0.0", "0.2.0"])
    def test_a_minimum_below_the_oldest_swappable_version_is_refused(
        self, tool: ModuleType, world: World, minimum: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """下げる指定は署名の前に断る 古い版が失敗する目録を作らない"""
        with pytest.raises(SystemExit) as stopped:
            world.main(tool, "--minimum", minimum)
        assert stopped.value.code == 2
        assert "#279" in capsys.readouterr().err
        assert world.github.writes == [] and world.secrets == []

    def test_differences_cover_every_item_of_the_manifest(self, tool: ModuleType) -> None:
        """目録に項目を足しても比べ漏れない 型から数える"""
        base = tool.Manifest(
            schema=1,
            version=VERSION,
            minimum="0.0.0",
            python_abi="cp314",
            notes_url="n",
            package=tool.PackageInfo("u", 1, "s"),
        )
        names = [item.name for item in dataclasses.fields(tool.Manifest) if item.name != "package"]
        for name in names:
            changed = dataclasses.replace(base, **{name: 2 if name == "schema" else "x"})
            assert tool.manifest_differences(changed, base)[0].startswith(f"{name} が ")
        for part in ("url", "size", "sha256"):
            value: object = 2 if part == "size" else "x"
            package = dataclasses.replace(base.package, **{part: value})
            changed = dataclasses.replace(base, package=package)
            assert tool.manifest_differences(changed, base)[0].startswith(f"package.{part} が ")
        assert tool.manifest_differences(base, base) == []


class TestDryRun:
    def test_it_writes_nothing_and_lists_what_is_left(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # --dry-run でタグ・上げる・確かめ・署名のどれかを行うと、
        # 様子を見るだけのつもりでタグや下書きが変わる
        world.answers = ["y", "y"]
        assert world.main(tool, "--dry-run") == 0
        out = capsys.readouterr().out
        assert world.github.writes == []
        assert world.smoked == [] and world.launched == [] and world.secrets == []
        # 落とすのはソースの索引を標準出力へ読むだけ ファイルには落とさない
        downloads = [a for a in world.github.calls if a[:3] == ["gh", "release", "download"]]
        assert downloads and all(a[-2:] == ["--output", "-"] for a in downloads)
        assert not (world.root / "dist").exists()
        assert f"[済] {TAG} は push 済み" in out
        assert "[済] Release（v1.2.3） が success" in out
        assert f"[済] {SOURCES_TAG} に索引（sources-manifest.json）の載せたソースが全部ある" in out
        assert "[残] zip を落とす" in out
        assert "[残] 目録を作り" in out
        assert "[残] 要約を出して" in out
        assert world.answers == ["y", "y"]

    def test_it_reports_a_missing_prerequisite_and_goes_on(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # --dry-run が前提の欠けで止まると、後の段（下書きのソースなど）の様子が見られない
        world.github.branch = "phase/x"
        assert world.main(tool, "--dry-run") == 1
        out = capsys.readouterr().out
        assert "[NG] 手元が main でない" in out and f"[済] {SOURCES_TAG} に索引" in out
        assert world.github.writes == []

    def test_without_a_tag_it_says_the_tag_would_be_made(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # タグの無い版の --dry-run でタグを打つと、試しに見ただけで push され、
        # Release の組み立てが走る
        world.github.remote_tag = None
        world.github.draft = None
        world.github.runs["release.yml"] = []
        assert world.main(tool, "--dry-run") == 0
        out = capsys.readouterr().out
        assert f"[残] {TAG} を aaaaaaa に打って push する" in out
        assert "[残] 下書き" in out
        assert world.github.writes == []


def test_the_main_entry_has_no_flag_that_skips_the_question(tool: ModuleType) -> None:
    """確かめを全部飛ばす旗を足すと、公開を機械に任せられてしまう"""
    with pytest.raises(SystemExit):
        tool.main([VERSION, "--yes"])


def _dotted(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


class TestThePythonInTheZip:
    """zip に入った Python が下限より古ければ、署名と公開の前に止める（#410）

    0.2.2 は脆弱性の修正（3.14.8）が出た後に 3.14.7 で組まれ、そのまま配られた 組み立てた
    機械の Python ではなく、zip の中の DLL を読んで見る
    """

    def test_an_old_python_stops_before_signing(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """下限の 1 つ前の修正版で組んだ zip は、自己診断・署名・公開まで進まない

        通すと、直っていない ssl や zipfile を全員の手元へ自動更新で配る
        """
        minimum = minimum_python()
        old = just_below(minimum)
        world.github.files[ZIP] = _zip_bytes(python=old)
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert f"Python {_dotted(old)} は下限 {_dotted(minimum)}" in out
        assert world.smoked == [] and world.secrets == []
        assert not world.published

    def test_a_zip_without_a_readable_python_stops(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """版の読めない zip も止める 通すと DLL の形が変わった日から黙って確かめなくなる"""
        path_like = io.BytesIO()
        source = zipfile.ZipFile(io.BytesIO(world.github.files[ZIP]))
        with source, zipfile.ZipFile(path_like, "w") as archive:
            for name in source.namelist():
                if not name.endswith("python314.dll"):
                    archive.writestr(name, source.read(name))
        world.github.files[ZIP] = path_like.getvalue()
        assert world.main(tool) == 1
        assert "Python の版が読めない" in capsys.readouterr().out
        assert world.secrets == [] and not world.published

    def test_the_minimum_or_newer_goes_on(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """下限ちょうどより新しい修正版も通す 次の修正版が出るたびに止まると出せない"""
        major, minor, micro = minimum_python()
        newer = (major, minor, micro + 1)
        world.github.files[ZIP] = _zip_bytes(python=newer)
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert f"zip に入った Python は {_dotted(newer)}" in capsys.readouterr().out
        assert world.published

    def test_a_dry_run_counts_an_old_python(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """試しに見たときも [NG] として数える 本番で初めて気付くと、タグを打った後になる"""
        old = _zip_bytes(python=just_below(minimum_python()))
        world.github.files[ZIP] = old
        folder = world.root / "dist" / "release"
        folder.mkdir(parents=True)
        (folder / ZIP).write_bytes(old)
        assert world.main(tool, "--dry-run") == 1
        assert "[NG] zip に入った Python" in capsys.readouterr().out
        assert world.github.writes == []


class TestLinuxPreview:
    """Linux の試験版（tar.gz #688）も、下書きの物を照らしてから公開する"""

    def test_a_draft_without_it_is_not_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # リリースノートは tar.gz へ直に飛ぶリンクを張る 欠けたまま公開すると 404 になる
        del world.github.files[TAR]
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert f"下書きに Linux の試験版 {TAR} が無い" in capsys.readouterr().out
        assert not world.published

    def test_a_bill_for_another_archive_is_not_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 前の組み立ての一覧が残った下書きを公開すると、配った tar.gz と違う一覧を配る
        world.github.files[LINUX_BOM] = _bill(b"another archive")
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        assert "SHA-256 が下書きの tar.gz と違う" in capsys.readouterr().out
        assert not world.published

    def test_an_archive_of_another_version_is_not_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 名前だけ新しい版で中身が前の版だと、入れた人は毎回「新しい版があります」と言われる
        def older(archive: Path) -> bytes:
            bill = json.loads(_bill(archive.read_bytes()))
            if archive.name == TAR:
                bill["metadata"]["component"]["version"] = "1.2.2"
            return json.dumps(bill).encode()

        world.github.files[LINUX_BOM] = older(_written(world.root / TAR, TAR_BYTES))
        world.answers = ["y", "y"]
        assert world.main(tool, bill=older) == 1
        assert f"{TAR} の中の版が 1.2.2" in capsys.readouterr().out
        assert not world.published

    def test_its_sources_are_checked_before_the_tag(
        self, tool: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 見ないと、Linux だけの部品の入手先が消えたのに、組み立てを待った後の 5 で初めて止まる
        seen: list[str] = []

        def check(sources: Iterable[Any]) -> list[str]:
            seen.extend(source.name for source in sources)
            return []

        monkeypatch.setattr(tool.collect_sources, "check_urls", check)
        assert tool.Release(version=VERSION).reach() == []
        assert {"alsa-lib", "GnuTLS", "GMP"} <= set(seen)


def _written(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


class TestBill:
    """部品の一覧（SBOM #517） 下書きの一覧を zip から作り直して照らし、違えば公開しない"""

    def test_a_draft_without_a_bill_gets_one_made_from_the_zip(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """一覧の無い下書き（一覧を作る前の run の物）で止めると、組み直さないと出せない

        手元で zip から作って上げて進む
        """
        world.github.bill_follows_zip = False
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert world.github.files[BOM] == _bill(world.github.files[ZIP])
        assert "作って上げた" in capsys.readouterr().out
        assert world.published

    def test_a_bill_for_another_zip_is_not_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """前の zip の一覧が残った下書きを公開すると、配った物と違う一覧を配る"""
        world.github.files[BOM] = _bill(b"another zip")
        world.answers = ["y", "y"]
        assert world.main(tool) == 1
        out = capsys.readouterr().out
        assert "zip から作り直した物と違う" in out
        assert "SHA-256 が下書きの zip と違う" in out
        assert f"gh release delete-asset {TAG} {BOM} -y" in out
        assert world.secrets == [] and not world.published

    def test_a_zip_that_cannot_be_listed_is_not_published(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """足し忘れ・版違いで一覧を作れない zip は、一覧の無いまま出さない"""

        def broken(archive: Path) -> bytes:
            raise tool.sbom.BomError(["av.libs/libnew.dll がどの部品の物か決まっていない"])

        world.answers = ["y", "y"]
        assert world.main(tool, bill=broken) == 1
        out = capsys.readouterr().out
        assert "部品の一覧（SBOM）を作れない" in out
        assert "libnew.dll" in out
        assert not world.published

    def test_the_summary_names_the_parts_that_changed(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """前に公開した版の一覧と比べ、公開の前に部品の出入りを見せる 止めはしない"""
        before = json.loads(_bill(b"previous zip"))
        before["metadata"]["component"]["version"] = "1.2.2"
        before["components"].append({"name": "外した部品", "version": "1.0"})
        world.previous = json.dumps(before).encode()
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        out = capsys.readouterr().out
        assert "部品      1.2.2 から: 外した: 外した部品 1.0" in out
        assert "部品      1.2.2 から: 版が変わった: 部品" in out
        assert world.published

    @pytest.mark.parametrize(
        "previous",
        [
            b'{"metadata": null, "components": []}',
            b"[]",
            b'{"metadata": {}, "components": [1]}',
        ],
    )
    def test_a_broken_previous_bill_does_not_stop(
        self,
        tool: ModuleType,
        world: World,
        capsys: pytest.CaptureFixture[str],
        previous: bytes,
    ) -> None:
        """参考に見せるだけの前の一覧の崩れで落ちると、正しい版を公開できなくなる"""
        world.previous = previous
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert "前に公開した版の部品の一覧を読めず" in capsys.readouterr().out
        assert world.published

    def test_a_previous_bill_without_hashes_is_still_compared(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """版は読めてハッシュの欄だけが空の前の一覧を読めない扱いにすると、部品の出入りを見せずに
        公開する ハッシュ無しとして比べ、止めずに進む
        """
        world.previous = (
            b'{"metadata": {"component": {"version": "1.2.2"}},'
            b' "components": [{"name": "x", "components": [{"name": "a.dll", "hashes": []}]}]}'
        )
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert "部品      1.2.2 から: 外した: x" in capsys.readouterr().out
        assert world.published

    def test_an_unreadable_previous_bill_does_not_stop(
        self, tool: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """初めて一覧を添付する版では前の一覧が無い ここで止めると 0.2.7 を出せない"""
        world.answers = ["y", "y"]
        assert world.main(tool) == 0
        assert "前に公開した版の部品の一覧を読めず" in capsys.readouterr().out
        assert world.published
