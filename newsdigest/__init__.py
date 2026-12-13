"""NewsDigest: RSS/podcast/advisory digest builder for banking delivery leads.

Pipeline (each stage is its own module and can be tested on its own):

    fetch.py      pull feeds, extract article text, store new items          (no LLM)
    db.py         SQLite storage, dedup by canonical URL, run log            (no LLM)
    summarize.py  one structured Claude call per new item                    (LLM)
    agents.py     researcher -> controller (writer) -> independent verifier  (LLM, tool use)
    render.py     Markdown + static HTML briefing                            (no LLM)
    linkedin.py   LinkedIn draft output files                                (no LLM)
    cli.py        command line entry point that wires the stages together
"""
__version__ = "0.3.0"  # 0.3.0: configurable buckets, topics and --focus; 0.2.0: agentic research / write / verify
