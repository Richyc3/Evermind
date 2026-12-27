# Evermind 🧠 — your second memory

**ContextCon: Remember Everything** entry · Theme: **Token Efficiency — Do More With Fewer Tokens**
Submission deadline: **Jan 17, 2027, 11:59 PM PT**

Capture anything messy — note, task, person, decision, link, idea. Three
agents share one memory:

- **Capture agent** structures it (kind, tags, due date) and stores it.
- **Planner agent** answers questions from retrieved memories only, with
  source cards you can audit.
- **Follow-up agent** resurfaces due tasks, open decisions, and people to
  contact in the Today view.

One agent's learning is every agent's advantage: capture a person once,
the Planner can answer "who do I know who…?", and Follow-up reminds you
to reach out.

## The token-efficiency proof

Same question, same prompt template, two ways:

- **Baseline:** stuff *every* memory into the prompt.
- **Evermind:** retrieve only the relevant memories, send just those.

The dashboard computes both prompt strings live from the actual memory
store and counts them with one deterministic token estimator applied to
both sides. Nothing is hard-coded — add memories and the baseline grows;
a test asserts exactly that.

Measured on the shipped seed week (28 memories, 6 benchmark questions):
**7,068 baseline tokens → 940 retrieval tokens = 86.7% fewer tokens**,
with the same grounded, cited answers. Your numbers will differ as the
store changes — that's the point; the dashboard recomputes on every
load. Honest caveats: the counter is a reproducible estimator
(word/punctuation units), not a vendor tokenizer, and answers are
extractive (composed from the memories themselves), so every answer
sentence cites a source by construction rather than by model discipline.

## Run it (free, local, no account)

Requires Python 3.10+. No dependencies, no build step, no network calls.

```bash
git clone <this-repo> evermind   # or unzip the submission
cd evermind
python3 app.py
# open http://localhost:8765
```

First run seeds a fictional demo week (28 invented memories, relative
dates so Today is always alive) into `data/memories.json`. Use **Reset
demo data** in the UI to restore it.

Options via environment:

```bash
PORT=9000 python3 app.py
HOST=0.0.0.0 python3 app.py        # when a host routes traffic to you
EVERMIND_DATA=/path/to/my-memories.json python3 app.py
```

## Tests

```bash
python3 -m unittest discover -s tests -v   # 32 tests
```

Covers capture kind/tag/due inference, persistence, retrieval relevance
(the video editor ranks first), honest "I don't remember" answers, token
counting + dashboard growth with the store, edit/forget propagation to
every agent, Today resurfacing, the Meko adapter (capture mirroring with
persisted Meko ids, edit/forget sync, no-Meko-id local-only behavior,
conversation caching, search parsing, outage fallback, a guarantee that
demo reset never bulk-uploads to Meko), and the Slice 4 env transport
(handshake, auth header, session handling, SSE parsing, missing-key
fallback, error paths, redirect refusal, datapack-id resolution) — all
with fake runners/opener, so tests burn zero Meko quota and need no key.

## Architecture

```
static/            vanilla HTML/CSS/JS UI (no framework, no CDN)
app.py             stdlib HTTP server + JSON API
evermind_core.py   agents + retrieval + token metrics + context-layer adapter
seed_data.py       fictional demo week, relative dates
tests/             unittest suite
Procfile           web: python3 app.py (for hosts that read it)
data/              local memory store + local Meko config (git-ignored)
```

Agents never touch storage directly — they talk to a **context-layer
adapter** (`ContextLayer` protocol in `evermind_core.py`):

- `LocalContextLayer` — JSON file. Free; works offline; the default.
- `MekoContextLayer` — Slices 2–4 (below). The local store stays the
  working cache; captures, edits and forgets mirror to Meko and search
  runs against the datapack.

Retrieval is TF-IDF-style scoring with intent boosts (who→person,
decide→decision, due→task), a relevance cutoff so weak hits don't waste
tokens, and matched-term explanations on every source card.

## Meko wiring (Slices 2–4 — free tier)

Meko is the context layer for the final submission. Evermind is wired
to a free Meko Cloud datapack (Free tier, $0, no card) over two
transports, selected with `EVERMIND_MEKO_TRANSPORT`:

| Transport | Where | How the key is handled |
|---|---|---|
| `helper` (default) | Local development | The Muse `custom.meko` helper client injects the API key from Muse secure storage. Evermind code never sees a key; arguments travel in a temp JSON file. |
| `env` (Slice 4) | Submitted/demo build | Direct Streamable-HTTP MCP client (stdlib only) to `https://mcp.mekodata.ai/mcp`. `MEKO_API_KEY` is read from the process environment at call time only, sent as a Bearer header, never logged/printed/stored. Redirects are disabled on authenticated requests. |

**Datapack id:** nothing is hard-coded (scrubbed in Slice 4), so a
public repo never publishes one.

- `env` transport requires `MEKO_DATAPACK_ID` in the environment.
- `helper` transport accepts `MEKO_DATAPACK_ID`, or a git-ignored
  `data/meko_config.json` containing `{"datapack_id": "..."}`, or the
  datapack id cached in `data/meko_conversation.json` by earlier runs.
- No id configured = a clear setup error and fallback to the local
  layer, never a silent default.

Local run:

```bash
EVERMIND_CONTEXT_LAYER=meko python3 app.py
```

