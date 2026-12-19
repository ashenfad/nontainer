"""What a guest without kvgit can import.

kvgit's Python package is a native extension with no build for a
browser (Pyodide), so a guest there loads nontainer without it. That
works only while nontainer imports kvgit when a store is opened and not
before: the package itself, and the apps dispatcher a tab-side
publication runs, must import with kvgit absent. Each check runs in a
fresh interpreter, since this one has kvgit loaded already.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

_BLOCK_KVGIT = textwrap.dedent(
    """
    import sys

    class _NoKvgit:
        def find_spec(self, name, path=None, target=None):
            if name == "kvgit" or name.startswith("kvgit."):
                raise ImportError(f"kvgit is not available here: {name}")
            return None

    sys.meta_path.insert(0, _NoKvgit())
    """
)


@pytest.mark.parametrize(
    "module",
    ["nontainer", "nontainer.apps.dispatch", "nontainer.recipes", "nontainer.wswatch"],
)
def test_imports_without_kvgit(module):
    code = _BLOCK_KVGIT + f"\nimport {module}\nassert 'kvgit' not in sys.modules\n"
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
