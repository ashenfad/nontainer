"""The `ui = {...}` rich-reply convention: namespace values become
workspace artifacts under <root>/ui/, sniffed down a theming hierarchy
(spec formats > pixels > html). The set is closed: a value outside it
is never written, and never silently dropped either — it comes back as
a problem note.
"""

import importlib.util
import json

import pytest

from nontainer import Workspace
from nontainer.adapters.render import (
    artifact_kind,
    artifacts_note,
    parse_artifacts_note,
)
from nontainer.providers import KvgitProvider
from nontainer.ui import materialize_ui


@pytest.fixture
def ws():
    w = Workspace(KvgitProvider.open(None, session="ui"))
    yield w
    w.close()


def test_plotly_figure_becomes_spec(ws):
    plotly = pytest.importorskip("plotly.graph_objects")
    fig = plotly.Figure(data=[plotly.Scatter(x=[1, 2], y=[3, 4])])
    out, _ = materialize_ui(ws, {"trend": fig})
    assert out == [("trend", "/workspace/ui/trend.plotly.json")]
    spec = json.loads(ws.files.fs.read("/workspace/ui/trend.plotly.json"))
    assert spec["data"][0]["x"] == [1, 2]  # the SPEC, not baked output


def test_dataframe_becomes_capped_table(ws):
    pd = pytest.importorskip("pandas")
    df = pd.DataFrame({"a": range(500), "b": range(500)})
    out, _ = materialize_ui(ws, {"rows": df})
    assert out == [("rows", "/workspace/ui/rows.table.json")]
    table = json.loads(ws.files.fs.read("/workspace/ui/rows.table.json"))
    assert table["columns"] == ["a", "b"]
    assert len(table["data"]) == 200  # capped...
    assert table["total"] == 500  # ...and the cap announces itself


def test_table_carries_column_types(ws):
    """Cells cross as JSON scalars, so an ISO timestamp is
    indistinguishable from a string that looks like one and a numeric
    column sorts lexically. pandas knows the dtypes; carry them rather
    than make every renderer guess. Additive: the existing
    {columns, data, total} keys are untouched."""
    pd = pytest.importorskip("pandas")
    df = pd.DataFrame(
        {
            "n": [1, 2],
            "f": [1.5, 2.5],
            "flag": [True, False],
            "name": ["a", "b"],
            "when": pd.to_datetime(["2024-01-01", "2024-02-01"]),
            "nullable": pd.array([1, None], dtype="Int64"),
            "cat": pd.Categorical(["x", "y"]),
        }
    )
    materialize_ui(ws, {"rows": df})
    table = json.loads(ws.files.fs.read("/workspace/ui/rows.table.json"))
    assert table["columnTypes"] == [
        "number",
        "number",
        "boolean",
        "string",
        "datetime",
        "number",  # extension dtypes classify like their numpy kin
        "string",  # category has no grid meaning beyond text
    ]
    assert len(table["columnTypes"]) == len(table["columns"])


def test_column_types_are_omitted_rather_than_raised():
    """Metadata is a nicety: a frame whose dtypes can't be read still
    renders, just without the hint. The a2ui boundary treats a missing
    columnTypes as unknown, so omission is always safe."""
    from nontainer.ui import _column_types

    class NoDtypes:
        @property
        def dtypes(self):
            raise RuntimeError("no dtypes for you")

    assert _column_types(NoDtypes()) is None
    assert _column_types(object()) is None


def test_matplotlib_figure_becomes_png(ws):
    plt = pytest.importorskip("matplotlib.pyplot")
    fig, ax = plt.subplots()
    ax.plot([1, 2], [3, 4])
    out, _ = materialize_ui(ws, {"chart": fig})
    plt.close(fig)
    assert out == [("chart", "/workspace/ui/chart.png")]
    assert ws.files.fs.read("/workspace/ui/chart.png")[:8] == b"\x89PNG\r\n\x1a\n"


def test_bytes_and_html_tiers(ws):
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001080200000090"
        "7753de0000000c49444154089963f8cfc000000301010018dd8db0000000"
        "0049454e44ae426082"
    )

    class Widget:
        def _repr_html_(self):
            return "<b>hi</b>"

    out = dict(
        materialize_ui(
            ws,
            {
                "shot": png,
                "widget": Widget(),
                "blob": b"\x00\x01\x02",
            },
        )[0]
    )
    assert out["shot"] == "/workspace/ui/shot.png"
    assert out["widget"] == "/workspace/ui/widget.html"
    assert ws.files.fs.read("/workspace/ui/widget.html") == b"<b>hi</b>"
    assert out["blob"] == "/workspace/ui/blob.bin"


