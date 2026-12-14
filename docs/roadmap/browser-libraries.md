# Sharing browser libraries through Commons

**Design spike.** Can a shift planner and a dashboard use the same chart,
keep independent versions and publish without retaining either session?
Yes for the [two fixtures below](#what-ran). The commands and conventions
here are proposals. This track can proceed independently of
[service bindings](services.md). A chart takes data as an argument. The
dashboard's own backend decides where to get it.

## One import on both sides

The author puts a summary and usage example in `shared/charts/ABOUT.md`.
Alongside it go `index.js`, `util/label.mjs` and this `package.json`.

```json
{
  "name": "charts",
  "type": "module",
  "exports": "./index.js",
  "files": ["index.js", "util/label.mjs"]
}
```

```js
// shared/charts/index.js
import { label } from "./util/label.mjs";
export const Coverage = n => label(n);
```

```js
// shared/charts/util/label.mjs
export const label = n => n + " shifts";
```

The author previews from the working tree and commits to offer the
package. A dashboard session reviews the captured contribution and
installs a copy.

```sh
ws-commons search coverage
ws-commons info charts
ws-lib install charts --browser
```

Both apps opt in before the first module in their root `app/index.html`.
The same bare import works inside the Studio JSX entry too.

```html
<div id="summary"></div>
<script src="_libs/imports.js"></script>
<script type="module">
  import { Coverage } from "charts";
  document.querySelector("#summary").textContent = Coverage(3);
</script>
```

### Which files become public?

1. **Offer.** As today, `ABOUT.md` shares the **whole** contribution with
   eligible peers. A package can be browser-only. No `__init__.py` or
   `pyproject.toml` required. Validate a browser capability independently
   of any Python package, service or skill in the same directory.
2. **Install.** Treat `package.json` as static data. Start with the
   subset above, an optional three-component version and one fixed
   export. Require the original directory name, explicit unique relative
   `.js` or `.mjs` files including `index.js`, and exact relative imports
   with extensions. Reject unsupported manifests, dependencies, scripts,
   patterns, links, escapes, missing files and oversized packages before
   writing. Never run package code or contact a registry during install.
3. **Expose.** Only serve the browser files the app selects. Try a small
   workspace-root `app-libs.json` with `{"charts":"shared"}` for the author
   or `{"charts":"installed"}` for the dashboard. Keys name local packages.
   Keep this outside `app/`. Fail on missing selections. Never fall back
   between roots or fetch a live peer. Installing a library alone should
   expose zero bytes to a visitor. Compare the extra setup with generating
   this selection through `ws-lib` in the first user trial.
4. **Publish.** Resolve from one clean commit. For a local selection,
   freeze the selected exports from `shared/NAME/`. For an installed
   selection, verify the pin and freeze those exact files. Use explicit
   `Store.publish(paths=...)` and filtered, versioned `Version.info` as in
   [S5](services.md#publication-and-lifetime). A local author preview
   creates no external consumer edge. A publication records its source
   and revision even when publishing from its author's own contribution.
   Regenerate the map per version from trusted configuration and selected
   names. Never serve the lock or provenance through the browser prefix.

The export list limits what is **served**. Imported code runs with the
page's privileges and can call its APIs. Review it before use. Every
listed file is public to the app audience, even an unused helper.
No automatic service binding, cross-session request or new model tool.

## Storage and lifecycle

Use `vendor/.browser/NAME/` and a sibling `vendor/.browser/pins.json`.
This reuses the managed write guard and keeps browser names outside the
Python package namespace. Existing readers strictly validate
`ws-libs.toml`. Leave that format intact. Refuse conflicting existing
paths and overlapping mounts. Preserve the default Python commands.
Require `--browser` for browser install, update and removal. Accept
`--as` for collisions. An alias changes the app's import name. Internal
relative imports keep working.

Pin the stable source, commit, local name, sorted files, optional version
and content revision. Hash exported names and bytes using the existing
Commons digest algorithm. With a fixed entry, a Python edit or a change
to the description alone needn't trigger a browser update. Compare
version separately. Keep the existing Python whole-listing digest.
An edit to JavaScript in a mixed listing can therefore still generate a
Python notice. Split listings for independent release cycles.

Apply existing [Commons](../commons.md) rules for offline removal,
explicit updates, passive notices, visibility and consumer discovery.
Normalize pins as `runtime=browser` in the [dependency
graph](services.md#consumers-and-dependency-maps). A TSX component and
the JavaScript it emits describe one dependency.

## Browser delivery

Keep `_libs/` app-relative and separate from Studio's host-owned
`vendor/` URL. Refuse prefix collisions when enabled. Generate one
synchronous bootstrap that installs one import map before any modules.
Compose host imports and selected local names. Refuse collisions with
host names and existing page maps, with a useful fix. Studio's
[loader](https://github.com/ashenfad/nontainer-studio/blob/78ce0137ea590563ccee3590a7dcf3a45cb7bbf7/nontainer_studio/appassets/jsx-loader.js)
skips **all** built-in mappings when it sees a page map. A map containing
only `charts` would lose React. Have Studio provide its complete curated
map from one source. The SDK should know nothing about React.

The spike uses [in-memory static assets](../apps.md) to prove delivery.
Those are trusted host assets exempt from normal size limits and frozen
on config creation. Production needs bounded, workspace-specific reads,
fresh on preview reload and fixed per publication version. Never reuse
one app's config for another app's modules. Keep existing CSP checks.
Test nested mount prefixes, rollback during a page load and cache keys
that prevent mixing releases. Keep module URLs version-specific on a
moving deployment. Do not silently relax a custom CSP.

## Where TypeScript fits

Ship browser-ready ESM first. To try TypeScript, compile on the **author**
side and commit the emitted files listed in `package.json`. Preview the
same bytes that consumers install. The second fixture transforms a
typed React component to `index.js` with Studio's local Sucrase bundle.
Its relative `.mjs` import survives and the automatic JSX runtime uses
the host's React. No compiler is needed to install or serve that library.
Studio still transforms the app's own JSX entry in the browser.

This transform strips types without checking them. Before promising a
build command, test a host-supplied, isolated compiler with a pinned
version, bounded inputs, output and time, no plugins or package scripts,
and actionable diagnostics. Record source and compiler digests to detect
stale output. Try two typed modules using emitted `.js` specifiers.
Keep sources and source maps out of the browser export by default.
A Node process in the fixture is a convenience for trusted test inputs.
No Node requirement for Nontainer or the plain ESM path.

## What ran

Run [the offline spike](spikes/browser_libraries.py) from the repository
root with the apps and dev extras and Playwright Chromium installed.
The second invocation also needs a recent Node and a trusted Studio
checkout. It runs both cases.

```sh
PYTHONPATH=. python docs/roadmap/spikes/browser_libraries.py
PYTHONPATH=. python docs/roadmap/spikes/browser_libraries.py \
  --studio-assets ../nontainer-studio/nontainer_studio/appassets
```

| Chromium check | Plain JavaScript | TSX compiled to ESM |
| --- | --- | --- |
| Author via `test_app`, then edit a helper | 3 shifts → 3 teams | 3 shifts → 3 teams |
| Reopen consumer after deleting author | 3 shifts | 3 shifts |
| Replay through `build_router` after deleting both | 3 shifts | 3 shifts |
| Unlisted JS, manifests, Python and TSX URLs | 404 | 404 |

The fixture uses the real Commons mount, guarded batch write, app
runtime, publication store and router under a token prefix. It checks
that a shell redirect cannot edit the copy and that unrelated files and
the lock stay out of the snapshot. It simulates one fresh install and
one selection with fixed inputs, a subset of Studio imports and a
per-version config. It exercises neither the Studio server nor agents.

## Implementation order

| Step | Deliverable | Exit check |
| --- | --- | --- |
| F1 | Browser discovery and managed copies | Test mixed listings, invalid metadata, aliases, atomic updates, local changes, rewind, deletion, passive notices and visible consumers. Preserve lazy opens and Python pins. |
| F2 | App selection, projection and import map | Match preview, `test_app`, `ws-vitest` and Studio. Check relative imports, dynamic imports, missing helpers, host collisions, hidden files, CSP, size limits and two concurrent apps. |
| F3 | Frozen selection and graph integration with S4/S5 | Test local and installed packages, two versions, rollback, deleted sessions, mixed Python/browser/service edges and no unselected browser bytes. |
| F4 | Optional TypeScript authoring trial | Compare plain ESM and typed components on the workplace dashboard. Measure build friction, stale output and agent success before adding a compiler dependency. |

Start F1 alongside services. Keep F2 independent of live dispatch. Bring
the two tracks together for publication and the dashboard replay.
