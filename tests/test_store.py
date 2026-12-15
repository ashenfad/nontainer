"""Store: the session set, and what outlives one session.

``workspace()`` is sugar over ``Store.open`` now, so the first thing
these check is that the sugar and the object are the same call.
"""

import pytest

from nontainer import (
    CommitNotFoundError,
    NotSupportedError,
    Ref,
    Store,
    Workspace,
    WorkspaceError,
    store,
    workspace,
)
from nontainer.providers import KvgitProvider

# -- refs --------------------------------------------------------------------


def test_ref_round_trips():
    r = Ref.parse("user-42@abc123")
    assert (r.session, r.commit, r.path) == ("user-42", "abc123", None)
    assert str(r) == "user-42@abc123"

    withpath = Ref.parse("user-42@abc123:/app/index.html")
    assert withpath.path == "/app/index.html"
    assert str(withpath) == "user-42@abc123:/app/index.html"

    assert Ref.parse(withpath) is withpath  # already a ref: passes through


@pytest.mark.parametrize("bad", ["nope", "@abc", "sess@", ""])
def test_ref_rejects_what_is_not_a_ref(bad):
    with pytest.raises(ValueError, match="Not a ref"):
        Ref.parse(bad)


def test_dot_session_is_an_ordinary_branch(tmp_path):
    from nontainer.wsgit import register_wsgit

    with Store(tmp_path) as store:
        with store.open(".memory") as owner:
            owner.files.write("note.md", "hello")
            owner.commit()
        with store.open("reader") as reader:
            register_wsgit(reader)
            assert ".memory" in reader.terminal("ws-git branch").stdout.split()
            result = reader.terminal("ws-git show .memory:note.md")
            assert result.stdout.strip() == "hello", result.stderr
        assert ".memory" in store.sessions()
        store.delete(".memory", min_age=0)
        assert store.sessions() == ["reader"]


# -- the sugar ---------------------------------------------------------------


def test_workspace_is_sugar_for_store_open(tmp_path):
    """Same store, same session, same state — the factory is one call
    into Store now, not a second resolution path that could drift."""
    with workspace("shared-id", store=tmp_path) as viafn:
        viafn.terminal("echo sugar > note.txt")
        assert type(viafn._provider) is KvgitProvider

    with store(tmp_path).open("shared-id") as viastore:
        assert viastore.session == "shared-id"
        assert viastore.terminal("cat note.txt").stdout.strip() == "sugar"


def test_workspace_still_takes_an_explicit_provider(tmp_path):
    """A ready provider instance overrides backend/store entirely — the
    substitution Store(provider_factory=...) makes, for one session."""
    provider = KvgitProvider.open(None, session="byo")  # in-memory
    with workspace("byo", provider=provider) as ws:
        assert ws._provider is provider
        ws.terminal("echo byo > x.txt")
        assert ws.terminal("cat x.txt").stdout.strip() == "byo"


def test_workspace_takes_every_keyword_store_open_takes():
    """The factory is sugar for Store.open, so a keyword the store
    takes and the sugar does not is a setting a caller on the
    one-liner cannot reach. When this fails, add the parameter to
    workspace() and forward it on both of its paths."""
    import inspect

    factory = set(inspect.signature(workspace).parameters)
    opened = set(inspect.signature(Store.open).parameters) - {"self", "session"}
    missing = opened - factory
    assert not missing, f"workspace() does not forward: {sorted(missing)}"


def test_store_open_passes_construction_settings_through(tmp_path):
    with store(tmp_path).open("rooted", root="/data", max_observation=99) as ws:
        assert ws.root == "/data"
        assert ws.runtime.max_observation == 99


# -- the session set ---------------------------------------------------------


def test_sessions_lists_what_the_store_holds(tmp_path):
    st = Store(tmp_path)
    assert st.sessions() == []

    for name in ("beta", "alpha"):
        with st.open(name) as ws:
            ws.terminal(f"echo {name} > who.txt")
    assert st.sessions() == ["alpha", "beta"]
    assert st.exists("alpha")
    assert not st.exists("gamma")