def test_name_sanitization_and_non_dict(ws):
    # the returned name is the SANITIZED one — it rides the artifacts
    # note verbatim, so a raw name with ", " or " -> " must never leak
    out, _ = materialize_ui(ws, {"my plot / v2": [{"label": "a", "value": 1}]})
    assert out == [("my-plot-v2", "/workspace/ui/my-plot-v2.cards.json")]
    assert materialize_ui(ws, "not a dict") == ([], [])
    assert materialize_ui(ws, None) == ([], [])


def test_cards_stats_and_callouts_normalize(ws):
    """A mixed row of stats (tagged and untagged) and a tagged callout
    materializes to <root>/ui/<name>.cards.json as {"items": [...]}, each item
    normalized to its canonical shape."""
    cards = [
        {"type": "stat", "label": "Revenue", "value": 42000, "sublabel": "up 8%"},
        {"label": "Users", "value": 1234},  # untagged stat
        {
            "type": "callout",
            "title": "Heads up",
            "body": "check inputs",
            "tone": "warning",
        },
    ]
    out, _ = materialize_ui(ws, {"dash": cards})
    assert out == [("dash", "/workspace/ui/dash.cards.json")]
    payload = json.loads(ws.files.fs.read("/workspace/ui/dash.cards.json"))
    assert payload == {
        "items": [
            {"type": "stat", "label": "Revenue", "value": 42000, "sublabel": "up 8%"},
            {"type": "stat", "label": "Users", "value": 1234},
            {
                "type": "callout",
                "title": "Heads up",
                "body": "check inputs",
                "tone": "warning",
            },
        ]
    }


def test_cards_callout_tone_clamps_and_defaults(ws):
    """Unknown/absent tones clamp to "info" — the renderer must never
    invent sentiment. Missing title/body become empty strings."""
    cards = [
        {"type": "callout", "title": "A", "body": "b", "tone": "chartreuse"},
        {"type": "callout", "body": "no title"},  # tone absent, title missing
    ]
    materialize_ui(ws, {"notes": cards})
    payload = json.loads(ws.files.fs.read("/workspace/ui/notes.cards.json"))
    assert payload == {
        "items": [
            {"type": "callout", "title": "A", "body": "b", "tone": "info"},
            {"type": "callout", "title": "", "body": "no title", "tone": "info"},
        ]
    }


def test_cards_normalization_drops_unknown_and_coerces_label(ws):
    """Unknown keys are dropped and the label is stringified — the shape
    that reaches the renderer is exactly {type, label, value, sublabel?}."""
    cards = [{"label": 2024, "value": 10, "color": "red", "footnote": "x"}]
    materialize_ui(ws, {"stat": cards})
    payload = json.loads(ws.files.fs.read("/workspace/ui/stat.cards.json"))
    assert payload == {"items": [{"type": "stat", "label": "2024", "value": 10}]}


def test_cards_legacy_delta_and_unit_fold(ws):
    """Legacy forgiveness: a stat with no sublabel folds `delta` into
    sublabel, and `unit` appends onto the value."""
    cards = [{"label": "Revenue", "value": 42000, "delta": "+8%", "unit": " USD"}]
    materialize_ui(ws, {"kpis": cards})
    payload = json.loads(ws.files.fs.read("/workspace/ui/kpis.cards.json"))
    assert payload == {
        "items": [
            {
                "type": "stat",
                "label": "Revenue",
                "value": "42000 USD",
                "sublabel": "+8%",
            },
        ]
    }


def test_cards_explicit_sublabel_beats_legacy_delta(ws):
    """When both are present, the explicit sublabel wins and delta is
    dropped as an unknown key."""
    cards = [{"label": "R", "value": 1, "sublabel": "real", "delta": "+9%"}]
    materialize_ui(ws, {"k": cards})
    payload = json.loads(ws.files.fs.read("/workspace/ui/k.cards.json"))
    assert payload == {
        "items": [{"type": "stat", "label": "R", "value": 1, "sublabel": "real"}]
    }


