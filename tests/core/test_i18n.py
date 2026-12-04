"""画面の文言を言語の表から引く仕組みと、言語パックの読み込み（#577 #578）

PySide6 を読まずに通ることも見る コア層・CLI からも同じ引き方で使うため
"""

from __future__ import annotations

import json
import os
import pickle
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sashimono.core import i18n
from sashimono.core.i18n import (
    FILE_LIMIT,
    Catalog,
    Filled,
    PackError,
    field_names,
    fill_later,
    language_value,
    read_pack,
    scan,
    suggested_language,
    tr,
    tr_error,
    tr_filled,
    tr_later,
    use_language,
    using,
)

ROOT = Path(__file__).resolve().parents[2]


def _write(path: Path, messages: dict[str, str], **header: object) -> Path:
    data: dict[str, object] = {"format": 1, "language": "en", "name": "English"}
    data.update(header)
    data["messages"] = messages
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _catalog(messages: dict[str, str]) -> Catalog:
    return Catalog("en", "English", messages)


class TestTr:
    def test_a_missing_text_comes_out_in_japanese(self) -> None:
        # 壊れると、訳の無い文言が空や例外になり、移していない画面が崩れる
        with using(_catalog({"保存": "Save"})):
            assert tr("保存") == "Save"
            assert tr("開く") == "開く"

    def test_without_a_language_the_source_comes_back(self) -> None:
        # 壊れると、日本語のままの今の利用者の画面が変わる
        with using(None):
            assert tr("保存") == "保存"
            assert tr("{count} 本", count=3) == "3 本"

    def test_values_fill_the_translation(self) -> None:
        # 壊れると、英語の画面に数の入らない文言が出る
        with using(_catalog({"{count} 本": "{count} clips"})):
            assert tr("{count} 本", count=3) == "3 clips"

    def test_a_broken_translation_falls_back_to_japanese(self) -> None:
        # 壊れると、言語パックの書き損じ 1 つで画面を開くたびに例外で落ちる
        with using(_catalog({"{count} 本": "{counts} clips {"})):
            assert tr("{count} 本", count=3) == "3 本"

    def test_braces_are_kept_without_values(self) -> None:
        # 壊れると、波括弧を含む文言（JSON の例など）を出すだけで例外になる
        with using(_catalog({})):
            assert tr("{ } の形") == "{ } の形"

    def test_tr_later_only_marks(self) -> None:
        # 壊れると、モジュールの頭の定数が読まれた時点の言語で固まる
        with using(_catalog({"黒": "Black"})):
            assert tr_later("黒") == "黒"
            assert tr(tr_later("黒")) == "Black"