def test_sessions_excludes_reserved_names(tmp_path):
    """Tag refs and the store namespace are not sessions. A store tag
    is stored as a reserved branch head, so a naive branch listing
    would report it as one."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo x > x.txt")
        st.tags.add(ws, "published")
        ws.tags.add("mine")
    assert st.sessions() == ["author"]


def test_delete_removes_a_session(tmp_path):
    st = Store(tmp_path)
    with st.open("doomed") as ws:
        ws.terminal("echo bye > b.txt")
    assert st.exists("doomed")

    st.delete("doomed", min_age=0)
    assert not st.exists("doomed")
    with st.open("doomed") as fresh:
        assert not fresh.terminal("cat b.txt")


def test_delete_is_idempotent_and_plural(tmp_path):
    st = Store(tmp_path)
    with st.open("a"):
        pass
    with st.open("b"):
        pass
    st.delete(["a", "b", "never-existed"], min_age=0)
    assert st.sessions() == []
    st.delete("a", min_age=0)  # deleting nothing is not an error


def test_going_back_leaves_nothing_to_sweep(tmp_path):
    """A session's history is append-only: going back is a new commit,
    so the turns it stepped off are still reachable and clean() has
    nothing to collect."""
    st = Store(tmp_path)
    with st.open("gc") as ws:
        ws.terminal("echo one > f.txt")
        one = ws.head
        ws.terminal("echo two > f.txt")
        ws.terminal("echo three > f.txt")
        three = ws.head
        ws.checkout(one)
        assert ws.terminal("cat f.txt").stdout.strip() == "one"
        assert {one, three} <= {e.id for e in ws.log()}

    assert st.clean(min_age=0) == 0
    with st.open("gc") as ws:
        assert ws.terminal("cat f.txt").stdout.strip() == "one"


def test_clean_sweeps_what_a_deletion_left_behind(tmp_path):
    """What DOES strand commits is dropping a branch. Deletion sweeps
    as it goes, but its grace period spares commits younger than the
    period — clean() is the standalone sweep that collects them."""
    st = Store(tmp_path)
    with st.open("kept") as ws:
        ws.terminal("echo kept > f.txt")
    with st.open("gone") as ws:
        ws.terminal("echo one > f.txt")
        ws.terminal("echo two > f.txt")

    st.delete("gone", min_age=3600)  # young commits left where they lie

    assert st.clean(min_age=0) > 0
    assert st.clean(min_age=0) == 0  # nothing left to sweep
    with st.open("kept") as ws:
        assert ws.terminal("cat f.txt").stdout.strip() == "kept"


# -- resolve -----------------------------------------------------------------


def test_resolve_reads_one_exact_commit(tmp_path):
    st = Store(tmp_path)
    with st.open("hist") as ws:
        ws.terminal("echo first > f.txt")
        first = ws.head
        ws.terminal("echo second > f.txt")
        assert ws.terminal("cat f.txt").stdout.strip() == "second"

    with st.resolve(f"hist@{first}") as past:
        assert past.frozen
        assert past.terminal("cat f.txt").stdout.strip() == "first"

    with st.resolve(Ref(session="hist", commit=first)) as also:
        assert also.terminal("cat f.txt").stdout.strip() == "first"


def test_resolve_refuses_an_unknown_session_rather_than_creating_it(tmp_path):
    st = Store(tmp_path)
    with st.open("real"):
        pass
    with pytest.raises(WorkspaceError, match="No such session"):
        st.resolve("ghost@deadbeef")
    assert st.sessions() == ["real"]  # the miss created nothing


def test_resolve_refuses_an_unknown_commit(tmp_path):
    st = Store(tmp_path)
    with st.open("real") as ws:
        ws.terminal("echo x > x.txt")
    with pytest.raises(CommitNotFoundError):
        st.resolve("real@0123456789abcdef")


def test_resolve_reads_a_commit_while_the_session_moves_on(tmp_path):
    """A host hands work to another process by commit: it lands the
    session's staged work under the lock, takes the ref, and reads
    that commit while the live session goes on changing — no tag."""
    st = Store(tmp_path)
    ws = st.open("demo", autocommit=False)
    ws.files.write("input.txt", "committed")
    ws.cache["count"] = 1
    ws.commit()
    ws.files.write("input.txt", "staged")
    ws.cache["count"] = 2
    assert ws.terminal("mkdir -p work && cd work")
    with ws.lock:
        ws.commit({"tool": "task"})
        ref = ws.ref

    ws.files.write("input.txt", "later")
    ws.cache["count"] = 3
    frozen = st.resolve(ref)
    short = st.resolve(f"demo@{ref.commit[:7]}")
    ws.commit()
    ws.close()  # the live workspace closing takes nothing from them
    try:
        for snap in (frozen, short):
            assert snap.frozen
            assert snap.files.read("/workspace/input.txt") == b"staged"
            assert snap.cache["count"] == 2
            assert snap.files.fs.getcwd() == "/workspace"
            assert snap.files.fs.isdir("/workspace/work")
            assert snap.ref == ref
    finally:
        frozen.close()
        short.close()
    assert st.tags.list() == {}


def test_resolve_refuses_another_sessions_commit_under_this_name(tmp_path):
    """A ref names a session AND a commit: a commit another session
    made is not one this session's name reaches, however whole the id,
    so it is refused rather than read as this session's state."""
    st = Store(tmp_path)
    with st.open("demo") as ws:
        ws.files.write("input.txt", "demo's")
        ws.commit()
    with st.open("other") as other:
        other.files.write("input.txt", "other's")
        other.commit()
        foreign = other.head

    for spelling in (foreign, foreign[:7]):
        with pytest.raises(CommitNotFoundError, match="'demo'"):
            st.resolve(f"demo@{spelling}")
    with st.resolve(f"other@{foreign}") as snap:  # under its own name it reads
        assert snap.files.read("input.txt") == b"other's"


