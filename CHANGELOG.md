# Changelog

## 0.4.1

- Fixed cloning from a plugin-only install. The plugin now ships a lockfile for `playwright-core`, so Claude Code installs it with the plugin and `web-embedding install` installs it for Codex. Before, capture failed unless the npm package was also installed globally.
- When `playwright-core` is missing, tools print the exact command that fixes this copy of the plugin, and `doctor` reports `browser_driver_installed`.
- Corrected the Node.js requirement to 20 or newer. New installs already received a Playwright release that refuses Node.js 18; that error is now shown instead of a missing-package message.
- The generated Next.js check no longer runs npm install scripts or Next.js telemetry, and installs a fixed TypeScript version instead of the latest one.
- Capture uses the plugin's own Playwright even when the current project has a different version.
- Added the plugin icon, policy and support links, and a README section on what the plugin runs, fetches, and stores.

## 0.4.0

- `clone --selector <css>` clones one element instead of the page and compares it with the live element.
- `clone --single-file` writes one HTML file that opens without a server, including SVG icons that `file://` blocks in the folder snapshot. It warns about resources that still load online, such as video and iframes.
- `clone --react vite|next` converts the captured page into an editable React project split into components.
- `clone --breakpoints` now merges the tablet and mobile layout that page scripts compute into the snapshot, so it matches at those widths too, and warns about elements it could not match.
- New `clone-site` command and `clone_site` MCP tool clone several linked pages with working local links. They respect robots.txt, pause between pages, and skip links that look like logout, delete, or add-to-cart.
- Re-running `clone` into the same folder removes the previous result first; a `react` folder is kept because it may hold your edits.
- With a session, token parameters in links are blanked as well.
- `clone` lists the files to use under `deliverables`. The MCP tool accepts the same options (`selector`, `single_file`, `react`).

## 0.3.14

- Made authenticated capture safe to use: with a supplied session, capture no longer clicks or types on the live page, and password, one-time-code, card, hidden, and CSRF fields plus inline scripts are blanked before anything is saved.
- Stopped writing live session cookies into the output directory by default. `--storage-state-output-path` still exports them, now with owner-only permissions.
- A private page is no longer delivered as an iframe of its login page, pages that answer 401/403 without a cookie can be captured with a session, and breakpoints work with a browser profile.
- `clone` now reports when it landed on a login page, and exits with status 1 when a supplied session was rejected or the browser could not run. Results carry `status`, `warnings`, and `session_check`.
- Fixed the crash (`Object of type set is not JSON serializable`) that hid the real error when Node, Playwright, or Chrome was missing. `capabilities` now reports a wrong `WEB_EMBEDDING_CHROME_PATH` and finds Playwright's own Chromium.
- Relative paths passed to the npm command resolve against the current directory instead of the package directory.
- Fixed `srcset` URLs that contain commas.
- Clarified supported and unsupported pages, requirements, and terminal-only use in the README and `llms.txt`.
- Hosted MCP now negotiates the protocol version (2025-06-18, 2025-03-26) instead of always answering 2025-03-26, and rejects unsupported `MCP-Protocol-Version` headers with 400.

## 0.3.13

- Described every tool argument in the local (94) and hosted (18) MCP input schemas, from one shared description table with per-tool overrides, so agents know what to pass (e.g. `breakpoint_profiles` sizes, `output_dir` snapshot location, queue states).
- Added server icons (PNG 1024x1024 and SVG) to `server.json` for the MCP Registry and to `serverInfo` in the local and hosted `initialize` responses.

## 0.3.12

- Fixed site-profile false positives from page prose: framework detection now needs markup/asset markers (Spanish "vuelve" no longer marks python.org as a Vue app shell; "Shopify." or "readymag" in copy no longer selects those platforms).
- Stopped proposing a page as its own `direct-iframe` candidate when its headers block framing, and tightened `generic-embed` so links like `linkpreview.app` are not treated as reusable embeds.
- Refreshed universal benchmark expectations for live-site drift (wikipedia.org portal now longform; framer.com no longer ships canvas/WebGL markers).
- Pointed plugin homepage/privacy/terms URLs at the live hosted domain `webembedding-jongkos-mcp.vercel.app`.

