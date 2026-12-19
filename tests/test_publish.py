"""Publications: the app subtree, derived, tagged, and served.

What a publish must NOT carry is as much of the contract as what it
does: the session's cache, its working directory, its ws-git
bookkeeping and its conversation record all stay behind, and the link
back to the session is a soft reference in the commit's info rather
than a parent pointer.
"""

import dataclasses
import json
import threading
from hashlib import sha256
from types import MappingProxyType

import pytest
from monkeyfs import VirtualFS

from nontainer import Publication, Ref, Store, Version, Workspace
from nontainer.errors import NotSupportedError, WorkspaceError
from nontainer.providers.kvgit import KvgitProvider


def seeded(store, session="author", *, conversation=True):
    """A session with an app, a private note, cache, cwd and ws-git."""
    ws = store.open(session)
    ws.files.write("app/index.html", "<h1>scores</h1>")
    ws.files.write("app/api/scores.py", "def get(request):\n    return {'n': 1}\n")
    ws.files.write("notes/private.txt", "the transcript lives here")
    ws.cache["expensive"] = {"answer": 42}
    ws.terminal("cd app")
    ws.index.stage(["/workspace/notes/private.txt"])
    ws.index.commit("wip")
    if conversation:
        ws._provider.kv["__agno__/session"] = b'{"messages": []}'
    ws.commit(info={"tool": "seed"})
    return ws


def commit_keys(store, ref):
    """Every store key the commit a ref names actually holds."""
    provider = store._provider_at_commit(ref.session, ref.commit)
    try:
        return sorted(provider.kv.keys())
    finally:
        provider.close()


def to_legacy_table(ws):
    """Rewrite this session's metadata as the single pre-row table.

    What a state written by an older monkeyfs looks like: no rows, one
    ``__vfs_metadata__`` blob describing every path. Publishing from one
    is the migration case, and the fixture has to be built by hand
    because nothing writes the table any more.
    """
    kv = ws._provider.kv
    table = {}
    for key in list(kv.keys()):
        if VirtualFS.is_metadata_key(key):
            row = json.loads(kv[key])
            row.pop("sha256", None)
            table[VirtualFS.path_for_metadata_key(key)] = row
            del kv[key]
    kv[VirtualFS.METADATA_KEY] = json.dumps(table).encode()
    ws.commit(info={"tool": "legacy"})


# -- what a publish produces -------------------------------------------------