def test_cards_survive_non_json_scalars(ws):
    """Stat values are routinely numpy scalars (df.sum()) — anything
    json.dumps rejects must degrade to a string tile via default=str,
    never bounce the whole row to the repr fallback."""
    from decimal import Decimal

    cards = [{"label": "revenue", "value": Decimal("12.5")}]
    out, _ = materialize_ui(ws, {"kpi": cards})
    assert out == [("kpi", "/workspace/ui/kpi.cards.json")]
    payload = json.loads(ws.files.fs.read("/workspace/ui/kpi.cards.json"))
    assert payload["items"] == [{"type": "stat", "label": "revenue", "value": "12.5"}]


def test_bare_card_list_adopts_default_envelope(ws):
    """Envelope forgiveness (the newstuff lesson): `ui = [<stats>]` —
    perfect items, missing dict wrapper — adopts as {"cards": ...}
    instead of rendering nothing."""
    out, problems = materialize_ui(
        ws,
        [
            {"label": "Revenue", "value": "$1.2M", "sublabel": "+8% MoM"},
            {"type": "callout", "title": "Note", "body": "n=42"},
        ],
    )
    assert out == [("cards", "/workspace/ui/cards.cards.json")]
    assert problems == []
    payload = json.loads(ws.files.fs.read("/workspace/ui/cards.cards.json"))
    assert [i["type"] for i in payload["items"]] == ["stat", "callout"]


def test_a_lone_callout_renders_as_a_one_item_row(ws):
    """From a real report: a single, correctly-formed caveat callout
    rendered as raw JSON. The item was perfect — only the LIST wrapper
    was missing, which is the same mistake the bare-list envelope
    forgiveness already covers, one level in.

    `type: "callout"` is an explicit marker nobody writes by accident,
    so there is nothing to guess.
    """
    out, problems = materialize_ui(
        ws,
        {
            "caveats": {
                "type": "callout",
                "title": "Read the caveats before quoting these numbers",
                "body": "179,538 BEVs have electric range = 0.",
            }
        },
    )
    assert out == [("caveats", "/workspace/ui/caveats.cards.json")]
    assert problems == []
    payload = json.loads(ws.files.fs.read("/workspace/ui/caveats.cards.json"))
    assert [i["type"] for i in payload["items"]] == ["callout"]
    assert payload["items"][0]["title"].startswith("Read the caveats")


def test_a_lone_stat_is_not_adopted_but_is_explained(ws):
    """The other half, deliberately asymmetric. `{label, value}` is too
    ordinary a shape to claim, so it is not adopted. But silence is what
    made the callout case a bug report, so it says the fix — and says it
    once, since the general rule about dicts would only repeat it."""
    out, problems = materialize_ui(ws, {"lonely": {"label": "BEVs", "value": "280k"}})
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/lonely.json")
    assert len(problems) == 1
    assert "card row is a LIST" in problems[0]
    assert "lonely" in problems[0]


def test_a_callout_carrying_stat_metadata_is_not_scolded(ws):
    """The predicates overlap: a tagged callout that also carries
    `label`/`value` satisfies `_is_stat` too. It renders as a one-item
    row, so the lone-stat note must not fire — telling an agent to fix
    a value that already worked is worse than the silence it
    replaced."""
    both = {"type": "callout", "title": "T", "body": "B", "label": "x", "value": 1}
    out, problems = materialize_ui(ws, {"note": both})
    assert out == [("note", "/workspace/ui/note.cards.json")]
    assert problems == [], problems


def test_ordinary_dicts_are_not_mistaken_for_cards(ws):
    """No false positives: a dict that is neither tagged nor
    stat-shaped is never read as a card row. It is a plain dict, so it
    earns the plain-dict note and not the card one."""
    out, problems = materialize_ui(ws, {"cfg": {"a": 1, "b": 2}})
    assert out == []
    (problem,) = problems
    assert "looks like a card row" not in problem
    assert "plain dict" in problem


def test_plain_dict_is_data_not_an_artifact(ws):
    """A raw payload has no component on the other side, so announcing
    it as an artifact tells the agent a rendering happened that did
    not. Nothing is written and the note names the three shapes that
    do render."""
    out, problems = materialize_ui(ws, {"payload": {"a": 1, "b": [2, 3]}})
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/payload.json")
    (problem,) = problems
    assert "payload" in problem
    assert "DataFrame" in problem and "plotly" in problem and "card" in problem


