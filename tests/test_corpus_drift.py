"""The committed corpus JSON and JSON Schemas match the Python sources.

Harnesses in other languages read the files under
``nontainer/conformance/harness/json/`` and ``nontainer/conformance/
schema/``; the scenarios and the turn events are written in Python. Ports
of ``ws-git`` read ``nontainer/conformance/wsgit/json/``, recorded by
running each script here, so this also fails when the verb's output
changes without the corpus being re-exported. Ports of the trace
renderer read ``nontainer/conformance/traces/json/``, each case's runs
with the files they render to. Ports of ``ws-sessions directory`` and
``send`` read ``nontainer/conformance/sessions/peers.json``. This fails when any of them drift apart. Regenerate with
``python -m nontainer.conformance.export`` (and
``python -m nontainer.adapters.corpus_peers`` for the peer cases), or run this test with
``NONTAINER_UPDATE_GOLDEN=1``.
"""

import os

from nontainer.adapters import corpus_peers
from nontainer.conformance import export


def test_the_committed_corpus_matches_its_sources():
    if os.environ.get("NONTAINER_UPDATE_GOLDEN"):
        export.write()
        corpus_peers.FILE.write_text(corpus_peers.export())
    wanted = export.files()
    for path, text in wanted.items():
        assert path.exists(), f"{path.name} is missing: run the export"
        assert path.read_text() == text, f"{path.name} drifted: run the export"
    stale = [
        p.name
        for directory in (export.JSON_DIR, export.WSGIT_DIR, export.TRACES_DIR)
        for p in directory.glob("*.json")
        if p not in wanted
    ]
    assert not stale, f"no scenario or script makes {stale}: run the export"


def test_the_peer_cases_match_what_this_records():
    assert corpus_peers.FILE.read_text() == corpus_peers.export(), (
        "peers.json drifted: run python -m nontainer.adapters.corpus_peers"
    )
