"""Moving a disk store nontainer 0.16 wrote onto kvgit 0.5's format."""

from pathlib import Path

import pytest

from nontainer import LegacyDiskStoreError, Store, workspace
from nontainer.store_upgrade import main, upgrade

diskcache = pytest.importorskip("diskcache")

pytestmark = pytest.mark.disk_only

BIG = b"x" * 100_000  # past diskcache's 32 KB, so it kept the value in a file


def old_store(tmp_path: Path) -> tuple[Path, str]:
    """A store at ``tmp_path / "old"`` in the layout nontainer 0.16
    kept: every key of a real store, copied into diskcache. Returns the
    store path and the session's head."""
    from kvgit.kv.disk import Disk

    made = tmp_path / "made"
    with workspace("s1", store=made, autocommit=False) as ws:
        ws.files.write("notes.md", b"hello\n")
        ws.files.write("big.bin", BIG)
        head = ws.commit()
    source = Disk(str(made / "kvgit"))
    old = tmp_path / "old"
    cache = diskcache.Cache(str(old / "kvgit"))
    for key, value in source.items():
        cache[key] = value
    cache.close()
    source.close()
    return old, head


def test_an_old_store_is_refused_naming_the_command(tmp_path):
    old, _ = old_store(tmp_path)
    with pytest.raises(LegacyDiskStoreError) as e:
        workspace("s1", store=old)
    assert e.value.directory == str(old / "kvgit")
    assert "python -m nontainer.store_upgrade" in str(e.value)
    with pytest.raises(LegacyDiskStoreError), Store(old) as store:
        store.sessions()


def test_an_upgraded_store_opens_with_its_sessions_and_history(tmp_path):
    old, head = old_store(tmp_path)
    report = upgrade(old)
    assert report.imported and report.directory == str(old / "kvgit")
    assert "cache.db" in report.old_files and report.old_bytes > len(BIG)
    assert not report.removed_old
    with Store(old) as store:
        assert store.sessions() == ["s1"]
    with workspace("s1", store=old, autocommit=False) as ws:
        assert ws.head == head
        assert ws.files.read("notes.md") == b"hello\n"
        assert ws.files.read("big.bin") == BIG


def test_a_second_upgrade_changes_nothing(tmp_path):
    old, head = old_store(tmp_path)
    upgrade(old)
    again = upgrade(old / "kvgit")  # the kvgit directory names it too
    assert not again.imported and again.old_files
    with workspace("s1", store=old, autocommit=False) as ws:
        assert ws.head == head


def test_remove_old_leaves_the_new_store_alone(tmp_path):
    old, head = old_store(tmp_path)
    report = upgrade(old, remove_old=True)
    assert report.removed_old
    left = {p.name for p in (old / "kvgit").iterdir()}
    assert not left & set(report.old_files)
    assert "kvgit.sqlite3" in left
    with workspace("s1", store=old, autocommit=False) as ws:
        assert ws.head == head
        assert ws.files.read("big.bin") == BIG


def test_a_path_with_no_store_is_refused(tmp_path):
    with pytest.raises(FileNotFoundError):
        upgrade(tmp_path)


def test_the_command_line(tmp_path, capsys):
    old, _ = old_store(tmp_path)
    assert main([str(old)]) == 0
    out = capsys.readouterr().out
    assert "upgraded" in out and "--remove-old" in out
    assert main([str(old), "--remove-old"]) == 0
    assert "already upgraded" in capsys.readouterr().out
    assert main([str(tmp_path / "nothing")]) == 2
    assert "no kvgit store" in capsys.readouterr().err