Demo/hosted run (set secrets in the host's secret settings — never in
chat, never in the repo; see `.env.example`):

```bash
EVERMIND_CONTEXT_LAYER=meko \
EVERMIND_MEKO_TRANSPORT=env \
MEKO_API_KEY=<from-host-secret-settings> \
MEKO_DATAPACK_ID=<your-datapack-id> \
HOST=0.0.0.0 python3 app.py
```

Behavior, both transports:

- **Capture → Meko.** Every capture saves to the local cache first
  (a capture is never lost), then mirrors to the datapack with one
  `memory_add` MCP call — kind/tags/due/status/captured-by ride along
  as metadata, so all three agents share the same governed memory.
- **Search → Meko.** `MekoContextLayer.search()` runs one metered
  `memory_search` against the datapack and returns id/text/score/
  metadata hits. Timeline, Today, and the token dashboard read the
  local cache, so opening the app never burns quota.
- **Conversation.** Meko tools require a `conversation_id`; Evermind
  creates one (`agent_id: evermind`) and caches it in
  `data/meko_conversation.json` (git-ignored) for reuse.
- **Fallback.** If Meko is unreachable — or, on the env transport,
  `MEKO_API_KEY` is missing — captures still save locally, a clear
  warning is printed and kept on `layer.last_warning` (and surfaced
  in API/UI), and the demo keeps running. Nothing silently pretends
  to be in Meko.
- **Edit/forget → Meko (Slice 3).** Edits and forgets apply locally
  first (an edit is never lost, a forget never resurrects), then
  mirror via `memory_update` / `memory_delete_by_id` when the record
  carries a Meko id. Records without one (seed/demo data, pre-sync
  captures, outage saves) stay local-only and the warning says so.
  Honest limit: `memory_update` replaces text only, so kind/tags/
  due/status edits remain local metadata; the datapack copy's
  metadata can go stale.

Live verification so far (helper transport, Dec 25, 2026): one marked
verification memory was added and retrieved as the single search hit
(score 0.369, metadata intact); Slice 3 then updated it, confirmed the
new text, deleted it, and confirmed `not_found` — four calls, no new
adds, nothing else touched.

**Honest status of the env transport:** it is fake-tested (scripted
MCP server in the test suite), not yet live-proven. We deliberately do
not hold the raw API key outside secure storage, so the first live
proof happens at deploy time, when the key is set in the host's secret
settings and one real capture mirrors successfully (warning = null).

**Quota caution:** the free limits are *one-time allowances that do
not reset* (1,000 conversation turns, 10,000 memory adds, metered
searches, 100 MB knowledge storage). So: no bulk seed uploads (demo
reset is local-only, enforced by a test), no dashboard polling against
Meko, and live Meko calls are spent on real captures and demo runs.
Project rule: if completing this ever requires money, we build our
own thing instead. Hosting comparison and recommendation:
`../hosting-decision.md` (research only; nothing deployed yet).

## API

| Route | What |
|---|---|
| `GET /api/health` | layer + transport + memory count |
| `GET /api/memories?q=&kind=` | timeline / search |
| `POST /api/memories` | capture `{text, kind?, due_at?}` |
| `PATCH /api/memories/:id` | edit text/kind/tags/due/status |
| `DELETE /api/memories/:id` | forget this, for every agent |
| `POST /api/ask` | `{question}` → answer + sources + token metrics |
| `GET /api/today` | due tasks / open decisions / follow-ups |
| `GET /api/dashboard` | baseline vs retrieval, computed live |
| `GET /api/activity` | shared-memory handoff trail |
| `POST /api/reset` | restore demo seed week |

## Submission checklist

- [x] Working local app: capture / timeline / ask / today / dashboard
- [x] Token-efficiency measurement computed from real store data
- [x] Tests (32 passing; Meko adapter + env transport fake-tested)
- [x] Meko datapack wired through `MekoContextLayer` (Slice 2, free
      tier, live-verified with one add + one search)
- [x] Meko-side edit/forget (`memory_update` / `memory_delete_by_id`
      live-verified, Slice 3; text-only update, metadata edits local)
- [x] Demo-build `MEKO_API_KEY` env path to the MCP endpoint
      (Slice 4, fake-tested; live proof at deploy time)
- [x] Datapack id scrubbed from code/docs; `.env.example` placeholders
      only; `data/`, `.env`, `__pycache__` git-ignored
- [x] Free hosting decision researched (`../hosting-decision.md`)
- [ ] Public GitHub repo with these setup instructions
      (needs owner go-ahead to create/push)
- [ ] Working demo link (deploy needs owner go-ahead + secret entry
      in the host's settings; must stay free, no card)
- [ ] Presentation
- [ ] Demo video under 5 minutes
- [ ] Submit before Jan 17, 2027, 11:59 PM PT (submit early; deadline
      hour had conflicting listings — confirm in Discord)

## Privacy stance

Your memories are yours: searchable, editable, deletable ("forget this"
removes it for every agent locally and, for memories mirrored to Meko,
deletes the datapack copy too — records never mirrored are local-only
and the UI says so), and every answer shows exactly which memories it
used. On the local layer, data never leaves the machine; on the Meko
layer, captures you make are mirrored to your own free datapack —
seed/demo data is never uploaded, and seed people/notes are invented.
