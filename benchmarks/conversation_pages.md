# Conversation index benchmark

See the [paging API](../docs/api/conversation.md#paging-long-conversations) for rollout and migration.

## Reproduce

Run `python -m benchmarks.conversation_pages 2000` from the repository
root. Each SQLite trial commits 2,000 synthetic turns, each with a
random 32-character run ID and 1 KiB of text. The benchmark verifies
first, middle and final snapshots after deep GC. Storage is the growth
in logical key and value bytes, excluding SQLite page and WAL overhead.
Read volume includes values fetched from the underlying KV after opening
a fresh workspace.

| SQLite on CPython 3.13 and kvgit 0.5.7 | Flat | Paged |
| --- | ---: | ---: |
| Growth after deep GC | 81.02 MiB | 18.54 MiB |
| Last 10 IDs and bodies | 96.28 KiB | 30.66 KiB |
| All IDs and bodies | 2,656.99 KiB | 2,662.89 KiB |

The last 100 appends took a median of 2.73 ms flat and 1.10 ms paged in
one local run. Timings varied with concurrent load. Storage and read
volume are more reproducible. A tail that crosses a page boundary
also reads the overlapping page, so the 10-run figure depends on where
the conversation ends.