class TestFilled:
    """埋め込んで作った日本語を、出す所で訳す（取り消しの名前など #579）"""

    def test_the_value_stays_japanese_in_every_language(self) -> None:
        # 壊れると、英語を選んだ人の取り消しの名前が英語で積まれ、AI へ送る履歴の名前が
        # 日本語の人と食い違う（AI の読みと人の画面が合わなくなる）
        with using(_catalog({"{count} 本を移動": "Move {count} clip(s)"})):
            label = fill_later("{count} 本を移動", count=3)
        assert label == "3 本を移動"
        assert json.loads(json.dumps({"label": label})) == {"label": "3 本を移動"}

    def test_a_filled_text_is_translated_where_it_is_shown(self) -> None:
        # 壊れると、英語の画面の〔元に戻す: …〕に日本語の名前が出る
        label = fill_later("{count} 本をトリム", count=2)
        with using(_catalog({"{count} 本をトリム": "Trim {count} clip(s)"})):
            assert tr_filled(label) == "Trim 2 clip(s)"
        with using(None):
            assert tr_filled(label) == "2 本をトリム"

    def test_the_form_travels_with_the_text(self) -> None:
        # 壊れると、取り消しの履歴を写した・別のプロセスへ送った名前が訳されなくなる
        label = fill_later("{count} 本をトリム", count=2)
        copied = pickle.loads(pickle.dumps(label))
        assert isinstance(copied, Filled) and copied == label
        with using(_catalog({"{count} 本をトリム": "Trim {count} clip(s)"})):
            assert tr_filled(copied) == "Trim 2 clip(s)"

    def test_a_format_spec_is_kept_in_the_translation(self) -> None:
        # 壊れると、速度の 150% が英語の画面だけ 150.0% と出る
        label = fill_later("再生速度を変更: {percent:g}%", percent=150.0)
        with using(_catalog({"再生速度を変更: {percent:g}%": "Change speed: {percent:g}%"})):
            assert tr_filled(label) == "Change speed: 150%"

    def test_a_marked_text_is_looked_up_directly(self) -> None:
        # 壊れると、埋め込みの無い取り消しの名前（「クリップを分割」など）が訳されない
        with using(_catalog({"クリップを分割": "Split clip"})):
            assert tr_filled(tr_later("クリップを分割")) == "Split clip"

    def test_a_nested_label_is_translated_but_names_are_not(self) -> None:
        # 壊れると、「ぼかしを追加」の「ぼかし」が日本語で残る あるいは本人が付けた
        # 名前（トラックの名前・AviUtl のスクリプトの名前）まで表で訳され、名前が勝手に変わる
        added = fill_later("{label}を追加", label=tr_later("ぼかし"))
        named = fill_later("トラックを追加: {name}", name="ぼかし")
        catalog = _catalog(
            {
                "{label}を追加": "Add {label}",
                "ぼかし": "Blur",
                "トラックを追加: {name}": "Add track: {name}",
            }
        )
        with using(catalog):
            assert tr_filled(added) == "Add Blur"
            assert tr_filled(named) == "Add track: ぼかし"

    def test_an_unmarked_name_is_never_reshaped(self) -> None:
        # 壊れると、印の無い名前（「プレビューで位置を変更」）が、形を 1 度使った後だけ
        # 「Change プレビューで位置」のように崩れ、セッションの途中から表示が変わる（PR #584）
        catalog = _catalog({"{label}を変更": "Change {label}", "{name} を変更": "Change {name}"})
        with using(catalog):
            before = tr_filled("なにかの位置を変更")
            fill_later("{label}を変更", label="不透明度")
            fill_later("{name} を変更", name="opacity")
            after = tr_filled("なにかの位置を変更")
            ai_label = tr_filled("クリップのopacity を変更")
        assert before == after == "なにかの位置を変更"
        assert ai_label == "クリップのopacity を変更"

    def test_untranslated_or_broken_translations_come_back_as_they_are(self) -> None:
        # 壊れると、訳の無い名前や、訳の形の書き損じで画面に例外や崩れた文が出る
        label = fill_later("{count} 行を消す", count=4)
        with using(_catalog({"{count} 行を消す": "Delete {count} {missing}"})):
            assert tr_filled(label) == "4 行を消す"
        with using(_catalog({})):
            assert tr_filled(label) == "4 行を消す"
            assert tr_filled("AI: 字幕を整えて") == "AI: 字幕を整えて"


