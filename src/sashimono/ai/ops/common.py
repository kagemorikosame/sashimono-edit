"""どの分野の操作も使う補助 引数の読み方・スキーマの組み方・外へ送る物の組（#503）

引数の読み方は分野ごとに書き直さない 同じ誤り（"false" の文字・2.7 の整数・null の配列）に
分野ごとに違う文が返ると、AI が直し方を読み取れない 断りの文には何で渡してほしいかを書く
"""

from __future__ import annotations

from typing import Any

from sashimono.ai.host import EditorHost, ToolError
from sashimono.ai.outbound import Outbound
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import MediaId, MediaItem, Project

__all__ = [
    "STRUCTURE",
    "WITH_TEXT",
    "audio_stream",
    "boolean",
    "flag_argument",
    "integer",
    "integer_value",
    "no_explicit_null",
    "number",
    "project_of",
    "require_media",
    "schema",
    "string",
    "string_items",
    "whole_number",
    "whole_within",
]

#: 道具の結果に入りうる物の組（:attr:`~sashimono.ai.contract.Operation.sends`）
#: 位置・長さ・ID・エフェクトの値だけを返す道具 素材の名前が混ざるのはエラーの文くらいで、
#: そこは名前を送らないと決めた人には伏せ字にして送る（:func:`sashimono.ai.outbound.redact`）
STRUCTURE = frozenset({Outbound.PROJECT})
#: 字幕の文かテキストの本文を返す道具（引数で受けた本文を結果で返す道具も 断られたら動かさない）
WITH_TEXT = frozenset({Outbound.PROJECT, Outbound.TEXT})


# --- スキーマ ---


def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def string(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def integer(description: str) -> dict[str, Any]:
    return {"type": "integer", "description": description}


def number(description: str) -> dict[str, Any]:
    return {"type": "number", "description": description}


def boolean(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


# --- 作品から引く ---


def project_of(host: EditorHost) -> Project:
    return host.project


def require_media(project: Project, media_id: str) -> MediaItem:
    item = project.find_media(MediaId(media_id))
    if item is None:
        raise ToolError(
            fill_later(
                "素材が見つかりません: {media_id}（list_media で一覧を取れます）", media_id=media_id
            )
        )
    return item


def audio_stream(media: MediaItem, arguments: dict[str, Any]) -> int | None:
    """引数 ``audio``（1 から数えた音声の番号）を音声ストリームの番号へ 省けば ``None``（1 本目）

    番号はタイムラインの札（音声 N）と同じく 1 から数える ffprobe の番号は映像を含み、
    AI が素材ごとに数え直すことになる
    """
    if arguments.get("audio") is None:
        return None
    try:
        number = int(arguments["audio"])
    except (TypeError, ValueError) as exc:
        raise ToolError(tr_later("audio は 1 から数えた音声の番号です")) from exc
    if not 1 <= number <= len(media.audio_streams):
        raise ToolError(
            fill_later(
                "{name} の音声は {count} 本です（audio は 1 から）",
                name=media.name,
                count=len(media.audio_streams),
            )
        )
    return media.audio_streams[number - 1].index


# --- 引数の値 ---


def flag_argument(arguments: dict[str, Any], key: str, default: bool) -> bool:
    """真偽値の引数 省いたら ``default`` true / false 以外（"false" などの文字列）は断る"""
    value = arguments.get(key, default)
    if not isinstance(value, bool):
        raise ToolError(
            fill_later(
                "{key} は true か false で渡してください（{value} が来ました）",
                key=key,
                value=repr(value),
            )
        )
    return value


def no_explicit_null(arguments: dict[str, Any], key: str) -> None:
    """配列の引数に null を明示したら断る 省いたときと同じに扱わない

    省いたときの既定は「選択中のクリップすべて」「字幕すべて」「全体の 12 コマ」のように
    広い 明示の null をそちらへ読み替えると、AI が渡したつもりの物とは別の、ずっと
    広い相手に効く
    """
    if key in arguments and arguments[key] is None:
        raise ToolError(
            fill_later("{key} に null が来ました 省くか、配列で渡してください", key=key)
        )


def whole_number(arguments: dict[str, Any], key: str, default: int) -> int:
    """整数の引数 省けば ``default`` 小数や文字で来たら、直し方を書いて断る

    ``int()`` で読むと 2.7 が黙って 2 になり、AI が頼んだのと違うコマを見て判断する
    """
    value = arguments.get(key)
    if value is None:
        return default
    return integer_value(value, key)


def integer_value(value: object, name: str) -> int:
    """整数 1 つ 省いたときの既定は持たない（配列の中の null を既定へ読み替えないため）"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ToolError(
            fill_later(
                "{name} は整数で渡してください（{type_name} が来ました）",
                name=name,
                type_name=type(value).__name__,
            )
        )
    if isinstance(value, float) and not value.is_integer():
        raise ToolError(
            fill_later("{name} は整数で渡してください（{value}）", name=name, value=value)
        )
    return int(value)


def whole_within(arguments: dict[str, Any], key: str, default: int, bounds: tuple[int, int]) -> int:
    """範囲のある整数の引数 省けば ``default`` 小数や範囲の外は、受け付ける範囲を書いて断る

    丸めて受けると 100.5 ms が黙って 100 ms になり、頼んだのと違う長さで付く
    """
    value = whole_number(arguments, key, default)
    low, high = bounds
    if not low <= value <= high:
        raise ToolError(
            fill_later(
                "{key} は {low}〜{high} で渡してください（{value} が来ました）",
                key=key,
                low=low,
                high=high,
                value=value,
            )
        )
    return value


def string_items(raw: list[Any], name: str) -> list[str]:
    """文字の配列の中身を 1 つずつ確かめる null や数は、何番目かを書いて断る

    ``str()`` で読むと null が "None" という ID や名前になり、見当違いの「見つかりません」
    が返るか、何にも当たらずに黙って減る
    """
    for index, entry in enumerate(raw):
        if not isinstance(entry, str):
            raise ToolError(
                fill_later(
                    "{name} の {value} 個目は文字で渡してください（{type_name} が来ました）",
                    name=name,
                    value=index + 1,
                    type_name=type(entry).__name__,
                )
            )
    return list(raw)
