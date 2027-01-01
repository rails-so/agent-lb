from __future__ import annotations

import pytest

from app.modules.proxy.kept_answer import client_kept_answer


@pytest.mark.e2e
def test_client_kept_answer_ignores_unhashable_call_id() -> None:
    payload = [
        {"role": "assistant", "content": "working"},
        {"type": "function_call_output", "call_id": {"nested": "bad"}},
        {"type": "function_call_output", "call_id": ["list-id"]},
        {"type": "function_call_output", "call_id": "call_1"},
    ]
    assert client_kept_answer(payload, stored_count=0, call_ids={"call_1"}) is True
    assert client_kept_answer(payload[:3], stored_count=0, call_ids={"call_1"}) is False