class TestForms:
    """値を渡さずに覚えた形 別のプロセスから文字だけで届く文を照らす"""

    def test_a_form_can_be_learned_without_filling(self) -> None:
        # 壊れると、子のプロセスで作った書き出しの失敗の文が、親の窓で訳されない
        form = fill_later("出力 {path} を開けない（{error}）")
        assert form == "出力 {path} を開けない（{error}）"
        text = form.format(path="a.mp4", error="denied")
        with using(_catalog({form: "Cannot open {path} ({error})"})):
            assert tr_filled(text) == "Cannot open a.mp4 (denied)"

    def test_the_narrower_form_wins_whatever_the_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、名前の長い埋め込みを持つ広い形が先に当たり、「場面: 3 本」のような名前の
        # 中に別の形を読み込んで崩す 覚えた順でも結果が変わる
        wide = "{label}: {count} 件目"
        narrow = "シーンを置く: {name}"
        catalog = _catalog({wide: "{label}: item {count}", narrow: "Place scene: {name}", "x": "x"})
        results = []
        for order in ((wide, narrow), (narrow, wide)):
            monkeypatch.setattr(i18n, "_FORMS", [])
            for form in order:
                fill_later(form)
            with using(catalog):
                results.append(tr_filled("シーンを置く: 場面: 3 件目"))
        assert results == ["Place scene: 場面: 3 件目"] * 2

    def test_a_nested_label_that_cannot_be_translated_is_not_a_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、照らし違いで名前と取り違えた日本語の切れ端が、英語の文の中に残る
        monkeypatch.setattr(i18n, "_FORMS", [])
        fill_later("{label}を追加")
        with using(_catalog({"{label}を追加": "Add {label}", "ぼかし": "Blur"})):
            assert tr_filled("ぼかしを追加") == "Add Blur"
            assert tr_filled("BGMを追加") == "BGMを追加"

    def test_a_huge_text_is_not_matched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 壊れると、長い出力の混ざった例外の文を出すたびに、照らす式の後戻りで画面が止まる
        monkeypatch.setattr(i18n, "_FORMS", [])
        fill_later("{a}: {b}: {c}")
        text = ": " * 30000
        with using(_catalog({"{a}: {b}: {c}": "{a} {b} {c}"})):
            started = time.perf_counter()
            assert tr_filled(text) == text
            assert time.perf_counter() - started < 0.5

    def test_an_error_keeps_its_form(self) -> None:
        # 壊れると、投げた例外の理由が str(exc) で文字だけになり、英語の画面に日本語で出る
        reason = fill_later("トラック {name} はロックされている", name="'V1'")
        with using(_catalog({"トラック {name} はロックされている": "Track {name} is locked"})):
            assert tr_error(ValueError(reason)) == "Track 'V1' is locked"
            assert tr_error(KeyError(reason)) == "Track 'V1' is locked"


class TestFieldNames:
    @pytest.mark.parametrize(
        ("text", "names"),
        [
            ("文", set()),
            ("{a} と {b:g}", {"a", "b"}),
            ("{{ }}", set()),
            ("{a:{width}}", {"a", "width"}),
            ("{a:{b:{c}}}", None),
            ("{}", None),
            ("{0}", None),
            ("{a.__class__}", None),
            ("{a[0]}", None),
            ("{a", None),
        ],
    )
    def test_names(self, text: str, names: set[str] | None) -> None:
        # 壊れると、値の中身を出せる訳や名前の合わない訳を読んでしまう
        assert field_names(text) == names