## 0.3.11

- Added a `runtime-snapshot` renderer: a SingleFile-style serialization of the live DOM with authored/CSSOM stylesheets inlined, adoptedStyleSheets, open shadow roots as declarative shadow DOM, canvas pixels, form state, and localized image/font/stylesheet assets. Self-verify tries it first and skips scaffold renderers (and the Next build) when it is ready.
- Replaced the fixed post-load sleep with readiness signals: load event, network quiet, a lazy-load scroll pass, `document.fonts.ready`, and image decode. `wait_seconds` is now an upper bound.
- Scoped script-written pixel geometry (masonry, equal-height, slider widths) to the capture viewport so breakpoint renders fall back to authored layout.
- Captured breakpoint variants in parallel.
- Added a numpy/Pillow fast path for screenshot fingerprints (~80x faster on full-page screenshots, identical results; pure-Python fallback kept) and reported block SSIM / pixel-diff ratio alongside the existing screenshot score.
- Fixed the local MCP stdio transport: it now speaks standard newline-delimited JSON-RPC (Content-Length framing still accepted), negotiates the protocol version, and answers `ping`. Previously standard MCP clients received no response.
- Added MCP `instructions` (local and hosted) and rewrote the main tool descriptions around user intent, so agents know when to pick `clone_reference_url`, `audit_reference_url`, and friends.
- Added `llms.txt`, an agent quick-install and FAQ section in the README, refreshed benchmark numbers, and clearer registry/npm/plugin descriptions and keywords.
- Synced Claude/Codex plugin manifest versions with `package.json`.

## 0.3.10

- Fixed hosted Apps SDK review readiness for direct iframe reuse so public pages without frame blockers report exact/embed reuse instead of forcing rebuild routing.
- Fixed local MCP `classify_clone_mode` dispatch so submitted candidate/source arguments are passed through consistently.
- Moved the hosted Apps SDK endpoint to the `jongkos-projects` Vercel project at `https://webembedding-jongkos-mcp.vercel.app/mcp` and aligned widget metadata, submission package URLs, and smoke coverage.

## 0.3.9

- Added safe preflight `audit` CLI/MCP routing to report reuse readiness, local-capture needs, session requirements, manual-review cases, and blockers before browser capture.
- Added hosted Apps SDK readiness reports and local MCP handoff guidance to the remote intake endpoint.
- Expanded AI auto-selection golden prompts for audit/preflight, hosted intake, local clone/capture, and unsafe authorization cases.

## 0.3.8

- Hardened local MCP URL entrypoints to reject non-HTTP schemes and added tool annotations for safer agent approvals.
- Documented the hosted-vs-local sandboxing boundary and authenticated capture approval model.
- Bumped package, MCP registry, hosted endpoint, and plugin metadata versions for the next release.

## 0.3.7

- Added the primary hosted Apps SDK MCP alias at `https://webembedding-mcp.vercel.app/mcp`.
- Hosted public Apps SDK review pages for the app listing, privacy policy, terms, and icon.
- Aligned Apps SDK submission golden prompts with the hosted endpoint's read-only intake scope.
- Updated MCP Registry remote metadata to advertise the `/mcp` endpoint.

## 0.3.6

- Added a hosted Apps SDK intake MCP endpoint for low-risk source-first URL routing tools.
- Added remote MCP smoke coverage and Apps SDK submission prompts.
- Added MCP Registry remote transport metadata for the hosted endpoint.

## 0.3.5

- Added MCP Registry metadata and npm `mcpName` ownership verification.
- Added a direct `web-embedding mcp` stdio server command for registry and MCP client installs.
- Added repo-local Codex and Claude marketplace manifests.
- Aligned package, plugin, MCP server, and capture schema versions.
- Added AI auto-selection documentation, golden prompts, and local validation.

## 0.3.4

- Added a default opt-in telemetry collector endpoint and coarse execution-context labels.
