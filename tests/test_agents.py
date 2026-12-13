"""Agentic stage: researcher -> controller -> verifier, against a scripted mock API. No network."""
import json
from datetime import datetime

import anthropic
import httpx2 as httpx
import pytest

from newsdigest import agents, cli, db
from newsdigest.config import Feed, Settings

WHEN = datetime(2026, 12, 12, 7, 0)
POST = {"post": "The EBA opened a consultation on DORA RTS, closing 1 March 2027.", "hashtags": ["#DORA"]}
POST_BAD = {"post": "The EBA finalised DORA RTS, in force from 1 January 2027.", "hashtags": ["DORA"]}
BRIEF = {"headline": "DORA consultation open", "overview": ["The EBA consults on DORA RTS until 1 March 2027."],
         "actions": ["Respond to the EBA consultation by 1 March 2027"]}
RESEARCH = {"selected_item_ids": [], "themes": ["DORA"], "gaps": [],
            "facts": [{"id": "F1", "statement": "EBA consults on DORA RTS", "item_id": "", "source_url": "https://reg.example/a",
                       "evidence": "Consultation closes 2027-03-01."}]}


def ok(claim):
    """A claim check with verdict "supported" and evidence quoted from the stored EBA item."""
    return {"claim": claim, "verdict": "supported", "source": "item", "evidence": "Consultation closes 2027-03-01.", "correction": ""}


def bad(claim):
    """A contradicted claim check, with a correction for the writer."""
    return {"claim": claim, "verdict": "contradicted", "source": "item", "evidence": "Consultation closes 2027-03-01.",
            "correction": "It is a consultation closing 1 March 2027, not a final rule"}


def msg(content, stop="end_turn"):
    """Minimal Messages API response body."""
    return {"id": "msg", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 10}}


def tool(name, inp, i="tu_1"):
    """A response in which the model calls one tool."""
    return msg([{"type": "tool_use", "id": i, "name": name, "input": inp}], "tool_use")


def text(obj):
    """A response whose text is the JSON of ``obj`` (structured output)."""
    return msg([{"type": "text", "text": json.dumps(obj)}])


