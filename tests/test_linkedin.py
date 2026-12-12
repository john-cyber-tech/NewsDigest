"""LinkedIn output files. The post itself is written and verified in agents.py (see test_agents.py). No network."""
import json
from datetime import datetime

from newsdigest import agents, linkedin
from newsdigest.config import Settings
from newsdigest.render import Entry


def row(i, relevance):
    """A fake database row with a summary of the given relevance."""
    s = {"bullets": [f"b{i}"], "tags": [], "bucket": "Other", "relevance": relevance, "relevance_reason": "r",
         "jurisdiction": "EU", "action": "", "deadline": "", "listen_if": ""}
    return {"id": str(i), "title": f"Item {i}", "url": f"https://x/{i}", "feed_name": "EBA", "source_type": "advisory",
            "published_at": "2026-12-12", "summary_json": json.dumps(s)}


def test_pick_filters_and_ranks():
    """Candidates below min_relevance are dropped; the rest are ranked and capped at top_n."""
    rows = [row(i, r) for i, r in enumerate([3, 9, 6, 8, 5, 7, 10])]
    picked = agents.pick(rows, Settings(min_relevance=4, top_n=5))
    assert [e.s["relevance"] for e in picked] == [10, 9, 8, 7, 6]


def test_write_outputs(tmp_path):
    """Text and HTML files, escaping, verification note, latest-linkedin copy, no overwrite on a second run."""
    when = datetime(2026, 12, 12, 7, 0)
    post = linkedin.LinkedInPost(post="Three things.\n\nDORA <first>.", hashtags=["DORA", "CoreBanking"])
    entries = [Entry.from_row(row(1, 9))]
    txt, ht = linkedin.write_outputs(post, entries, tmp_path, when, checked=4)
    assert txt.read_text().endswith("#DORA #CoreBanking\n")
    page = ht.read_text()
    assert "DORA &lt;first&gt;" in page and "https://x/1" in page and "4 claims" in page
    assert (tmp_path / "latest-linkedin.txt").exists()
    txt2, _ = linkedin.write_outputs(post, entries, tmp_path, when)  # same day: no overwrite
    assert txt2 != txt
