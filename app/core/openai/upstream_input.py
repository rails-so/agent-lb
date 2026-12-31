from __future__ import annotations

from collections.abc import Callable, Mapping
from json import JSONEncoder
from operator import is_

from pydantic import TypeAdapter

from app.core.types import JsonValue

_encode = JSONEncoder(ensure_ascii=True, separators=(",", ":")).encode
_JSON_VALUE = TypeAdapter(JsonValue)


def _parts(item: JsonValue) -> list[object]:
    return [*item, *item.values()] if isinstance(item, dict) else []


class PreparedItems:
    __slots__ = ("_prepared", "_texts")

    def __init__(self) -> None:
        self._prepared: dict[int, tuple[JsonValue, list[object], list[JsonValue]]] = {}
        self._texts: dict[int, tuple[JsonValue, str]] = {}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, PreparedItems)

    def __deepcopy__(self, memo: object) -> PreparedItems:
        return PreparedItems()

    def prepare(self, source: list[JsonValue], clean: Callable[[list[JsonValue]], list[JsonValue]]) -> list[JsonValue]:
        result: list[JsonValue] = []
        for item in source:
            parts = _parts(item)
            known = self._prepared.get(id(item))
            if (
                known is None
                or known[0] is not item
                or len(known[1]) != len(parts)
                or not all(map(is_, known[1], parts))
            ):
                known = (item, parts, clean([_JSON_VALUE.dump_python(item, mode="json", exclude_none=True)]))
                self._prepared[id(item)] = known
            result.extend(known[2])
        return result

    def encode(self, payload: Mapping[str, JsonValue], *, last: bool = False) -> str:
        fields = [
            f"{_encode(key)}:{self._encode_items(value) if key == 'input' and isinstance(value, list) else _encode(value)}"
            for key, value in payload.items()
        ]
        if last:
            self._texts.clear()
        return f"{{{','.join(fields)}}}"

    def _encode_items(self, items: list[JsonValue]) -> str:
        texts: list[str] = []
        for item in items:
            known = self._texts.get(id(item))
            if known is None or known[0] is not item:
                known = (item, _encode(item))
                self._texts[id(item)] = known
            texts.append(known[1])
        return f"[{','.join(texts)}]"