def scripted(script, seen):
    """Answer each request with the next scripted response; record every request body."""
    it = iter(script)

    def handler(req):
        """Record the request body and reply with the next scripted response."""
        seen.append(json.loads(req.content))
        return httpx.Response(200, json=next(it))
    return anthropic.Anthropic(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.fixture
def store(tmp_path):
    """A temporary database holding one summarised EBA item; returns (settings, conn, item_id, research_brief)."""
    s = Settings(database=tmp_path / "t.db", output_dir=tmp_path / "out", min_relevance=4, web_tools=False,
                 max_revisions=1, role="Lead", jurisdictions=["IE"], interests=["DORA"])
    conn = db.connect(s.database)
    iid = db.insert_item(conn, url="https://reg.example/a", title="EBA consults on DORA RTS",
                         feed=Feed("EBA", "https://reg.example/feed", "advisory"), published_at="2026-12-11",
                         content="The EBA launched a consultation on DORA RTS. Consultation closes 2027-03-01.")
    db.save_summary(conn, iid, {"bullets": ["EBA consults"], "tags": ["dora"], "bucket": "Regulatory Action Required",
                                "relevance": 9, "relevance_reason": "r", "jurisdiction": "EU", "action": "Respond",
                                "deadline": "2027-03-01", "listen_if": ""})
    research = {**RESEARCH, "selected_item_ids": [iid]}
    research["facts"] = [{**research["facts"][0], "item_id": iid}]
    return s, conn, iid, research


def test_revise_after_failed_check_then_approve(store):
    """Full flow: research, draft, failed check, revision, fresh verifier, approval. Also checks context isolation."""
    s, conn, iid, research = store
    seen = []
    client = scripted([
        tool("read_item", {"item_id": iid}),                                        # researcher
        tool("submit_research", research, "tu_2"),
        text(POST_BAD),                                                             # controller draft 1
        tool("read_item", {"item_id": iid}),                                        # verifier 1
        tool("submit_verification", {"claims": [bad("finalised DORA RTS")], "summary": "wrong status"}, "tu_3"),
        text(POST),                                                                 # controller draft 2
        tool("submit_verification", {"claims": [ok("consultation closes 1 March 2027")], "summary": "ok"}),  # verifier 2
    ], seen)
    o = agents.produce("linkedin", db.undelivered(conn), conn, s, WHEN, client=client)

    assert o.approved and o.rounds == 2 and o.draft.post == POST["post"] and o.draft.hashtags == ["DORA"]
    research_req, research_req2, writer1, ver1a, ver1b, writer2, ver2 = seen
    # researcher: local tools + submit tool, read_item returned the stored text
    assert [t["name"] for t in research_req["tools"]] == ["read_item", "search_archive", "submit_research"]
    assert "Consultation closes 2027-03-01." in json.dumps(research_req2["messages"][-1])
    assert research_req["output_config"]["effort"] == "low" and research_req["fallbacks"] == "default"
    assert research_req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "EBA consults" not in research_req["system"][0]["text"]                    # per-run data stays out of the cached prompt
    # controller sees the research brief; verifier never does
    assert "research_brief" in writer1["messages"][0]["content"] and writer1["output_config"]["effort"] == "medium"
    for v in (ver1a, ver2):
        assert "research_brief" not in json.dumps(v["messages"]) and "F1" not in json.dumps(v["messages"])
        assert [t["name"] for t in v["tools"]] == ["read_item", "submit_verification"]
    # verifier 2 is a fresh context: a single user turn holding only the revised draft
    assert len(ver2["messages"]) == 1 and POST["post"] in ver2["messages"][0]["content"]
    assert POST_BAD["post"] not in ver2["messages"][0]["content"]
    # revision request goes back into the controller's own conversation with the correction
    assert len(writer2["messages"]) == 3 and "not a final rule" in writer2["messages"][2]["content"]


def test_rejected_when_checks_keep_failing(store):
    """After max_revisions failed checks the outcome is rejected."""
    s, conn, iid, research = store
    fail = tool("submit_verification", {"claims": [bad("finalised")], "summary": "wrong"})
    client = scripted([tool("submit_research", research), text(POST_BAD), fail, text(POST_BAD), fail], [])
    o = agents.produce("linkedin", db.undelivered(conn), conn, s, WHEN, client=client)
    assert not o.approved and o.rounds == 2 and len(o.checks) == 2


def test_empty_verification_is_not_approval():
    """A verifier that found no claims has checked nothing, so it can't approve."""
    assert not agents.is_approved(agents.Verification(claims=[], summary="nothing"))


def test_web_tools_enabled(store):
    """Researcher gets web_search + web_fetch; verifier gets web_fetch only."""
    s, conn, iid, research = store
    s.web_tools, s.max_revisions = True, 0
    seen = []
    client = scripted([tool("submit_research", research), text(BRIEF),
                       tool("submit_verification", {"claims": [ok("x")], "summary": "ok"})], seen)
    agents.produce("digest", db.undelivered(conn), conn, s, WHEN, client=client)
    assert {"web_search", "web_fetch"} <= {t["name"] for t in seen[0]["tools"]}
    assert "web_fetch" in {t["name"] for t in seen[2]["tools"]} and "web_search" not in {t["name"] for t in seen[2]["tools"]}


def test_unknown_tool_and_invalid_submit_are_reported_back(store):
    """Bad tool calls come back to the model as errors instead of crashing the run."""
    s, conn, iid, research = store
    s.max_revisions = 0
    seen = []
    client = scripted([tool("nope", {}), tool("submit_research", {"themes": []}), tool("submit_research", research),
                       text(POST), tool("submit_verification", {"claims": [ok("x")], "summary": "ok"})], seen)
    assert agents.produce("linkedin", db.undelivered(conn), conn, s, WHEN, client=client).approved
    assert seen[1]["messages"][-1]["content"][0]["is_error"] is True
    assert "Invalid result" in seen[2]["messages"][-1]["content"][0]["content"]


def _outcome(store, approved, fmt="digest"):
    """A canned Outcome for testing the CLI publish gate without any API calls."""
    s, conn, iid, research = store
    rows = db.undelivered(conn)
    draft = agents.DigestBrief(**BRIEF) if fmt == "digest" else agents.LinkedInPost(**POST)
    check = agents.Verification(claims=[agents.ClaimCheck(**(ok("c") if approved else bad("c")))], summary="s")
    return agents.Outcome(fmt, approved, draft, agents.pick(rows, s), agents.ResearchBrief(**research), [check], 1)


def test_cli_publishes_only_approved_digest(store, monkeypatch):
    """Rejected: exit 3, nothing in latest.*, draft saved under rejected/. Approved: brief rendered with its note."""
    s, conn, iid, _ = store
    monkeypatch.setattr(agents, "produce", lambda *a, **k: _outcome(store, False))
    code, paths, _ = cli._produce("digest", db.undelivered(conn), conn, s, WHEN)
    assert code == 3 and paths is None and not (s.output_dir / "latest.html").exists()
    assert list((s.output_dir / "rejected").iterdir()) and list(s.output_dir.glob("verification-digest-*.md"))

    monkeypatch.setattr(agents, "produce", lambda *a, **k: _outcome(store, True))
    code, (md, ht), _ = cli._produce("digest", db.undelivered(conn), conn, s, WHEN)
    assert code == 0 and "## DORA consultation open" in md.read_text()
    assert "Fact-checked by an independent verifier: 1 claims" in ht.read_text()


def test_cli_linkedin_approved(store, monkeypatch):
    """An approved LinkedIn post is written with the verification note."""
    s, conn, iid, _ = store
    monkeypatch.setattr(agents, "produce", lambda *a, **k: _outcome(store, True, "linkedin"))
    code, (txt, ht), _ = cli._produce("linkedin", db.undelivered(conn), conn, s, WHEN)
    assert code == 0 and txt.read_text().startswith("The EBA opened") and "Fact-checked" in ht.read_text()