def test_publish_makes_a_branch_a_tag_and_a_record(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")

    assert isinstance(pub, Publication)
    assert pub.name == "scoreboard"
    assert pub.current == "v1"
    (version,) = pub.versions
    assert isinstance(version, Version)
    assert version.tag == "scoreboard/v1"

    # the tag names the derived commit
    assert store.tags.list()["scoreboard/v1"] == version.ref.commit
    # the branch is the anchor that keeps it openable
    assert "@store/pub/scoreboard/v1" in store._branches()
    assert version.ref.session == "@store/pub/scoreboard/v1"
    # the record is in the store's own backend
    registry = _registry(store)
    assert registry == {
        "scoreboard": {
            "current": "v1",
            "versions": {
                "v1": {
                    "tag": "scoreboard/v1",
                    "ref": str(version.ref),
                    "published_from": str(ws.ref),
                    "created": version.created,
                    "root": "/workspace",
                    "paths": ["app/"],
                    "exclude": ["app/logs/", "app/screenshots/"],
                    "ignore": [],
                    "info": {},
                }
            },
            "meta": {},
        }
    }
    ws.close()


def test_exclude_leaves_paths_out_from_under_the_published_ones(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    ws.files.write("/workspace/app/logs/api.log", "Traceback: password is hunter2")
    ws.files.write("/workspace/app/screenshots/shot-1.png", "png")
    ws.files.write("/workspace/app/drafts/todo.md", "later")
    ws.files.write("/workspace/app/logsheet.html", "<p>kept</p>")
    ws.commit()

    # the default leaves out the app's authoring artifacts
    pub = store.publish(ws, "scoreboard")
    assert pub.current_version.exclude == ("app/logs/", "app/screenshots/")
    snap = pub.open()
    assert not snap.files.exists("app/logs")
    assert not snap.files.exists("app/screenshots")
    assert snap.files.read("app/drafts/todo.md") == b"later"
    assert snap.files.read("app/logsheet.html") == b"<p>kept</p>"
    assert snap.files.read("app/index.html") == b"<h1>scores</h1>"
    snap.close()

    # a caller's own list replaces it, and a bare string is one entry
    pub = store.publish(ws, "scoreboard", exclude="/workspace/app/drafts")
    assert pub.current_version.exclude == ("/workspace/app/drafts",)
    snap = pub.open()
    assert not snap.files.exists("app/drafts")
    assert snap.files.exists("app/logs/api.log")
    snap.close()

    # and () publishes everything under paths
    pub = store.publish(ws, "scoreboard", exclude=())
    assert pub.current_version.exclude == ()
    snap = pub.open()
    assert snap.files.exists("app/logs/api.log")
    assert snap.files.exists("app/screenshots/shot-1.png")
    snap.close()
    ws.close()


def test_excluding_everything_is_nothing_to_publish(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    with pytest.raises(ValueError, match="once 'app/' is left out"):
        store.publish(ws, "scoreboard", exclude=("app/",))
    assert store.publication("scoreboard") is None
    ws.close()


def test_the_published_commit_holds_the_subtree_and_nothing_else(tmp_path):
    """No cache, no cwd, no ws-git blob, no conversation, no file from
    outside the published paths — the privacy and GC argument for a
    derived commit is only true if the keyset says so."""
    store = Store(tmp_path)
    ws = seeded(store)
    session_keys = commit_keys(store, ws.ref)
    assert any(k.startswith("__cache__/") for k in session_keys)
    assert "__agno__/session" in session_keys

    pub = store.publish(ws, "scoreboard")
    keys = commit_keys(store, pub.current_version.ref)

    # A row per published file (plus the directories above them), and
    # never the legacy table, which describes files this tree lacks.
    assert VirtualFS.METADATA_KEY not in keys
    rows = [k for k in keys if VirtualFS.is_metadata_key(k)]
    files = [k for k in keys if k not in rows]
    # exactly the two app files, and they are file keys
    assert len(files) == 2
    assert all(k.startswith(VirtualFS.PREFIX) for k in files)
    assert {VirtualFS.path_for_metadata_key(k) for k in rows} >= {
        VirtualFS.path_for_metadata_key(
            VirtualFS.META_PREFIX + f[len(VirtualFS.PREFIX) :]
        )
        for f in files
    }
    assert not [k for k in keys if k.startswith("__cache__/")]
    assert VirtualFS.CWD_KEY not in keys
    assert "__agno__/session" not in keys
    assert not [k for k in keys if k.startswith("__ws_git")]

    snapshot = pub.open()
    assert sorted(snapshot.files.list("app", recursive=True)) == [
        "app/api",
        "app/api/scores.py",
        "app/index.html",
    ]
    assert not snapshot.files.exists("notes/private.txt")
    # the live cache is session state, not a file: a publication does
    # not carry it, and a frozen open starts with an empty one
    assert dict(snapshot.cache) == {}
    snapshot.close()
    ws.close()


def _tag_snapshot_store(tmp_path):
    """A store whose tagged commit is zeta's, read through the branch
    the tag snapshot borrows (alpha's, which sorts first)."""
    store = Store(tmp_path)
    with store.open("alpha") as ws:
        ws.files.write("notes.txt", "alpha's")
        ws.commit()
    ws = seeded(store, "zeta")
    kept = store.tags.add(ws, "kept")
    ws.close()
    return store, kept


def test_a_version_published_from_a_store_tag_records_the_tags_ref(tmp_path):
    """The snapshot's session is a branch it only borrowed; the tag is
    where the state came from, and its ref reads back."""
    store, kept = _tag_snapshot_store(tmp_path)
    with store.tags.at("kept") as snap:
        assert snap.session == "alpha"
        pub = store.publish(snap, "scoreboard")
    version = pub.current_version
    assert version.published_from == Ref.at_tag("kept", kept)
    assert pub.open().log()[0].info["published_from"] == str(version.published_from)
    with store.resolve(version.published_from) as source:
        assert (
            source.files.read("/workspace/notes/private.txt")
            == b"the transcript lives here"
        )


def test_a_tag_publish_that_died_spelling_its_source_the_old_way_is_resumed(
    tmp_path, monkeypatch
):
    """An attempt that died under a release recording the borrowed
    branch is the same attempt to a retry recording the tag: the source
    is compared by its commit. The row records what the commit says."""
    store, kept = _tag_snapshot_store(tmp_path)
    with store.tags.at("kept") as snap:
        tag, snap._store_tag = snap._store_tag, None  # an earlier release
        _registry_write_dies(monkeypatch)
        with pytest.raises(RuntimeError):
            store.publish(snap, "scoreboard")
        monkeypatch.undo()
        stranded = store.tags.list()["scoreboard/v1"]

        snap._store_tag = tag
        pub = store.publish(snap, "scoreboard")
    version = pub.current_version
    assert version.ref.commit == stranded
    assert version.published_from == Ref("alpha", kept)  # as the commit says
    with store.resolve(version.published_from) as source:  # ...and it reads
        assert (
            source.files.read("/workspace/notes/private.txt")
            == b"the transcript lives here"
        )


def test_provenance_is_a_soft_ref_not_a_parent(tmp_path):
    """The publication's history is one commit deep: the session it came
    from is named in the info, and pinned by nothing."""
    store = Store(tmp_path)
    ws = seeded(store)
    session_ref = ws.ref
    pub = store.publish(ws, "scoreboard")
    version = pub.current_version

    assert version.published_from == session_ref
    assert isinstance(version.published_from, Ref)

    snapshot = pub.open()
    log = list(snapshot.log())
    # The publish commit, and beneath it nothing: the branch was started
    # from the store's empty root, so no commit of the session's is
    # reachable from here and the tag pins none of them alive.
    assert len(log) == 2
    assert log[0].id == version.ref.commit
    assert log[0].info["tool"] == "publish"
    assert log[0].info["name"] == "scoreboard"
    assert log[0].info["version"] == "v1"
    assert log[0].info["published_from"] == str(session_ref)

    session_commits = [e.id for e in ws.log()]
    assert log[0].id not in session_commits
    # The one commit the two share is that empty root, which the session
    # started from too — it holds nothing.
    assert log[1].id == session_commits[-1]
    assert commit_keys(store, Ref(session=version.ref.session, commit=log[1].id)) == []
    snapshot.close()
    ws.close()


def test_info_rides_along_on_the_commit(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard", info={"verified": "green"})
    snapshot = pub.open()
    entry = next(iter(snapshot.log()))
    assert entry.info["verified"] == "green"
    assert entry.info["tool"] == "publish"
    snapshot.close()
    ws.close()


def test_the_version_row_carries_the_callers_info(tmp_path):
    """Listing published apps with their titles is a registry read: the
    caller's keys ride on the row, so no tag has to be opened for them."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard", info={"title": "Scores", "owner": "ann"})
    ws.close()

    version = Store(tmp_path).publications()["scoreboard"].current_version
    assert version.info == {"title": "Scores", "owner": "ann"}
    assert version.paths == ("app/",)

    row = _registry(Store(tmp_path))
    row = row["scoreboard"]["versions"]["v1"]
    assert row["info"] == {"title": "Scores", "owner": "ann"}
    # The provenance keys are row fields already; the info mapping is
    # the caller's own and does not repeat them.
    assert set(row["info"]).isdisjoint({"tool", "name", "version", "published_from"})


def test_a_version_row_written_without_info_reads_as_empty(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()

    registry = _registry(store)
    row = registry["scoreboard"]["versions"]["v1"]
    row.pop("info")
    row.pop("paths")
    _set_registry(store, registry)

    version = Store(tmp_path).publication("scoreboard").current_version
    assert version.info == {}
    assert version.paths == ()
    with pytest.raises(TypeError):
        version.info["title"] = "no"


def test_a_version_and_a_publication_stay_hashable(tmp_path):
    """Public frozen records go in sets and dict keys. The info mapping
    holds whatever JSON the caller passed, so it is out of the hash and
    in the comparison."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "plain")
    store.publish(ws, "tagged", info={"title": "Scores", "labels": ["a", "b"]})
    ws.close()

    pubs = Store(tmp_path).publications()
    for pub in pubs.values():
        assert hash(pub) == hash(pub)
        assert {v: v.version for v in pub.versions}
    assert len({pub for pub in pubs.values()}) == 2

    version = pubs["tagged"].current_version
    other = dataclasses.replace(version, info=MappingProxyType({"title": "Other"}))
    assert version != other
    assert hash(version) == hash(other)


def test_paths_select_what_lands(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    ws.files.write("/workspace/data/seed.csv", "a,b\n1,2\n")
    ws.commit()
    pub = store.publish(ws, "scoreboard", paths=("app/", "data/seed.csv"))
    snapshot = pub.open()
    assert snapshot.files.exists("data/seed.csv")
    assert snapshot.files.exists("app/index.html")
    assert not snapshot.files.exists("notes/private.txt")
    snapshot.close()
    ws.close()


def test_publishing_nothing_is_refused(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    with pytest.raises(ValueError, match="Nothing to publish"):
        store.publish(ws, "scoreboard", paths=("nowhere/",))
    ws.close()


# -- versions and the current pointer ---------------------------------------


def test_publishing_twice_increments_and_moves_current(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.files.write("/workspace/app/index.html", "<h1>scores v2</h1>")
    ws.commit()
    pub = store.publish(ws, "scoreboard")

    assert [v.version for v in pub.versions] == ["v1", "v2"]
    assert pub.current == "v2"
    assert pub.open().files.read("app/index.html") == b"<h1>scores v2</h1>"
    assert pub.open("v1").files.read("app/index.html") == b"<h1>scores</h1>"

    moved = store.set_current("scoreboard", "v1")
    assert moved.current == "v1"
    assert store.publication("scoreboard").current == "v1"
    assert moved.open().files.read("app/index.html") == b"<h1>scores</h1>"
    ws.close()


def test_an_explicit_version_must_be_unused(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard", version="beta")
    assert pub.current == "beta"
    with pytest.raises(ValueError, match="Version already published"):
        store.publish(ws, "scoreboard", version="beta")
    # the default sequence ignores names it did not mint
    assert store.publish(ws, "scoreboard").current == "v1"
    ws.close()


def test_the_default_version_is_the_next_in_the_v_series(tmp_path):
    """The default version name is a series of its own. A version the
    caller named stands outside it and is never counted, so a lineage
    holding v1, v2 and release-1 gets v3 next."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.publish(ws, "scoreboard")
    store.publish(ws, "scoreboard", version="release-1")
    pub = store.publish(ws, "scoreboard")
    assert pub.current == "v3"
    assert [v.version for v in pub.versions] == ["v1", "v2", "v3", "release-1"]
    ws.close()


def test_publish_can_record_a_version_without_taking_the_pointer(tmp_path):
    """current=False records the version and leaves what is served
    alone, so a caller can land the tree first and switch after."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.files.write("/workspace/app/index.html", "<h1>scores v2</h1>")
    ws.commit()

    pub = store.publish(ws, "scoreboard", current=False)
    assert [v.version for v in pub.versions] == ["v1", "v2"]
    assert pub.current == "v1"
    assert pub.open().files.read("app/index.html") == b"<h1>scores</h1>"
    assert pub.open("v2").files.read("app/index.html") == b"<h1>scores v2</h1>"

    promoted = store.set_current("scoreboard", "v2")
    assert promoted.current == "v2"
    ws.close()


def test_the_first_version_is_current_whatever_current_says(tmp_path):
    """A publication must point somewhere, so the version that opens a
    lineage takes the pointer even when the caller declined it."""
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard", current=False)
    assert pub.current == "v1"
    ws.close()


def test_set_current_refuses_a_version_that_is_not_there(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    with pytest.raises(ValueError, match="No such version"):
        store.set_current("scoreboard", "v9")
    with pytest.raises(ValueError, match="No such publication"):
        store.set_current("nope", "v1")
    with pytest.raises(ValueError, match="No such version"):
        store.publication("scoreboard").open("v9")
    ws.close()


def test_publications_lists_every_lineage(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.publish(ws, "dashboard")
    found = store.publications()
    assert sorted(found) == ["dashboard", "scoreboard"]
    assert all(isinstance(p, Publication) for p in found.values())
    assert store.publication("nothing") is None
    assert Store(tmp_path / "empty").publications() == {}
    ws.close()


# -- opening and resolving --------------------------------------------------


def test_a_publication_opens_frozen(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    snapshot = pub.open()
    assert isinstance(snapshot, Workspace)
    assert snapshot.frozen
    assert snapshot.session == "@store/pub/scoreboard/v1"
    assert snapshot.files.read("app/index.html") == b"<h1>scores</h1>"
    with pytest.raises(NotSupportedError):
        snapshot.files.write("app/index.html", "nope")
    snapshot.close()
    ws.close()


def test_a_publication_is_served_with_the_embedders_settings(tmp_path):
    """A publication carries the tree; the live objects a handler calls
    are the embedder's, and it hands them over at the open."""
    from nontainer import PythonConfig

    class Db:
        def read(self):
            return "live"

    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    ws.close()

    db = Db()
    snapshot = pub.open(python=PythonConfig(host_objects={"db": db}))
    assert snapshot.runtime.python_config.host_objects["db"] is db
    assert snapshot.run_python("out = db.read()").namespace["out"] == "live"
    snapshot.close()

    bare = pub.open()
    assert bare.runtime.python_config.host_objects == {}
    bare.close()


def test_a_publication_open_takes_no_root(tmp_path):
    """The root the files were published under is recorded with the
    version, so a second spelling could only contradict it."""
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    ws.close()
    with pytest.raises(TypeError, match="takes no 'root'"):
        pub.open(root="/elsewhere")
    with pytest.raises(TypeError, match="a frozen open takes python, mounts"):
        pub.open(autocommit=False)


def test_store_resolve_takes_a_version_ref(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(ws, "scoreboard").current_version
    resolved = store.resolve(str(version.ref))
    assert resolved.frozen
    assert resolved.files.read("app/index.html") == b"<h1>scores</h1>"
    resolved.close()
    with pytest.raises(WorkspaceError, match="No longer published"):
        store.resolve("@store/pub/scoreboard/v9@" + version.ref.commit)
    ws.close()


def test_a_version_ref_takes_a_short_commit_id(tmp_path):
    """A ref this store hands out is a ref it takes back however the
    commit is spelled: the expansion happens before the registry row is
    compared, so a shortened version ref is not read as unpublished."""
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(ws, "scoreboard").current_version
    short = Ref(version.ref.session, version.ref.commit[:7])

    resolved = store.resolve(str(short))
    assert resolved.files.read("app/index.html") == b"<h1>scores</h1>"
    resolved.close()

    assert store.tags.add(str(short), "shipped") == version.ref.commit
    assert store.tags.list()["shipped"] == version.ref.commit

    ws.files.attach(str(short), "/workspace/peek")
    assert ws.files.read("/workspace/peek/app/index.html") == b"<h1>scores</h1>"

    # and an unpublished version stays refused, short or whole
    ws.files.detach("/workspace/peek")
    store.unpublish("scoreboard", "v1")
    with pytest.raises(WorkspaceError, match="No longer published"):
        store.resolve(str(short))
    ws.close()


def test_a_session_ref_with_a_short_commit_id_tags(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    whole = ws.head

    assert store.tags.add(f"author@{whole[:7]}", "here") == whole
    assert store.tags.list()["here"] == whole
    ws.close()


def test_publication_branches_are_not_sessions(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    assert store.sessions() == ["author"]
    assert not store.exists("@store/pub/scoreboard/v1")
    assert "@store/pub/scoreboard/v1" in store._branches()
    ws.close()


def test_a_publication_outlives_its_session(tmp_path):
    """The point of the derived commit: deleting the session takes the
    transcript, the cache and the history with it, and the published
    version reads exactly as before."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()
    store.delete("author", min_age=0)

    assert store.sessions() == []
    snapshot = store.publication("scoreboard").open()
    assert snapshot.files.read("app/index.html") == b"<h1>scores</h1>"
    snapshot.close()
    # ...and a store tag can still be read with no session to anchor on,
    # because the publication brings its own branch — which the read
    # borrows rather than minting the store's own anchor.
    anchored = store.tags.at("scoreboard/v1")
    assert (
        anchored.files.describe_many("app/index.html")["app/index.html"].sha256
        == sha256(b"<h1>scores</h1>").hexdigest()
    )
    assert anchored.files.read("app/index.html") == b"<h1>scores</h1>"
    anchored.close()
    assert "@store/anchor" not in store._branches()


# -- the static tier --------------------------------------------------------
#
# A publication is an app, and an app with no handlers is a directory of
# files: nothing to execute, so nothing is built to execute it.


def frontend_only(store, session="frontend"):
    """A session whose app is a frontend and nothing else."""
    ws = store.open(session)
    ws.files.write("app/index.html", "<h1>a chart</h1>")
    ws.files.write("app/chart.js", "// every bit of it client-side")
    ws.commit(info={"tool": "seed"})
    return ws


def test_a_publication_with_no_handlers_opens_static(tmp_path):
    store = Store(tmp_path)
    ws = frontend_only(store)
    pub = store.publish(ws, "chart")
    ws.close()

    snapshot = pub.open()
    assert snapshot.runtime.executes is False
    assert snapshot.files.read("app/index.html") == b"<h1>a chart</h1>"
    with pytest.raises(WorkspaceError, match="chart/v1 opened static"):
        snapshot.run_python("1 + 1")
    with pytest.raises(WorkspaceError, match="no handler under app/api/"):
        snapshot.terminal("echo hi")
    snapshot.close()


def test_a_publication_with_a_handler_opens_with_an_executor(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    ws.close()

    snapshot = pub.open()
    assert snapshot.runtime.executes is True
    assert snapshot.run_python("out = 1 + 1").namespace["out"] == 2
    snapshot.close()


def test_a_helper_module_is_not_a_handler(tmp_path):
    """An ``_``-prefixed module under ``app/api/`` is imported by
    handlers and routed to by nothing, so a tree holding only those has
    nothing to run — and an empty handler directory is the same tree
    with one fewer file in it."""
    store = Store(tmp_path)
    ws = frontend_only(store)
    ws.files.write("app/api/_scoring.py", "def total(xs):\n    return sum(xs)\n")
    ws.commit()
    pub = store.publish(ws, "chart")
    ws.close()

    snapshot = pub.open()
    assert snapshot.runtime.executes is False
    assert snapshot.files.read("app/api/_scoring.py").startswith(b"def total")
    snapshot.close()


def test_the_handler_rule_reads_the_root_the_version_records(tmp_path):
    """Detection happens at the publication's own root, so a flat-layout
    session is read at ``/app/api`` the way a rooted one is read at
    ``/workspace/app/api``."""
    store = Store(tmp_path)
    ws = store.open("flat", root="/")
    ws.files.write("app/index.html", "<h1>flat</h1>")
    ws.files.write("app/api/scores.py", "def get(req):\n    return {'n': 1}\n")
    ws.commit()
    pub = store.publish(ws, "flat")
    ws.close()

    snapshot = pub.open()
    assert snapshot.runtime.executes is True
    snapshot.close()


def test_a_directory_named_like_a_handler_is_not_one(tmp_path):
    """A handler is a file. A directory under ``app/api/`` whose name
    ends in ``.py`` routes to nothing, so a tree holding only that is
    as static as an empty handler directory."""
    store = Store(tmp_path)
    ws = frontend_only(store)
    ws.files.write("app/api/notes.py/README", "not a module, a folder")
    ws.commit()
    pub = store.publish(ws, "chart")
    ws.close()

    snapshot = pub.open()
    assert snapshot.runtime.executes is False
    snapshot.close()


def test_a_static_open_takes_the_embedders_settings_and_builds_nothing(tmp_path):
    """One table serves every publication, so the settings arrive
    whatever the tier a name turns out to be: they are accepted and go
    unused, and the factory is never called."""
    from nontainer import PythonConfig

    store = Store(tmp_path)
    ws = frontend_only(store)
    pub = store.publish(ws, "chart")
    ws.close()

    def factory():
        raise AssertionError("a static open builds no executor")

    snapshot = pub.open(
        python=PythonConfig(host_objects={"db": object()}),
        executor_factory=factory,
        max_observation=1_000,
    )
    assert snapshot.runtime.executes is False
    snapshot.close()


def test_the_static_refusal_names_the_ref_that_runs_code(tmp_path):
    """Staticness is a fact about a publication, not about the state
    behind it: the refusal hands over the ref, and resolving that ref
    opens a workspace with an executor like any other frozen open."""
    store = Store(tmp_path)
    ws = frontend_only(store)
    version = store.publish(ws, "chart").current_version
    ws.close()

    snapshot = store.publication("chart").open()
    with pytest.raises(WorkspaceError) as refusal:
        snapshot.run_python("1 + 1")
    snapshot.close()
    assert str(version.ref) in str(refusal.value)

    resolved = store.resolve(str(version.ref))
    assert resolved.runtime.executes is True
    assert resolved.run_python("out = 1 + 1").namespace["out"] == 2
    resolved.close()


# -- refusals ---------------------------------------------------------------


def test_a_dirty_workspace_is_refused(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    ws.autocommit = False
    ws.files.write("/workspace/app/index.html", "<h1>uncommitted</h1>")
    assert ws.uncommitted
    with pytest.raises(WorkspaceError, match="ws.commit\\(\\) or drop"):
        store.publish(ws, "scoreboard")
    ws.discard()
    assert store.publish(ws, "scoreboard").current == "v1"
    ws.close()


def test_a_workspace_from_another_store_is_refused(tmp_path):
    mine = Store(tmp_path / "mine")
    theirs = Store(tmp_path / "theirs")
    ws = seeded(theirs)
    with pytest.raises(WorkspaceError, match="Cannot publish"):
        mine.publish(ws, "scoreboard")
    loose = Workspace(KvgitProvider.open(None, session="loose"))
    with pytest.raises(WorkspaceError, match="no store owns it"):
        mine.publish(loose, "scoreboard")
    loose.close()
    ws.close()


def test_unversioned_and_factory_stores_refuse(tmp_path):
    pytest.importorskip("agentfs_sdk")
    plain = Store(tmp_path / "agentfs", backend="agentfs")
    ws = plain.open("author")
    ws.files.write("app/index.html", "<h1>hi</h1>")
    with pytest.raises(NotSupportedError, match="kvgit"):
        plain.publish(ws, "scoreboard")
    ws.close()

    factory = Store(provider_factory=lambda s: KvgitProvider.open(None, session=s))
    other = factory.open("author")
    with pytest.raises(NotSupportedError, match="provider_factory"):
        factory.publish(other, "scoreboard")
    other.close()


def test_a_bad_publication_name_is_refused(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    for bad in ("with/slash", "", ".dotted", "per%cent"):
        with pytest.raises(ValueError, match="publication name"):
            store.publish(ws, bad)
    for version in ("a/b", ".dotted"):
        with pytest.raises(ValueError, match="version name"):
            store.publish(ws, "scoreboard", version=version)
    ws.close()


# -- unpublish --------------------------------------------------------------


def test_unpublish_removes_the_tag_the_branch_and_the_record(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.unpublish("scoreboard", "v1", min_age=0)

    assert store.publication("scoreboard") is None
    assert store.tags.list() == {}
    assert "@store/pub/scoreboard/v1" not in store._branches()
    assert _registry(store) == {}
    ws.close()


def test_unpublish_refuses_the_current_version_while_others_remain(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.publish(ws, "scoreboard")
    with pytest.raises(WorkspaceError, match="current version"):
        store.unpublish("scoreboard", "v2", min_age=0)
    # the other one goes without argument, and current stays put
    store.unpublish("scoreboard", "v1", min_age=0)
    pub = store.publication("scoreboard")
    assert [v.version for v in pub.versions] == ["v2"]
    assert pub.current == "v2"
    # ...and now the last one may go, current or not
    store.unpublish("scoreboard", "v2", min_age=0)
    assert store.publication("scoreboard") is None
    ws.close()


def _registry(store):
    """The store's publication registry, as stored in its backend."""
    return store._registry_read()


def _set_registry(store, registry):
    """Write the registry straight into the backend, as an older release
    or a hand edit would have left it."""
    store.repo.store.set("__nontainer_publications__", json.dumps(registry).encode())


def _registry_write_dies(monkeypatch):
    """Make the record's write raise, so a publish dies exactly where
    its branch and tag are already in the store and its record is
    not — the one window publish cannot make atomic."""

    def boom(self, *args, **kwargs):
        raise RuntimeError("the process died writing the registry")

    monkeypatch.setattr(Store, "_record_version", boom)


def test_a_publish_that_died_before_its_record_is_resumed(tmp_path, monkeypatch):
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard")
    monkeypatch.undo()

    stranded = store.tags.list()["scoreboard/v1"]
    assert store.publication("scoreboard") is None
    assert "@store/pub/scoreboard/v1" in store._branches()

    # the same publish again: the branch is that attempt's, so it is
    # adopted rather than rebuilt or refused
    pub = store.publish(ws, "scoreboard")
    assert [v.version for v in pub.versions] == ["v1"]
    assert pub.current_version.ref.commit == stranded
    assert pub.open().files.read("app/index.html") == b"<h1>scores</h1>"
    assert [b for b in store._branches() if b.startswith("@store/pub/")] == [
        "@store/pub/scoreboard/v1"
    ]
    ws.close()


def test_a_publish_that_died_leaves_a_tag_the_retry_adopts(tmp_path, monkeypatch):
    """The tag is written with the branch, so the retry finds it there
    and keeps it rather than refusing its own name."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", version="beta")
    monkeypatch.undo()

    assert "scoreboard/beta" in store.tags.list()
    pub = store.publish(ws, "scoreboard", version="beta")
    assert pub.current == "beta"
    assert store.tags.list()["scoreboard/beta"] == pub.current_version.ref.commit
    ws.close()


def test_a_resumed_row_records_the_commits_info_not_the_retrys(tmp_path, monkeypatch):
    """The adopted commit is immutable, so the retry's info never landed
    anywhere. Recording it on the row would make Version.info disagree
    with what Publication.open() serves."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", info={"title": "a", "dropped": "yes"})
    monkeypatch.undo()

    pub = store.publish(ws, "scoreboard", info={"title": "b"})
    version = pub.current_version
    assert version.info == {"title": "a", "dropped": "yes"}

    row = store._registry_read()
    assert row["scoreboard"]["versions"]["v1"]["info"] == dict(version.info)

    snapshot = pub.open()
    entry = next(iter(snapshot.log()))
    assert entry.info["title"] == "a"
    assert entry.info["dropped"] == "yes"
    snapshot.close()
    ws.close()


def test_a_resumed_tag_carries_the_commits_info_not_the_retrys(tmp_path, monkeypatch):
    """The tag is minted late when the crash came between the commit and
    the tag, and it describes the commit it names."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", info={"title": "a"})
    monkeypatch.undo()
    store.tags.delete("scoreboard/v1")

    store.publish(ws, "scoreboard", info={"title": "b"})
    assert store.tags.info("scoreboard/v1").info["title"] == "a"
    ws.close()


def test_a_stranded_branch_from_another_attempt_is_refused_and_cleared(
    tmp_path, monkeypatch
):
    """A recordless branch whose commit is not this publish's is not
    adopted: the message names the branch and unpublish clears it."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", version="v1")
    monkeypatch.undo()

    ws.files.write("/workspace/app/index.html", "<h1>different</h1>")
    ws.commit()
    with pytest.raises(WorkspaceError, match="@store/pub/scoreboard/v1"):
        store.publish(ws, "scoreboard", version="v1")

    # no record names it, and unpublish takes it out anyway
    assert store.publication("scoreboard") is None
    store.unpublish("scoreboard", "v1", min_age=0)
    assert "@store/pub/scoreboard/v1" not in store._branches()
    assert store.tags.list() == {}

    fresh = store.publish(ws, "scoreboard", version="v1")
    assert fresh.open().files.read("app/index.html") == b"<h1>different</h1>"
    ws.close()


def test_publishing_other_paths_is_a_different_attempt(tmp_path, monkeypatch):
    """Adoption matches on what was published as well as where from, so
    a retry that widened paths= is refused rather than served the
    narrower tree."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", version="v1", paths=("app/",))
    monkeypatch.undo()

    with pytest.raises(WorkspaceError, match="@store/pub/scoreboard/v1"):
        store.publish(ws, "scoreboard", version="v1", paths=("app/", "notes/"))
    ws.close()


def test_excluding_other_paths_is_a_different_attempt(tmp_path, monkeypatch):
    """What was left out is part of what was published, so a retry that
    narrowed exclude= is refused rather than served the other tree."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", version="v1")
    monkeypatch.undo()

    with pytest.raises(WorkspaceError, match="@store/pub/scoreboard/v1"):
        store.publish(ws, "scoreboard", version="v1", exclude=())
    ws.close()


def test_a_commit_without_exclude_is_still_a_publish_attempt():
    """A version published before publish recorded ``exclude`` carries
    only the other keys, and is a publication all the same."""
    from nontainer.store import _is_publish_attempt

    info = {
        "tool": "publish",
        "name": "scoreboard",
        "version": "v1",
        "published_from": "author@abc",
        "paths": ["app/"],
    }
    assert _is_publish_attempt(info, {"name": "scoreboard", "version": "v1"})
    # ...but it is not the attempt of a publish that records one
    assert not _is_publish_attempt(info, {"exclude": ["app/logs/"]})


def test_a_commit_without_ignore_patterns_records_none():
    """A version published before publish recorded ignore patterns is
    the attempt of a publish from a workspace without any, and of no
    other."""
    from nontainer.store import _is_publish_attempt

    info = {
        "tool": "publish",
        "name": "scoreboard",
        "version": "v1",
        "published_from": "author@abc",
        "paths": ["app/"],
        "exclude": [],
    }
    assert _is_publish_attempt(info, {"ignore": []})
    assert not _is_publish_attempt(info, {"ignore": ["*.log"]})


# -- ignore patterns travel with the version ---------------------------------

PATTERNS = ("__pycache__/", "*.log")


def ignoring_author(store, session="author"):
    """A session with ignore patterns and an app to publish."""
    ws = store.open(session, ignore=PATTERNS)
    ws.files.write("app/index.html", "<h1>scores</h1>")
    ws.commit(info={"tool": "seed"})
    return ws


def test_a_version_records_its_workspaces_ignore_patterns(tmp_path):
    """An app served from a publication keeps the rules its author
    had: every frozen open of the version starts from them."""
    store = Store(tmp_path)
    ws = ignoring_author(store)
    pub = store.publish(ws, "scoreboard")
    version = pub.current_version

    assert version.ignore == PATTERNS
    assert version.info == {}
    assert _registry(store)["scoreboard"]["versions"]["v1"]["ignore"] == list(PATTERNS)
    assert store.tags.info("scoreboard/v1").info["ignore"] == list(PATTERNS)

    with pub.open() as served:
        assert served.ignore == PATTERNS
        assert served._ignores("/workspace/app/run.log")
    with store.tags.at(version.tag) as tagged:
        assert tagged.ignore == PATTERNS
    with store.resolve(version.ref) as resolved:
        assert resolved.ignore == PATTERNS
    with store.resolve(Ref.at_tag(version.tag, version.ref.commit)) as by_tag:
        assert by_tag.ignore == PATTERNS
    # ...and a session's own ref records nothing: it is the caller's
    with store.resolve(ws.ref) as session_state:
        assert session_state.ignore == ()
    ws.close()


def test_ignore_at_the_call_replaces_what_the_version_recorded(tmp_path):
    store = Store(tmp_path)
    ws = ignoring_author(store)
    pub = store.publish(ws, "scoreboard")
    version = pub.current_version

    with pub.open(ignore=["*.tmp"]) as served:
        assert served.ignore == ("*.tmp",)
    with pub.open(ignore=()) as served:
        assert served.ignore == ()
        assert not served._ignores("/workspace/app/run.log")
    with pub.open(ignore=None) as served:  # None is not passing it
        assert served.ignore == PATTERNS
    with store.tags.at(version.tag, ignore=()) as tagged:
        assert tagged.ignore == ()
    with store.resolve(version.ref, ignore=["*.tmp"]) as resolved:
        assert resolved.ignore == ("*.tmp",)
    ws.close()


def test_a_version_without_ignore_patterns_opens_with_none(tmp_path):
    """A workspace without patterns publishes a version that records
    none, and a row and commit written before patterns were recorded
    read the same way."""
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    assert pub.current_version.ignore == ()
    with pub.open() as served:
        assert served.ignore == ()

    registry = _registry(store)
    del registry["scoreboard"]["versions"]["v1"]["ignore"]
    _set_registry(store, registry)
    pub = store.publication("scoreboard")
    assert pub.current_version.ignore == ()
    with pub.open() as served:
        assert served.ignore == ()
    with pub.open(ignore=["*.log"]) as served:
        assert served.ignore == ("*.log",)
    ws.close()


def test_a_retry_with_other_ignore_patterns_is_another_attempt(tmp_path, monkeypatch):
    """Two publishes of one tree with different ignore patterns serve
    differently, so a retry with other patterns does not adopt the
    version a dead attempt left: it is refused by name."""
    store = Store(tmp_path)
    ws = ignoring_author(store)
    with monkeypatch.context() as m:
        _registry_write_dies(m)
        with pytest.raises(RuntimeError):
            store.publish(ws, "scoreboard", version="v1")
    other = store.open("author", ignore=["*.tmp"])
    try:
        with pytest.raises(WorkspaceError, match="@store/pub/scoreboard/v1"):
            store.publish(other, "scoreboard", version="v1")
    finally:
        other.close()
    # the same patterns adopt it
    pub = store.publish(ws, "scoreboard", version="v1")
    assert pub.current_version.ignore == PATTERNS
    ws.close()


def test_unpublish_leaves_a_store_tag_it_did_not_publish_alone(tmp_path):
    """A store tag may hold a slash, so 'release/prod' is a version of
    'release' by name alone. Only what carries publish's own provenance
    is cleared; anything else is left where it is."""
    store = Store(tmp_path)
    ws = seeded(store)
    tagged = store.tags.add(ws, "release/prod")

    with pytest.raises(ValueError, match="release/prod"):
        store.unpublish("release", "prod", min_age=0)

    assert store.tags.list() == {"release/prod": tagged}
    at = store.tags.at("release/prod")
    assert at.files.read("/workspace/app/index.html") == b"<h1>scores</h1>"
    at.close()
    ws.close()


def test_unpublish_clears_a_stranded_branch_whose_tag_never_landed(
    tmp_path, monkeypatch
):
    """The commit lands before the tag, so an attempt can die with a
    branch and no tag at all. The branch's own info is what proves it
    came from a publish."""
    store = Store(tmp_path)
    ws = seeded(store)
    _registry_write_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard")
    monkeypatch.undo()
    store.tags.delete("scoreboard/v1")

    assert store.tags.list() == {}
    assert "@store/pub/scoreboard/v1" in store._branches()
    store.unpublish("scoreboard", "v1", min_age=0)
    assert "@store/pub/scoreboard/v1" not in store._branches()
    ws.close()


def _publication_commit_dies(monkeypatch):
    """Die on the publication branch's commit: the reserved branch is
    made, and nothing is written on it."""
    from kvgit import Worktree

    real = Worktree.commit

    def dying(self, *args, **kwargs):
        if self.branch.startswith("@store/pub/"):
            raise RuntimeError("the machine went away before the commit")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Worktree, "commit", dying)


def test_a_publish_that_died_before_committing_is_simply_retried(tmp_path, monkeypatch):
    """A reserved branch that holds nothing yet is nobody's state: the
    retry writes on it rather than refusing it as a leftover."""
    store = Store(tmp_path)
    ws = seeded(store)
    _publication_commit_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", version="v1")
    monkeypatch.undo()
    assert "@store/pub/scoreboard/v1" in store._branches()

    version = store.publish(ws, "scoreboard", version="v1")
    assert version.open().files.read("app/index.html") == b"<h1>scores</h1>"
    ws.close()


def test_unpublish_clears_a_branch_that_died_before_committing(tmp_path, monkeypatch):
    """Nothing on the branch carries a publish's provenance, and nothing
    has to: an empty branch is cleared without it."""
    store = Store(tmp_path)
    ws = seeded(store)
    _publication_commit_dies(monkeypatch)
    with pytest.raises(RuntimeError):
        store.publish(ws, "scoreboard", version="v1")
    monkeypatch.undo()

    store.unpublish("scoreboard", "v1", min_age=0)
    assert "@store/pub/scoreboard/v1" not in store._branches()
    ws.close()


def test_unpublish_refuses_what_is_not_there(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    with pytest.raises(ValueError, match="No such version"):
        store.unpublish("scoreboard", "v9")
    with pytest.raises(ValueError, match="No such publication"):
        store.unpublish("nothing", "v1")
    ws.close()


# -- the registry -----------------------------------------------------------


def test_the_registry_survives_reopening_the_store(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()
    store.close()

    reopened = Store(tmp_path)
    pub = reopened.publication("scoreboard")
    assert pub is not None and pub.current == "v1"
    assert pub.open().files.read("app/index.html") == b"<h1>scores</h1>"


def test_a_store_with_no_layout_keeps_the_registry_in_memory(tmp_path):
    """A provider_factory owns where state lives, so there is no backend
    of the store's own to keep it in: the registry lives as long as the
    Store object."""
    store = Store(
        tmp_path, provider_factory=lambda s: KvgitProvider.open(None, session=s)
    )
    assert store.publications() == {}
    row = {"tag": "scoreboard/v1", "ref": "@store/pub/scoreboard/v1@" + "a" * 40}
    store._update_registry(
        lambda r: r.update(scoreboard={"versions": {"v1": row}, "current": "v1"})
    )
    assert list(store.publications()) == ["scoreboard"]
    assert not (tmp_path / "publications.json").exists()
    assert Store(tmp_path).publications() == {}


def test_an_unreadable_registry_says_so(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.repo.store.set("__nontainer_publications__", b"{not json")
    with pytest.raises(WorkspaceError, match="unreadable"):
        store.publications()
    ws.close()


def test_an_unreadable_legacy_registry_file_says_so(tmp_path, caplog):
    """A file an earlier release kept is imported on first use. One that
    does not parse is logged there and the read goes on, and the
    explicit import refuses it."""
    store = Store(tmp_path)
    ws = seeded(store)
    ws.close()
    (tmp_path / "publications.json").write_text("{not json")
    with caplog.at_level("WARNING", logger="nontainer.store"):
        assert Store(tmp_path).publications() == {}
    assert "publications.json" in caplog.text
    with pytest.raises(WorkspaceError, match="unreadable"):
        Store(tmp_path).import_registry()


# -- concurrent publishing ---------------------------------------------------


def test_two_stores_publishing_different_names_both_land(tmp_path):
    """Two Store objects over one path are two handles on one registry
    file. Read-modify-write around the file rather than under a lock
    would drop one record while its branch and tag stayed."""
    stores = [Store(tmp_path), Store(tmp_path)]
    sessions = [seeded(stores[0], "a"), seeded(stores[1], "b")]
    done = []

    def publish(store, ws, name):
        done.append(store.publish(ws, name).name)

    threads = [
        threading.Thread(target=publish, args=(store, ws, name))
        for store, ws, name in zip(stores, sessions, ("first", "second"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(done) == ["first", "second"]
    registry = _registry(Store(tmp_path))
    assert sorted(registry) == ["first", "second"]
    for name in ("first", "second"):
        assert Store(tmp_path).publication(name).open().files.exists("app/index.html")
    for ws in sessions:
        ws.close()


def test_two_stores_publishing_one_name_get_two_versions(tmp_path):
    """The harder race: both readers see the same version list, so both
    would pick v1 — the version number has to be chosen inside the same
    lock the write lands under."""
    stores = [Store(tmp_path), Store(tmp_path)]
    sessions = [seeded(stores[0], "a"), seeded(stores[1], "b")]
    errors = []

    def publish(store, ws):
        try:
            store.publish(ws, "scoreboard")
        except Exception as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [
        threading.Thread(target=publish, args=(store, ws))
        for store, ws in zip(stores, sessions)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    pub = Store(tmp_path).publication("scoreboard")
    assert [v.version for v in pub.versions] == ["v1", "v2"]
    assert {v.published_from.session for v in pub.versions} == {"a", "b"}
    branches = set(Store(tmp_path)._branches())
    for version in pub.versions:
        assert version.ref.session in branches
    for ws in sessions:
        ws.close()


# -- create_only -------------------------------------------------------------


def test_create_only_opens_a_lineage(tmp_path):
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard", create_only=True)
    assert [v.version for v in pub.versions] == ["v1"]
    assert pub.current == "v1"
    ws.close()


def test_create_only_refuses_a_name_that_is_already_published(tmp_path):
    """The refusal lands before anything is written: no branch, no tag,
    no commit, no record."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")

    registry = _registry(store)
    branches = sorted(store._branches())
    tags = dict(store.tags.list())

    with pytest.raises(ValueError, match="already published"):
        store.publish(ws, "scoreboard", create_only=True)

    assert _registry(store) == registry
    assert sorted(store._branches()) == branches
    assert dict(store.tags.list()) == tags
    ws.close()


def test_create_only_refuses_a_name_whose_pointer_moved_off_v1(tmp_path):
    """Any version of the name counts, not just the current one."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard", current=False, version="draft")
    with pytest.raises(ValueError, match="already published"):
        store.publish(ws, "scoreboard", create_only=True)
    ws.close()


def test_create_only_lets_exactly_one_of_two_racing_publishes_win(tmp_path):
    """Two workers that each checked the name was free: without this the
    loser silently publishes a second version of someone else's app."""
    stores = [Store(tmp_path), Store(tmp_path)]
    sessions = [seeded(stores[0], "a"), seeded(stores[1], "b")]
    gate = threading.Barrier(2)
    landed = []
    errors = []

    def publish(store, ws):
        gate.wait()
        try:
            landed.append(store.publish(ws, "scoreboard", create_only=True))
        except ValueError as e:
            errors.append(e)

    threads = [
        threading.Thread(target=publish, args=(store, ws))
        for store, ws in zip(stores, sessions)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(landed) == 1 and len(errors) == 1
    pub = Store(tmp_path).publication("scoreboard")
    assert [v.version for v in pub.versions] == ["v1"]
    for ws in sessions:
        ws.close()


# -- a retained Publication is not a licence ---------------------------------


def test_a_retained_publication_will_not_open_an_unpublished_version(tmp_path):
    """The Publication object is a snapshot of the registry, not a
    capability: unpublish means unpublish, grace period or not."""
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    store.unpublish("scoreboard", "v1")  # default grace: commits linger

    with pytest.raises(WorkspaceError, match="No longer published"):
        pub.open()
    with pytest.raises(WorkspaceError, match="No longer published"):
        pub.open("v1")
    with pytest.raises(WorkspaceError, match="No longer published"):
        store.resolve(str(pub.current_version.ref))
    ws.close()


def test_opening_an_unpublished_version_creates_no_branch(tmp_path):
    """kvgit creates a branch opened by an unknown name, so a stale ref
    could resurrect the branch unpublish deleted — and the leftover
    would then block republishing that version."""
    store = Store(tmp_path)
    ws = seeded(store)
    pub = store.publish(ws, "scoreboard")
    store.unpublish("scoreboard", "v1", min_age=0)
    before = set(store._branches())
    assert "@store/pub/scoreboard/v1" not in before

    for attempt in (
        lambda: pub.open(),
        lambda: store.resolve(str(pub.current_version.ref)),
    ):
        with pytest.raises(WorkspaceError):
            attempt()
    assert set(store._branches()) == before

    # ...so the name is free again
    republished = store.publish(ws, "scoreboard", version="v1")
    assert republished.current == "v1"
    assert republished.open().files.read("app/index.html") == b"<h1>scores</h1>"
    ws.close()


def test_resolve_refuses_a_stale_commit_on_a_live_publication(tmp_path):
    """Same version name, different commit: the registry's ref is the
    only one that resolves."""
    store = Store(tmp_path)
    ws = seeded(store)
    stale = store.publish(ws, "scoreboard", version="v1").current_version.ref
    store.unpublish("scoreboard", "v1", min_age=0)
    ws.files.write("/workspace/app/index.html", "<h1>different</h1>")
    ws.commit()
    fresh = store.publish(ws, "scoreboard", version="v1").current_version.ref

    assert stale.commit != fresh.commit
    with pytest.raises(WorkspaceError, match="No longer published"):
        store.resolve(str(stale))
    assert store.resolve(str(fresh)).files.read("app/index.html") == (
        b"<h1>different</h1>"
    )
    ws.close()


# -- provenance is not the caller's to write --------------------------------


def test_info_may_not_overwrite_the_provenance_keys(tmp_path):
    """A false published_from in an immutable commit outlives every
    chance to notice it, so it is refused rather than overridden."""
    store = Store(tmp_path)
    ws = seeded(store)
    for bad in (
        {"published_from": "someone-else@deadbeef"},
        {"tool": "not-publish"},
        {"name": "other"},
        {"version": "v99"},
        {"paths": ["everything/"]},
        {"exclude": []},
        {"ignore": ["*.log"]},
    ):
        with pytest.raises(ValueError, match="info may not set"):
            store.publish(ws, "scoreboard", info=bad)
    with pytest.raises(ValueError, match="'name', 'version'"):
        store.publish(ws, "scoreboard", info={"version": "v9", "name": "x"})

    # nothing was written by any of those
    assert store.publication("scoreboard") is None
    assert store.tags.list() == {}
    assert store._branches() == ["author"]

    # a key of the caller's own still rides along
    pub = store.publish(ws, "scoreboard", info={"published_by": "the studio"})
    entry = next(iter(pub.open().log()))
    assert entry.info["published_by"] == "the studio"
    assert entry.info["published_from"] == str(ws.ref)
    ws.close()


def test_publishing_an_old_format_state_writes_rows_and_leaves_the_table(tmp_path):
    """A session whose metadata is still the one legacy table publishes
    a row per file like any other: the rows are asked of a filesystem
    over the source commit, and the table — which describes files this
    publication does not hold — never travels."""
    store = Store(tmp_path)
    ws = seeded(store)
    to_legacy_table(ws)
    assert VirtualFS.METADATA_KEY in commit_keys(store, ws.ref)
    assert not [k for k in commit_keys(store, ws.ref) if VirtualFS.is_metadata_key(k)]

    pub = store.publish(ws, "scoreboard")
    keys = commit_keys(store, pub.current_version.ref)

    assert VirtualFS.METADATA_KEY not in keys
    rows = {
        VirtualFS.path_for_metadata_key(k) for k in keys if VirtualFS.is_metadata_key(k)
    }
    assert {"workspace/app/index.html", "workspace/app/api/scores.py"} <= rows
    assert "workspace/notes/private.txt" not in rows

    snapshot = pub.open()
    try:
        assert sorted(snapshot.files.list("app", recursive=True)) == [
            "app/api",
            "app/api/scores.py",
            "app/index.html",
        ]
        body = snapshot.files.read("/workspace/app/index.html")
        assert snapshot.files.fs.stat("/workspace/app/index.html").size == len(body)
        assert (
            snapshot.files.describe_many("app/index.html")["app/index.html"].sha256
            == sha256(body).hexdigest()
        )
    finally:
        snapshot.close()
    ws.close()


def test_a_publication_ref_is_a_tag_source(tmp_path):
    """A ref nontainer hands out is a ref nontainer takes back: the
    version's own ref names a commit on a reserved branch, and naming
    that commit store-scoped is a read of the branch and a write of the
    tag."""
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(ws, "scoreboard").current_version
    ws.close()

    commit = store.tags.add(version.ref, "snap", info={"by": "ann"})

    assert commit == version.ref.commit
    info = store.tags.info("snap")
    assert info is not None
    assert info.id == version.ref.commit
    assert info.info["by"] == "ann"

    with store.resolve(version.ref) as resolved:
        assert resolved.files.read("app/index.html") == b"<h1>scores</h1>"
    with store.tags.at("snap") as snap:
        assert snap.files.read("app/index.html") == b"<h1>scores</h1>"


def test_a_publication_ref_spelled_as_a_string_is_a_tag_source(tmp_path):
    """The string spelling of that ref names the same commit."""
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(ws, "scoreboard").current_version
    ws.close()

    assert store.tags.add(str(version.ref), "snap") == version.ref.commit


def test_tagging_an_unpublished_reserved_branch_is_refused(tmp_path):
    """A reserved branch the registry does not hold is not a tag
    source, and the refusal says so instead of minting the branch."""
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(ws, "scoreboard").current_version
    ws.close()

    made_up = Ref(session="@store/pub/nothing/v1", commit=version.ref.commit)
    with pytest.raises(WorkspaceError, match="No longer published"):
        store.tags.add(made_up, "snap")
    assert store.tags.list() == {"scoreboard/v1": version.ref.commit}
    assert "@store/pub/nothing/v1" not in store._branches()


def test_publication_meta_is_set_read_and_replaced_whole(tmp_path):
    """The mutable half of a publication that is not a version pointer:
    a mapping on the row, replaced entire, read back from both listing
    verbs."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()

    assert store.publication("scoreboard").meta == {}

    store.set_meta("scoreboard", {"title": "Scores", "owner": "ann"})

    assert store.publication("scoreboard").meta == {"title": "Scores", "owner": "ann"}
    assert store.publications()["scoreboard"].meta["title"] == "Scores"
    assert Store(tmp_path).publication("scoreboard").meta["owner"] == "ann"

    store.set_meta("scoreboard", {"title": "Scoreboard"})

    assert store.publication("scoreboard").meta == {"title": "Scoreboard"}


def test_publication_meta_is_a_read_only_mapping(tmp_path):
    """A Publication is a record of the registry, not a handle on it:
    writing through .meta is refused, and a snapshot taken before a
    set_meta keeps what it was fetched with."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()
    store.set_meta("scoreboard", {"title": "Scores"})

    before = store.publication("scoreboard")
    store.set_meta("scoreboard", {"title": "Renamed"})

    assert before.meta == {"title": "Scores"}
    assert store.publication("scoreboard").meta == {"title": "Renamed"}
    with pytest.raises(TypeError):
        before.meta["title"] = "nope"


def test_publication_meta_survives_a_later_publish(tmp_path):
    """Publishing a version says nothing about the publication's own
    metadata, so it is left exactly as it was — and a new lineage
    starts empty."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.set_meta("scoreboard", {"title": "Scores"})

    pub = store.publish(ws, "scoreboard")

    assert pub.meta == {"title": "Scores"}
    assert [v.version for v in pub.versions] == ["v1", "v2"]
    assert store.publish(ws, "other").meta == {}
    ws.close()


def test_publication_meta_goes_with_the_last_unpublish(tmp_path):
    """Metadata belongs to the row, and the last version takes the row
    — so republishing the name starts empty rather than inheriting what
    the old publication was called."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    store.publish(ws, "scoreboard", current=False)
    store.set_meta("scoreboard", {"title": "Scores"})

    store.unpublish("scoreboard", "v2")
    assert store.publication("scoreboard").meta == {"title": "Scores"}

    store.unpublish("scoreboard", "v1")
    assert store.publication("scoreboard") is None
    assert store.publish(ws, "scoreboard").meta == {}
    ws.close()


def test_publication_meta_of_an_old_row_reads_as_empty(tmp_path):
    """A registry written before the field existed has no meta key, and
    reads as an empty mapping rather than raising."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()

    registry = _registry(store)
    registry["scoreboard"].pop("meta", None)
    _set_registry(store, registry)

    assert Store(tmp_path).publication("scoreboard").meta == {}


def test_set_meta_refuses_a_bad_value_or_an_unknown_name(tmp_path):
    """The caller's mistakes, all ValueError: not a mapping, not JSON,
    no such publication."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()

    for bad in ("title", [("title", "Scores")], None, 7):
        with pytest.raises(ValueError, match="mapping"):
            store.set_meta("scoreboard", bad)
    with pytest.raises(ValueError, match="JSON"):
        store.set_meta("scoreboard", {"handler": object()})
    with pytest.raises(ValueError, match="No such publication"):
        store.set_meta("nothing", {"title": "Scores"})

    assert store.publication("scoreboard").meta == {}


def test_concurrent_set_meta_keeps_the_rest_of_the_registry(tmp_path):
    """Two writers replacing two publications' metadata at once: the
    registry is read, changed and written under one lock, so neither
    call drops the other's row, versions or pointer."""
    stores = [Store(tmp_path), Store(tmp_path)]
    ws = seeded(stores[0])
    for name in ("first", "second"):
        stores[0].publish(ws, name)
    ws.close()

    ready = threading.Barrier(2)
    errors = []

    def rename(store, name):
        try:
            ready.wait()
            store.set_meta(name, {"title": name.title()})
        except Exception as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [
        threading.Thread(target=rename, args=(store, name))
        for store, name in zip(stores, ("first", "second"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    fresh = Store(tmp_path).publications()
    assert sorted(fresh) == ["first", "second"]
    for name in ("first", "second"):
        assert fresh[name].meta == {"title": name.title()}
        assert [v.version for v in fresh[name].versions] == ["v1"]
        assert fresh[name].current == "v1"


def _unpublish_between_check_and_open(tmp_path, read):
    """Drive ``read`` past its registration check, let an unpublish of
    that very version land in another thread, and report what the store
    looks like afterwards.

    The hook waits for the unpublish rather than racing it, so the
    window is opened deliberately instead of by timing. Nothing holds
    the unpublish off: the registry is shared across hosts and no lock
    spans them, so what is tested is that the open after the check
    creates no branch, and the read either reads the version or says
    it is no longer published.

    Half a second is ample for the unpublish to land (it takes
    milliseconds). A machine stalled for longer could only leave the
    window closed, which tests less, never fail a correct store.
    """
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(ws, "scoreboard").current_version
    ws.close()

    checked = threading.Event()
    unpublished = threading.Event()
    real = store._require_branch

    def hook(name, op):
        real(name, op)
        checked.set()
        unpublished.wait(timeout=0.5)

    store._require_branch = hook
    outcome = {}

    def remove():
        checked.wait(timeout=5.0)
        try:
            Store(tmp_path).unpublish("scoreboard", "v1", min_age=0)
        except Exception as e:  # noqa: BLE001 - reported below
            outcome["unpublish"] = e
        unpublished.set()

    remover = threading.Thread(target=remove)
    remover.start()
    try:
        outcome["read"] = read(store, version)
    except Exception as e:  # noqa: BLE001 - reported below
        outcome["read"] = e
    finally:
        checked.set()
        remover.join(timeout=10.0)
    store._require_branch = real
    return store, version, outcome


def test_tagging_a_publication_ref_cannot_straddle_an_unpublish(tmp_path):
    """A check that passed and an open that followed must not sit
    either side of an unpublish: opening a kvgit branch by a name it no
    longer knows mints it, and a reserved branch no record names blocks
    republishing that version for good."""

    def read(store, version):
        return store.tags.add(version.ref, "snap")

    store, version, outcome = _unpublish_between_check_and_open(tmp_path, read)

    assert outcome.get("unpublish") is None
    if isinstance(outcome["read"], Exception):
        assert isinstance(outcome["read"], WorkspaceError)
        assert "No longer published" in str(outcome["read"])
        assert "snap" not in store.tags.list()
    else:
        assert outcome["read"] == version.ref.commit
        assert store.tags.info("snap").id == version.ref.commit
    assert version.ref.session not in Store(tmp_path)._branches()
    assert Store(tmp_path).publication("scoreboard") is None


def test_resolving_a_publication_ref_cannot_straddle_an_unpublish(tmp_path):
    """The same window on the read side, which is also the one
    ws.files.attach opens: no ordering may leave the reserved branch
    behind."""

    def read(store, version):
        ws = store.resolve(version.ref)
        try:
            return ws.files.read("app/index.html")
        finally:
            ws.close()

    store, version, outcome = _unpublish_between_check_and_open(tmp_path, read)

    assert outcome.get("unpublish") is None
    if isinstance(outcome["read"], Exception):
        assert isinstance(outcome["read"], WorkspaceError)
        assert "No longer published" in str(outcome["read"])
    else:
        assert outcome["read"] == b"<h1>scores</h1>"
    assert version.ref.session not in Store(tmp_path)._branches()
    assert Store(tmp_path).publication("scoreboard") is None


def test_set_meta_takes_a_copy_of_what_it_is_given(tmp_path):
    """A record holds its own data: the caller's nested containers are
    normalized on the way in, so editing them afterwards says nothing
    about the publication."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()

    given = {"title": "Scores", "owners": ["ann"], "links": {"home": "/"}}
    pub = store.set_meta("scoreboard", given)
    given["owners"].append("bo")
    given["links"]["home"] = "/elsewhere"

    assert pub.meta == {"title": "Scores", "owners": ("ann",), "links": {"home": "/"}}
    assert store.publication("scoreboard").meta["owners"] == ("ann",)
    assert store.publication("scoreboard").meta["links"] == {"home": "/"}


def test_publication_meta_is_frozen_all_the_way_down(tmp_path):
    """The mapping refuses writes at every depth: a caller who wants a
    change builds a new mapping and calls set_meta with it."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()
    store.set_meta("scoreboard", {"links": {"home": "/"}, "owners": ["ann"]})

    meta = store.publication("scoreboard").meta

    with pytest.raises(TypeError):
        meta["links"] = {}
    with pytest.raises(TypeError):
        meta["links"]["home"] = "/elsewhere"
    with pytest.raises(AttributeError):
        meta["owners"].append("bo")
    assert store.publication("scoreboard").meta["links"] == {"home": "/"}


def test_version_info_is_frozen_all_the_way_down(tmp_path):
    """The immutable half reads the same way the mutable one does: a
    nested value cannot be edited through the record."""
    store = Store(tmp_path)
    ws = seeded(store)
    version = store.publish(
        ws, "scoreboard", info={"owners": ["ann"], "links": {"home": "/"}}
    ).current_version
    ws.close()

    with pytest.raises(TypeError):
        version.info["links"]["home"] = "/elsewhere"
    with pytest.raises(AttributeError):
        version.info["owners"].append("bo")
    assert store.publication("scoreboard").current_version.info["links"] == {
        "home": "/"
    }


def test_meta_read_off_a_record_can_be_written_back(tmp_path):
    """The frozen view round-trips: the obvious edit — read the meta,
    change one key, set it — is not refused for the shape it came
    back in."""
    store = Store(tmp_path)
    ws = seeded(store)
    store.publish(ws, "scoreboard")
    ws.close()
    store.set_meta("scoreboard", {"title": "Scores", "links": {"home": "/"}})

    meta = store.publication("scoreboard").meta
    store.set_meta("scoreboard", {**meta, "title": "Scoreboard"})

    assert store.publication("scoreboard").meta == {
        "title": "Scoreboard",
        "links": {"home": "/"},
    }