def test_a_merged_in_commit_is_read_under_the_session_that_made_it(tmp_path):
    """ "On a session" is its own line of history, the commits its head
    moved through — the line a short id expands against. A merge brings
    another session's work into the tree, but the commits it brings
    stay that session's, and a ref to one names it."""
    st = Store(tmp_path)
    parent = st.open("parent")
    parent.files.write("/workspace/a.txt", "base\n")
    parent.commit(info={"tool": "seed"})
    child = parent.fork("parent.child", inherit="fresh")
    child.files.write("/workspace/b.txt", "from the child\n")
    child.commit(info={"tool": "work"})
    theirs = child.head
    child.close()
    parent.files.write("/workspace/c.txt", "the parent's own\n")
    parent.commit(info={"tool": "turn"})
    parent.index.merge("parent.child")
    try:
        with pytest.raises(CommitNotFoundError, match="another line"):
            st.resolve(f"parent@{theirs}")
        with st.resolve(f"parent.child@{theirs}") as snap:
            assert snap.files.read("/workspace/b.txt") == b"from the child\n"
        with st.resolve(parent.ref) as merged:  # the merge itself is the parent's
            assert merged.files.read("/workspace/b.txt") == b"from the child\n"
    finally:
        parent.close()


def test_a_resolved_ref_lasts_as_long_as_its_session(tmp_path):
    """Heads only move forward, so a commit on a session's line reads
    for as long as the session exists. Deleting the session ends it."""
    st = Store(tmp_path)
    with st.open("demo") as ws:
        ws.files.write("input.txt", "v1")
        ws.commit()
        ref = ws.ref
        ws.checkout(ws.log()[-1].id)  # a restore appends; nothing rewinds
    with st.resolve(ref) as snap:
        assert snap.files.read("input.txt") == b"v1"
    st.delete("demo", min_age=0)
    with pytest.raises(WorkspaceError, match="No such session"):
        st.resolve(ref)


def test_every_verb_that_reads_a_ref_refuses_another_sessions_commit(tmp_path):
    """One rule for ``session@commit`` wherever it is read: the
    workspace verbs that take a ref measure the commit against the
    named session's line just as ``store.resolve`` does."""
    st = Store(tmp_path)
    with st.open("other") as other:
        other.files.write("/workspace/b.txt", "other's\n")
        other.commit()
        foreign = other.head
    ws = st.open("demo")
    ws.files.write("/workspace/a.txt", "demo's\n")
    ws.commit()
    try:
        with pytest.raises(CommitNotFoundError, match="'demo'"):
            ws.checkout(foreign)
        with pytest.raises(CommitNotFoundError):
            ws.take(foreign, paths=["/workspace/b.txt"])
        with pytest.raises(CommitNotFoundError, match="another line"):
            ws.fork("demo.child", at=foreign)
        with pytest.raises(CommitNotFoundError, match="another line"):
            ws.files.attach(f"demo@{foreign}", "peek")
        with pytest.raises(CommitNotFoundError, match="another line"):
            st.tags.add(f"demo@{foreign}", "mislabelled")
        assert "mislabelled" not in st.tags.list()
        assert st.sessions() == ["demo", "other"]  # the refused fork made nothing
        assert ws.files.read("/workspace/a.txt") == b"demo's\n"

        # Named by the session that made it, each one reads.
        ws.take(f"other@{foreign}", paths=["/workspace/b.txt"])
        assert ws.files.read("/workspace/b.txt") == b"other's\n"
        assert st.tags.add(f"other@{foreign}", "theirs") == foreign
    finally:
        ws.close()


