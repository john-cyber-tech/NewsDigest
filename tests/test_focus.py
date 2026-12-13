"""Configurable buckets, topics and --focus. Offline: no network, no API calls."""
import json
from datetime import datetime

import pytest

from newsdigest import agents, cli, db, render
from newsdigest.config import Bucket, ConfigError, Feed, Settings, Topic, load_settings, validate
from newsdigest.focus import resolve, tag_matches
from newsdigest.summarize import Summary, resummarize, summary_model, system_prompt

WHEN = datetime(2026, 12, 12, 7, 0)
FEEDS = [Feed("Krebs", "https://k/feed", "article", "cyber"), Feed("EBA", "https://e/feed", "advisory", "regulatory"),
         Feed("Finextra", "https://f/feed", "article", "fintech"), Feed("Old", "https://o/feed", "article", "legacy", enabled=False)]
TOPICS = {
    "cyber": Topic("cyber", "Cybersecurity", categories=["cyber"], buckets=["Cyber & Security"], tags=["ransomware"],
                   interests=["Ransomware against banks"]),
    "regulatory": Topic("regulatory", "Regulation", categories=["regulatory"]),
    "payments": Topic("payments", "Payments", tags=["instant-payments"], interests=["Instant payments"]),
}


def settings(tmp_path=None, **kw) -> Settings:
    """Settings with the test topics and, if given, a temporary database and output folder."""
    extra = dict(database=tmp_path / "t.db", output_dir=tmp_path / "out") if tmp_path else {}
    return Settings(topics=dict(TOPICS), role="Lead", jurisdictions=["IE"], interests=["DORA"], **extra, **kw)


def summary(bucket, tags, relevance=7):
    """A stored summary dict with the given bucket, tags and relevance (other fields fixed)."""
    return {"bullets": ["b"], "tags": tags, "bucket": bucket, "relevance": relevance, "relevance_reason": "r",
            "jurisdiction": "EU", "action": "", "deadline": "", "listen_if": ""}


@pytest.fixture
def store(tmp_path):
    """Four summarised items: a Krebs post, an EBA notice, a Finextra ransomware story and a Finextra payments story."""
    s = settings(tmp_path)
    conn = db.connect(s.database)
    items = [("https://k/1", "Krebs post", FEEDS[0], summary("Other", ["phishing"])),
             ("https://e/1", "EBA notice", FEEDS[1], summary("Regulatory Action Required", ["dora"])),
             ("https://f/1", "Bank hit by ransomware", FEEDS[2], summary("Competitor / Peer Move", ["Ransomware-Attack"])),
             ("https://f/2", "SEPA instant rollout", FEEDS[2], summary("Competitor / Peer Move", ["SEPA Instant Payments"]))]
    ids = {}
    for url, title, feed, summ in items:
        iid = db.insert_item(conn, url=url, title=title, feed=feed, published_at="2026-12-11", content="text")
        db.save_summary(conn, iid, summ)
        ids[title] = iid
    return s, conn, ids


def test_buckets_and_topics_load_from_toml(tmp_path):
    """[[buckets]] and [topics.*] parse; colours default; Other is always last; interests merge without duplicates."""
    p = tmp_path / "config.toml"
    p.write_text('[profile]\ninterests = ["DORA"]\n[[buckets]]\nname = "Payments"\ndescription = "Payment news"\n'
                 '[[buckets]]\nname = "Other"\n[[buckets]]\nname = "Cyber"\ncolour = "#123456"\n'
                 '[topics.Pay]\ntags = ["psd3"]\ninterests = ["DORA", "PSD3"]\n')
    s = load_settings(p)
    assert s.bucket_names() == ["Payments", "Cyber", "Other"]
    assert s.buckets[0].colour.startswith("#") and s.buckets[2].colour == "#123456"
    assert list(s.topics) == ["pay"] and s.topics["pay"].label == "Pay"
    assert s.all_interests() == ["DORA", "PSD3"] and s.tag_vocabulary() == ["psd3"]


