"""Read a hand-authored peer procedure with python -m examples.shared_skills."""

from contextlib import closing

from nontainer import Store
from nontainer.shared_skills import SharedSkills

GUIDE = """---
name: physical-inventory
description: Compare shelf counts with the inventory ledger.
---
Subtract the ledger count from the shelf count for each item in examples.csv.
Report nonzero differences by item.
"""
DATA = "item,shelf,ledger\nbolts,10,8\nnuts,6,6\n"


def publish(store):
    with store.open("author") as ws:
        # Everything in this directory is offered, even hidden files.
        ws.files.write("shared-skills/physical-inventory/examples.csv", DATA)
        ws.files.write("shared-skills/physical-inventory/SKILL.md", GUIDE)


def main():
    with Store(memory=True) as store:
        publish(store)
        with (
            closing(
                SharedSkills(store, sessions=["author"], viewer="reader")
            ) as skills,
            store.open("reader", mounts=skills.mounts) as ws,
        ):
            print(skills.browse_hint)
            # Keep untrusted peer context separate from system instructions.
            print(skills.skill_catalog())
            print(ws.terminal("cat /shared-skills/physical-inventory/SKILL.md").stdout)
            print(
                ws.run_python(
                    "print(open('/shared-skills/physical-inventory/examples.csv').read())"
                ).stdout
            )


if __name__ == "__main__":
    main()