def test_fork_at_takes_a_ref_into_another_session_or_a_store_tag(tmp_path):
    """A bare word is this session's fork point; a ref forks from the
    state it names — another session's commit, or a store tag's."""
    st = Store(tmp_path)
    with st.open("other") as other:
        other.files.write("/workspace/b.txt", "other's\n")
        other.commit()
        foreign = other.head
        st.tags.add(other, "kept")
    ws = st.open("demo")
    ws.files.write("/workspace/a.txt", "demo's\n")
    ws.commit()
    try:
        for name, at in (
            ("demo.ref", f"other@{foreign[:7]}"),
            ("demo.obj", Ref("other", foreign)),
            ("demo.tag", ws.expand_ref("kept")),
        ):
            with ws.fork(name, at=at) as child:
                assert child.files.read("/workspace/b.txt") == b"other's\n"
                assert not child.files.exists("/workspace/a.txt")
            with st.resolve(f"{name}@{foreign}"):  # the fork point is on its line
                pass
    finally:
        ws.close()


def test_a_store_tag_ref_reads_only_while_its_tag_names_it(tmp_path):
    """A tag ref means the commit its tag names: every verb that reads
    one checks it against the tag, as ``store.resolve`` does, so a ref
    outlived by its tag — or made up — forks, takes and applies nothing,
    even while the commit itself is still held."""
    st = Store(tmp_path)
    with st.open("other") as other:
        other.files.write("/workspace/b.txt", "first\n")
        other.commit()
        first = other.head
        st.tags.add(other, "kept")
        other.files.write("/workspace/b.txt", "second\n")
        other.commit()
    ws = st.open("demo")
    try:
        # A commit half typed short is read against the tag.
        short = f"@store/tag/kept@{first[:7]}"
        assert ws.expand_ref(short) == ws.expand_ref("kept")
        with ws.fork("demo.short", at=short) as child:
            assert child.files.read("/workspace/b.txt") == b"first\n"
        ws.take(short, paths=["/workspace/b.txt"])
        assert ws.files.read("/workspace/b.txt") == b"first\n"

        stale = ws.expand_ref("kept")
        st.tags.delete("kept")  # "other" still holds the commit
        made_up = Ref.at_tag("missing", first)
        for ref in (stale, made_up):
            for read in (
                lambda: st.resolve(ref),
                lambda: ws.expand_ref(ref),
                lambda: ws.fork("demo.stale", at=ref),
                lambda: ws.take(ref, paths=["/workspace/b.txt"]),
                lambda: ws.index.apply(None, ref, paths="/workspace/b.txt"),
                lambda: ws.files.attach(ref, "peek"),
            ):
                with pytest.raises(WorkspaceError, match="No such store tag"):
                    read()

        # Deleted and added again elsewhere: a different state under the
        # same word, which the old ref is no way to read.
        with st.open("other") as other:
            assert st.tags.add(other, "kept") != first
        with pytest.raises(WorkspaceError, match="names commit"):
            ws.fork("demo.moved", at=stale)
        with pytest.raises(WorkspaceError, match="names commit"):
            ws.take(stale, paths=["/workspace/b.txt"])
        assert st.sessions() == ["demo", "demo.short", "other"]
    finally:
        ws.close()


# -- store-scoped tags -------------------------------------------------------


def test_store_tags_round_trip(tmp_path):
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo published > report.txt")
        commit = st.tags.add(ws, "report", info={"kind": "demo"})

    assert st.tags.list() == {"report": commit}
    info = st.tags.info("report")
    assert info is not None
    assert (info.name, info.scope, info.id) == ("report", "store", commit)
    assert info.info == {"kind": "demo"}
    assert info.tree  # the content hash is read, not left blank

    with st.tags.at("report") as snap:
        assert snap.frozen
        assert snap.terminal("cat report.txt").stdout.strip() == "published"

    assert st.tags.info("absent") is None
    st.tags.delete("report")
    assert st.tags.list() == {}
    with pytest.raises(CommitNotFoundError):
        st.tags.delete("report")


