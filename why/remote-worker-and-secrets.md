# Why remote worker probes, runs, and rig pages stay bounded

## Remote worker host pinning and redirect blocking

**Decision:** `scripts/remote_worker.py` routes HTTP and MCP probes through
`scripts/http_guard.py`, pins secrets to the host allowlist in `hosts.json`,
masks secret values in outputs, and disables automatic `3xx` redirects via
`_NoRedirectHandler`.

**Why:** Remote worker payloads cross process and runner boundaries. If a probe
carries a credential header or a `{{SECRET_NAME}}` reference, an unpinned URL
or an open `302`/`307` redirect from an upstream endpoint causes Python's default
`urllib.request` handler to forward `Authorization`, `Cookie`, or API key headers
to an untrusted destination. Returning raw responses or exception strings without
masking also leaks credentials into `worker_output.json` and CI logs.

**So:** Keep every named secret's allowed hostnames in `hosts.json`, check
`may_reach` before opening a connection, leave redirects blocked by default
(`redirect: manual` / `allow_redirects: false`), and pass outputs and errors
through `mask_secrets`. Never add a secret to `hosts.json` with a wildcard like
`*` or disable `_NoRedirectHandler` for credentialed probes.

## Read-only `runs/` logs

**Decision:** Files under `runs/` (`runs/<YYYY-MM-DD>.jsonl`) remain read-only
historical records and test fixtures.

**Why:** `rig` renders the status board and morning digest directly from the
night logs on disk. Modifying or rewriting `runs/` alters the audit record of
what ran overnight and breaks deterministic digest verification and tests.

**So:** Read `runs/*.jsonl` in digest and status views, and never write,
truncate, or reformat existing `runs/` files from `rig`, remote workers, or
maintenance scripts.

## Server-rendered JSX on `rig` pages

**Decision:** `rig` pages render server-side HTML with `hono/jsx` and a single
inline stylesheet, with zero client-side JavaScript (ADR 0001).

**Why:** `rig` pages are inspected by humans reading slowly, by visual
screenshots, and by agents calling `fetch` on the raw HTML. Server-only
rendering guarantees that every reader sees the exact same document with no
hydration drift, build step, or live client state to stall.

**So:** Express page state through HTML routes, links, and server responses in
`src/views/` and `src/app.tsx`. Never add client `<script>` bundles or
browser-side state management to `rig` pages.
