"""Checks the request we send to the Claude API, using a mocked HTTP transport."""
import json

import anthropic
import httpx2 as httpx

from newsdigest.config import Settings
from newsdigest.summarize import Summarizer

CANNED = {"bullets": ["a", "b"], "tags": ["dora"], "bucket": "Regulatory Action Required", "relevance": 12,
          "relevance_reason": "r", "jurisdiction": "IE", "action": "", "deadline": "", "listen_if": "Listen if..."}


def make_client(seen):
    """Anthropic client whose HTTP transport records each request and returns CANNED."""
    def handler(req: httpx.Request):
        """Record (request, body) and reply with CANNED as structured-output text."""
        seen.append((req, json.loads(req.content)))
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": json.dumps(CANNED)}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 10}})
    return anthropic.Anthropic(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))


ROW = {"id": "x", "feed_name": "CBI", "source_type": "advisory", "title": "T", "url": "https://u",
       "published_at": "2026-12-12", "content": "body"}


def test_request_shape_and_clamping():
    """Model, fallback beta, effort, JSON schema output and cached system prompt; relevance clamped to 10."""
    seen = []
    out = Summarizer(Settings(interests=["DORA"]), client=make_client(seen)).summarize(ROW)
    req, body = seen[0]
    assert body["model"] == "claude-opus-5-5"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in req.headers["anthropic-beta"]
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert out.relevance == 10          # clamped
    assert out.listen_if == ""          # not a podcast


def test_without_fallbacks_uses_ga_endpoint():
    """fallbacks = false sends no beta header and no fallbacks field."""
    seen = []
    Summarizer(Settings(fallbacks=False), client=make_client(seen)).summarize(ROW)
    req, body = seen[0]
    assert "fallbacks" not in body and "anthropic-beta" not in req.headers