def test_plain_list_is_data_not_an_artifact(ws):
    """The list half of the same rule: a list of things that are not
    card rows renders nothing either."""
    out, problems = materialize_ui(ws, {"rows": [1, 2, 3]})
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/rows.json")
    assert len(problems) == 1


def test_card_rows_still_render(ws):
    """The supported set is untouched: a list of card rows is still an
    artifact, with no problem note."""
    out, problems = materialize_ui(
        ws, {"kpis": [{"label": "Revenue", "value": "$1.2M"}]}
    )
    assert out == [("kpis", "/workspace/ui/kpis.cards.json")]
    assert problems == []


def test_plotly_spec_written_as_a_dict_still_renders(ws):
    """A figure serialized to a plain dict is the one dict shape with a
    real component behind it, so it keeps its artifact — and lands on
    the suffix that says what it is, rather than on a consumer's
    content sniff."""
    spec = {"data": [{"type": "scatter", "x": [1, 2], "y": [3, 4]}], "layout": {}}
    out, problems = materialize_ui(ws, {"trend": spec})
    assert out == [("trend", "/workspace/ui/trend.plotly.json")]
    assert problems == []
    assert json.loads(ws.files.fs.read("/workspace/ui/trend.plotly.json")) == spec
    assert artifact_kind(out[0][1]) == "plotly"


def test_plotly_spec_with_exotic_values_is_still_a_chart(ws):
    """A spec straight out of `fig.to_dict()` carries NumPy arrays and
    timestamps, which plain json rejects. Falling through to the repr
    floor there wrote a .txt and said nothing, so a value advertised as
    a chart quietly stopped being one."""
    import datetime as dt

    np = pytest.importorskip("numpy")
    spec = {
        "data": [
            {
                "type": "scatter",
                "x": np.array([1, 2, 3]),
                "y": np.array([1.5, 2.5, 3.5]),
            }
        ],
        "layout": {"xaxis": {"range": [dt.datetime(2020, 1, 1), dt.date(2020, 2, 1)]}},
    }
    out, problems = materialize_ui(ws, {"trend": spec})
    assert out == [("trend", "/workspace/ui/trend.plotly.json")]
    assert artifact_kind(out[0][1]) == "plotly"
    # plotly is what encodes these exactly. Without it the artifact
    # still lands, and the note says what was approximated.
    if importlib.util.find_spec("plotly") is not None:
        assert problems == []
    else:
        assert any("may not plot" in p for p in problems), problems
    payload = json.loads(ws.files.fs.read("/workspace/ui/trend.plotly.json"))
    assert payload["data"][0]["type"] == "scatter"
    # and the projection still reads it as a chart, not a link
    from nontainer.adapters.a2ui import component_for

    frag = component_for(
        "trend",
        out[0][1],
        ws.files.fs.read(out[0][1]),
        lambda p: f"https://host{p}",
    )
    assert frag["component"]["componentType"] == "Chart"


def test_plotly_spec_dict_encodes_the_way_the_figure_does(ws):
    """The rule behind it: one encoder for both spellings of a figure,
    so a chart does not depend on whether the agent assigned the object
    or its dict."""
    plotly = pytest.importorskip("plotly.graph_objects")
    fig = plotly.Figure(data=[plotly.Scatter(x=[1, 2], y=[3, 4])])
    materialize_ui(ws, {"obj": fig, "spec": fig.to_dict()})
    assert json.loads(ws.files.fs.read("/workspace/ui/obj.plotly.json")) == json.loads(
        ws.files.fs.read("/workspace/ui/spec.plotly.json")
    )


@pytest.mark.parametrize(
    "name,value",
    [("n", 42), ("note", "all done"), ("nothing", None), ("flag", True)],
)
def test_scalars_are_not_ui_artifacts(ws, name, value):
    """The primer names a closed set, so the code has to mean it. A
    number or a loose string announced as an artifact sends an agent to
    embed a path whose file holds a bare literal."""
    out, problems = materialize_ui(ws, {name: value})
    assert out == []
    assert not ws.files.fs.exists(f"/workspace/ui/{name}.json")
    (problem,) = problems
    assert name in problem
    assert "print it" in problem


