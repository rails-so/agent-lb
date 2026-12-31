from __future__ import annotations

import copy
import json

import pytest

from app.core.clients.proxy_payload_slim import (
    _UPSTREAM_RESPONSE_CREATE_MAX_BYTES,
    _prepare_websocket_response_create_payload,
    _slim_response_create_payload_for_upstream,
)

pytestmark = [pytest.mark.e2e]


def _oversized_payload(tool_output_bytes: int = 40 * 1024) -> dict:
    large_output = "x" * tool_output_bytes
    inline_image = "data:image/png;base64," + ("A" * 1024)
    return {
        "model": "gpt-5.2",
        "stream": True,
        "background": False,
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "first turn"}]},
            {"type": "function_call_output", "call_id": "call_1", "output": large_output},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "historical caption"},
                    {"type": "input_image", "image_url": inline_image},
                ],
            },
            {"type": "input_image", "image_url": inline_image},
            {"role": "assistant", "content": [{"type": "output_text", "text": "kept history"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "latest turn"}]},
            {"type": "function_call_output", "call_id": "call_recent", "output": large_output},
        ],
    }


def test_cow_slimming_preserves_caller_input_and_shares_unchanged_items():
    payload = _oversized_payload()
    snapshot = copy.deepcopy(payload)

    slimmed, summary = _slim_response_create_payload_for_upstream(payload, max_bytes=1024)

    assert summary == {"historical_tool_outputs_slimmed": 1, "historical_images_slimmed": 2}
    assert payload == snapshot
    assert slimmed is not payload
    assert slimmed["input"] is not payload["input"]
    assert "omitted historical tool output" in slimmed["input"][1]["output"]
    assert slimmed["input"][2]["content"][0] is payload["input"][2]["content"][0]
    assert "omitted historical inline image" in slimmed["input"][2]["content"][1]["text"]
    assert "omitted historical inline image" in slimmed["input"][3]["content"][0]["text"]
    assert slimmed["input"][4] is payload["input"][4]
    assert slimmed["input"][5] is payload["input"][5]
    assert slimmed["input"][6] is payload["input"][6]
    assert slimmed["input"][6]["output"] == payload["input"][6]["output"]

    serialized = json.dumps(slimmed, ensure_ascii=True, separators=(",", ":"))
    assert json.loads(serialized) == slimmed
    assert payload == snapshot


def test_prepare_websocket_response_create_payload_leaves_caller_input_intact():
    payload = _oversized_payload(tool_output_bytes=_UPSTREAM_RESPONSE_CREATE_MAX_BYTES + 1024)
    payload["input"][6]["output"] = "recent small output"
    snapshot = copy.deepcopy(payload)

    prepared = _prepare_websocket_response_create_payload(payload)

    assert payload == snapshot
    assert prepared["type"] == "response.create"
    assert "stream" not in prepared
    assert "background" not in prepared
    assert "omitted historical tool output" in prepared["input"][1]["output"]
    assert prepared["input"][6]["output"] == "recent small output"
    assert json.loads(json.dumps(prepared, ensure_ascii=True, separators=(",", ":"))) == prepared
    assert payload == snapshot
