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
| Brand setup: profile from sample posts, approved claims, WordPress login stored encrypted | Next |
| Web tools, research brief, test set, outline, writer, fact and claim checks, images, scorecard, WordPress, review page, production, README and demo | To do |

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

## Layout

| Path | What it holds |
|---|---|
| `src/blogwriter/` | The package: `config.py` settings and the agents' models, `db.py` connections and migrations, `migrations/` the schema, `jobs.py` the stages, claims, leases, steps and approvals, `worker.py` the worker that runs stages, `pipeline.py` each stage's code (filled in topic by topic), `gateway.py` model calls and their trace, `brand.py` brands, `cli.py` the `blogwriter` command |
| `tests/` | The schema, the job state machine, the worker with stand-in stages, against a real Postgres in a throwaway database; model calls against a fake gateway |
| `docker-compose.yml` | Postgres 18 on 127.0.0.1:5435 (the gateway's is on 5433, Project 2's on 5434) |

## Quick start

```bash
docker compose up -d        # Postgres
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

`uv run blogwriter check` then prints an `ok` line for Postgres and for each model, and which
model each agent gets.

```bash
uv run blogwriter brand add nisargsattva "NisargSattva"
uv run blogwriter post new --brand nisargsattva --topic "Sattu for summer: benefits and 5 recipes"
uv run blogwriter post list
uv run blogwriter post show 1
uv run blogwriter worker    # runs the stages that are built; none yet, so the post waits at research
```

With an old Docker Compose plugin and Docker 29, `docker compose` fails with "client version 1.42
is too old"; prefix it with `DOCKER_API_VERSION=1.44`, or update the plugin.
