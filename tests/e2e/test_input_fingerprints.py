from __future__ import annotations

import pytest

from app.modules.proxy._service.response_create import _fingerprint_input_items
from app.modules.proxy.input_fingerprints import InputFingerprints

pytestmark = pytest.mark.e2e

ITEMS = [
    {"type": "message", "role": "user", "content": [{"text": 'é 😀 \ud800 "quoted"\n\u2028', "type": "input_text"}]},
    {"z": 1.5, "a": [None, True, 10**30, 1e300, -0.0], "é": {"b": 1, "a": {}}},
    "plain text",
    [],
    {"call_id": "c", "type": "function_call_output", "output": '{"model": "x"}'},
]


def test_fingerprints_equal_the_stored_ones_for_every_prefix():
    known = InputFingerprints()
    for count in range(len(ITEMS) + 1):
        assert known.of(ITEMS, count) == _fingerprint_input_items(ITEMS[:count])
    assert known.of(ITEMS) == _fingerprint_input_items(ITEMS)
    assert known.of([]) == _fingerprint_input_items([])


def test_another_conversation_never_gets_the_first_ones_fingerprint():
    known = InputFingerprints()
    known.of(ITEMS)
    other = [{**ITEMS[0], "role": "assistant"}, *ITEMS[1:]]
    assert known.of(other) == _fingerprint_input_items(other) != _fingerprint_input_items(ITEMS)
    grown = list(ITEMS)
    known.of(grown)
    grown.append("one more")
    assert known.of(grown) == _fingerprint_input_items(grown)


def test_a_prefix_matches_only_a_longer_input_with_the_same_beginning():
    stored = _fingerprint_input_items(ITEMS[:3])
    known = InputFingerprints()
    assert known.prefix_matches(ITEMS, stored_count=3, stored_fingerprint=stored)
    assert not known.prefix_matches(ITEMS, stored_count=2, stored_fingerprint=stored)
    assert not known.prefix_matches(ITEMS[:3], stored_count=3, stored_fingerprint=stored)
    assert not known.prefix_matches(ITEMS, stored_count=0, stored_fingerprint=stored)
    assert not known.prefix_matches(ITEMS, stored_count=3, stored_fingerprint=None)
    assert not known.prefix_matches("text", stored_count=1, stored_fingerprint=stored)
