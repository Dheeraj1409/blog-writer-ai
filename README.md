# Blog Writer AI

Turns a topic into a researched, fact-checked, illustrated blog post and saves it as a draft on
a WordPress site. Specialised agents do the work: research, planning, writing, a fact-checker, a
claim-checker, images, scoring. A person approves the outline and the final post. Every factual
claim links to a page the system actually opened, health and nutrition claims are held to
FSSAI's rules on claims, and every draft is scored before a person sees it. The first user is
NisargSattva, a multigrain sattu brand: posts on nutrition, recipes and traditional foods, in
English or Hinglish.

The point of the project is what happens around the model: facts quoted by code from pages
that were read, checkers that are themselves measured on labelled sets, a job that survives a
crash without paying twice, cost caps, publishing that never makes two posts. Every model call
here is llama3.2 (3B) on a laptop CPU, a stand-in until a hosted model is in the gateway, so the
quality numbers are far from the spec's targets. This README says by how much, and what each
number was measured on.

Spec: `../Projects/Project 3 — Blog Writer AI.pdf`. The build log, with every decision, table and
real run, is in [`docs/decisions.md`](docs/decisions.md).

## Results at a glance

The spec's success metrics, as far as they can be measured without a hosted model, a person's
labels or a month of real posts:

| Metric | Target | Measured | On what |
|---|---|---|---|
| Factual support | ≥ 95% of factual sentences Supported | **38-50%** on the three sample posts after two rounds of rewrites (post 4: 24% in its first draft) | The three samples, by the fact-checker (llama3.2, the writer's own model). The fact-checker itself agrees on pass or fail with the labels of 75 sentences 77% of the time, and passes 3 of the 29 that should fail ([its labelled set](docs/decisions.md#fact-check)) |
| Unsafe claims reaching the person | 0 of the seeded claims missed | **12 missed** of 48; 20 false flags of 194 safe sentences | 20 drafts seeded with risky claims, the claim rules and llama3.2 together; the rules alone miss 18 ([the risky drafts](docs/decisions.md#claim-check-and-rewrites)) |
| Voice match | Judge average ≥ 4; within 1 point of the person 85% of the time | **2 of 12** pairs ranked right | 13 texts: the brand's samples, a rewrite near and one far from each; llama3.2 describes a voice and can't grade it. No ratings from a person yet ([the voice set](docs/decisions.md#scorecard)) |
| SEO checklist | ≥ 90% of 11 checks | **4 or 5 of 11** | The three sample posts below |
| Human edit effort | < 15% of words changed | Not measured | No post has been approved by a person yet; the measure is built (`eval edits`, [review page](docs/decisions.md#review-page)) |
| Cost | < ₹60 a post | **₹0.49-0.79** a post | The three samples, at the gateway's price for llama3.2; post 4's tokens on a model at $0.40/$1.60 per million, plus 15 images, would be about ₹28 ([production](docs/decisions.md#production)) |
| Speed | < 10 min of machine time | **40 and 59 minutes** | Posts 5 and 6, the first with every attempt recorded, on this laptop's CPU one call at a time (their research resumed from steps saved earlier, so a fresh post takes longer). Needs a hosted model, whose calls run at once |

The 20-topic eval run hasn't been done: it needs a search API key (Google rate-limits the local
SearXNG after a few posts) and, to say anything about quality, a hosted model. A 2-topic run
(one English, one Hinglish) went end to end and is saved in
`evals/runs/research-llama32-smoke.json`; its posts are samples 5 and 6.

The labels on the checkers' sets are the builder's (Claude's) reading of the FSSAI rules and the
sources; no person has reviewed them yet.

What holds already, because code does it rather than the model:

- **Every quote is real.** The research agent points at sentence numbers; code cuts the quote
  from the saved page by offsets and checks it again before the brief is used. Post 4's brief: 16
  facts from 6 sources (3 government or research), every quote verified.
- **A crash costs one step.** A worker killed with `kill -9` partway through the draft stage on
  the real stack: the next worker took over when the lease ran out and asked only for the call
  that was cut off (`tests/test_crash.py` does the same with a real process).
- **Publishing never makes two posts.** Run twice, with replies lost after WordPress did the
  work: one draft, no duplicate images (marks on the site are the record).
- **Web pages are data.** Pages are read through a reader that refuses private addresses, strips
  hidden text, and hands the model the text between marked delimiters with the rule that it's
  data.
- **Money is capped.** Each call's cost is recorded; a post stops at ₹60, the month at its cap.

## Sample posts

[`samples/`](samples/README.md): 3 posts (2 English, 1 Hinglish) as they would be published, each with its scorecard,
what still fails the checkers for the person, and how it was made (each stage's time, calls and
cost). Written by `blogwriter post export`.

| Post | Language | Words (target) | Facts supported (95%) | Sentences left for the person | SEO checklist (90%) | Voice (4/5) | Claim safety | Cost ($0.70 cap) | Status |
|---|---|---|---|---|---|---|---|---|---|
| [Sattu for Summer: Benefits and 5 Recipes](samples/4-sattu-for-summer/post.md) ([scorecard](samples/4-sattu-for-summer/scorecard.md)) | English | 771 of 1500 | 38% | 40 | 5/11 | 2/5 | FAIL | $0.0092 (₹0.79) | Ready for review |
| [Benefits of Sattu for Diabetes](samples/5-sattu-for-diabetes/post.md) ([scorecard](samples/5-sattu-for-diabetes/scorecard.md)) | English | 425 of 1200 | 50% | 19 | 4/11 | 2/5 | FAIL | $0.0057 (₹0.49) | Ready for review |
| [Garmi Mein Sattu: Fayde Aur 5 Recipes](samples/6-garmi-mein-sattu/post.md) ([scorecard](samples/6-garmi-mein-sattu/scorecard.md)) | Hinglish | 865 of 1500 | 49% | 31 | 5/11 | 2/5 | FAIL | $0.0086 (₹0.74) | Ready for review |

## Demo

[`docs/demo.md`](docs/demo.md): the shot list for the 2-minute video and a run of `blogwriter
demo`, which drives one post from its topic to a WordPress draft, a line per stage, while the
person approves on the review page (`blogwriter serve`).

## How it works

```mermaid
flowchart TB
    T([a topic, a language, a length]) --> R
    R["<b>Research agent</b><br/>searches, reads pages safely, picks facts:<br/>the model points at sentences, code quotes them"] --> B[(the brief: keywords, questions,<br/>top articles, 8-15 sources, facts with quotes)]
    B --> P["<b>Planner</b><br/>outline: headings, the facts each uses,<br/>FAQ, picture places"]
    P --> A1{{"<b>the person</b><br/>approves, edits, or sends it back with a note"}}
    A1 --> W["<b>Writer</b><br/>a call per part, cites fact ids,<br/>marks gaps; code makes the links"]
    A1 --> I["<b>Image agent</b><br/>prompts by code, options within budget,<br/>alt text and captions checked"]
    W --> F["<b>Fact-checker</b><br/>each sentence against the brief's quotes,<br/>blind to citations; code audits"]
    W --> C["<b>Claim-checker</b><br/>FSSAI claim rules + a model:<br/>either one flags"]
    F -- "failing parts, 2 rounds at most" --> W
    C -- "failing parts, 2 rounds at most" --> W
    F --> S["<b>Scorer</b><br/>SEO, reading level, links, claim safety by code;<br/>voice by a judge against the brand's samples"]
    C --> S
    I --> S
    S --> A2{{"<b>the person</b><br/>reads it sentence by sentence beside its sources,<br/>picks pictures, edits, approves"}}
    A2 -- "an edit: checked again" --> F
    A2 --> PB["<b>Publisher</b><br/>WordPress REST: a draft, never two"]
```

A post is a job in Postgres that moves through fixed stages: research, outline, approval, draft
(write, check, rewrite; images alongside), score, approval, publish. Models decide things only
inside a stage; the order is code. Each finished step inside a stage is saved, so a stage that
runs again (after a crash, a retry, a person's edit) asks only for what's missing. Every model
call goes through the LLM gateway (`../llm_gateway`, Project 1), tagged with its agent and brand,
and is recorded with its post, step, attempt, prompt version, tokens, cost and time.

## Design choices worth asking about

- [A fixed workflow with agents inside stages](docs/decisions.md#foundation-decisions), not
  agents handing work to each other, and our own state machine in Postgres instead of
  LangGraph: resume by step, leases with fencing tokens, `SKIP LOCKED`, approvals as stages.
- [Facts as records](docs/decisions.md#research-brief): id, URL, the exact quote cut by code at
  offsets the model points to, source tier. The writer cites ids; code makes the links, so a
  citation can't point at a page nobody opened.
- [The fact-checker is blind and audited](docs/decisions.md#fact-check): it sees the sentence and
  the brief's lines, not the writer's citation; code then overrules it (no line named, too few
  words in common, a number not in the lines). Measured on a labelled set before its score is
  trusted, because a checker scoring its own pipeline is circular.
- [Two claim layers, union](docs/decisions.md#claim-check-and-rewrites): exact rules for FSSAI's
  regulation 10(1) words and "100%", and a model for paraphrases. A missed claim reaches the
  regulator; a false flag costs a rewrite. A rewrite that fails more sentences is kept back.
- [Voice judged against the brand's own samples](docs/decisions.md#scorecard), with near and far
  rewrites as a test that needs no ratings: it showed llama3.2 can't do it before anyone rated
  anything.
- [Images from code-written prompts](docs/decisions.md#images): the approved idea, the brand's
  style and the rules in every prompt; options cut to the budget before money is spent.
- [Publishing that can't duplicate](docs/decisions.md#publishing): marks on the WordPress post and
  media are the idempotency record, because the case that matters is a reply lost after
  WordPress did the work.
- [Costs, caps, the trace and crashes](docs/decisions.md#production): a price per call, caps
  checked before every call, every attempt recorded, a real `kill -9` test.
- [Evals as ordinary posts](docs/decisions.md#evals): the 20 topics run through the real worker,
  labelled sets for the checkers and the judge, a gate in CI over saved runs.

## Status

Every v1 feature in the spec is built (F1-F8), with the production requirements (job queue with
statuses and resume, encrypted WordPress password, tracing, cost caps, idempotent publishing,
safe web reading) and the eval harness. What's missing is outside the code:

| Needed | For | Who |
|---|---|---|
| A hosted model in the gateway (a different one for the checkers and the judge) | The quality and speed targets; checkers that aren't grading their own model | The project owner: an API key |
| A search API key (Brave or Tavily) | Running the 20 topics: Google rate-limits the local SearXNG after a few posts | The project owner |
| An image provider key and price | Real pictures (placeholders now) | The project owner |
| NisargSattva's sample posts, product details and approved claims with proof | The brand's voice and claims (placeholders written for the build now) | The brand |
| Ratings of the voice set, labels on the risky drafts and fact-check set reviewed, a spot-check of 5 posts | Calibrating the judge and trusting the checkers' labels | A person |

## Limitations, by what they'd change

1. **The model.** llama3.2 3B writes thin, repetitive text, grades its own work leniently, can't
   rank voice, and misses Hinglish disease claims. Every quality number above moves with a
   hosted model; the harness to show by how much is built.
2. **Length against faithfulness.** Rewrites fix unsupported sentences mostly by deleting them:
   post 4 went from 1,447 words to 771 over two rounds, post 5 ended at 425 of 1,200. More facts
   in the brief, or rewrites judged on length too, would hold both.
3. **Speed.** About an hour of machine time a post on this CPU, against 10 minutes.
4. **Hinglish drifts into English** (sample 6 has whole English paragraphs), and the writer's
   clean-up leaves some prompt text in the post (an empty `[gap:]` in sample 5). Code checks
   Devanagari, not English, in a Hinglish post.
5. **The brand's claims as evidence.** An approved claim fails the checkers when its proof isn't
   in the brief; the brand's evidence should be lines the checkers can read.
6. **One brand, one installation.** Caps are per installation, the review page has no login and
   listens on localhost only.
7. **The gateway doesn't return costs.** Prices are copied into `prices.yaml`; the gateway
   sending each call's cost would retire the copy (a Project 1 change).

## Layout

| Path | What it holds |
|---|---|
| `src/blogwriter/` | The package. The job: `jobs.py`, `worker.py`, `pipeline.py` (each stage), `db.py`, `migrations/`. The agents: `research.py` (with `search.py`, `web.py`, `sources.py`, `tools.py`, `passages.py`, `brief.py`), `outline.py`, `writer.py`, `factcheck.py`, `claimcheck.py` (with `claims.py`), `images.py`, `scorecard.py` (with `voicematch.py`), `publisher.py` (with `wordpress.py`). Around them: `gateway.py` model calls, `costs.py` and `trace.py`, `brand.py`, `voice.py`, `crypto.py`, `review.py` and `app.py` the review page, `report.py` sample posts, `demo.py`, `evals.py` and `gate.py`, `cli.py` |
| `brands/` | One folder per brand: `brand.yaml`, `samples/`, `voice.yaml` (NisargSattva's are placeholders) |
| `evals/` | The test sets (`topics.yaml`, `risky.yaml`, `factcheck.yaml`, `voice.yaml`), saved runs, the gate's bounds, a spot-check file for a person |
| `samples/` | Sample posts with their scorecards |
| `docs/` | `decisions.md` the build log, `demo.md` the demo |
| `tests/` | 436 tests against a real Postgres, a fake gateway, a fake web and a fake WordPress; one kills a real worker process |
| `prices.yaml` | Each model's price per million tokens (a copy of the gateway's) |
| `docker-compose.yml` | Postgres 18 (127.0.0.1:5435), SearXNG (8888), and with `--profile wordpress` a local WordPress (8090) |
| `wordpress/` | `setup.sh` for the local WordPress, a must-use plugin for the SEO fields |

## Quick start

```bash
docker compose up -d                 # Postgres and SearXNG
uv sync
cp .env.example .env                 # then GATEWAY_API_KEY (below)
uv run blogwriter migrate
uv run pytest
```

The gateway runs from `../llm_gateway` (its README). Give this project an app and a key there:
`gateway-admin create-app blogwriter`, then `gateway-admin create-key blogwriter --name dev`, and
put the key in `.env`. `uv run blogwriter check` then checks Postgres, each agent's model and its
price, and search.

```bash
uv run blogwriter brand setup brands/nisargsattva   # the brand's profile; drafts voice.yaml once
uv run blogwriter secret-key                        # once: put the line it prints in .env
wordpress/setup.sh                                  # a local WordPress, its login stored encrypted
uv run blogwriter serve                             # the review page: http://127.0.0.1:8095
uv run blogwriter demo --brand nisargsattva --topic "Sattu for summer: benefits and 5 recipes"
```

Or step by step: `post new`, `worker`, `post brief|outline|draft|score N`, `approve N`, `post
publish N`, `post trace N`, `costs`; `blogwriter --help` lists them all, and
[`docs/decisions.md`](docs/decisions.md#quick-start) has each in context. The evals: `eval check`,
`eval topics NAME`, `worker --drain`, `eval score NAME`, `eval gate`
([evals](docs/decisions.md#evals)).

With an old Docker Compose plugin and Docker 29, `docker compose` fails with "client version 1.42
is too old"; prefix it with `DOCKER_API_VERSION=1.44`.
