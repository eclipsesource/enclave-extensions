# shared-views

Opt-in feature that lets the agent share HTML views with you during a
session: a diagram that explains a problem, a proposed change as a rendered
diff, an annotated table. The agent publishes views with the `enclave-views`
CLI, which the bundled skill explains. You open the session's list of views
with the host command `enclave shared-views`, which shows them in an isolated
browser window.

## Owner

Philip Langer ([@planger](https://github.com/planger))

## How it is used

When something is easier to discuss with a picture than in the terminal, ask
the agent to share it as a view, for example "show me the request flow as a
diagram" or "show me the changes you plan as a side-by-side diff". Then run
`enclave shared-views` on the host and look at it in the browser while you keep
talking to the agent. Views are for showing things. Feedback goes back through
the chat.

## State

🟡 Occasionally used, may receive updates. Experimental.

## Install

```bash
enclave features add eclipsesource/enclave-extensions --name shared-views
enclave --features +shared-views …
enclave shared-views [container-or-session-name]   # on the host, in the project directory
```

The feature ships a host command, `enclave shared-views`, which runs on your
host outside the sandbox. `enclave features add` reports that before writing
anything.

## How it works

```
 container (untrusted)                         host (trusted)
 ┌──────────────────────────────┐  127.0.0.1:<auto>   ┌───────────────────────────────┐
 │ enclave-views CLI (agent)    │◄────────────────────│ enclave shared-views          │
 │ server on :7861              │  Bearer <key>       │  proxy on 127.0.0.1:<auto>    │
 │  /api/views  /views/<id>/…   │                     │  list page, view shell page,  │
 │  /lib/… (Mermaid, diff2html) │                     │  sandboxed iframe, forced CSP │
 └──────────────────────────────┘                     └──────────────▲────────────────┘
                                                                     │ one-time launch URL
                                                     isolated Chromium (temp profile,
                                                     no network except the proxy)
```

### In the container

`commands.startup` launches `enclave-shared-views-supervisor` as the sandbox
user. It keeps `enclave-shared-views-server` running on container port `7861`
and restarts it with backoff. Every request needs `Authorization: Bearer
<key>`. The server reads or creates the key once at start
(`/tmp/enclave-shared-views/key`, 32 hex characters, mode 0600) and keeps it
in memory, so a restarted server keeps the key a running host command already
holds.

The agent manages views with `enclave-views`:

```bash
enclave-views add --title "Request flow" --file /tmp/flow.html
enclave-views add --id request-flow --title "Request flow" --file /tmp/flow.html   # replace
enclave-views add --title "Cache refactor" --dir /tmp/cache-view
enclave-views ls | rm <id> | status
```

Server and CLI share `lib/shared_views_common.py` (listing, path checks) and
read their limits from `contract.json`, which the host command reads too.

### Ports

The container port is declared with `hostAllocation: auto`, so the engine
picks a free host port per session and binds it to `127.0.0.1`. Concurrent
sessions never contend for a port. `enclave ps --json` reports the binding,
which is how the host command finds it.

The port is meant for the host command only. Enclave prints a declared port's
`openUrl` at session start and in `enclave ps`, so the feature sets it to plain
text instead of a link: `Shared views available at port 41234 (key-protected;
open with: enclave shared-views)`.

### On the host

`enclave shared-views` resolves the session the same way `enclave vnc-viewer`
does: a container name, a session name, or the current project's only
container with this feature. It reads the key through `docker exec` or
`podman exec` as the session user and validates it strictly. It then starts a
proxy on `127.0.0.1` with an OS-assigned port and its own random path key.

The browser gets a one-time launch URL that redirects to the proxy and stops
working after first use or 60 seconds, so the path key never sits in a
process's argv.

The command stays in the foreground until you close the browser window, press
Ctrl-C, or the session ends. It then stops the browser and deletes its
profile. `--no-open` prints the proxy URL instead of starting a browser.

The list page refreshes every 2 seconds, so views the agent adds while it is
open just appear. A view's page reloads when the agent updates the view.

## Why an isolated browser and a proxy

Everything a view contains is written by the agent, but it runs in a browser
on your host, outside the session gateway and its egress allowlist. Opened
directly, a view could send session data to any domain, talk to other services
on `localhost`, or read and plant `localhost` cookies, which browsers do not
separate by port. Security headers from the container would not help, because
the agent controls the server that sends them.

The proxy treats everything from the container as hostile:

- It renders the list and the page around each view itself, from validated
  data, with `textContent` only and a nonce-based CSP.
- Each view runs in `<iframe sandbox="allow-scripts">`: opaque origin, no
  cookies or storage, no top-level navigation, no popups, no forms, no
  downloads. The surrounding page's `frame-src 'self'` stops the frame from
  navigating itself to an external URL.
- Every view and library response gets a CSP the proxy sets itself:
  `sandbox allow-scripts`, everything else `'self'` plus inline, `data:` and
  `blob:`, `connect-src 'self'`, `frame-src`/`child-src 'self'`,
  `object-src 'none'`, `form-action 'none'`.
- All headers from the container are dropped. The proxy sets Content-Type
  from the extension whitelist in `contract.json`, never follows redirects,
  caps bodies at 20 MiB, enforces a hard deadline per request, and refuses
  compressed responses.
- HTML is only served as an iframe and SVG only as an image or iframe
  (`Sec-Fetch-Dest`), so "open frame in new tab" cannot run a view as a
  top-level page.
- The proxy only answers under its random path key, checks the `Host` header
  against DNS rebinding, and accepts only GET and HEAD.
- The host command never executes or reads anything on the host based on
  container data.

CSP and the sandbox do not cover everything a browser does on its own. In a
normal browser profile a view can still leak data through WebRTC (STUN/TURN),
`<link rel=prerender>` (a full GET, even without JavaScript) and DNS/TCP
preconnects. Tests confirmed all three in Chrome and WebRTC also in Firefox.
That is why
`enclave shared-views` starts its own Chrome, Chromium or Edge with:

- a fresh temporary profile (no cookies, logins or extensions of yours)
- `--proxy-server` pointing at a closed local port, with only the shared-views
  proxy exempt, so every other connection fails
- WebRTC limited to proxied connections and network prediction off

With those flags, the same leak tests produced no traffic.

The browser is found via `$SHARED_VIEWS_CHROME`, then `google-chrome`,
`chromium`, `chromium-browser` and `microsoft-edge` on `PATH`, then the macOS
application bundles. If none is found, the command prints a warning and opens
your normal browser via `$BROWSER`, `xdg-open` or `open`, where the leaks above
are possible.

## What views can use

Views are self-contained HTML. Libraries are vendored into the image and
referenced relative to `index.html` as `../../lib/<file>`:

| File | Library |
|------|---------|
| `mermaid.min.js` | Mermaid 12.4.1 (global `mermaid`) |
| `diff2html.min.js`, `diff2html.min.css` | diff2html 3.8.14 (global `Diff2Html`) |

Views cannot use `fetch`/XHR, module scripts, or workers loaded from files:
their origin is `null`, so those requests fail even for the view's own files.
Data goes inline in the page and fonts in as `data:` URIs. The skill spells
this out for the agent, with working Mermaid and diff2html examples.

## Requirements

- Host: `python3` (standard library only), `docker` or `podman`, and
  preferably Chrome, Chromium or Edge. On macOS, `python3` comes with the Xcode
  Command Line Tools or Homebrew.
- Image: `python3` (in the base image). The build fetches the two libraries
  with `npm pack` and checks them against pinned sha512 hashes.

## Persistence

Nothing persists. Views, the key and logs live under
`/tmp/enclave-shared-views/` and go with the container when the session ends.
The browser profile on the host is deleted when the command exits.

## Troubleshooting

- `enclave-views status` inside the session shows whether the server is up.
- Logs: `/tmp/enclave-shared-views/log/supervisor.log` (startup, crashes) and
  `server.log` (requests).
- `enclave shared-views` says no container has shared views: start the session
  with `--features +shared-views`.
- The browser does not start: set `SHARED_VIEWS_CHROME` to the browser binary,
  or use `--no-open`.
- A view stays empty: check the browser console. Usually the cause is an
  external resource, an absolute `/lib/...` path, or `fetch`, all blocked by
  design.

## Residual risks

- Without Chrome, Chromium or Edge the fallback opens your normal browser.
  There a view can leak data via WebRTC, prerender and preconnects, past the
  egress allowlist. The command warns when that happens.
- A managed Chrome policy (for example `ProxyMode`) can override the isolation
  flags.
- A view can send information back to the agent: requests for files under its
  own path reach the in-container server, and anything you type into a view is
  readable by its script. Don't type secrets into views.
- A view can show misleading content, and its copy handler can change what you
  copy from it. Check what you paste into a terminal.
- Opening an external link from a view through the context menu leaves the
  sandbox.
- The agent can replace the in-container server, since it runs as the same
  user. The key-protected port and the plain-text `openUrl` keep you from
  landing on it by accident. Don't open the published port in a browser.
- Inside the container's network namespace the server listens on all
  interfaces, gated only by the bearer key, as with the vnc feature.
- `enclave shared-views` runs on the host with your privileges. It is this
  extension's code, so install it only if you trust where it came from.

## Tests

From the repository root:

```bash
python3 -B -m unittest discover -s features/shared-views/tests
```

Changing the tests changes the feature's build context and thus triggers an
image rebuild. Nothing from `tests/` is installed into the image.