def test_store_tag_can_name_a_ref(tmp_path):
    """A tag on an exact past commit, without opening the session."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo v1 > f.txt")
        first = ws.head
        ws.terminal("echo v2 > f.txt")

    assert st.tags.add(f"author@{first}", "release") == first
    with st.tags.at("release") as snap:
        assert snap.terminal("cat f.txt").stdout.strip() == "v1"


def test_store_tag_outlives_its_session(tmp_path):
    """The publication property, through the store surface: the tag and
    its commit survive the deletion of the session that made it."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo published > report.txt")
        st.tags.add(ws, "report")
    with st.open("bystander"):
        pass

    st.delete("author", min_age=0)
    assert st.sessions() == ["bystander"]
    assert "report" in st.tags.list()
    with st.tags.at("report") as snap:
        assert snap.terminal("cat report.txt").stdout.strip() == "published"


def test_store_tags_never_move(tmp_path):
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo x > x.txt")
        st.tags.add(ws, "pinned")
        ws.terminal("echo y > y.txt")
        with pytest.raises(WorkspaceError, match="never move"):
            st.tags.add(ws, "pinned")


def test_a_store_scoped_read_needs_no_session(tmp_path):
    """The store owns an anchor of its own: a store-scoped tag opens
    with every session deleted and nothing published."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo published > report.txt")
        st.tags.add(ws, "report")
    st.delete("author", min_age=0)
    assert st.sessions() == []

    with st.tags.at("report") as snap:
        assert snap.files.read("report.txt") == b"published\n"
        quoted = snap.ref
    # The anchor is only what the read borrowed: the snapshot quotes the
    # tag, which is what holds the commit, and that ref resolves.
    assert quoted.tag == "report"
    with st.resolve(quoted) as again:
        assert again.files.read("report.txt") == b"published\n"
        assert again.ref == quoted
    st.tags.delete("report")
    with pytest.raises(WorkspaceError, match="No such store tag"):
        st.resolve(quoted)

    assert st.sessions() == []  # ...and the anchor is not a session
    assert "@store/anchor" in st._branches()


def test_a_ref_saved_from_a_tag_snapshot_before_it_quoted_the_tag(tmp_path):
    """Earlier releases quoted ``<borrowed branch>@<commit>`` as a store
    tag's snapshot ref, and embedders and publish rows saved it. The
    commit is on no line of that branch's, and ``store.resolve`` still
    reads it — while a store tag names that commit, by whole id, and
    through ``resolve`` alone."""
    st = Store(tmp_path)
    with st.open("alpha") as ws:
        ws.files.write("/workspace/a.txt", "alpha's\n")
        ws.commit()
    with st.open("zeta") as ws:
        ws.files.write("/workspace/z.txt", "zeta's\n")
        ws.commit()
        kept = st.tags.add(ws, "kept")
    old = Ref(st.sessions()[0], kept)  # what tags.at("kept").ref used to be
    assert old.session == "alpha"

    with st.resolve(old) as snap:
        assert snap.files.read("/workspace/z.txt") == b"zeta's\n"
        assert snap.ref == old
    with pytest.raises(CommitNotFoundError):
        st.resolve(Ref("alpha", kept[:7]))  # a short id keeps the line
    with st.open("alpha") as ws:
        with pytest.raises(CommitNotFoundError, match="another line"):
            ws.fork("alpha.old", at=old)  # ...and so do the workspace verbs

    # With the tag gone the commit is zeta's again, and only zeta's.
    st.tags.delete("kept")
    with pytest.raises(CommitNotFoundError, match="another line"):
        st.resolve(old)
    with st.resolve(f"zeta@{kept}") as snap:
        assert snap.files.read("/workspace/z.txt") == b"zeta's\n"


def test_a_ref_saved_from_an_anchored_tag_snapshot_still_resolves(tmp_path):
    """The store's own anchor was the borrowed branch where no session
    or publication was there to borrow."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo published > report.txt")
        kept = st.tags.add(ws, "report")
    st.delete("author", min_age=0)
    with st.tags.at("report"):
        pass  # mints the anchor, as the first such read always did
    with st.resolve(Ref("@store/anchor", kept)) as snap:
        assert snap.files.read("report.txt") == b"published\n"