def test_a_supported_path_that_raises_says_which_value_and_why(ws):
    """A renderer that blows up used to leave a capped repr in a .txt
    and no note, so the agent read an artifact line and never learned
    its figure had failed."""

    class Cursed:
        def _repr_html_(self):
            raise RuntimeError("nope")

        def __repr__(self):
            return "<Cursed>"

    out, problems = materialize_ui(ws, {"x": Cursed()})
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/x.txt")
    (problem,) = problems
    assert "'x'" in problem
    assert "RuntimeError" in problem and "nope" in problem


def test_ui_note_names_the_supported_set(ws):
    """The note is what the agent reads before it assigns anything, so
    it must name the set exactly and stop implying a dict is one."""
    from nontainer.adapters.render import PYTHON_UI_NOTE

    assert "or dict" not in PYTHON_UI_NOTE
    assert "a list of card rows" in PYTHON_UI_NOTE
    assert "That is the whole\nset." in PYTHON_UI_NOTE
    assert "is data, not an artifact" in PYTHON_UI_NOTE


def test_bare_non_card_list_still_renders_nothing(ws):
    assert materialize_ui(ws, [1, 2, 3]) == ([], [])
    assert materialize_ui(ws, []) == ([], [])


def test_bare_near_miss_list_gets_a_problem_note(ws):
    """A bare list where MOST items are cards but one isn't: nothing
    materializes (adoption stays strict), but the problems channel names
    the offending item — the dict-native constructor error."""
    out, problems = materialize_ui(
        ws,
        [
            {"label": "A", "value": 1},
            {"label": "B", "value": 2},
            {"label": "C"},  # no value: breaks the row
        ],
    )
    assert out == []
    assert len(problems) == 1
    assert "looks like a card row" in problems[0]
    assert "'label': 'C'" in problems[0]


def test_named_near_miss_list_notes_which_item_broke_the_row(ws):
    """A NAMED almost-cards value renders nothing, and the one note it
    gets is the specific one: which item to fix, not the general rule
    about lists."""
    out, problems = materialize_ui(
        ws, {"kpis": [{"label": "A", "value": 1}, {"labl": "B", "value": 2}]}
    )
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/kpis.json")
    assert len(problems) == 1
    assert "'kpis' looks like a card row" in problems[0]
    assert "'labl': 'B'" in problems[0]


def test_near_miss_note_is_bounded_for_huge_items(ws):
    """The offending-item preview rides reprobate's hard budget, so a
    pathological value (a huge string, a dict holding one) can't balloon
    the problems note — or the memory it takes to build it."""
    _, problems = materialize_ui(
        ws,
        {"kpis": [{"label": "A", "value": 1}, {"labl": "x" * 1_000_000}]},
    )
    assert len(problems) == 1
    assert len(problems[0]) < 600


def test_minority_match_list_is_not_diagnosed_as_cards(ws):
    """A list where card-shaped dicts are the MINORITY isn't plausibly a
    card row, so nobody is told to fix an item. It is still a plain
    list, which renders nothing and says so."""
    out, problems = materialize_ui(ws, {"stuff": [{"label": "A", "value": 1}, 2, 3]})
    assert out == []
    (problem,) = problems
    assert "looks like a card row" not in problem
    assert "plain list" in problem


def test_ui_note_shows_the_envelope():
    """The teaching example must carry the dict wrapper — the misread
    that caused the newstuff miss."""
    from nontainer.adapters.render import PYTHON_UI_NOTE

    assert 'ui = {"kpis": [{"label"' in PYTHON_UI_NOTE


def test_cards_cap_at_24(ws):
    """The row is capped: 25 tiles in, 24 out."""
    cards = [{"label": f"m{n}", "value": n} for n in range(25)]
    materialize_ui(ws, {"wall": cards})
    payload = json.loads(ws.files.fs.read("/workspace/ui/wall.cards.json"))
    assert len(payload["items"]) == 24
    assert payload["items"][-1] == {"type": "stat", "label": "m23", "value": 23}