def test_unknown_topic_setting_is_rejected(tmp_path):
    """A misspelt key inside a topic is an error, not silently ignored."""
    p = tmp_path / "config.toml"
    p.write_text('[topics.cyber]\ncategory = ["cyber"]\n')
    with pytest.raises(ConfigError, match="unknown setting"):
        load_settings(p)


def test_validate_reports_every_problem():
    """Duplicate buckets, bad colours, unknown categories/feeds/buckets and empty topics are all reported together."""
    s = Settings(buckets=[Bucket("A", colour="red"), Bucket("A")], topics={
        "x": Topic("x", categories=["nope"], feeds=["Nobody"], buckets=["Missing"]),
        "empty": Topic("empty"),
        "legacy": Topic("legacy", categories=["legacy"])})  # disabled feeds still count as known
    with pytest.raises(ConfigError) as e:
        validate(s, FEEDS)
    msg = str(e.value)
    for part in ("'A' is defined more than once", "colour must look like", "no feed has category 'nope'",
                 "no feed named 'Nobody'", "no bucket named 'Missing'", "topics.empty: set at least one"):
        assert part in msg
    assert "topics.legacy" not in msg
    validate(settings(), FEEDS)  # the test topics are valid


def test_summary_schema_and_prompt_follow_config():
    """The bucket enum and the prompt come from config; an unknown bucket fails validation."""
    s = Settings(buckets=[Bucket("Payments", "Payment rules and schemes")], topics={"p": Topic("p", tags=["psd3"])})
    model = summary_model(s)
    assert model.model_json_schema()["properties"]["bucket"]["enum"] == ["Payments", "Other"]
    with pytest.raises(ValueError):
        model(**summary("Cyber & Security", []))
    prompt = system_prompt(s)
    assert "* Payments: Payment rules and schemes" in prompt and "* Other: nothing above fits." in prompt
    assert "psd3" in prompt and "Cyber & Security" not in prompt


def test_tag_matching():
    """Case, hyphens and plurals are ignored; words must match whole, so short tags don't hit longer words."""
    assert tag_matches("ransomware", "Ransomware-Attack") and tag_matches("iso20022", "ISO 20022")
    assert tag_matches("instant-payments", "sepa instant payment")
    assert not tag_matches("ai", "email") and not tag_matches("sepa", "separation")


def test_focus_union_and_feed_selection():
    """Combined topics are a union; a tag-only topic fetches every feed; unknown topics are an error."""
    s = settings()
    f = resolve(s, ["cyber", "Regulatory", "cyber"])
    assert f.keys == ["cyber", "regulatory"] and f.slug == "cyber-regulatory" and f.label == "Cybersecurity + Regulation"
    assert [x.name for x in f.feeds_to_fetch(FEEDS)] == ["Krebs", "EBA"]
    assert resolve(s, ["payments"]).feeds_to_fetch(FEEDS) == FEEDS
    assert resolve(s, None) is None
    with pytest.raises(ConfigError, match="unknown topic.*Known topics: cyber, payments, regulatory"):
        resolve(s, ["sports"])


def test_focus_selects_by_source_bucket_and_tag(store):
    """Cyber picks its own feed's items plus a ransomware story from a fintech feed; payments matches by tag only."""
    s, conn, ids = store
    rows = db.undelivered(conn)
    titles = lambda keys: sorted(r["title"] for r in resolve(s, keys).select(rows))  # noqa: E731
    assert titles(["cyber"]) == ["Bank hit by ransomware", "Krebs post"]
    assert titles(["payments"]) == ["SEPA instant rollout"]
    assert titles(["cyber", "regulatory"]) == ["Bank hit by ransomware", "EBA notice", "Krebs post"]