class TestReadPack:
    def test_one_file(self, tmp_path: Path) -> None:
        # 壊れると、1 つのファイルで置いた言語パックが読まれない
        pack = read_pack(_write(tmp_path / "en.json", {"保存": "Save"}, version="0.2.9"))
        assert (pack.language, pack.name, pack.version) == ("en", "English", "0.2.9")
        assert pack.messages == {"保存": "Save"}

    def test_a_folder_joins_its_files(self, tmp_path: Path) -> None:
        # 壊れると、画面のまとまりごとに分けた本体の表の片方しか引かれない
        _write(tmp_path / "en" / "menu.json", {"開く": "Open"})
        _write(tmp_path / "en" / "settings.json", {"設定": "Settings"})
        pack = read_pack(tmp_path / "en")
        assert pack.messages == {"開く": "Open", "設定": "Settings"}
        assert pack.conflicts == ()

    def test_the_same_text_twice_with_the_same_words_is_fine(self, tmp_path: Path) -> None:
        # 同時に作業した 2 人が同じ文言を足しても、訳が同じなら食い違いにしない
        _write(tmp_path / "en" / "a.json", {"閉じる": "Close"})
        _write(tmp_path / "en" / "b.json", {"閉じる": "Close"})
        assert read_pack(tmp_path / "en").conflicts == ()

    def test_different_words_for_the_same_text_keep_the_first_file(self, tmp_path: Path) -> None:
        # 壊れると、どちらの訳が出るかが読む順で揺れ、道具も食い違いに気付けない
        _write(tmp_path / "en" / "b.json", {"閉じる": "Shut"})
        _write(tmp_path / "en" / "a.json", {"閉じる": "Close"})
        pack = read_pack(tmp_path / "en")
        assert pack.messages["閉じる"] == "Close"
        assert pack.conflicts == ("閉じる",)

    def test_empty_translations_are_untranslated(self, tmp_path: Path) -> None:
        # 壊れると、雛形をそのまま置いた人の画面が空白だらけになる
        pack = read_pack(_write(tmp_path / "en.json", {"保存": "Save", "開く": ""}))
        assert pack.messages == {"保存": "Save"}

    def test_translations_with_foreign_fields_are_dropped(self, tmp_path: Path) -> None:
        # 壊れると、渡した値の中身（属性）を言語パックが画面へ出せてしまう
        path = _write(
            tmp_path / "en.json",
            {"保存": "Save", "{count} 本": "{count.__class__}", "{n} 件": "{m} items"},
        )
        pack = read_pack(path)
        assert pack.messages == {"保存": "Save"}
        assert set(pack.dropped) == {"{count} 本", "{n} 件"}

    def test_markup_the_source_lacks_is_dropped(self, tmp_path: Path) -> None:
        # 壊れると、置いた言語パックの訳が補足の中で文字の飾りとして読まれ、
        # <img src="//host/share/a.png"> で補足を出すたびに共有の場所の画像を読みに行ける
        path = _write(
            tmp_path / "en.json",
            {
                "保存": "Save",
                "閉じる": '<img src="//host/share/a.png">Close',
                "<b>{name}</b> を開く": "Open <b>{name}</b>",
            },
        )
        pack = read_pack(path)
        assert pack.messages == {"保存": "Save", "<b>{name}</b> を開く": "Open <b>{name}</b>"}
        assert pack.dropped == ("閉じる",)

    def test_a_deeply_nested_spec_is_dropped_not_crashed(self, tmp_path: Path) -> None:
        # 壊れると、"{count:" を 2000 段重ねた訳 1 つで名前を集める再帰が尽き、RecursionError が
        # 読み込みの外へ漏れて、英語での起動や設定画面が落ちる（PR #584 の Codex の指摘）
        deep = "{count:" * 2000 + "}" * 2000
        path = _write(tmp_path / "en.json", {"保存": "Save", "{count} 本": deep})
        pack = read_pack(path)
        assert pack.messages == {"保存": "Save"}
        assert pack.dropped == ("{count} 本",)
        assert field_names(deep) is None
        shelf = scan(placed=tmp_path, bundled=tmp_path / "none")
        assert shelf.catalog("en") is not None

    @pytest.mark.parametrize(
        ("content", "reason"),
        [
            (b"{", "JSON"),
            ("{}".encode("utf-16"), "UTF-8"),
            (b'{"format": 1, "format": 1}', "2 回"),
            (b"[]", "{ }"),
            (b"9" * 5000, "JSON"),
            (b"[" * 100000, "JSON"),
        ],
        ids=["unclosed", "utf16", "duplicate-key", "not-object", "huge-number", "deep"],
    )
    def test_broken_files_are_refused_with_a_reason(
        self, tmp_path: Path, content: bytes, reason: str
    ) -> None:
        # 壊れると、壊れた言語パックを置いただけで起動が止まるか、理由が出ずに迷う
        path = tmp_path / "x.json"
        path.write_bytes(content)
        with pytest.raises(PackError, match=reason.replace("{", r"\{").replace("}", r"\}")):
            read_pack(path)

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"format": 2}, "format"),
            ({"format": True}, "format"),
            ({"language": "English"}, "language"),
            ({"name": ""}, "name"),
            ({"version": 3}, "version"),
            ({"font": "Arial"}, "知らない項目"),
            ({"messages": []}, "messages"),
            ({"messages": {"保存": 1}}, "文字ではない"),
            ({"messages": {}}, "1 つも無い"),
        ],
    )
    def test_wrong_shapes_are_refused(
        self, tmp_path: Path, change: dict[str, object], reason: str
    ) -> None:
        # 壊れると、文言以外（字体）を持つ物や形の違う物を読んで画面が崩れる
        data: dict[str, object] = {
            "format": 1,
            "language": "en",
            "name": "English",
            "messages": {"保存": "Save"},
        }
        data.update(change)
        path = tmp_path / "x.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(PackError, match=reason):
            read_pack(path)

    def test_a_folder_must_speak_one_language(self, tmp_path: Path) -> None:
        # 壊れると、別の言語の表が混ざった画面になる
        _write(tmp_path / "pack" / "a.json", {"開く": "Open"})
        _write(tmp_path / "pack" / "b.json", {"開く": "Ouvrir"}, language="fr")
        with pytest.raises(PackError, match="別の言語"):
            read_pack(tmp_path / "pack")

    def test_a_huge_file_is_not_read(self, tmp_path: Path) -> None:
        # 壊れると、巨大なファイルを置かれただけで起動がメモリを使い切る
        path = tmp_path / "x.json"
        with path.open("wb") as stream:
            stream.truncate(FILE_LIMIT + 1)
        with pytest.raises(PackError, match="大きすぎる"):
            read_pack(path)


