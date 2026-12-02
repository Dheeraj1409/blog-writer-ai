# Demo: from a topic to a WordPress draft

The spec asks for a 2-minute demo from topic to WordPress draft. On this laptop's CPU a post
takes about an hour of machine time, so the video is a cut of a real run: the review page in a
browser, the demo's lines in a terminal beside it, and each wait trimmed. With a hosted model in
the gateway the run itself gets near the spec's 10 minutes, and the same steps apply.

## Setting it up

```bash
docker compose up -d                              # Postgres and SearXNG
DOCKER_API_VERSION=1.44 docker compose --profile wordpress up -d --wait   # the local WordPress
(cd ../llm_gateway && DOCKER_API_VERSION=1.44 docker compose up -d --wait)  # the gateway
uv run blogwriter check                           # every line ok; prices known; the caps
uv run blogwriter serve                           # the review page, http://127.0.0.1:8095
uv run blogwriter demo --brand nisargsattva --topic "Sattu for summer: benefits and 5 recipes" \
    --out docs/demo-run.md                        # in a second terminal
```

`blogwriter demo` queues the post and runs its stages (no other post's), a line for each as it
finishes: what it made, its time, its model calls. At each approval it prints the post's page
and waits for the person, who approves, edits or sends it back there; it never approves for
them. It ends with the WordPress draft's preview link, the machine time against the spec's 10
minutes, the time spent waiting for the person, and the cost against the cap. `--post N` follows
a post already queued.

## The shot list (2 minutes)

| Time | Show | What it proves |
|---|---|---|
| 0:00-0:10 | The review page's "new post" form: topic, English, 1,500 words. The terminal starts | The spec's input |
| 0:10-0:30 | The brief on the post's page: sources by tier (government, research, institute first), each fact with its exact quote and a link that opens the page at it; the reader questions, the angle | Facts come from pages the system opened, quoted by code |
| 0:30-0:45 | The outline: title and alternatives, meta description, the facts each heading will use, the FAQ, picture places, the notes (a risky word in a heading). Edit a heading, approve | The cheapest place to change direction, with a person |
| 0:45-1:15 | The draft, sentence by sentence: a Supported sentence beside its quote; a Not supported one and what no fact states; a risky one ("controls blood sugar") with the rule it breaks and a safer wording; a gap the writer marked instead of guessing; the rounds of rewrites | The two checkers and the loop: what reaches the person is listed, not hidden |
| 1:15-1:30 | The scorecard: the SEO checklist, reading level, links, voice against the brand's samples, claim safety, the fixes. Pick a picture's option | F6 and F7 |
| 1:30-1:45 | Approve. The terminal shows publishing | The person approves before anything goes to the site |
| 1:45-2:00 | WordPress: the draft (never published) with its featured image, categories, tags, slug, excerpt and SEO description. The terminal's last line: machine time, waiting time, cost against ₹60. `blogwriter post trace N` for a stage's calls | F8, the trace, the caps |

Said over it, once: every model here is a 3B model on a laptop CPU, so the text is weak and the
checkers catch a lot; the point is what catches it.

## A run

`blogwriter demo --post 5` on 2026-12-03, following a post the worker had already taken to its
final approval (an eval run's post: its outline was approved without a person, and it can't be
published). The times are each stage's machine time as recorded; llama3.2 on this laptop's CPU:

```
- 01:25:10 queued: nisargsattva, en, 1200 words
- 01:25:10 Researching (4 min 48 s, 10 model calls): 7 sources (4 government, research or institute), 17 facts quoted, main keyword "sattu for diabetes"
- 01:25:10 Planning (2 min 01 s, 1 model calls): "Benefits of Sattu for Diabetes": 4 sections, 1 questions in the FAQ
- 01:25:10 Outline ready for review (0.0 s with the person): approved by eval run
- 01:25:10 Writing and checking (31 min 51 s, 71 model calls): 425 of 1200 words, 50% of factual sentences supported, 2 rounds of rewrites, 19 sentences left for the person
- 01:25:10 Scoring (57.4 s, 1 model calls): SEO 4/11, voice 2/5, claim safety FAIL, 32 fixes before publishing
- 01:25:11 Ready for review: your turn, at http://127.0.0.1:8095/posts/5
```

Post 5's draft stage took two attempts: the first failed when a rewrite asked for more than
llama3.2's 4,096-token window (fixed: a rewrite now sends the checkers' notes that fit), and its
research resumed from steps saved a week earlier, when Google had rate-limited the search. The
post as it would be published, with its scorecard: [`samples/5-sattu-for-diabetes`](../samples/5-sattu-for-diabetes/scorecard.md).

The last step, publishing, needs the person's approval; it was tried on the local WordPress in
Topic 12 with post 4's content: five images and the draft in 3.4 s, and a second run that sent
nothing ([publishing](decisions.md#publishing)). A recorded demo runs `blogwriter demo` on a new
topic, with a person at the review page, through to that step.

