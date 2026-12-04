"""コマンドの基底"""

from __future__ import annotations

from abc import ABC, abstractmethod

from sashimono.core.model import Project

__all__ = ["Command"]


class Command(ABC):
    """プロジェクトを別のプロジェクトへ変換する操作

    実装は純関数でなければならない 同じ入力から常に同じ出力を返し、副作用を
    持たないこと これが守られていれば、Undo は「前のプロジェクトに戻す」だけで済む

    失敗するときは例外を投げる 中途半端な状態のプロジェクトを返してはいけない
    """

    @property
    @abstractmethod
    def label(self) -> str:
        """履歴パネルに出す操作名

        どの言語でも日本語で返す AI へ送る操作の履歴（get_history）と同じ値で、言語で変わると
        AI の読みと人の画面が食い違う 画面に出す所で ``tr_filled`` を通して今の言語にするので、
        埋め込みの無い名前は ``tr_later``、埋めて作る名前は ``fill_later`` で印を付ける（#579）
        """

    @abstractmethod
    def apply(self, project: Project) -> Project:
        """変更後のプロジェクトを返す 引数は変更しない"""
