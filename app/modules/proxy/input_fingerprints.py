from __future__ import annotations

from collections.abc import Sequence
from hashlib import sha256
from json import JSONEncoder

from app.core.types import JsonValue

_canonical = JSONEncoder(ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode


class InputFingerprints:
    __slots__ = ("_items", "_texts")

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self._items: Sequence[JsonValue] | None = None
        self._texts: list[str] = []

    def of(self, items: Sequence[JsonValue], count: int | None = None) -> str:
        if self._items is not items or len(self._texts) != len(items):
            self._texts = [_canonical(item) for item in items]
            self._items = items
        digest = sha256(b"[")
        for index, text in enumerate(self._texts[:count]):
            if index:
                digest.update(b",")
            digest.update(text.encode("ascii"))
        digest.update(b"]")
        return digest.hexdigest()

    def prefix_matches(self, items: JsonValue, *, stored_count: int, stored_fingerprint: str | None) -> bool:
        if stored_count <= 0 or stored_fingerprint is None or not isinstance(items, list):
            return False
        return len(items) > stored_count and self.of(items, stored_count) == stored_fingerprint