class TestScan:
    def test_a_placed_pack_comes_before_the_bundled_one(self, tmp_path: Path) -> None:
        # 壊れると、本体の訳の直しを版上げ前に試せず、抜けた文言も本体の訳で埋まらない
        _write(tmp_path / "bundled" / "en" / "a.json", {"保存": "Save", "開く": "Open"})
        _write(tmp_path / "placed" / "en.json", {"保存": "Store"}, name="English (mine)")
        shelf = scan(tmp_path / "placed", tmp_path / "bundled")
        catalog = shelf.catalog("en")
        assert catalog is not None
        assert catalog.messages == {"保存": "Store", "開く": "Open"}
        assert catalog.placed is not None
        assert shelf.languages() == [("en", "English (mine)")]

    def test_broken_packs_are_skipped_with_reasons(self, tmp_path: Path) -> None:
        # 壊れると、壊れた物を置いた人が起動できないか、なぜ並ばないのかが分からない
        placed = tmp_path / "placed"
        placed.mkdir()
        (placed / "broken.json").write_text("{", encoding="utf-8")
        _write(placed / "ja.json", {"保存": "保存"}, language="ja")
        _write(placed / "a.json", {"保存": "Sauver"}, language="fr", name="Français")
        _write(placed / "b.json", {"保存": "Enregistrer"}, language="fr", name="Français 2")
        (placed / "notes.txt").write_text("読まない", encoding="utf-8")
        shelf = scan(placed, tmp_path / "no-bundled")
        assert shelf.languages() == [("fr", "Français")]
        reasons = {item.path.name: item.reason for item in shelf.skipped}
        assert set(reasons) == {"broken.json", "ja.json", "b.json"}
        assert "日本語" in reasons["ja.json"]
        assert "a.json" in reasons["b.json"]

    def test_missing_folders_give_an_empty_shelf(self, tmp_path: Path) -> None:
        # 壊れると、置き場を作っていない初めての人の起動が止まる
        shelf = scan(tmp_path / "none", tmp_path / "none2")
        assert shelf.languages() == []
        assert shelf.catalog("en") is None

    def test_the_bundled_english_table_reads(self) -> None:
        # 壊れると、配る版で英語を選べない
        shelf = scan(Path(os.devnull) / "none")
        assert "en" in shelf.bundled
        assert not shelf.skipped