def test_the_anchor_is_the_last_resort(tmp_path):
    """A store with a session to read through grows no anchor branch."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo published > report.txt")
        st.tags.add(ws, "report")
        with st.tags.at("report") as snap:
            assert snap.files.read("report.txt") == b"published\n"
    assert "@store/anchor" not in st._branches()


def test_teardown_leaves_the_anchor(tmp_path):
    """Deleting every session and sweeping the store keeps the anchor
    and the tag it reads through: a branch head is a GC root, and the
    anchor's own commit holds nothing to collect."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo published > report.txt")
        st.tags.add(ws, "report")
    st.delete("author", min_age=0)
    st.tags.at("report").close()  # mints the anchor

    st.delete(["author", "reader"], min_age=0)
    assert st.clean(min_age=0) == 0  # nothing the anchor or the tag reaches
    assert "@store/anchor" in st._branches()
    with st.tags.at("report") as snap:
        assert snap.files.read("report.txt") == b"published\n"


def test_delete_deletes_sessions_only(tmp_path):
    """The reserved branches are the store's own and `delete` is the
    session verb: a name that is not a session id is refused before the
    provider sees it, so no caller takes out the read anchor or a
    publication's branch by spelling it."""
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.files.write("app/index.html", "<h1>scores</h1>")
        ws.commit()
        st.tags.add(ws, "report")
    st.delete("author", min_age=0)
    with st.tags.at("report") as snap:  # nothing to borrow: mints the anchor
        quoted = snap.ref

    with st.open("publisher") as ws:
        ws.files.write("app/index.html", "<h1>scores</h1>")
        ws.commit()
        st.publish(ws, "scoreboard")
    st.delete("publisher", min_age=0)  # an ordinary delete, unchanged
    assert st.sessions() == []

    for reserved in ("@store/anchor", "@store/pub/scoreboard/v1"):
        with pytest.raises(ValueError, match="not a session id"):
            st.delete([reserved], min_age=0)
        assert reserved in st._branches()

    # ...so a snapshot read through the anchor still resolves.
    with st.resolve(quoted) as again:
        assert again.files.read("app/index.html") == b"<h1>scores</h1>"


def test_session_scoped_tags_stay_off_the_store_surface(tmp_path):
    st = Store(tmp_path)
    with st.open("author") as ws:
        ws.terminal("echo x > x.txt")
        ws.tags.add("mine")  # session scope
        st.tags.add(ws, "ours")
    assert st.tags.list() == {"ours": st.tags.list()["ours"]}
    assert "mine" not in st.tags.list()


# -- other backends ----------------------------------------------------------


def test_unversioned_backends_have_no_refs_or_tags(tmp_path):
    st = Store(tmp_path, backend="agentfs")
    with pytest.raises(NotSupportedError):
        st.resolve("s1@abc")
    with pytest.raises(NotSupportedError):
        st.tags
    assert st.clean() == 0  # an unversioned store has nothing to sweep


# -- bring your own substrate ------------------------------------------------


def test_provider_factory_drives_open(tmp_path):
    built = []

    def factory(session):
        built.append(session)
        return KvgitProvider.open(None, session=session)

    st = Store(provider_factory=factory)
    with st.open("custom") as ws:
        assert ws.session == "custom"
        ws.terminal("echo x > x.txt")
    assert built == ["custom"]


def test_provider_factory_refuses_the_store_level_verbs():
    """The factory owns where state lives, so the store cannot list,
    delete or sweep it — saying so beats guessing a layout."""
    st = Store(provider_factory=lambda s: KvgitProvider.open(None, session=s))
    for call in (
        st.sessions,
        lambda: st.delete("x"),
        st.clean,
        lambda: st.tags,
        lambda: st.resolve("a@b"),
    ):
        with pytest.raises(NotSupportedError, match="provider_factory"):
            call()


def test_store_is_a_context_manager(tmp_path):
    with Store(tmp_path) as st:
        with st.open("s"):
            pass
        assert st.sessions() == ["s"]


def test_tags_add_refuses_a_workspace_from_another_store(tmp_path):
    """Tagging goes through the workspace's own provider, so a
    workspace from elsewhere would write to ITS store and leave this
    one's listing empty — a silent no-op. It is refused instead."""
    a = Store(tmp_path / "a")
    b = Store(tmp_path / "b")
    with b.open("s") as from_b:
        from_b.terminal("echo x > x.txt")
        with pytest.raises(WorkspaceError, match="not to"):
            a.tags.add(from_b, "release")
        assert a.tags.list() == {}
        assert b.tags.list() == {}


def test_tags_add_refuses_an_unowned_workspace(tmp_path):
    """A workspace built straight from a provider has no store to
    speak for it, so no store may tag through it."""
    ws = Workspace(KvgitProvider.open(None, session="loose"))
    try:
        ws.terminal("echo x > x.txt")
        with pytest.raises(WorkspaceError, match="no store owns it"):
            Store(tmp_path).tags.add(ws, "release")
    finally:
        ws.close()


