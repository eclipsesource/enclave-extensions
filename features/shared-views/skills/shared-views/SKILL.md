---
name: shared-views
description: Show the user an HTML view (diagram, diff, annotated table, review proposal) in a browser window on their host with the enclave-views CLI. Use when something is easier to understand visually than as terminal text, e.g. an architecture or flow diagram, a proposed change as a side-by-side diff, or a comparison table.
---

# Shared views

You can publish HTML pages ("views") that the user opens on their host, in a
separate, isolated browser window. Good uses:

- a Mermaid diagram that explains a problem, a flow, or an architecture
- proposed changes as a rendered diff (diff2html) before or after you apply them
- annotated tables, comparisons of options, review summaries

Views are for showing things. Do not build input forms or buttons that expect
an answer: nothing the user does in a view reaches you. A view can only
request its own files and the vendored libraries from the session's view
server, which just serves them. Feedback comes through the chat. Views live
in `/tmp/enclave-shared-views/` and are gone when the session's container
stops.

## CLI

```bash
enclave-views add --title "Request flow" --description "Where the cache sits" --file /tmp/flow.html
enclave-views add --title "Cache refactor" --dir /tmp/cache-view   # index.html + assets
some-generator | enclave-views add --title "Report"                 # HTML on stdin
enclave-views add --id request-flow --title "Request flow (v2)" --file /tmp/flow.html  # update
enclave-views ls            # or: enclave-views ls --json
enclave-views rm request-flow
enclave-views status        # is the server up?
```

- `add` prints `Added view <id>` (or `Replaced view <id>` with `--id` of an
  existing view), followed by a reminder to tell the user how to open it.
- **To update a view, always pass its `--id`.** Without `--id`, `add` derives
  the id from the title and never replaces anything: running it again with the
  same title creates a second view with a suffix like `-2` and warns that a
  view with that title already exists. With `--id`, the view is replaced in
  place and keeps its created time.
- Ids match `^[a-z0-9][a-z0-9-]{0,63}$`.
- `--file` becomes the view's `index.html`. `--dir` must contain `index.html`;
  only regular files are copied (symlinks, dot-files and unservable names are
  skipped with a warning). `meta.json` at the top of the directory is reserved.
- If `status` reports the server down, start it with
  `nohup enclave-shared-views-supervisor >/dev/null 2>&1 &`.

After adding or updating a view, **tell the user to run `enclave shared-views`
on their host** (in a terminal outside the sandbox). It opens this session's
views in a separate, isolated browser window; the list there refreshes by
itself, so a user who already has it open just needs to look. Do not give them
a URL or port: the published port needs a key and is not meant to be opened
directly.

## How views are rendered (hard constraints)

The user's browser shows each view inside a sandboxed iframe with a strict
Content-Security-Policy. The page gets an opaque origin, so anything that needs
network access or same-origin rights fails. Write views to fit:

- **No external resources at all.** No CDNs, no Google Fonts, no remote images,
  scripts, styles, or iframes. They are blocked.
- **Libraries are vendored.** Reference them with the relative path
  `../../lib/<file>` from `index.html` (add one `../` per subdirectory for
  nested pages). Never use an absolute `/lib/...` path. Available:
  - `mermaid.min.js` (Mermaid 12.4.1, global `mermaid`)
  - `diff2html.min.js` (diff2html 3.8.14, global `Diff2Html`) and
    `diff2html.min.css`
- **Inline everything else**: `<script>` and `<style>` blocks, inline SVG,
  `data:` URIs. Plain `<script src>`, `<link rel="stylesheet">` and `<img>`
  pointing to files inside the view directory (relative paths) also work.
- **No fetch, XMLHttpRequest, WebSocket or EventSource**, no `<script
  type="module">`, no web workers from files, no font files (use system fonts
  or a `data:` URI). Put the data into the page as a JavaScript literal.
- **No forms, popups, new windows, `alert`/`confirm`/`prompt`, downloads, or
  navigating the top window.** They are blocked. Relative links between pages
  of the same view are fine; links to the internet do not work.
- **Files**: names only `A-Z a-z 0-9 . _ -`, not starting with `.`, at most
  8 path levels, at most 20 MiB each, and only these extensions are served:
  `.html .css .js .mjs .json .svg .png .jpg .jpeg .gif .webp .woff .woff2
  .txt .map`.
- `prefers-color-scheme` works; supporting dark mode is a nice touch.
- The user sees the content as-is. Do not put secrets or tokens into a view.

When embedding text (a diff, a log, source code) inside a `<script>` block,
encode it as a JSON string and replace every `</` with `<\/`, otherwise a
`</script>` in the text ends your script. The same goes for comments inside a
script block: never write a literal `</script>` there.

## Example: Mermaid diagram

```html
<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Request flow</title>
<script src="../../lib/mermaid.min.js"></script>
<style>
  body { font-family: system-ui, sans-serif; margin: 2rem; }
  @media (prefers-color-scheme: dark) { body { background: #1e1e1e; color: #ddd; } }
</style>
</head>
<body>
<h1>Request flow</h1>
<p>Where the cache lookup sits today.</p>
<pre class="mermaid">
flowchart LR
  A[Request] --> B{In cache?}
  B -- yes --> C[Return cached]
  B -- no --> D[Fetch upstream] --> E[Store] --> C
</pre>
<script>
  mermaid.initialize({
    startOnLoad: true,
    securityLevel: "strict",
    theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "default",
  });
</script>
</body>
</html>
```

Save it as `/tmp/flow.html` and run
`enclave-views add --title "Request flow" --file /tmp/flow.html`.

## Example: diff with diff2html

```html
<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Proposed change</title>
<link rel="stylesheet" href="../../lib/diff2html.min.css">
<script src="../../lib/diff2html.min.js"></script>
<style>body { font-family: system-ui, sans-serif; margin: 1rem; }</style>
</head>
<body>
<h1>Proposed change</h1>
<div id="diff"></div>
<script>
  const patch = "diff --git a/src/cache.py b/src/cache.py\n--- a/src/cache.py\n+++ b/src/cache.py\n@@ -1,3 +1,4 @@\n def get(key):\n-    return store[key]\n+    if key not in store:\n+        return None\n+    return store[key]\n";
  document.getElementById("diff").innerHTML = Diff2Html.html(patch, {
    drawFileList: true,
    matching: "lines",
    outputFormat: "side-by-side",  // or "line-by-line"
    colorScheme: "auto",           // follow the browser's light/dark setting
  });
</script>
</body>
</html>
```

To build this from a real diff, generate the page instead of pasting the patch
by hand, for example:

```bash
git diff > /tmp/change.diff
python3 - /tmp/change.diff > /tmp/change.html <<'EOF'
import json, sys
patch = json.dumps(open(sys.argv[1], encoding="utf-8", errors="replace").read()).replace("</", "<\\/")
print("""<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="../../lib/diff2html.min.css">
<script src="../../lib/diff2html.min.js"></script></head><body>
<div id="diff"></div>
<script>
document.getElementById("diff").innerHTML = Diff2Html.html(%s,
  {drawFileList: true, matching: "lines", outputFormat: "side-by-side", colorScheme: "auto"});
</script></body></html>""" % patch)
EOF
enclave-views add --title "Proposed cache change" --description "Return None for missing keys" --file /tmp/change.html
```

Add a few sentences of explanation above the diff or diagram when the reason
for the change is not obvious; the view should make sense on its own.
