# Blog Writer AI

Turns a topic into a researched, fact-checked, illustrated blog post and saves it as a draft on
a WordPress site. Specialised agents do the work (research, planning, writing, fact and claim
checks, images, scoring); a person approves the outline and the final post. Every factual claim
links to a source the system actually opened, and health and nutrition claims are checked
against FSSAI's advertising and claims rules. The first user is NisargSattva, a multigrain
sattu brand: posts about nutrition, recipes and traditional foods, in English or Hinglish.

Spec: `../Projects/Project 3 — Blog Writer AI.pdf`

## Status

| Step | State |
|---|---|
| Foundation: stack, storage, gateway wiring, the job and its stages, resume after a crash | Done |
| Brand setup: profile from sample posts, approved claims, WordPress login stored encrypted | Done, with placeholder brand material (below) |
| Web tools: search, safe page reading, source tiers, page budget | Done, searching through a local SearXNG until there's a search API key |
| Research brief: the research agent, facts quoted from the pages it read | Next |
| Test set, outline, writer, fact and claim checks, images, scorecard, WordPress, review page, production, README and demo | To do |

## How a post moves

```mermaid
flowchart LR
    R[research] --> O[outline] --> A1{{approve outline}} --> D[draft:<br/>write, check, rewrite<br/>images alongside]
    D --> S[score] --> A2{{approve final}} --> P[publish:<br/>WordPress draft]
```

A post is a job in Postgres. It moves through fixed stages in this order; at the two approvals it
waits for a person (`blogwriter approve`). A worker runs one stage at a time under a lease. Models
decide things only inside a stage (which pages to read, what to write); the order is code.

Inside a stage, work is split into steps (a search, a page read, a draft, a check), and each
finished step is saved. If the worker dies, its lease runs out, another worker takes the post over
and runs the stage again, and the saved steps return their results instead of running again. A
crash costs at most the step it was in.

Every LLM call goes through the LLM gateway (`../llm_gateway`), tagged with its agent, and is
recorded in `model_calls` with its post, stage, step and prompt version.

## Foundation decisions

| Decision | Choice | Why |
|---|---|---|
| Agents or a workflow | A fixed workflow of stages, with an agent (its own prompt, model and tools) inside each | The spec fixes the order: research, outline, approval, write, check, score, approval, publish. Only research needs a model choosing its next move, and it does that inside its stage, within a page budget. A fixed order is easier to test, trace, cost and resume than agents handing work to each other |
| Orchestration framework | None: our own state machine in Postgres (`jobs.py`, `worker.py`) | It does what LangGraph's checkpointer and interrupts would (resume, waiting for a person) in ~300 lines we can test, with the job's state in our own tables, next to the posts. Same choice as Project 2: the steps we measure are steps we can see |
| Unit of resume | The step, not the stage | A crash during the third rewrite shouldn't redo research or the first two drafts: each costs model calls against the ₹60 cap |
| Job queue | Postgres (`FOR UPDATE SKIP LOCKED`) with leases | 2–4 posts a month don't need Redis, Celery or a broker. Workers claiming at once never get the same post |
| A dead worker | Its lease runs out (renewed every third of `LEASE_S`) and another worker takes the post over | No one has to notice the crash |
| A worker that lost its lease | Every write it makes checks its lease token, so it fails | A worker that stalled and came back can't overwrite the new owner's work, or publish twice |
| Failures | Retried with doubling back-off, at most 3 attempts per stage, crashes included; `Permanent` errors fail at once | A stage that kills its worker every time can't loop forever. `blogwriter retry` starts again from the saved steps |
| A stage that hangs | Fails after `STAGE_TIMEOUT_S` | Otherwise it renews its lease forever |
| Model per agent | A setting per role (research, planner, writer, checker, judge): a gateway tier or a model id | The checkers and the judge should be a different model from the writer, or they grade their own model's work (Project 2's judge failed this way). `blogwriter check` warns when they're the same |
| LLM calls | The gateway, through the `openai` SDK (`extra_body={"gateway": ...}`); `feature` = the agent, `user_id` = the brand | Budgets, rate limits, fallbacks, guardrails and per-agent cost without writing them again |
| Trace | `model_calls`: post, stage, step, agent, prompt name and version, model asked for and the one that answered, tokens, time, the gateway's request id, error | The spec asks for prompt version, model, tokens, cost and time per agent step. The gateway can't record the post or step, so we do, and the request id joins the two |
| Monthly cost cap | The gateway's monthly budget on the `blogwriter` app | Already built and enforced there |
| Migrations | Plain SQL files, applied in order by `blogwriter migrate` | No ORM, so no Alembic |