def test_tags_add_accepts_forks_and_snapshots_of_its_own(tmp_path):
    """The stamp travels with fork() and at_tag(): a fork is still on
    the store its parent came from."""
    st = Store(tmp_path)
    with st.open("parent") as ws:
        ws.terminal("echo x > x.txt")
        with ws.fork("kid") as kid:
            kid.terminal("echo y > y.txt")
            st.tags.add(kid, "from-a-fork")
    assert "from-a-fork" in st.tags.list()


def test_agentfs_backend_lists_files_only(tmp_path):
    """The mirror rule: a session is one db file, so a directory that
    happens to be named like one is not a session."""
    (tmp_path / "impostor.db").mkdir()
    (tmp_path / "real.db").write_bytes(b"")
    st = Store(tmp_path, backend="agentfs")
    assert st.sessions() == ["real"]
    assert not st.exists("impostor")


# -- execution settings on a frozen open -------------------------------------


class Db:
    """A live host object: the thing a commit cannot hold."""

    def __init__(self, answer="live"):
        self.answer = answer

    def read(self):
        return self.answer


def _snapshot_source(st, session="app"):
    """A committed session, its ref, and a store tag naming its head."""
    ws = st.open(session)
    ws.files.write("app/api/board.py", "def get(req):\n    return {'n': 1}\n")
    ws.commit()
    ref = ws.ref
    st.tags.add(ws, "published")
    ws.close()
    return ref


def test_the_frozen_settings_are_store_opens_settings(tmp_path):
    """The two surfaces are hand-written lists, so they can drift. A
    frozen open takes every construction keyword ``Store.open`` takes
    except ``create``, which selects an existing branch,
    ``autocommit``, which a provider that commits nothing has
    nothing to switch, and ``profile``, which is not a setting but a
    bundle of six of them that ``Store.open`` expands; a frozen open
    takes those six."""
    import inspect

    from nontainer.store import _FROZEN_SETTINGS

    live = {
        name
        for name, p in inspect.signature(Store.open).parameters.items()
        if p.kind is inspect.Parameter.KEYWORD_ONLY
    }
    assert set(_FROZEN_SETTINGS) == live - {"autocommit", "profile", "create"}
    # and each one is really a Workspace construction argument
    built = inspect.signature(Workspace.__init__).parameters
    assert set(_FROZEN_SETTINGS) <= set(built)


def test_a_store_tag_opens_with_the_embedders_host_objects(tmp_path):
    """The store opens a tree, not a session, so it inherits no
    settings — the embedder supplies them at the call."""
    from nontainer import PythonConfig

    st = Store(tmp_path)
    _snapshot_source(st)
    db = Db()
    with st.tags.at("published", python=PythonConfig(host_objects={"db": db})) as snap:
        assert snap.frozen
        assert snap.runtime.python_config.host_objects["db"] is db
        assert snap.run_python("out = db.read()").namespace["out"] == "live"


def test_resolve_opens_with_the_embedders_host_objects(tmp_path):
    from nontainer import PythonConfig

    st = Store(tmp_path)
    ref = _snapshot_source(st)
    db = Db("from the ref")
    with st.resolve(ref, python=PythonConfig(host_objects={"db": db})) as snap:
        assert snap.runtime.python_config.host_objects["db"] is db
        assert snap.run_python("out = db.read()").namespace["out"] == "from the ref"


def test_a_frozen_open_with_no_settings_is_bare(tmp_path):
    """Passing nothing is the old call: a readable, writable-nowhere
    snapshot with the default config and no host objects."""
    st = Store(tmp_path)
    ref = _snapshot_source(st)
    for snap in (st.tags.at("published"), st.resolve(ref)):
        assert snap.frozen
        assert snap.root == "/workspace"
        assert snap.runtime.python_config.host_objects == {}
        assert snap.files.exists("app/api/board.py")
        with pytest.raises(NotSupportedError):
            snap.files.write("app/api/board.py", "nope")
        snap.close()


