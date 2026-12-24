# webEmbedding

[![mcp.market](https://mcp.market/badge/jongko54-web-embedding.svg)](https://mcp.market/server/jongko54-web-embedding)

<!-- mcp-name: io.github.jongko54/web-embedding -->

**webEmbedding clones web pages from their URL, for AI coding agents and for the terminal.** It opens the live page in real Chrome, writes a local copy with its styles, fonts, and images, and compares the two with screenshots so you know how close it is.

```bash
claude mcp add web-embedding -- npx -y web-embedding@latest mcp   # Claude Code
codex mcp add web-embedding -- npx -y web-embedding@latest mcp    # Codex CLI
npx web-embedding@latest clone --url https://example.com --output-dir ./clone   # no agent needed
```

Then ask your agent for what you want:

| Ask for | Option | You get |
| --- | --- | --- |
| "Clone this page" | `clone` | `snapshot/index.html` with its CSS, fonts, and images, plus a fidelity report |
| "Make it one file I can send" | `--single-file` | `index.single.html`, opens with a double click; video and iframes stay online |
| "Just the header" | `--selector "header"` | Only that element, checked against the live one |
| "Turn it into React" | `--react vite` or `--react next` | An editable project split into components |
| "It should match on mobile too" | `--breakpoints mobile tablet` | The tablet and mobile layout merged into the same page, with a warning for anything that could not be |
| "Clone the docs section" | `clone-site --max-pages 10` | Several pages with working local links |
| "A page behind my login" | `--storage-state-path` | The page as your session sees it ([details](#clone-a-page-behind-a-login)) |

When the original page allows framing, you also get a ready-to-paste embed of the original. A machine-readable summary for LLMs is in [`llms.txt`](./llms.txt).

![webEmbedding Skill and MCP workflow](./docs/assets/webembedding-skill-mcp-card.png)

GitHub listing, social preview, and launch-copy recommendations are in [`docs/github-listing.md`](./docs/github-listing.md).

## What Works And What Doesn't

It works best on pages that are mostly content: company, brand, marketing, and documentation sites, landing pages, and pages that block iframes. Outside that range:

| | Supported? |
| --- | --- |
| Pages behind a login | Yes, with a browser session you own ([how](#clone-a-page-behind-a-login)). It never logs in for you. |
| Page scripts and app behavior | No. The snapshot keeps the rendered state and CSS (`:hover`, media queries), not the original JavaScript. |
| Server behavior (search, payments, booking, live data) | No. It isn't visible from a browser, so no page cloner can copy it. |
| Captcha and bot-protection bypass | No, by design. |
| Maps, games, canvas/WebGL | A static frame only. |
| Native-app-only screens | No. |

## Measured Checkpoints

Each page is cloned, rendered again, and compared with the live page at 1440, 768, and 390 px (`scripts/check_clone_quality_bench.py`, 0.4.0, 2026-12-23, one run each on a laptop):

| Page | Pixels that differ (desktop / tablet / mobile) | Overall score | Time |
| --- | --- | --- | --- |
| `developer.mozilla.org/en-US/` | 0% / 0% / 0% | 99 | 34 s |
| `lit.dev` (web components) | 0% / 0% / 0% | 99 | 38 s |
| `www.mozilla.org` | 0.07% / 0.04% / 0.08% | 95 | 44 s |
| `www.python.org` (script-driven layout) | 0.7% / 0.8% / 0.7% | 93 | 34 s |

"Pixels that differ" is measured on screenshots scaled to 360 px wide. The overall score also weighs DOM, computed styles, and interactions, so it can be below 100 when the page looks identical. Live pages change, so your numbers will vary.

CI checks older, looser thresholds, listed in `docs/benchmark-evidence.json`.
Production readiness gates are tracked in `docs/production-pipeline-gates.json`.

## Core Features

- Source-first routing:
  - direct iframe or embed reuse when it is safe and frameable
  - original preview, export, remix, or source routes when available
  - bounded rebuild only when exact reuse is unavailable
- Live browser capture:
  - DOM snapshot
  - runtime HTML
  - full-page screenshot
  - computed style summaries
  - CSS analysis
  - asset inventory
  - HAR-like network metadata
  - interaction states and replay traces
  - storage state export for session-aware flows
- Blocked-site rebuild:
  - handles `X-Frame-Options` and CSP-blocked pages by rebuilding from captured evidence
  - generates reusable frontend reconstruction artifacts from captured page structure
  - preserves custom tags, shadow-root host structure, and semantic document structure where captured
- Evidence limitation reporting:
  - separates directly captured artifacts from inferred or missing evidence in reproduction results and prompts
  - marks app-gated, auth-gated, and native-app-led surfaces as bounded evidence, with recommendations for user screenshots or authenticated session capture
- Operational failure classification:
  - reports typed pipeline action codes such as `network-replay-limited`, `auth-session-missing`, `public-app-gate`, and `canvas-visual-fallback`
  - exposes HAR/network `replay_readiness` before treating captured network evidence as replay-grade
- Production pipeline helpers:
  - filesystem-backed async clone job queue with durable JSON records, worker locks, retry scheduling, cancellation, and manifest annotation
  - deterministic HAR replay engine for standard HAR, near-HAR, and captured `network/manifest.json` artifacts
  - authenticated dashboard live corpus runner that accepts user-provided `storage_state_path` or `user_data_dir` outside the repo
- Self-verification:
  - screenshot similarity
  - DOM snapshot similarity
  - computed-style similarity
  - hover/focus/click interaction state parity
  - interaction trace parity
  - desktop/mobile/tablet breakpoint reports
- Responsive benchmark support:
  - primary desktop viewport: `1440x1200`
  - tablet profile: `768x1024`
  - mobile profile: `390x844`
- Repair loop:
  - bounded self-repair can run when the first scaffold misses the readiness threshold

## Install

### Requirements

- Node.js 20 or newer
- Python 3.9 or newer (standard library only)
- Chrome or Chromium, for browser capture; the package uses `playwright-core` and does not download one

An MCP host is optional: every tool also runs from the terminal. Check your setup with `npx web-embedding@latest capabilities`. To try URL inspection with nothing installed, connect an MCP client to the [hosted endpoint](#hosted-apps-sdk-intake-endpoint).

Installing this project adds the `source-first-clone` plugin bundle, the `exact-clone-intake` skill, and the MCP server that exposes the URL inspection, capture, rebuild, and verification tools.

### Install From npm

```bash
npm install -g web-embedding
web-embedding install
web-embedding doctor
```

Clone a public URL after installing:

```bash
web-embedding clone \
  --url https://developer.mozilla.org/en-US/ \
  --output-dir ./.tmp/mdn-clone \
  --wait-seconds 2 \
  --timeout-seconds 35 \
  --breakpoints mobile tablet
```

If you already have an older local plugin installed, overwrite it with:

```bash
web-embedding install --force
web-embedding doctor
```

You can also run the installer without a global install:

```bash
npx web-embedding install
```

### Recipes

```bash
# One HTML file, with tablet and mobile layout merged in
npx web-embedding@latest clone --url https://lit.dev/ --output-dir ./lit \
  --breakpoints mobile tablet --single-file

# Only the site footer, as a React project
npx web-embedding@latest clone --url https://www.python.org --output-dir ./footer \
  --selector "footer.main-footer" --react vite

# Up to 10 linked documentation pages
npx web-embedding@latest clone-site --url https://lit.dev/docs/ --output-dir ./lit-docs \
  --max-pages 10 --include "/docs/*"
```

- **Snapshot:** serve the folder over HTTP (`python3 -m http.server -d ./lit/snapshot`); browsers block some SVG icons on `file://`. The single file has no such limit. It lists any resource that still loads from the internet.
- **`--selector`:** takes any CSS selector and uses the first match, with a warning when several elements match. Elements inside a web component's shadow root can't be selected.
- **`--react`:** a mechanical conversion of the rendered page into JSX components, one stylesheet, and local assets. It looks the same and is yours to edit, but menus, sliders, and other scripted behavior are not recreated. Run `npm install && npm run dev` in the `react` folder. An existing `react` folder is never overwritten.
- **`clone-site`:** follows same-origin links only, respects robots.txt, waits between pages, skips links that look like logout, delete, or add-to-cart, and stops at 50 pages.

### Clone A Page Behind A Login

Pass a session you already own, either a Playwright storage-state file or a browser profile directory made for this purpose (not both):

```bash
npx playwright open --channel=chrome --save-storage=session.json https://app.example.com   # log in, then close the window
npx web-embedding@latest clone \
  --url https://app.example.com/dashboard \
  --output-dir ./dashboard-clone \
  --storage-state-path ./session.json
```

- Capture is passive with a session: it scrolls and hovers but never clicks or types, so it does not change your account.
- Password fields, one-time codes, card fields, hidden inputs, CSRF tokens, token parameters in links, and inline scripts are blanked before anything is saved. Session cookies are written only if you pass `--storage-state-output-path`.
- The output still contains whatever the page showed you. Treat it as private data.
- If the site sends you to a login page instead, the command says so, and fails when a session was supplied.

### Use As An MCP Server

For MCP clients that can launch npm stdio servers:

```json
{
  "mcpServers": {
    "source-first-clone": {
      "command": "npx",
      "args": ["-y", "web-embedding@latest", "mcp"]
    }
  }
}
```

For local smoke testing:

```bash
npx web-embedding@latest mcp
```

The MCP Registry identity is `io.github.jongko54/web-embedding`; `server.json` and `package.json#mcpName` are kept in sync for registry ownership verification.

### Hosted Apps SDK Intake Endpoint

The public remote MCP intake endpoint for Apps SDK Developer Mode is:

```text
https://webembedding-jongkos-mcp.vercel.app/mcp
```

It exposes low-risk source-first routing tools such as URL inspection, embed candidate discovery, clone-mode classification, and embed snippet generation. Full browser capture, HAR replay, queues, bounded rebuilds, and one-pass clone execution remain local-first through the stdio MCP package.

Apps SDK review pages are hosted alongside the endpoint:
`https://webembedding-jongkos-mcp.vercel.app/privacy.html`,
`https://webembedding-jongkos-mcp.vercel.app/terms.html`, and
`https://webembedding-jongkos-mcp.vercel.app/submission.html`.

### Sandboxing And Approvals

webEmbedding has two different execution boundaries:

- Hosted Apps SDK intake: read-only URL routing and classification only. It accepts absolute `http` and `https` URLs, does not run Playwright, does not read local files, does not use browser profiles or storage state, and does not persist capture artifacts.
- Local stdio MCP and CLI: full capture, HAR replay, queues, rebuild scaffolds, and self-verify run on the user's machine under the user's local agent and filesystem permissions. Output is written only to caller-provided paths such as `output_dir` or `queue_root`.
- Authenticated capture: session-aware runs require the caller to intentionally provide a `storage_state_path` or `user_data_dir`. webEmbedding does not collect credentials, perform login bypasses, or treat a public login shell as private app evidence.
- Access-controlled surfaces: paywalls, captcha flows, private dashboards, payment/checkout/account/admin flows, and native-app-led screens should be blocked, marked `needs_session`, or sent to manual review unless the user has explicit authorization and supplies the needed evidence.

Local URL entrypoints reject non-HTTP schemes such as `file://` so an agent cannot use clone/capture tools as a local file reader. Telemetry is disabled by default and, when enabled, excludes target URLs, local paths, captured HTML, screenshots, storage state, environment variables, API keys, and command output.

### Agent Marketplaces

This repository includes marketplace metadata for the two local agent surfaces:

- Codex: `.agents/plugins/marketplace.json` points to `./bundle/source-first-clone`.
- Claude Code: `.claude-plugin/marketplace.json` points to the same bundle and the bundle includes `.claude-plugin/plugin.json`.

Claude Code users can add the marketplace from GitHub with:

```text
/plugin marketplace add jongko54/webEmbedding
/plugin install source-first-clone@webembedding
```

Claude Code installs the plugin's one npm dependency, `playwright-core`, from the plugin's lockfile, so `npm` must be on your `PATH`. `web-embedding install` does the same for Codex, but `codex plugin add` straight from GitHub does not. If a clone reports that `playwright-core` is not installed, run the `npm ci` command it prints.

### What The Plugin Runs, Fetches, And Stores

- **Runs locally:** a Python MCP server, Node.js, and your installed Chrome or Chromium. Clones are previewed on a temporary `127.0.0.1` server.
- **Fetches from the web:** the URLs you name, the files those pages load, and, for `clone_site`, `robots.txt` and linked pages on the same site.
- **Fetches from npm:** `playwright-core` when the plugin is installed. When the offline snapshot is missing or fails verification, the clone is also checked in a generated Next.js project, which installs `next`, `react`, `react-dom`, `typescript`, React and Node type packages, and their dependencies into the output folder. Install scripts and Next.js telemetry are turned off.
- **Reads only if you pass it:** a browser profile or a Playwright storage state file. Password fields and fields marked as one-time codes or card details are always blanked before a page is saved. With a session you supply, hidden fields, inline scripts, and common token parameters in links are blanked too. Review the output before sharing it.
- **Stores:** results in the output folder you choose, and nothing on a remote server.
- **Sends:** the plugin sends no telemetry. The separate npm command has [opt-in telemetry](#opt-in-telemetry), off by default.

Clone only pages you own or may copy. The tool does not bypass logins, paywalls, or CAPTCHAs. See the [privacy notes](docs/privacy.md).

AI auto-selection expectations and golden prompts live in `docs/ai-distribution.md` and `evals/ai-selection/webembedding-golden-prompts.json`.

### Install From Release

```bash
curl -fsSL https://github.com/jongko54/webEmbedding/releases/latest/download/install.sh | bash
```

### Install From This Checkout

```bash
git clone https://github.com/jongko54/webEmbedding.git
cd webEmbedding
npm install
node ./bin/web-embedding.mjs install
node ./bin/web-embedding.mjs doctor
```

### Install Into A Temporary Home

Useful for testing without touching your real agent home:

```bash
python3 python/web_embedding/installer.py install --target-home ./.tmp/home
python3 python/web_embedding/installer.py doctor --target-home ./.tmp/home
python3 python/web_embedding/installer.py uninstall --target-home ./.tmp/home
```

## Opt-in Telemetry

Telemetry is disabled by default. On an interactive first install, `web-embedding install` asks once and defaults to `No`. Non-interactive installs such as CI and `curl | bash` do not prompt. If you opt in, `web-embedding` sends a small anonymous command-completion event to a JSON POST endpoint you control. It does not send target URLs, local paths, captured HTML, screenshots, storage state, environment variables, API keys, or command output.

Enable it during install:

```bash
web-embedding install --telemetry --telemetry-endpoint https://your-collector.example/events
```

Or manage it later:

```bash
web-embedding telemetry enable --endpoint https://your-collector.example/events
web-embedding telemetry status
web-embedding telemetry disable
web-embedding telemetry reset-id
```

Each event contains an anonymous install id, package version, command name, success/failure status, OS/runtime basics, and coarse option flags such as `breakpoint_count` or `install_source`.

Environment controls:

```bash
WEB_EMBEDDING_TELEMETRY=1
WEB_EMBEDDING_NO_TELEMETRY=1
WEB_EMBEDDING_TELEMETRY_PROMPT=0
WEB_EMBEDDING_TELEMETRY_ENDPOINT=https://your-collector.example/events
WEB_EMBEDDING_TELEMETRY_LOG=./telemetry.jsonl
```

Run a local/self-hosted JSONL collector:

```bash
npm run telemetry:collector -- --host 127.0.0.1 --port 8765 --out ./telemetry.jsonl
WEB_EMBEDDING_TELEMETRY=1 \
WEB_EMBEDDING_TELEMETRY_ENDPOINT=http://127.0.0.1:8765/events \
web-embedding doctor
```

Summarize collected usage:

```bash
npm run telemetry:summarize -- ./telemetry.jsonl
```

The summary includes install and clone executions, total command executions, unique anonymous install IDs, command counts, and version counts. See [docs/telemetry.md](docs/telemetry.md) for collector and analyzer details.

## Quick Start

Inspect a URL and get route hints:

```bash
node ./bin/web-embedding.mjs inspect \
  --url https://developer.mozilla.org/en-US/
```

Run a safe preflight audit before capture or clone:

```bash
node ./bin/web-embedding.mjs audit \
  --url https://developer.mozilla.org/en-US/
```

The audit reports whether the reference is ready for exact/embed reuse, needs local capture, needs an authenticated session, requires manual review, or should be blocked before any browser capture or filesystem output runs.

Run the full clone workflow:

```bash
node ./bin/web-embedding.mjs clone \
  --url https://developer.mozilla.org/en-US/ \
  --output-dir ./.tmp/mdn-clone \
  --wait-seconds 2 \
  --timeout-seconds 35 \
  --breakpoints mobile tablet
```

Run a lightweight quality benchmark:

```bash
python3 scripts/check_clone_quality_bench.py \
  https://developer.mozilla.org/en-US/ \
  --output-root ./.tmp/clone-quality-bench \
  --wait-seconds 1 \
  --timeout-seconds 35 \
  --breakpoints mobile tablet
```

The benchmark prints compact rows for root, visual, and breakpoint scores. The full artifacts are written under the output directory.

## CLI Commands

```bash
node ./bin/web-embedding.mjs capabilities
node ./bin/web-embedding.mjs install
node ./bin/web-embedding.mjs doctor
node ./bin/web-embedding.mjs uninstall
node ./bin/web-embedding.mjs paths
node ./bin/web-embedding.mjs telemetry status
```

```bash
node ./bin/web-embedding.mjs inspect --url https://www.mozilla.org/
```

```bash
node ./bin/web-embedding.mjs audit --url https://www.mozilla.org/
```

```bash
node ./bin/web-embedding.mjs capture \
  --url https://www.mozilla.org/ \
  --output-dir ./.tmp/capture-mozilla \
  --breakpoints mobile tablet
```

```bash
node ./bin/web-embedding.mjs reproduce \
  --url https://www.mozilla.org/ \
  --output-dir ./.tmp/reproduce-mozilla \
  --breakpoints mobile tablet
```

```bash
node ./bin/web-embedding.mjs clone \
  --url https://www.mozilla.org/ \
  --output-dir ./.tmp/clone-mozilla \
  --breakpoints mobile tablet
```

```bash
node ./bin/web-embedding.mjs clone-site \
  --url https://lit.dev/ \
  --output-dir ./.tmp/site-lit \
  --max-pages 4
```

```bash
node ./bin/web-embedding.mjs verify \
  --reference-bundle ./.tmp/reference/capture.json \
  --candidate-bundle ./.tmp/candidate/capture.json
```

## Output Artifacts

The printed JSON lists what to use under `deliverables`. The rest is evidence:

- `snapshot/index.html`, `snapshot/assets/`: the clone
- `index.single.html`: with `--single-file`
- `react/`: with `--react`
- `section-reference.png`, `section-clone.png`: the live element and its clone, with `--selector`
- `capture.json`
- `pipeline-run-manifest.json`
- `dom/snapshot.json`
- `dom/runtime.html`
- `styles/computed-summary.json`
- `styles/css-analysis.json`
- `network/manifest.json`
- `network/har.json`
- `network/har-like.json`
- `network/replay-report.json`
- `assets/inventory.json`
- `interactions/states.json`
- `interactions/trace.json`
- `screenshots/runtime.png`
- `session` cookies are never written here; use `--storage-state-output-path` to export them
- `reproduction/plan.json`
- `reproduction/evidence-limitations.json`
- `reproduction/rebuild-prompt.txt`
- `reproduction/rebuild/starter.html`
- `reproduction/rebuild/starter.css`
- `reproduction/rebuild/starter.tsx`
- `reproduction/rebuild/next-app/`
- `reproduction/self-verify/summary.json`
- `reproduction/self-verify/renderers/*/verification.json`
- `reproduction/self-verify/renderers/*/visual-qa.json`
- `reproduction/self-verify/renderers/*/breakpoints/*-verification.json`

## Quality Benchmark

Run the default small benchmark:

```bash
npm run check:clone-bench:local
```

Run the universal route regression corpus and expectations gate:

```bash
npm run check:benchmark-routes:local
```

Run a lightweight clone score gate:

```bash
npm run check:clone-score-gate:local
```

Validate the committed benchmark evidence manifest:

```bash
npm run check:benchmark-evidence:local
```

Validate production pipeline gates:

```bash
npm run check:production-readiness:local
```

Run the operational smokes individually:

```bash
npm run check:job-queue:local
npm run check:har-replay:local
npm run check:authenticated-corpus:local
```

Classify failure/action codes from a route report:

```bash
npm run classify:pipeline-failures -- --report ./.tmp/universal-route-benchmark/universal-route-report.json
```

Find low-scoring persisted benchmark artifacts:

```bash
npm run summarize:benchmark-scores -- --root ./.tmp --min-score 60 --max-score 70
```

Run specific URLs:

```bash
python3 scripts/check_clone_quality_bench.py \
  https://www.example.com \
  https://www.mozilla.org/ \
  --no-breakpoints
```

Run a responsive benchmark:

```bash
python3 scripts/check_clone_quality_bench.py \
  https://developer.mozilla.org/en-US/ \
  --breakpoints mobile tablet
```

## Development Checks

```bash
python3 -m py_compile \
  bundle/source-first-clone/mcp/source_first_clone/*.py \
  scripts/check_integration_smoke.py \
  scripts/check_clone_quality_bench.py
```

```bash
npm run check:integration:local
```

```bash
git diff --check
```

## Repo Layout

- `bundle/source-first-clone`
  Installed plugin bundle, MCP server, and exact-clone intake skill.
- `bundle/source-first-clone/mcp/source_first_clone`
  Capture, planning, rebuild, repair, and verification engine.
- `bin/web-embedding.mjs`
  Node CLI wrapper.
- `python/web_embedding/installer.py`
  Shared installer and command dispatcher.
- `scripts/check_clone_quality_bench.py`
  URL clone quality benchmark helper.
- `scripts/benchmark_routes.py`
  Universal route/capture-depth regression benchmark helper.
- `scripts/check_benchmark_report.py`
  Benchmark expectation validator for exact, minimum, and contains-style checks.
- `scripts/check_benchmark_evidence.py`
  Benchmark evidence manifest validator.
- `scripts/check_job_queue_smoke.py`
  Filesystem async clone job queue smoke test.
- `scripts/check_har_replay_smoke.py`
  Deterministic HAR replay engine smoke test.
- `scripts/benchmark_authenticated_corpus.py`
  User-provided authenticated dashboard corpus runner.
- `scripts/summarize_benchmark_scores.py`
  Utility for finding low or high scoring persisted benchmark artifacts under an output root.
- `scripts/classify_pipeline_failures.py`
  Operational failure/action taxonomy summarizer for reports and capture artifacts.
- `scripts/check_production_readiness.py`
  Production readiness gate validator for corpus, failure taxonomy, CI wiring, and policy docs.
- `scripts/check_integration_smoke.py`
  Release, install, and URL-only clone smoke test.
- `scripts/release_bundle.py`
  Release artifact builder.
- `docs/`
  Architecture notes and universal benchmark documentation.

## Positioning

The strongest claim for this project is:

> A source-first website cloning engine that combines Playwright capture, HAR replay, MCP tools, and self-verification to rebuild iframe-blocked public pages with reproducible visual, DOM, style, interaction, and responsive scores.

Avoid treating the output as a legal or ownership bypass. The engine can reconstruct public page structure, but permission, licensing, and acceptable use still matter.

## FAQ

**How can an AI coding agent clone a website from a URL?**
Install the MCP server (`npx -y web-embedding@latest mcp`) and ask the agent to clone the URL. The agent calls `clone_reference_url`, which inspects the page, captures it in a real Chromium, picks reuse or rebuild, and returns the clone entrypoint with fidelity scores.

**What does the clone look like on disk?**
For pages that block iframes, `snapshot/index.html` plus `snapshot/assets/` is a self-contained copy of the rendered page: stylesheets inlined from source (including CSS-in-JS and `adoptedStyleSheets`), open shadow roots as declarative shadow DOM, canvas pixels, form state, and localized images, fonts, and SVG sprites. Serve it over HTTP (`python3 -m http.server`); `file://` blocks external SVG `<use>` references.

**How is this different from SingleFile, screenshot-to-code, or open-lovable?**
SingleFile saves a page from a browser extension or CLI; webEmbedding uses the same class of DOM serialization but runs as an MCP tool, decides between embed reuse, snapshot, and rebuild, and verifies the result at three breakpoints. Screenshot-to-code and open-lovable generate new code from an image or scrape with an LLM; webEmbedding starts from the live DOM and CSS, so text, fonts, and layout come from the source instead of being re-imagined.

**What can't it clone?**
Server behavior (payments, search, real-time data), the page's own JavaScript, captcha- or bot-protected pages, closed shadow roots, and canvas/WebGL apps beyond a static frame. You also need the right to reproduce the page.

**Can it clone a page behind a login?**
Yes, if you supply your own session with `--storage-state-path` or `--user-data-dir`. It does not log in, bypass authentication, or keep your cookies. See [Clone A Page Behind A Login](#clone-a-page-behind-a-login).

**Do I need an MCP client or an AI agent?**
No. `npx web-embedding@latest clone --url https://example.com --output-dir ./clone` does the same from a terminal. You need Node.js 20+, Python 3.9+, and Chrome or Chromium.

## License

MIT