def test_render_uses_config_buckets_and_focus_files(store):
    """Sections follow config order and colours; a stale bucket shows under Other; focused files keep latest.* intact."""
    s, conn, ids = store
    s.buckets = [Bucket("Cyber & Security", colour="#abcdef"), Bucket("Regulatory Action Required")]
    focus = resolve(s, ["cyber"])
    md, ht = render.write_outputs(db.undelivered(conn), s.output_dir, WHEN, 4, 40, buckets=s.buckets, focus=focus)
    text = md.read_text()
    assert md.name == "digest-cyber-2026-12-12.md" and (s.output_dir / "latest-cyber.html").exists()
    assert not (s.output_dir / "latest.html").exists()
    assert text.startswith("# Banking Delivery Briefing: Cybersecurity, Saturday 12 December 2026")
    # the Krebs post (Other) and both Finextra stories (stale "Competitor / Peer Move") land in Other
    assert text.index("## Regulatory Action Required (1)") < text.index("## Other (3)")
    assert "Competitor / Peer Move" not in text
    assert ".b-cyber-security{--b:#abcdef}" in ht.read_text()


def test_cli_focus_marks_only_focused_items_delivered(store, monkeypatch):
    """A focused --no-llm run fetches only the topic's feeds and marks only the matching items delivered."""
    s, conn, ids = store
    fetched = []
    monkeypatch.setattr(cli, "_common", lambda args: (s, [f for f in FEEDS[:2]], resolve(s, args.focus)))
    monkeypatch.setattr(cli.fetch, "ingest", lambda feeds, *a, **k: fetched.extend(feeds) or [])
    assert cli.main(["run", "--no-llm", "--focus", "regulatory"]) == 0
    left = sorted(r["title"] for r in db.undelivered(conn))
    assert left == ["Bank hit by ransomware", "Krebs post", "SEPA instant rollout"]
    assert (s.output_dir / "latest-regulatory.md").exists() and not (s.output_dir / "latest.md").exists()


def test_cli_config_error_exits_2(tmp_path, capsys):
    """An unknown --focus topic stops the run with exit code 2 before anything is fetched."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[digest]\ndatabase = "{tmp_path / "t.db"}"\n')
    assert cli.main(["--config", str(cfg), "run", "--no-llm", "--focus", "cyber"]) == 2


def test_focus_note_goes_to_researcher_and_writer_not_verifier(store):
    """The focus is in the researcher's and writer's user turns, never in a system prompt or the verifier's turn."""
    s, conn, ids = store
    f = resolve(s, ["cyber"])
    entries = agents.pick(f.select(db.undelivered(conn)), s)
    assert "focused briefing on: Cybersecurity" in agents._research_task("digest", entries, WHEN, f)
    brief = agents.ResearchBrief(selected_item_ids=[entries[0].id], themes=[], gaps=[], facts=[])
    assert "Ransomware against banks" in agents._writer_task("digest", brief, entries, WHEN, f)
    assert "focus" not in agents._verify_task("digest", "draft", "sources", WHEN).lower()
    assert "Cybersecurity" not in agents.research_system(s)


def test_reclassify_keeps_old_summary_on_failure(store):
    """resummarize overwrites on success and keeps the existing summary when a call fails."""
    s, conn, ids = store

    class Half:
        """Re-buckets the Krebs post; fails on everything else."""

        def summarize(self, row):
            """Return a new summary for the Krebs post, raise otherwise."""
            if row["title"] != "Krebs post":
                raise RuntimeError("boom")
            return Summary(**summary("Cyber & Security", ["phishing"], 8))
    rows = [r for r in db.undelivered(conn) if r["title"] in ("Krebs post", "EBA notice")]
    assert resummarize(conn, s, rows, summarizer=Half()) == (1, 1)
    got = {r["title"]: (r["status"], r["bucket"]) for r in conn.execute("SELECT * FROM items")}
    assert got["Krebs post"] == ("summarized", "Cyber & Security")
    assert got["EBA notice"] == ("summarized", "Regulatory Action Required")