Open: the gateway computes each call's cost but doesn't return it, so `model_calls.cost_usd` is
empty and the per-post cost cap (₹60) can't be enforced yet. The fix is in the gateway: return the
cost in a response header.

All the tiers are the local llama3.2 for now. That's enough to wire things up, but not for the
spec's quality, speed or Hinglish targets, which need a hosted model in the gateway.

## Brand setup

A brand is a folder, `brands/<slug>/`:

| File | Who writes it | What it holds |
|---|---|---|
| `brand.yaml` | The brand | Products, audience, words to use and avoid, the claims it may make and their proof, default categories, tags and call to action, image style |
| `samples/*.md` | The brand | 3 to 10 posts in its voice, each with front matter (title, language, placeholder, source) |
| `voice.yaml` | A model drafts it, a person corrects it | The voice described for the writer and the voice-match judge: summary, tone, how it addresses the reader, sentences, dos and don'ts, signature phrases, Hindi words |

`blogwriter brand setup brands/<slug>` checks the folder, drafts `voice.yaml` if there's none,
measures the samples, and saves it all as a new profile version (none if nothing changed). Each
post keeps the version it was queued with.

| Decision | Choice | Why |
|---|---|---|
| Where the brand lives | Files in git, saved to Postgres as versioned profiles | The brand's facts and voice get edited, reviewed and diffed like code; a post and an eval run can be reproduced with the profile they used |
| What a model does | Drafts the voice description, once. A person corrects it and sets `reviewed: true`; setup then uses the file as it is | A model reads tone well enough to start, not well enough to trust (the llama3.2 draft below). Facts the brand owns (products, claims, words) never go through a model |
| What code measures | Reading grade (Flesch-Kincaid), words per sentence, sentences per paragraph, "you" per 100 words, exclamations | Exact and free, and the scorecard will measure drafts the same way, so a draft can be compared with the brand |
| Phrases the draft gives | Kept only if the samples contain them word for word | A "signature phrase" the brand never wrote would teach the writer a voice that isn't theirs |
| Samples in the draft | An excerpt of each, ~400 words (`VOICE_SAMPLE_WORDS`) | 3-5 whole posts don't fit llama3.2's 4,096-token context; a hosted model can take more |
| Claims | Each has a kind from the FSSAI Advertising and Claims Regulations, 2018, and proof. No proof: pending, and the writer can't use it. Disease-risk claims need FSSAI's approval as proof (reg. 11). Refused outright: claims that a food prevents, treats or cures a disease (reg. 10(1)) and "100%" (FSSAI notice, 2025). Words like "natural" and "traditional" get a Schedule V note | The approved list is what the writer may say and what the claim-checker checks against, so it holds only claims with proof. The rules come from the documents in Project 2's corpus |
| Words to avoid | The brand's list plus a fixed list of machine-sounding words ("delve", "unlock", "elevate", "superfood", ...) | The spec's risk of generic, AI-sounding text |
| Image rules | The brand's colours, mood and people (none, hands only, people), plus the spec's fixed rules: no text, no real faces, no other brands' logos | Every image prompt gets them |
| WordPress login | `blogwriter brand wordpress`; the application password is encrypted with AES-256-GCM, keys from `SECRET_KEYS` (never in the database), each bound to its brand; kept out of the profile | The spec: stored encrypted, never in logs or prompts. A database dump alone gives nothing; a ciphertext copied to another brand's row won't decrypt; keys rotate by putting a new one first. The password is checked to be an application password, and the site to be HTTPS (or local) |

**The NisargSattva folder is a placeholder.** Claude wrote `brand.yaml` and the four samples
(three English, one Hinglish) to wire setup up; they're marked `placeholder: true`, setup warns
about them, and all three claims are pending (no proof). `voice.yaml` is llama3.2's draft, not
reviewed: it took 56 s, and it shows why a person reviews it. Its dos are recipe steps copied
from the samples ("mix sattu with finely chopped onion...") and its don'ts are cooking advice
("use a blender"): a 3B model mixes up what the brand says with how it says it.