def test_mounts_reach_a_frozen_open_read_only(tmp_path):
    """A mount is a live host directory, so it is settings, not state —
    and the frozen wrapper sits over the whole composed filesystem, so
    the mounted bytes read and refuse writes like the rest."""
    from nontainer import Mount

    src = tmp_path / "share"
    src.mkdir()
    (src / "seed.txt").write_text("from the host")
    st = Store(tmp_path / "store")
    _snapshot_source(st)
    with st.tags.at("published", mounts={"/data": Mount(src)}) as snap:
        assert snap.files.read("/data/seed.txt") == b"from the host"
        assert "from the host" in snap.terminal("cat /data/seed.txt").stdout
        assert (
            snap.run_python("open('/data/seed.txt', 'w').write('nope')").error
            is not None
        )
        # the host-side escape hatch reaches the same composed filesystem,
        # so the mount refuses it too
        with pytest.raises(PermissionError):
            snap.files.fs.write("/data/seed.txt", b"nope")
    assert (src / "seed.txt").read_text() == "from the host"


@pytest.mark.parametrize(
    "call",
    [
        lambda st, ref, pub: st.tags.at("published"),
        lambda st, ref, pub: st.resolve(ref),
        lambda st, ref, pub: pub.open(),
    ],
)
def test_a_frozen_open_refuses_writes_by_every_door(tmp_path, call):
    """A frozen workspace accepts no writes from anyone. ``files.fs``
    goes around the workspace's policy gates — the view rule, the commit
    flow — and frozenness is not one of them, so it refuses like the
    named verbs and the executor do, while every read still works."""
    st = Store(tmp_path / "store")
    ref = _snapshot_source(st)
    with st.open("app") as ws:
        pub = st.publish(ws, "board")

    snap = call(st, ref, pub)
    try:
        assert b"def get" in snap.files.read("app/api/board.py")
        for write in (
            lambda: snap.files.fs.write("/workspace/app/api/board.py", b"nope"),
            lambda: snap.files.fs.write("/workspace/new.txt", b"nope"),
            lambda: snap.files.fs.remove("/workspace/app/api/board.py"),
            lambda: snap.files.fs.makedirs("/workspace/new"),
            lambda: snap.files.fs.rename("/workspace/app", "/workspace/gone"),
        ):
            with pytest.raises(PermissionError, match="frozen snapshot"):
                write()
        with pytest.raises(NotSupportedError, match="frozen"):
            snap.files.write("app/api/board.py", "nope")
        assert snap.run_python("open('/workspace/new.txt', 'w')").error is not None
        assert b"def get" in snap.files.read("app/api/board.py")
        assert not snap.files.exists("new.txt")
    finally:
        snap.close()

    with st.tags.at("published") as reopened:
        assert b"def get" in reopened.files.read("app/api/board.py")
        assert not reopened.files.exists("new.txt")
    with st.open("app") as live:
        assert b"def get" in live.files.read("app/api/board.py")
        assert not live.files.exists("new.txt")


@pytest.mark.parametrize(
    "call",
    [
        lambda st, ref, pub, m: st.tags.at("published", mounts=m),
        lambda st, ref, pub, m: st.resolve(ref, mounts=m),
        lambda st, ref, pub, m: pub.open(mounts=m),
    ],
)
def test_a_frozen_open_refuses_a_writable_mount(tmp_path, call):
    """A frozen workspace accepts no writes from anyone. A mount is the
    one part of its filesystem that is a real host directory, and
    ``files.fs`` would carry a write straight into it — so the flag is
    refused rather than coerced, and the caller hears about it."""
    from nontainer import Mount

    src = tmp_path / "share"
    src.mkdir()
    (src / "seed.txt").write_text("from the host")
    st = Store(tmp_path / "store")
    ref = _snapshot_source(st)
    with st.open("app") as ws:
        pub = st.publish(ws, "board")

    mounts = {"/data": Mount(src, readonly=False)}
    with pytest.raises(ValueError, match=r"'/data'.*read-only mounts only"):
        call(st, ref, pub, mounts)
    assert (src / "seed.txt").read_text() == "from the host"


@pytest.mark.parametrize(
    "call",
    [
        lambda st, ref: st.tags.at("published", autocommit=False),
        lambda st, ref: st.tags.at("published", provider=None),
        lambda st, ref: st.resolve(ref, executor=None),
        lambda st, ref: st.resolve(ref, pythn=None),
    ],
)
def test_a_frozen_open_names_the_settings_it_takes(tmp_path, call):
    """``**settings`` accepts any name, so an unknown one has to be
    refused here or it is silently dropped."""
    st = Store(tmp_path)
    ref = _snapshot_source(st)
    with pytest.raises(TypeError, match="a frozen open takes python, mounts"):
        call(st, ref)