class TestHostilePacks:
    """外から置いた言語パックの細工（PR レビューの指摘）"""

    @pytest.mark.parametrize(
        "translated",
        ["{count:>9223372036854775807}", "{count:>300000000}", "{count:.5000f}", "{count:{count}}"],
        ids=["huge-width", "large-width", "large-precision", "nested-width"],
    )
    def test_huge_format_specs_are_dropped(self, tmp_path: Path, translated: str) -> None:
        # 壊れると、訳 1 つで設定画面を開くたびに MemoryError で落ちるか、数億字の文字列を作る
        pack = read_pack(_write(tmp_path / "en.json", {"保存": "Save", "{count} 件": translated}))
        assert pack.dropped == ("{count} 件",)

    def test_small_format_specs_are_kept(self, tmp_path: Path) -> None:
        # 壊れると、桁をそろえるふつうの訳まで日本語で出る
        pack = read_pack(_write(tmp_path / "en.json", {"{count} 件": "{count:>3} items"}))
        assert pack.messages == {"{count} 件": "{count:>3} items"}

    def test_tr_survives_a_huge_width_from_an_unchecked_table(self) -> None:
        # 壊れると、読む時を通らない表（本体の表など）の誤り 1 つで画面ごと落ちる
        with using(_catalog({"{count} 件": "{count:>9223372036854775807}"})):
            assert tr("{count} 件", count=3) == "3 件"

    def test_doubled_braces_without_fields_are_dropped(self, tmp_path: Path) -> None:
        # 壊れると、値を渡さない文言の訳に波括弧が 2 つずつ出る
        pack = read_pack(_write(tmp_path / "en.json", {"保存": "Save", "形": "{{ }} shape"}))
        assert pack.dropped == ("形",)

    def test_too_many_files_in_a_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、1 つのフォルダに数千のファイルを入れられて起動画面の前に全部読む
        monkeypatch.setattr(i18n, "FOLDER_FILE_LIMIT", 2)
        for index in range(3):
            _write(tmp_path / "en" / f"{index}.json", {"保存": "Save"})
        with pytest.raises(PackError, match="多すぎる"):
            read_pack(tmp_path / "en")

    def test_too_large_in_total(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # 壊れると、上限近くのファイルを並べられて数百 MB を読む
        monkeypatch.setattr(i18n, "PACK_SIZE_LIMIT", 100)
        _write(tmp_path / "en" / "a.json", {"保存": "Save"})
        _write(tmp_path / "en" / "b.json", {"開く": "Open"})
        with pytest.raises(PackError, match="大きすぎる"):
            read_pack(tmp_path / "en")

    def test_an_untranslated_file_in_a_folder_does_not_skip_the_pack(self, tmp_path: Path) -> None:
        # 壊れると、tools/i18n.py template --missing の雛形を置いただけで、訳した物まで飛ばされる
        _write(tmp_path / "en" / "done.json", {"保存": "Save"})
        _write(tmp_path / "en" / "todo.json", {"開く": ""})
        assert read_pack(tmp_path / "en").messages == {"保存": "Save"}

    def test_a_folder_with_no_translation_at_all_is_refused(self, tmp_path: Path) -> None:
        # 壊れると、雛形だけの言語パックを選べてしまい、選んでも何も変わらない
        _write(tmp_path / "en" / "todo.json", {"開く": ""})
        with pytest.raises(PackError, match="1 つも無い"):
            read_pack(tmp_path / "en")

    def test_too_many_packs_are_summed_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、数百置いた人の設定画面が 1 つずつの理由で埋まる
        monkeypatch.setattr(i18n, "PACK_LIMIT", 2)
        for index, language in enumerate(("de", "en", "fr", "it")):
            _write(tmp_path / "placed" / f"{index}.json", {"保存": "x"}, language=language)
        shelf = scan(tmp_path / "placed", tmp_path / "none")
        assert [code for code, _name in shelf.languages()] == ["de", "en"]
        assert len(shelf.skipped) == 1
        assert "ほか 2 個" in shelf.skipped[0].reason

    def test_reasons_and_names_are_short_and_plain(self, tmp_path: Path) -> None:
        # 壊れると、3 MB の鍵で設定画面の 1 行が 300 万字になり、名前の改行で行が崩れる
        huge = "鍵" * 100_000
        path = tmp_path / "x.json"
        path.write_text('{"messages": {"' + huge + '": 1, "' + huge + '": 2}}', encoding="utf-8")
        with pytest.raises(PackError) as caught:
            read_pack(path)
        assert len(str(caught.value)) < 200
        pack = read_pack(_write(tmp_path / "en.json", {"保存": "Save"}, name="Eng\nlish\x07"))
        assert pack.name == "Eng lish"

    def test_a_long_language_name_is_refused(self, tmp_path: Path) -> None:
        # 壊れると、Qt の訳の名前や設定に何千字もの言語の名前が入る
        long = "en" + "-abcdefgh" * 5
        assert language_value(long) == "ja"
        with pytest.raises(PackError, match="language"):
            read_pack(_write(tmp_path / "en.json", {"保存": "Save"}, language=long))


class TestUseLanguage:
    def test_an_unknown_language_stays_japanese(self, tmp_path: Path) -> None:
        # 壊れると、言語パックを外した人の画面が起動しないか空白になる
        try:
            assert use_language("fr", scan(tmp_path, tmp_path)) is None
            assert i18n.active_language() == "ja"
            assert tr("保存") == "保存"
        finally:
            use_language("ja")

    def test_english_from_the_bundled_table(self, tmp_path: Path) -> None:
        # 壊れると、英語を選んで再起動しても日本語のまま 置き場は空のフォルダへ向け、
        # 走らせる機械に置いた言語パックに左右されないようにする
        try:
            catalog = use_language("en", scan(placed=tmp_path / "none"))
            assert catalog is not None
            assert i18n.active_language() == "en"
            assert tr("設定") == "Settings"
        finally:
            use_language("ja")
        assert tr("設定") == "設定"


class TestChoices:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [("en", "en"), ("pt-BR", "pt-BR"), ("ja", "ja"), ("英語", "ja"), (3, "ja"), ("", "ja")],
    )
    def test_language_value(self, value: object, expected: str) -> None:
        # 壊れると、手で壊した設定で起動が止まるか、置いた言語パックの言語を選べない
        assert language_value(value) == expected

    @pytest.mark.parametrize(
        ("system", "expected"),
        [
            ("ja_JP", None),
            ("en_US", "en"),
            ("fr_FR", "fr"),
            ("pt_BR", "pt-BR"),
            ("de_DE", "en"),
            ("C", None),
        ],
    )
    def test_suggested_language(self, system: str, expected: str | None) -> None:
        # 壊れると、日本語の OS の人に切り替えを勧めるか、読める言語を勧め損なう
        assert suggested_language(system, ["en", "fr", "pt-BR"]) == expected


def test_the_core_reads_without_pyside(tmp_path: Path) -> None:
    """コア層の言語の表が PySide6 を読まない

    読むと、CLI や外の AI の口から文言を引くだけで Qt を読み、画面の無い所で動かない
    """
    code = (
        "import sys\n"
        "from sashimono.core.i18n import scan, use_language, tr\n"
        "use_language('en')\n"
        "assert tr('設定') == 'Settings'\n"
        "print(sorted(name for name in sys.modules if name.startswith('PySide6')))\n"
    )
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "APPDATA": str(tmp_path)}
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        timeout=120,
        check=False,
    )
    assert completed.stdout.strip() == "[]", completed.stderr
