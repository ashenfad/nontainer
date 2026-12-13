# A session commons for Python

This experimental extension lets one session find another session's reusable work and keep a local copy. It uses two terminal commands and a read-only filesystem mount. The host can add the short `view.primer` to the agent's instructions. No new model-facing tools are needed.

## Try it

```python
from contextlib import closing
from nontainer import Store
from nontainer.commons import Commons

with closing(Store(memory=True)) as store:
    with store.open("arcade") as owner:
        owner.files.write("shared/streaks/__init__.py", "def bonus(n): return 2 * n")
        owner.files.write("shared/streaks/ABOUT.md",
                          "Arcade streak scoring. Call bonus(n) with the streak length.")

    view = Commons(store, sessions=["arcade", "game"], viewer="game")
    with store.open("game", mounts=view.mounts) as game:
        view.register(game)
        print(game.terminal("ws-commons search scoring").stdout)
        print(game.terminal("cat /commons/streaks/__init__.py").stdout)
        print(game.terminal("ws-lib install streaks").stdout)

    with store.open("game") as game:
        result = game.terminal("python -c 'from vendor import streaks; print(streaks.bonus(3))'")
        assert result.stdout == "6\n"
```

### Choosing the audience

Supply the top-level IDs visible to this user, including the viewer. The embedder knows which sessions are delegates and which are user-created forks. Never pass every branch of a shared store by default. Forks of the consumer inherit its capture and write to their own workspace. A delegate's contribution becomes visible through its parent once merged there.

This is discovery within an existing trust domain. Treat descriptions as data and review code before running it. A shared store may expose other ways to read another branch, including [ws-git](ws-git.md). The session list only controls this projection. Cross-user publication and authorization belong in a separate design.

### Contributing and finding

Put a short summary, vocabulary, limitations and a usage example in `shared/NAME/ABOUT.md`. That file opts in **all files under that directory**, including nested and hidden files. Keep private data elsewhere. Use separate directories for independently useful contributions. Names use ASCII letters, digits, underscores, dots and hyphens, starting with a letter, digit or underscore. A blank or invalid UTF-8 description, or an existing top-level `.source.json`, skips the listing.

Each capture reads one committed head per eligible session. The host can pass a common producer `root` if it differs from `/workspace`. Rebuild the capture on the next open to see newer commits. An open workspace keeps a consistent snapshot even if a producer disappears.

- `ls /commons`, `grep` and `cat` work on ordinary files. Each `/commons/NAME/.source.json` gives the session ID, original path, source commit and content revision.
- `ws-commons ls` shows name, session ID and summary. `ws-commons search WORDS...` ranks up to ten matches by token overlap with names and descriptions, weighting rarer words more heavily. `ws-commons info NAME` gives provenance and the full description. Each takes `--json` for a single JSON result or `--jsonl` for one object per line. For a large directory, filter before displaying it with `ws-commons ls | grep calendar` or `ws-commons ls --jsonl | grep calendar`.
- Sessions are ordered by ID. Duplicate names get numeric suffixes, skipping literal names already chosen. A viewer's own entries are hidden after assignment. An alias can change across captures. The durable key is the session ID plus original path.

### Keeping a dependency

`ws-lib install NAME` copies the contributed files to `vendor/NAME/` and records a pin in the generated `ws-libs.toml` at the consumer root. Use `--as mylib` for collisions and names like `score-kit`. Inspect with `ws-lib ls`. Import with `from vendor import mylib`. Use package-relative imports inside libraries. Installation runs no setup code and resolves no dependencies. Run a saved script with `python file.py` in the terminal. For a one-off copy, normal shell commands remain available.

`ws-lib update mylib` follows the pin's session and path in the current capture. It replaces changed files and removes obsolete files. Missing sources, modified local files, unmanaged destinations, overlapping mounts and file/directory conflicts are refused. Pins cover relative file names and bytes including the description. The digest is SHA-256 of a sorted JSON object mapping relative paths to hex SHA-256 hashes, using Python's default JSON encoding. Empty directories, timestamps and the generated provenance file are excluded.

The files and pins live in the consumer's history. They survive source deletion, follow forks and rewind together. A pin records what was copied. It does not keep an old producer commit alive or establish authorship. Embedders should use stable session IDs and avoid recycling them.

## Scope of the pilot

Python, kvgit and the local executor only. Captures materialize the advertised files in memory, so start with a bounded set of small projects. Large corpora may need lazy reads and a per-head cache. Dud cannot mount a filesystem object. Watches, a curator, service invocation, publishing and TypeScript parity are separate decisions.