@pytest.mark.parametrize(
    "value",
    [
        [],  # empty list: no cards to render
        [{"label": "a", "value": 1}, {"not": "a card"}],  # one bad element
        [{"label": "a"}],  # stat missing "value"
        [{"type": "callout"}],  # callout with neither title nor body
        [{"label": "a", "value": 1}, "plain"],  # a non-dict element
    ],
)
def test_cards_near_miss_renders_nothing(ws, value):
    """A single element that is neither a stat nor a tagged callout
    disqualifies the WHOLE list — the convention never half-renders, and
    a list that is not a card row has no other component, so no artifact
    is written and the agent is told why."""
    out, problems = materialize_ui(ws, {"x": value})
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/x.json")
    assert len(problems) == 1


def test_agno_run_python_notes_ui_artifacts():
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws = Workspace(KvgitProvider.open(None, session="ui-agno"))
    tk = WorkspaceTools(ws)
    out = tk.functions["run_python"].entrypoint(
        code="ui = {'kpis': [{'label': 'n', 'value': 3}]}"
    )
    assert "[ui artifacts: kpis -> /workspace/ui/kpis.cards.json]" in out
    assert json.loads(ws.files.fs.read("/workspace/ui/kpis.cards.json"))["items"]
    # and the tool description teaches the convention
    assert "ui = " in (tk.functions["run_python"].entrypoint.__doc__ or "")
    ws.close()


def test_agno_run_python_adopts_direct_ui_writes():
    """The near-miss one step further out: agents write INTO /ui
    themselves (fig.write_json('/workspace/ui/x.json')) instead of assigning
    objects to `ui`. New files the call created join the artifacts
    note — without it they display nowhere; materialized values are
    not double-listed."""
    pytest.importorskip("agno")
    from nontainer.adapters.agno import WorkspaceTools

    ws = Workspace(KvgitProvider.open(None, session="ui-adopt"))
    ws.files.fs.makedirs("/workspace/ui", exist_ok=True)
    tk = WorkspaceTools(ws)
    out = tk.functions["run_python"].entrypoint(
        code=(
            "with open('/workspace/ui/chart.json', 'w') as f:\n"
            '    f.write(\'{"data": [], "layout": {}}\')\n'
            "ui = {'kpis': [{'label': 'n', 'value': 3}]}"
        )
    )
    assert "[ui artifacts:" in out
    assert "chart.json -> /workspace/ui/chart.json" in out
    # materialized, not re-adopted
    assert out.count("/workspace/ui/kpis.cards.json") == 1
    ws.close()


def test_string_path_to_existing_file_passes_through(ws):
    """The near-miss: the agent saved the file itself (savefig) and put
    its PATH in `ui`. A pointer, not content — honor it as-is."""
    ws.files.fs.makedirs("/workspace/ui", exist_ok=True)
    ws.files.fs.write("/workspace/ui/plot.png", b"\x89PNG\r\n\x1a\nfake")
    out, _ = materialize_ui(ws, {"plot": "/workspace/ui/plot.png"})
    assert out == [("plot", "/workspace/ui/plot.png")]
    # untouched: no re-encode, no sidecar artifact
    assert ws.files.fs.read("/workspace/ui/plot.png") == b"\x89PNG\r\n\x1a\nfake"


def test_string_path_to_missing_file_is_not_an_artifact(ws):
    """A path is honored because the FILE is the artifact. Nothing is
    there, so there is nothing to point at, and the string is a string."""
    out, problems = materialize_ui(ws, {"ghost": "/nope/missing.png"})
    assert out == []
    assert not ws.files.fs.exists("/workspace/ui/ghost.json")
    assert len(problems) == 1


def test_oversize_value_reports_why(ws):
    """The 8MB cap must produce a DIAGNOSIS, not a silent repr: the
    problems note reaches the agent (self-correct), and the .txt slot
    shows the human why there's no figure."""
    big = b"\x00" + b"x" * 9_000_000  # non-image magic, over the cap
    out, problems = materialize_ui(ws, {"blob": big})
    assert out == [("blob", "/workspace/ui/blob.txt")]
    (problem,) = problems
    assert "NOT rendered: too large" in problem and "9.0MB > 8MB" in problem
    assert ws.files.fs.read("/workspace/ui/blob.txt").decode() == problem