## Web tools

The research agent (Topic 4) gets two tools, `search` and `read`, in `tools.py`. `search.py`
asks the search provider; `web.py` opens pages and keeps their main text; `sources.py` decides
how far a site is trusted. To try them without a post:

```bash
uv run blogwriter web search "sattu protein ICMR"     # what the agent sees, with tiers
uv run blogwriter web search "sattu protein ICMR" --all
uv run blogwriter web read https://www.nin.res.in/downloads/DietaryGuidelinesforNINwebsite.pdf
```

| Decision | Choice | Why |
|---|---|---|
| Search provider | SearXNG in Docker now (no key); Brave or Tavily when there's a key (`SEARCH_PROVIDER`), one function each | SearXNG merges Google's and DuckDuckGo's results for free, so research works today, and its order is close to what ranks on Google, which the brief's "what the top articles cover" needs. It breaks when those engines rate-limit it, so production wants a hosted API. Tavily's own page text isn't used: every source must be one this system opened |
| Source tiers | By domain (`sources.py`): 1 government, journals, nutrition institutes (ICMR-NIN, `.res.in`, ICAR, ICRISAT); 2 universities, hospital references (Mayo, Cleveland Clinic); 3 everything else; not a source: social media, video, forums, shops | The spec prefers government, research and institute sources. The agent sees results sorted by tier, then by rank; the brief will show each fact's tier. A domain is a heuristic (a `.gov.in` page can be a press release), so the human spot-check stays |
| Which pages can be read | Only ones a search for this post found | A page can't steer the agent elsewhere (an injected link, an address to leak the prompt to), and every source in a brief is one a search found |
| Private addresses | Refused when the connection is made: a custom network backend resolves the name, refuses any private, loopback, link-local, CGNAT or multicast address, and connects to the address it checked; on every redirect too | The gateway (127.0.0.1:8080), Postgres and SearXNG run on this machine, and a cloud server has a metadata address. Checking the URL first and connecting later leaves a gap (DNS rebinding); checking at connect time doesn't. Only ports 80/443, no logins in URLs, no proxy from the environment |
| Limits | 30 s per page however slowly it arrives; 30 MB counted after decompression; 150 PDF pages; 300,000 characters kept; fewer than 100 words is a failure | The best sources here are big PDFs: ICMR-NIN's Dietary Guidelines (2024) is 24 MB and 148 pages, its food composition tables 12 MB and 585 pages. The byte limit counts decompressed bytes, so a small gzip can't blow up |
| Extraction | trafilatura for HTML (main text, title, site, date), pypdf for PDFs, both off the event loop | trafilatura drops menus, footers and ads. The guidelines PDF takes ~20 s to extract; on the event loop that would stop the worker renewing its lease. Each PDF page's offset is kept, so a citation can link to `#page=N`. pymupdf extracts better, but 2.x brings onnxruntime and numpy (~210 MB) |
| robots.txt | Obeyed; a missing one allows everything, one that can't be read (5xx) keeps us out (RFC 9309). The user agent says what it is | An honest crawler. Some sites refuse it (NDTV answers 403); we don't pass ourselves off as a browser to get past that |
| Page text is data | Hidden elements (`hidden`, `aria-hidden`, `display:none`) dropped; NFKC; invisible characters (zero-width, direction overrides, Unicode tag characters) and chat-template tokens (`<\|eot_id\|>`, `[INST]`) removed; phrases aimed at a model flagged, not removed; in prompts, page text sits between `PAGE START`/`PAGE END` lines carrying a mark that is a hash of the text | Each closes a known trick: instructions in text a reader doesn't see, invisible characters a model reads, tokens that end the page and start a new turn. A page can't forge its own mark (it would have to contain its own hash), and the same text always gets the same mark, so the gateway's cache still matches. ZWJ/ZWNJ stay: Devanagari needs them. None of this makes a model immune (a 3B model follows instructions it's told to ignore), so the real defence is what the agent can do: read-only tools, only URLs a search found, budgets, no secrets in its prompt, code checking each quote against the page (Topic 4), and a person approving |
| Once per post | Each search and page is saved for the post (`searches`, `pages`) and done once; a failed page stays failed | A stage that runs again after a crash fetches nothing new, and the saved text is the evidence the brief quotes and the fact-checker reads |
| Budgets | `MAX_SEARCHES` 8 and `MAX_PAGES` 25 per post, counting saved rows (pages skipped without a request don't count); past one, `BudgetSpent` | The spec: research stops after a fixed number of pages. Counting rows means a crash doesn't reset the budget; reads under way count too, so reads at once can't overshoot it |

**A trial on the real web** (2026-11-25): three searches through SearXNG (0.8-1.2 s each), the
8 results the agent would see from each, 24 pages read at once in 29 s. 20 were read, 1 was skipped
by robots.txt, and 3 failed: an ICMR-NIN page built by JavaScript, NDTV's 403, and a server that
closed the connection mid-page. Only 3 of the 24 were tier 1 (ICMR's site and both ICMR-NIN
guidelines PDFs); plain queries find brand blogs and recipe sites. So the research agent will need
queries aimed at institutes, and the brief has to show tiers.

Open: a source read for one post is downloaded again for the next (the guidelines PDF, 24 MB and
~25 s, for every sattu post). A shared cache of pages by URL would save that; at 2-4 posts a
month it can wait. Text past 300,000 characters is cut, so the later pages of the food
composition tables (585 pages) aren't reached; reading a PDF's relevant pages only is a Topic 4
question.

## Layout

| Path | What it holds |
|---|---|
| `src/blogwriter/` | The package: `config.py` settings and the agents' models, `db.py` connections and migrations, `migrations/` the schema, `jobs.py` the stages, claims, leases, steps and approvals, `worker.py` the worker that runs stages, `pipeline.py` each stage's code (filled in topic by topic), `gateway.py` model calls and their trace, `brand.py` brand folders, claim rules, versioned profiles, the WordPress login, `voice.py` samples, the voice measures and the model's draft of `voice.yaml`, `crypto.py` secrets at rest, `search.py` web search (SearXNG, Brave, Tavily), `web.py` the safe page reader, `sources.py` source tiers, `tools.py` the research agent's search and read for a post, with budgets, `cli.py` the `blogwriter` command |
| `brands/` | One folder per brand: `brand.yaml`, `samples/`, `voice.yaml` (NisargSattva's is a placeholder) |
| `tests/` | The schema, the job state machine, the worker with stand-in stages, brand setup (claims, versions, the voice drafted once, the login), the research tools (once per post, budgets, the lease), against a real Postgres in a throwaway database; model calls and the voice draft against a fake gateway; the page reader and search against a fake web (private addresses against the real client, which refuses them before connecting); the measures; encryption |
| `docker-compose.yml` | Postgres 18 on 127.0.0.1:5435 (the gateway's is on 5433, Project 2's on 5434); SearXNG on 127.0.0.1:8888 |
| `searxng/settings.yml` | SearXNG's settings: the JSON API on, the limiter off, web engines only |

## Quick start

```bash
docker compose up -d        # Postgres and SearXNG
uv sync
cp .env.example .env        # then set GATEWAY_API_KEY, below
uv run blogwriter migrate
uv run pytest
```

The gateway runs from `../llm_gateway` (its README), on 127.0.0.1:8000. Give this project its own
app and key there, and put the key in `.env`:

```bash
.venv/bin/gateway-admin create-app blogwriter      # in ../llm_gateway
.venv/bin/gateway-admin create-key blogwriter --name dev   # prints the key once
```

`uv run blogwriter check` then prints an `ok` line for Postgres, for each model and for search,
and which model each agent gets.

```bash
uv run blogwriter brand setup brands/nisargsattva   # drafts voice.yaml the first time (~1 min)
uv run blogwriter brand show nisargsattva
uv run blogwriter secret-key            # once: put the line it prints in .env
uv run blogwriter brand wordpress nisargsattva --url https://example.com --user editor
uv run blogwriter post new --brand nisargsattva --topic "Sattu for summer: benefits and 5 recipes"
uv run blogwriter post list
uv run blogwriter post show 1
uv run blogwriter worker    # runs the stages that are built; none yet, so the post waits at research
```

With an old Docker Compose plugin and Docker 29, `docker compose` fails with "client version 1.42
is too old"; prefix it with `DOCKER_API_VERSION=1.44`, or update the plugin.
