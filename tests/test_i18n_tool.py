"""言語の表の道具（tools/i18n.py #578） 文言の取り出しと、抜けと古さの数え"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from sashimono.core.i18n import Pack

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("i18n_tool", ROOT / "tools" / "i18n.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["i18n_tool"] = module
    spec.loader.exec_module(module)
    return module


def _source(tool: ModuleType, tmp_path: Path, code: str) -> Any:
    (tmp_path / "pkg").mkdir(exist_ok=True)
    (tmp_path / "pkg" / "screen.py").write_text(code, encoding="utf-8")
    return tool.extract(tmp_path / "pkg")


class TestExtract:
    def test_tr_and_tr_later_texts_are_collected(self, tool: ModuleType, tmp_path: Path) -> None:
        # 壊れると、訳す文言が元の表から漏れ、抜けとして数えられないまま日本語で出る
        source = _source(
            tool,
            tmp_path,
            'CHOICES = (tr_later("黒"),)\n'
            "def build(n):\n"
            '    tr("設定")\n'
            '    tr("{count} 本", count=n)\n'
            "    tr(CHOICES[0])\n",
        )
        assert set(source.messages) == {"黒", "設定", "{count} 本"}
        assert source.messages["設定"] == {"screen.py"}
        assert source.problems == []

    def test_fill_later_texts_are_collected(self, tool: ModuleType, tmp_path: Path) -> None:
        # 壊れると、取り消しの名前の形が元の表から漏れ、英語の〔元に戻す: …〕に日本語が出る
        # 値を渡さない形（モジュールの頭で形だけ覚える書き方）は誤りとして数えない
        source = _source(
            tool,
            tmp_path,
            'FORM = fill_later("{path} を開けない")\n'
            "def label(n):\n"
            '    return fill_later("{count} 本を移動", count=n)\n',
        )
        assert set(source.messages) == {"{path} を開けない", "{count} 本を移動"}
        assert source.problems == []

    def test_fill_later_with_wrong_names_is_a_problem(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        # 壊れると、埋める名前を書き損じた取り消しの名前が、出す所で照らせず日本語で残る
        source = _source(tool, tmp_path, 'def f(n):\n    fill_later("{count} 本", total=n)\n')
        assert any("合わない" in problem.text for problem in source.problems), source.problems

    @pytest.mark.parametrize(
        ("code", "found"),
        [
            ('X = tr("設定")\n', "モジュールの頭"),
            ('def f(n):\n    tr(f"{n} 本")\n', "f 文字列"),
            ('def f(n):\n    tr("{count} 本", total=n)\n', "合わない"),
            ('def f():\n    tr("{count} 本")\n', "値を渡していない"),
            ('def f(n):\n    tr("{} 本", n=n)\n', "{名前} の形"),
            ("def f(x):\n    tr_later(x)\n", "そのまま書く"),
            ('def f(text=tr("設定")):\n    return text\n', "モジュールの頭"),
            ('@mark(tr("設定"))\ndef f():\n    pass\n', "モジュールの頭"),
            ('class A:\n    def f(self, text=tr("設定")):\n        pass\n', "モジュールの頭"),
        ],
        ids=[
            "module-level",
            "f-string",
            "names",
            "no-values",
            "positional",
            "later-variable",
            "default-argument",
            "decorator",
            "method-default",
        ],
    )
    def test_mistakes_are_problems(
        self, tool: ModuleType, tmp_path: Path, code: str, found: str
    ) -> None:
        # 壊れると、#579 で文言を移す人の書き損じが、英語の画面で日本語や例外になるまで気付けない
        source = _source(tool, tmp_path, code)
        assert any(found in problem.text for problem in source.problems), source.problems


class TestCount:
    def test_missing_and_stale_after_the_source_changes(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        # 版が上がって元の文を直すと、古い訳 1 件と抜け 1 件になる 数え違えると訳の直し漏れが残る
        source = _source(
            tool, tmp_path, 'def f():\n    tr("保存する")\n    tr("開く")\n    tr("閉じる")\n'
        )
        pack = Pack(
            "en",
            "English",
            {"保存": "Save", "開く": "Open", "消す": "Delete"},
            tmp_path / "en.json",
        )
        counted = tool.count(pack, source)
        assert counted.translated == 1
        assert set(counted.missing) == {"保存する", "閉じる"}
        assert set(counted.stale) == {"保存", "消す"}
        lines = tool.report([counted], source, detail=True)
        assert any("直した先の候補" in line and "保存する" in line for line in lines)

    def test_the_bundled_tables_are_complete(self, tool: ModuleType) -> None:
        # 壊れると、tr に通した文言が英語の画面で日本語のまま出る（verify と CI も同じ所で落ちる）
        assert tool.check([], detail=False) == 0

    def test_no_bundled_table_fails(
        self, tool: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 壊れると、本体の言語の表（locales/en）を消しても検査と verify が通り、英語の画面が
        # 黙って日本語に戻る
        monkeypatch.setattr(tool, "bundled_packs", lambda: ([], []))
        assert tool.check([], detail=False) != 0
        assert "1 つも無い" in capsys.readouterr().out

    def test_a_placed_pack_is_counted_without_failing(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 壊れると、作りかけの言語パックを数えたいだけの人の道具が落ちる
        path = tmp_path / "fr.json"
        path.write_text(
            json.dumps(
                {
                    "format": 1,
                    "language": "fr",
                    "name": "Français",
                    "messages": {"設定": "Réglages"},
                }
            ),
            encoding="utf-8",
        )
        assert tool.check([path], detail=False) == 0
        assert "fr（Français）: 訳 1" in capsys.readouterr().out

    def test_an_unreadable_pack_fails(self, tool: ModuleType, tmp_path: Path) -> None:
        # 壊れると、読めない言語パックを「抜け 0」と見せてしまう
        path = tmp_path / "broken.json"
        path.write_text("{", encoding="utf-8")
        assert tool.check([path], detail=False) == 1


class TestTemplate:
    def test_only_missing_texts_of_some_files(self, tool: ModuleType, tmp_path: Path) -> None:
        # 壊れると、画面のまとまりごとに訳を足す人が、自分の分の抜けだけを取り出せない
        out = tmp_path / "t.json"
        assert (
            tool.write_template(
                "en",
                out,
                name="English",
                start=None,
                missing=True,
                files=["ui/preferences_dialog.py"],
            )
            == 0
        )
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["language"] == "en"
        assert data["messages"] == {}

    def test_japanese_has_no_template(self, tool: ModuleType, tmp_path: Path) -> None:
        # 壊れると、日本語の言語パックを作れるように見え、置くと飛ばされて迷う
        assert (
            tool.write_template(
                "ja", tmp_path / "ja.json", name="", start=None, missing=False, files=[]
            )
            == 1
        )