@pytest.mark.parametrize(
    "path,kind",
    [
        ("/workspace/ui/x.plotly.json", "plotly"),  # compound suffix beats bare .json
        ("/workspace/ui/x.json", "json"),
        ("/workspace/ui/x.table.json", "table"),
        ("/workspace/ui/x.cards.json", "cards"),  # phase 2 mapping, blessed early
        ("/workspace/ui/x.png", "image"),
        ("/workspace/ui/x.JPG", "image"),  # suffix match is case-insensitive
        ("/workspace/ui/x.jpeg", "image"),
        ("/workspace/ui/x.gif", "image"),
        ("/workspace/ui/x.webp", "image"),
        ("/workspace/ui/x.html", "html"),
        ("/workspace/ui/x.txt", "text"),
        ("/workspace/ui/x.bin", "binary"),
        ("/workspace/ui/x", "binary"),
    ],
)
def test_artifact_kind_dispatch(path, kind):
    assert artifact_kind(path) == kind


def test_artifacts_note_round_trip():
    """The note is a blessed contract: builder -> parser is lossless,
    even mid-string and even for names that needed sanitizing."""
    pairs = [
        ("trend", "/workspace/ui/trend.plotly.json"),
        ("my-plot-v2", "/workspace/ui/my-plot-v2.json"),  # already sanitized upstream
        ("shot", "/workspace/ui/shot.png"),
    ]
    base = "ok\nstdout: done"
    assert parse_artifacts_note(base + artifacts_note(pairs)) == pairs

    # single artifact
    one = [("stats", "/workspace/ui/stats.json")]
    assert parse_artifacts_note(artifacts_note(one)) == one


def test_artifacts_note_absent_returns_empty():
    assert artifacts_note([]) == ""
    assert parse_artifacts_note("just some tool output, no note here") == []
    assert parse_artifacts_note("") == []


def test_parse_tolerates_trailing_ui_note_lines():
    """The artifacts note is appended before the [ui note: ...] problem
    lines — the parser must not swallow those into the last path."""
    pairs = [("map", "/workspace/ui/map.txt")]
    text = (
        "render output"
        + artifacts_note(pairs)
        + "\n[ui note: 'map' NOT rendered: too large (9.0MB > 8MB cap).]"
    )
    assert parse_artifacts_note(text) == pairs


def test_oversize_plotly_gets_the_customdata_hint(ws):
    """The 280k-point map lesson: coordinates are cheap (binary bdata),
    per-point hover strings are what blow the cap — the note must steer
    there, not at the point count."""
    plotly = pytest.importorskip("plotly.graph_objects")
    fig = plotly.Figure(
        data=[
            plotly.Scatter(
                x=[0],
                y=[0],
                customdata=[["y" * 9_000_000]],  # the usual culprit, distilled
            )
        ]
    )
    out, problems = materialize_ui(ws, {"map": fig})
    assert out == [("map", "/workspace/ui/map.txt")]
    (problem,) = problems
    assert "customdata" in problem and "scattergl" in problem


def test_files_alone_are_enough(ws):
    """A host with a session's files and no workspace gets what a
    workspace would have written, where it says its root is."""
    pytest.importorskip("pandas")
    import pandas as pd
    from monkeyfs import VirtualFS

    values = {
        "rows": pd.DataFrame({"a": [1, 2]}),
        "cards": [{"label": "n", "value": 3}],
        "saved": "/data/mine.png",
        "missing": "/data/none.png",
    }
    fs = VirtualFS({})
    fs.makedirs("/data", exist_ok=True)
    fs.write("/data/mine.png", b"png")
    claims = {}
    out, problems = materialize_ui(fs, values, root="/data", claims=claims)
    assert out == [
        ("rows", "/data/ui/rows.table.json"),
        ("cards", "/data/ui/cards.cards.json"),
        ("saved", "/data/mine.png"),
    ]
    assert claims["rows"] == "/data/ui/rows.table.json"
    assert len(problems) == 1 and "missing" in problems[0]

    materialize_ui(ws, {"rows": values["rows"]})
    assert fs.read("/data/ui/rows.table.json") == ws.files.read("ui/rows.table.json")


@pytest.mark.parametrize("root", ["/", "/data/"])
def test_the_root_is_read_as_a_folder(root):
    from monkeyfs import VirtualFS

    out, _ = materialize_ui(
        VirtualFS({}), {"n": [{"label": "n", "value": 3}]}, root=root
    )
    assert out == [("n", f"{root.rstrip('/')}/ui/n.cards.json")]
