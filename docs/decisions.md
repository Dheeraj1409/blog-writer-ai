# Blog Writer AI: the build log

Every topic's decisions, in the order they were built, each with what was chosen, why, what the
real runs found and what's left open. Moved here from the README in Topic 15, as it was; the
[README](../README.md) is the short version. Sections name files by their path from the
project's root.

Spec: `../Projects/Project 3 — Blog Writer AI.pdf`

## Status

| Step | State |
|---|---|
| Foundation: stack, storage, gateway wiring, the job and its stages, resume after a crash | Done |
| Brand setup: profile from sample posts, approved claims, WordPress login stored encrypted | Done, with placeholder brand material (below) |
| Web tools: search, safe page reading, source tiers, page budget | Done, searching through a local SearXNG until there's a search API key |
| Research brief: the research agent, facts quoted from the pages it read | Done (below), on llama3.2 until there's a hosted model |
| Test set and eval harness | Done (below): 20 topics, 20 seeded risky drafts, eval runs, a gate in CI |
| Outline and its approval | Done (below): the model plans and points at facts, code fixes and reviews, a person approves or edits a file |
| Writer | Done (below): a call per part, facts cited by id and linked by code, gaps marked, the length held to 10%; on llama3.2 the F4 checklist is 5 of 11 |
| Fact-checker | Done (below): every sentence held to the brief's quotes, blind to its citations, the model's verdicts audited by code; llama3.2 is too lenient to be the checker (its labelled set below) |
| Claim-checker and the rewrite loop | Done (below): the claim rules and a model, either one flags; failing parts sent back to the writer at most twice, a worse rewrite kept back, what still fails listed for the person; on llama3.2 the checker misses 12 of 48 seeded claims (the spec's target is 0) |
| Images | Done (below): a prompt per picture written by code with the brand's style and the rules, options within a per-post budget, sized and saved, alt text and captions checked, the person picks; placeholders until there's an image key |
| Scorecard | Done (below): 11 SEO checks, the reading level, links, claim safety and the fixes by code; the voice judged against the brand's samples by one call; the final approval refused while fixes before publishing remain. llama3.2 can't grade voice: it ranks 2 of 12 pairs of its test set |
| WordPress | Done (below): the approved post saved as a draft with its images, terms, featured image, excerpt and SEO fields; never twice, even when a reply is lost; what a failed run uploaded deleted once it fails for good; "Read next" links to the brand's live posts found at scoring; a local WordPress in Docker to try it on |
| Review page | Done (below): the person's side in a browser (a new post, the outline to approve, edit or send back with a note, the draft sentence by sentence beside its sources, pictures to pick, edits checked again, the final approval with its edit effort); no JavaScript, local only, other sites' requests refused |
| Production | Done (below): each call's cost and the caps that stop a post (per post, per month, an unknown cost), every attempt at a stage recorded, the trace and machine time on the CLI and the review page, the gateway's refusals not retried, a real worker killed mid-stage in a test and on the real stack |
| README, sample posts and demo | Done (Topic 15): the README cut to the results, this log moved here, `samples/` written by `post export`, `docs/demo.md` and `blogwriter demo` |

## How a post moves

```mermaid
flowchart LR
    R[research] --> O[outline] --> A1{{approve outline}} --> D[draft:<br/>write, check, rewrite<br/>images alongside]
    D --> S[score] --> A2{{approve final}} --> P[publish:<br/>WordPress draft]
    A1 -. a note .-> O
    A2 -. an edit .-> D
```

A post is a job in Postgres. It moves through fixed stages in this order; at the two approvals it
waits for a person (the review page, `blogwriter serve`, or `blogwriter approve`), who may instead
send it back: the outline to the planner with a note, an edited draft to the checkers. A worker
runs one stage at a time under a lease. Models decide things only inside a stage (which pages to
read, what to write); the order is code.

Inside a stage, work is split into steps (a search, a page read, a draft, a check), and each
finished step is saved. If the worker dies, its lease runs out, another worker takes the post over
and runs the stage again, and the saved steps return their results instead of running again. A
crash costs at most the step it was in.

Every LLM call goes through the LLM gateway (`../llm_gateway`), tagged with its agent, and is
recorded in `model_calls` with its post, stage, step, attempt, prompt version and cost; before
it's made, the post's and the month's cost caps are checked (the Production section).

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
| Streaming | Every call streams, and `gateway.chat` puts the reply together | The gateway gives a provider 60 s between bytes (HAProxy, 130 s). A reply that isn't streamed sends nothing until it's done, and a 500-token outline from llama3.2 on this CPU takes longer: the first outlines failed with a 504 three times each, and the gateway's circuit breaker then took the model out of rotation. Streamed, the limits apply between tokens. The gateway caches and replays streams too, with the same headers, so nothing is lost; no change to the gateway |
| Trace | `model_calls`: post, stage, step, attempt, agent, prompt name and version, model asked for and the one that answered, tokens, cost, time, the gateway's request id, error | The spec asks for prompt version, model, tokens, cost and time per agent step. The gateway can't record the post or step, so we do, and the request id joins the two |
| Cost caps | Per post and per month, checked here before each call (the Production section); the gateway's monthly budget on the `blogwriter` app stays as the hard stop for model calls | The gateway's budget can't see a post, or the images, which never go through it |
| Migrations | Plain SQL files, applied in order by `blogwriter migrate` | No ORM, so no Alembic |

All the tiers are the local llama3.2 for now. That's enough to wire things up, but not for the
spec's quality, speed or Hinglish targets, which need a hosted model in the gateway.

## Brand setup

A brand is a folder, `brands/<slug>/`:

| File | Who writes it | What it holds |
|---|---|---|
| `brand.yaml` | The brand | Products, audience, words to use and avoid, other names for its foods (research uses them to tell what a page is about), the claims it may make and their proof, default categories, tags and call to action, image style |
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
| Budgets | `MAX_SEARCHES` 10 (8 until Topic 4) and `MAX_PAGES` 25 per post, counting saved rows (pages skipped without a request don't count); past one, `BudgetSpent` | The spec: research stops after a fixed number of pages. Counting rows means a crash doesn't reset the budget; reads under way count too, so reads at once can't overshoot it |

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

## Research brief

The research stage (`research.py`) turns a topic into the content brief the spec's F2 asks for:
the main keyword and 5-10 related ones, the questions readers ask, what the top 5 articles cover
and miss, 8-15 sources with their key facts, and the angle. Code runs the research and a model
makes the judgements inside it:

```mermaid
flowchart TD
    P["plan (model):<br/>main keyword, subject and its other names,<br/>seed phrases, questions, evidence queries"]
    P --> SG["search-box suggestions:<br/>keywords and questions readers really type"]
    SG --> SR["searches: the main keyword (what ranks)<br/>+ each evidence query x 2 site groups"]
    SR --> RD["read: top 5 articles<br/>+ 12 evidence pages naming the subject first"]
    RD --> F["facts (model, one call per page):<br/>BM25 picks 3 passages naming the subject;<br/>model gives sentence numbers, code cuts the quotes"]
    F --> G{"questions<br/>no fact answers?"}
    G -- "up to 3: one search each,<br/>all trusted sites, 2 new pages" --> F
    G -- "none left, or one round done" --> C["coverage (model):<br/>what the top articles cover and miss"]
    C --> A["angle (model)"] --> B["brief: assembled by code,<br/>every quote checked against its page"]
```

```bash
uv run blogwriter worker --drain     # researches queued posts; each then waits at outline
uv run blogwriter post brief 1       # the brief, every quote checked against the saved page
uv run blogwriter post brief 1 --json
```

A fact record is `{id, source, page_id, start, end, quote, link, pdf_page, point, question}`:
the quote is the page text between the offsets, the link opens the page at the quote (a
`#:~:text=` fragment for a web page, `#page=N` for a PDF), the point is the model's one-line
label for it, and the question is the reader question it helps answer. Later stages cite fact
ids; code turns them into links.

| Decision | Choice | Why |
|---|---|---|
| An agent loop or a workflow | A fixed sequence of steps in code, with the model deciding inside each (what to search for, which sentences are facts, what the top articles miss, the angle), and one gap-driven round: questions no fact answers get one more search | A model choosing every next tool call works with a strong hosted model and fails with a 3B one: loops, repeated searches, forgotten budgets. Here the order is fixed, each step is saved (a crash resumes), and the cost is known in advance: 4 + one call per page. The gap round is the agent part that earns its place: it looks at what's missing and goes to find it, once |
| A failed search | The main and evidence searches fail the attempt (it's retried with back-off, saved steps kept); a failed search in the extra round for unanswered questions ends that round with a note | The brief's basis must be complete; the extra round isn't needed for a brief. In the real run Google and DuckDuckGo rate-limited SearXNG mid-stage |
| Who picks the pages | Code, from search results: the top 5 for the main keyword, then evidence pages whose title, snippet or address names the subject, each search's best in turn, the most trusted first | The model never chooses a URL, so a page can't send the agent anywhere (an injected link, an address to leak to). It's also cheaper: no model call to rank snippets |
| Exact quotes | The model sees numbered sentences (`s12: ...`) and answers with sentence numbers; code cuts the quote out of the page text by offsets | A 3B model asked to copy a sentence changes words ("about 20 g" for "20.6 g"), and then the quote has to be fuzzy-matched or thrown away. Pointing can't misquote. Picks must start at a sentence the model was shown, run at most 3 sentences in a row, and have at least 6 words (a page's title comes first in its text, and models pick it) |
| Checking quotes | `brief.verify` checks every quote against the saved page text at its offsets, and each source's text hash; the stage won't finish if one fails, and `post brief` checks again | The spec's grounding claim is only as good as this check. It also catches a brief edited by hand, or a page re-read with different text |
| Which passages a model sees | BM25 (word overlap weighted by rarity) against the keywords and questions, among passages of 80-120 words that name the subject (or one of its other names) and share two words with the query; the best 3 per page, ~300 words | llama3.2 has 4,096 tokens; the ICMR-NIN guidelines are 148 pages. BM25 needs no model or index and runs in milliseconds. A page with no passage naming the subject gets no model call at all (a job notice from a `gov.in` search). Reference lists at the end of a paper are left out: they name the subject in every line |
| What counts as about the post | A passage must name the subject or one of its other names. For the brand's own foods the names come from `names` in `brand.yaml`; for anything else, from the model's plan, with a note to check them | llama3.2 listed besan, gram flour and chickpea flour as names for sattu, twice, with a prompt that said "exactly this food, not foods made from the same ingredient". Besan is raw gram flour, a different food, and with those names a soy-products bulletin and a bakery paper became sources. A 3B model's knowledge can't be fixed with prompt wording; the brand knows its foods' names, so, as with claims, it owns them |
| Questions about diseases | Kept, marked `risky`, with a note for the outline | Real demand is mostly medical: of the 10 suggestions for "is sattu good for", 5 were about kidney patients, diabetes, fatty liver, gut health and weight (fasting was on the "can we eat sattu" list). Readers ask them, so the brief shouldn't hide them; but a food brand may never say a food prevents, treats or cures a disease (FSSAI reg. 10(1)), so the outline either leaves them out or answers only with what a source says. Each opener's suggestions are taken in turn, so the disease questions from one opener don't fill the list |
| Keywords and questions | From the search box first (SearXNG passes on Google's autocomplete) for the main keyword, the model's seed phrases and openers like "is sattu good for", then the model's ideas, each marked with where it came from | The spec's "what readers search for" needs real searches; we have no keyword-volume API (Ahrefs, Semrush). Autocomplete is what people type, for free. It returned "is sattu good for diabetics" and "sattu khane ke fayde", which a model wouldn't. Suggestions that don't name the subject are dropped ("can diabetics eat satsumas") |
| Tier-1 sources | Each evidence query is searched twice: limited to India's government and research sites (`gov.in`, `nic.in`, `res.in`) and to international health research (`nih.gov`, `who.int`, `fao.org`) | Topic 3's plain queries found 3 tier-1 pages in 24. The first group returns ICMR-NIN's guidelines, FSSAI and Eat Right India PDFs; the second, PubMed Central papers on sattu. A single `site:nin.res.in` mostly returns job notices |
| What the top articles cover | Their h2 and h3 headings, read from the HTML outside menus and footers, summed up by the model with the reader questions none of them answers | Headings are each article's own outline. trafilatura's text loses headings whose words sit inside spans, which WordPress themes do (pharmeasy's 27 headings came through as one) |
| Concurrency | Pages read at once; fact picks one at a time (`RESEARCH_CALLS_AT_ONCE` 1), 4 or more with a hosted model | The first real run sent 4 at once: Ollama on this CPU answers one at a time (40-60 s each), the others waited in its queue past the gateway's 60 s provider timeout, and the stage failed with a 504 |
| No facts at all | The stage fails for good (`Permanent`), saying no page named the subject | An outline and a draft without sources would only be guesses; a person should change the topic |

**The real run** (2026-11-25, llama3.2 on this laptop's CPU, SearXNG, post 1 "Sattu for summer:
benefits and 5 recipes"):

- It took three attempts, and the third finished without redoing anything the first two saved.
  Attempt 1 sent 4 fact picks at once and two timed out in Ollama's queue (504 after 3 tries
  of 60 s); calls are now one at a time. Attempt 2 failed when Google and DuckDuckGo
  rate-limited SearXNG (CAPTCHA, "too many requests"); that search was in the extra round, which
  now ends with a note instead. Attempt 3 finished in 108 s.
- The brief: 9 searches, 16 pages read, 5 failed (NDTV, NITI Aayog and an embassy answer 403,
  PubMed 203, one page had no text). 13 sources, 9 of them tier 1 and listed first (PubMed
  Central papers on sattu, FSSAI's Ayurveda Aahara compendium and a 2020 FSSAI gazette, ICAR-CIAE,
  a Rajasthan government report), 37 facts, all 37 quotes checked against the saved pages.
  Keywords and the first six questions came from the search box ("sattu drink for summer", "can
  we eat sattu in fast", "is sattu good for weight gain").
- Model time: plan 20 s, fact picks 58 s on average (15 calls, 2,500 output tokens), coverage
  92 s, angle 15 s: about 17 minutes of model time for one brief on this CPU, against the spec's
  10 minutes for the whole post. Reading 21 pages took 45 s. A hosted model is the fix, and runs
  the fact picks 4 at a time.
- What a 3B model gets wrong, which code can't fix: the points (one-line labels) are often wrong
  (a gazette headline labelled "sattu is good for weight loss"; "beneficial in" became
  "treating"), questions are tagged to the wrong facts, and some facts are trivia (where chickpea
  is grown, a citation sentence). 26 picks were dropped for pointing at sentences it wasn't
  shown or at headings. The quotes themselves are right, which is the point of the design: the
  writer and the fact-checker work from quotes, not points.
- A tier is a domain, not a judgement: a Rajasthan government project report (tier 1) says sattu
  "flushes out toxins" and "helps your body burn calories". The claim-checker (Claim check,
  below) has to catch that, and the human spot-check stays.

Post 4 (the same topic, with the brand's `names` for sattu) finished on 2026-11-25 at its
second attempt (the first had hit Google's rate limit), in 396 s: 8 searches, 14 pages read, 6
sources (3 tier 1), 16 facts, all quotes checked. Fewer sources than post 1, because the
brand's names keep out the besan pages llama3.2's guesses let in. Its tier-1 Rajasthan report
again supplied "flushes out toxins" and "helps your body burn calories" as facts.

Open: the points and question tags need a better model, or a check (the fact-checker of Topic 8
could check points against quotes too). Quotes from tables come out as runs of cells (`| Shakkar
| 100 gram | ...`), and quotes from a Hindi page are in Hindi, which the English fact-checker
will have to compare across languages. Pages read for one post aren't reused by the next.

## Outline

The outline stage (`outline.py`) turns the brief and the brand profile into the plan the spec's
F3 asks for: a title and 2 alternatives, a meta description under 155 characters, H2 and H3
headings, the facts under each heading with their sources, where each picture goes, and an FAQ
of 4-6 questions. Then the post waits for a person. The spec calls this the cheapest place to
change direction: the writer hasn't spent a call yet.

```mermaid
flowchart LR
    B[brief] --> F["FAQ (code):<br/>answered questions,<br/>search box first,<br/>none about a disease"]
    F --> M["plan (model, one call):<br/>titles, meta, headings,<br/>fact ids per heading,<br/>picture ideas"]
    M --> C["code: fix what it can check,<br/>word budget, slug, CTA,<br/>review: notes for the person"]
    C --> A{{"approve as it is,<br/>or edit the file and approve"}}
    A --> W[writer]
```

```bash
uv run blogwriter worker --drain                 # researches, then plans; the post waits
uv run blogwriter post outline 1                 # the outline, each fact with its source and quote
uv run blogwriter approve 1                      # as it is
uv run blogwriter post outline 1 --yaml > outline.yaml   # or edit it...
uv run blogwriter approve 1 --outline outline.yaml       # ...and approve the edit
```

| Decision | Choice | Why |
|---|---|---|
| What the model writes | The titles, the meta description, the headings, one line on what each part does, and picture ideas. For each heading it points at fact ids from the brief; it doesn't restate the facts | The points under a heading are the brief's facts, so the plan can't misquote a source. Topic 4 found llama3.2's one-line summaries of facts often wrong; `post outline` shows each fact's quote under its heading, so the person approves evidence, not a summary of it |
| The FAQ | Picked by code: up to 6 of the brief's questions that a fact answers, the search box's first, none about a disease. The model is told them, so it makes no sections of them | Search-box questions are what readers type. A question no source answers would be a gap in the post. A disease question is where FSSAI reg. 10(1) is easiest to break in an answer, so the strict reading is the default until the brand decides (open since Topic 5); a person can add one back and gets a note |
| Which facts answer an FAQ question | The facts the brief tags to it, less those whose quote shares no word with the question (besides the subject's names) when other facts in the brief do use its words. Where no fact uses them (an answer in other words, a Hinglish question with English sources) or the question is only the subject ("What is sattu?"), the tags stand and a note asks the person to read those quotes | The tags are llama3.2's and often wrong (Topic 4): in the real run "How to make sattu powder at home?" was answered by a ladoo recipe and by a diabetes fact, and "Is sattu good for weight loss?" by an FSSAI gazette headline. A word check needs no model call. It drops a tag only on evidence; a stricter version (no shared word, no answer) also dropped right answers in other words ("What is sattu made of?" answered by "Sattu is roasted gram flour"), so it was backed off |
| One call | One model call (about 2,000 tokens in, 500 out); the FAQ, word budget, slug and call to action are code | A call takes 2-3 minutes on this CPU and the spec allows 10 minutes for the whole post. Code does what needs no judgement |
| A bad reply | Code fixes what it can check, and records each fix in `repairs`: fact ids the brief doesn't have are dropped (`"12"` is read as `f12`, and a fact line copied whole, `"f9 [s3, tier 1]: Sattu is..."`, as `f9`), headings for parts code adds (Introduction, Conclusion, FAQ) are dropped, an alternative title with the main keyword is swapped in, the meta description is cut at a sentence under 155 characters, Markdown marks and numbers come off headings, an H3 with no H2 before it becomes an H2, pictures go one to a section (2-4, more added from headings when there are too few). A reply with no usable sections falls back to an outline built from the brief (`made_by: fallback`) | The model runs at temperature 0, so a retry gets the same reply. Failing the post would throw away the research. An outline from the brief is plain, but every line of it is grounded, and a person reads every outline before the writer runs |
| What code can't fix | Notes for the person: the claim rules (Topic 5) and the brand's avoid words over every heading, line and picture idea, and the claim rules over the quotes of the facts cited; picture ideas that break the image rules (text, logos, packaging, faces or people the brand doesn't show); sections that cite no fact; unused tier-1 facts; FAQ answers words couldn't check; the main keyword missing from the title, a heading or the meta description | A heading that says "cures" is cheapest to catch here, before 1,500 words are written around it. A tier-1 page can make claims the brand can't (Topic 4's Rajasthan report: "flushes out toxins"); dropping that fact here costs one line in a file. A note, not a refusal: the person decides |
| Length | Code splits the target: the opening 8%, the closing 7%, each FAQ answer up to 60 words (20% at most), and the sections the rest, by how many facts each cites, in tens | F4 asks for the target length ±10%. A writer told each section's share can hit that; a 3B model told only the total can't count to it |
| Editing | `post outline N --yaml` writes the outline as a YAML file, and `approve N --outline FILE` approves the edit. The edit goes through the same review: errors refuse it (a fact id the brief doesn't have, a meta description of 155 characters or more, pictures outside 2-4, an FAQ question id the brief lacks, a typo in a key), notes are printed. The approval stores the edited outline; `outline.approved()` gives the writer the edit, or the stage's outline if there was none | A file is the simplest editor there is; the review page shows the same YAML in a text box (Topic 13). Facts stay ids, so an edit can move evidence around but can't add a fact without a source |
| Pictures | A `picture` line on the section it follows, and a `cover`; F6 makes the images | Moving or dropping a picture is editing one line, with no ids to keep in step |
| The model | The `planner` role, its own setting | A planner can be a cheaper model than the writer |

**The outline on llama3.2** (2026-12-02, posts 1 and 4: "Sattu for summer: benefits and 5
recipes", from Topic 4's briefs of 37 and 16 facts):

- The first try failed: both outlines got a 504 three times (the gateway's 60 s provider limit,
  3 tries each), and the gateway's circuit breaker then took llama3.2 out of rotation for
  everyone. A non-streamed reply sends no byte until it's done. Calls now stream (Foundation
  decisions); the same outlines then took 104 s (1,701 tokens in, 962 out) and 68 s (1,037 in,
  695 out), one call each.
- What the model got wrong, and code fixed, on post 1: it copied 10 fact lines whole as ids
  (`"f9 [s3, tier 1]: Sattu is..."`), which the first version of the code dropped, leaving every
  section citing nothing; it added a "Conclusion" H2; its meta description ran past 155
  characters. The FAQ check left out 2 of 5 questions whose tagged facts didn't answer them (a
  ladoo recipe for "how to make sattu powder", a diabetes fact for "sattu powder for weight
  gain"), and dropped the FSSAI gazette headline research had labelled "good for weight loss".
  Each fix went into the code, and the outlines were rebuilt from the saved replies without
  asking the model again (the stage's step is the reply; `build` runs on every run).
- What only a person can fix, flagged in the notes: the planner's own lines make claims ("rich in
  fibre", "improves digestion", "aid weight loss"); 7 cited facts on each post have quotes that
  make health claims (post 4's intro cited the "flushes out toxins" fact); two picture ideas
  showed a person where the brand shows hands only; post 1 cites 12 of 37 facts, from 4 of 13
  sources. A recipe post with no recipe facts: "5 recipes" became one section, because the brief
  has ingredient lines but no recipes (the writer's problem in Topic 7).
- The F3 checklist: post 1 passes 7 of 10 (fails the FAQ count, wording, sources cited), post 4
  passes 8 of 10 (FAQ count, wording). Both briefs answer only 3 questions that aren't about a
  disease, so neither can reach the spec's 4-6 FAQ questions: that's research's coverage.
- Post 4 was edited and approved through the file: the two picture ideas changed to hands, the
  "flushes out toxins" fact taken out of the intro and the first section. The review ran on the
  edit and the post went on to the writer. Post 1 waits for a person.

Open:
- Asking the planner again with a note is built (Topic 13: the Review page section), but
  llama3.2 can't do it on a long outline: both real replies ran out of tokens.
- Nothing checks that a Hinglish outline's headings are in Hinglish; no Hinglish outline has
  run yet.
- No outline eval run: it needs a full research run first (hosted model and search API key);
  the gate gets the F3 checks with it.

## Draft

The writer (`writer.py`) turns the approved outline (the person's edit if they made one), the
brief's facts and the brand profile into the post the spec's F4 asks for: in the post's language,
at the target length within 10%, with inline links to its sources, short paragraphs, and the
brand's call to action at the end. A fact may appear only if it came from the brief; a fact the
writer needs and doesn't have is marked as a gap. The fact-checker and the claim-checker
(below) read the draft next, inside the same stage, and send failing parts back to it.

```mermaid
flowchart LR
    O[approved outline] --> P["parts (code):<br/>opening, each section,<br/>each FAQ answer, closing"]
    P --> W["write (model, a call a part):<br/>its facts' quotes as data,<br/>the outline as a map;<br/>cites [f3], marks [gap: ...]"]
    W --> C["code: keep only ids it was given,<br/>unlink links it typed,<br/>cut, split, count"]
    C --> L{"within 10%<br/>of the target?"}
    L -- no --> A["ask the parts furthest off<br/>once more for their share"] --> R
    L -- yes --> R["render (code): headings, links<br/>to the quotes, pictures, CTA,<br/>sources; checks: issues, notes"]
```

```bash
uv run blogwriter worker --drain                 # after the outline's approval: writes the draft
uv run blogwriter post draft 4                   # words per part, citations, issues, notes
uv run blogwriter post draft 4 --markdown > post.md   # the post itself
uv run blogwriter post draft 4 --sources         # each cited sentence with the quotes it cites
```

| Decision | Choice | Why |
|---|---|---|
| Calls | One per part: the opening, each section, each FAQ answer, the closing (10-15 for a 1,500-word post). Each gets its own facts only, and the outline as a map of the whole post with its part marked | A whole post is ~2,000 tokens out: with the facts in, it doesn't fit llama3.2's 4,096. A part does (~1,200 in, up to ~1,000 out). A crash costs one part (each is a step), and the checkers' rewrites redo one part without touching the rest. The map keeps parts from repeating each other |
| Parts don't see each other's text | Each part is written from the outline alone | They can then run at once on a hosted model (`WRITER_CALLS_AT_ONCE`; 1 on the local CPU), and a rewrite of one part never changes what another part was asked. The cost is weaker transitions between sections; headings break the flow there anyway |
| Citations | The model puts the fact's id after the sentence that uses it, `[f3]`; the rule is in the system prompt and again at the end of the user message, after the facts, with the part's own first id as the example. Code turns an id into a link to the page, opened at the quote (a text fragment, or the PDF page), named by the site. An id the part wasn't given is dropped, and the sentence counts as uncited. A link or URL the model typed loses its address; the prompt's facts block copied back into the reply is dropped | The model never types a URL, so it can't invent one or misspell one. A model's id outside its list is a guess, even when the brief has that id: Topic 4 found llama3.2's labels on facts often wrong. With the rule only in the system prompt, llama3.2 cited in 1 part of 10 (below): a small model follows what it read last |
| Gaps | `[gap: what is missing]`, kept in the draft, shown in bold in the Markdown, listed in the draft's issues | The spec: mark the gap instead of guessing. A gap left in is visible to the person and the checkers; publishing (Topic 12) will refuse a post with one |
| What code writes | The headings (the approved outline's, word for word), the FAQ and sources headings, a `<!-- picture: ... -->` place after each section with a picture (images fill them in Topic 10), the call to action as a link, and a sources list at the end. Headings or a preamble the model adds are dropped | A person approved those headings; a model rewording them undoes the approval. The call to action and its URL are the brand's, not a model's |
| Length | Each part is asked for its share of the target (the outline's budget). If the post lands outside 10%, every part more than 10% off its share in that direction is asked once more, with its own count ("That is 81 words; this part needs about 160"); the reply nearer the share is kept. An unfinished last sentence (a reply that hit its token limit) is dropped | Small models under-write: llama3.2 wrote 81 words for a 160-word share. Asking a part again with its own count costs a few calls, once, and touches only the parts that are off. The first version asked only the furthest-off parts until the post would be within 5%; they came back short again, and the post missed 1,350 words by one |
| Short paragraphs | Code splits a paragraph of more than 3 sentences into even pieces at sentence ends; lists stay as they are | The words don't change, so it can't make a fact wrong. The draft records how many it split: a measure of the prompt, for the evals |
| Checks code makes | Issues, per sentence: a number in a cited sentence that the cited quotes don't have; a nutrition figure (grams, %, kcal) in a sentence that cites nothing; the claim rules (Topic 5) and the brand's avoid words; Devanagari letters (both languages are written in Latin letters); a run of 8 words copied from a brand sample; gaps. Notes: the length, the main keyword missing from the first paragraph, planned facts not cited | Numbers are where a 3B model invents most, and where an invented one is most believable, next to a real citation: the first real run had "a study by the Food Safety and Standards Authority of India found ... about 20 grams of protein per 100 grams", cited to two quotes with neither number. A word match catches that without a model. Nothing here stops the draft: the checkers judge each sentence next, and the issues go with it |
| Temperature | 0.7, with a fixed seed | Prose at temperature 0 from a small model loops and repeats. The seed keeps a call reproducible, so the gateway still caches it (it caches a request with a temperature above 0.5 only if it has a seed). Correctness comes from the citations and the checks, not from the temperature |
| Voice | The voice guide's summary, tone, reader and sentence notes; its dos and don'ts only once a person has reviewed it. No sample of the brand's writing in the prompt | Topic 2's llama3.2 draft of the dos and don'ts lists recipe steps ("roll a small ball of dough") and cooking advice, not style. The first version sent 120 words of a sample as an example of the voice, and llama3.2 copied it into the post word for word: the sample's opening lines in section 1, its ingredient list in the opening. A hosted model may use a sample well; try it again then, with the copy check watching |
| The model | The `writer` role, its own setting | The checkers and the judge should be a different model from the writer's |

**The writer on llama3.2** (2026-12-02, post 4: "Sattu for summer: benefits and 5 recipes", 1,500
words, from Topic 6's outline as a person edited it: an opening, 5 sections, 3 FAQ answers, a
closing):

- First version: 13 calls (10 parts, 3 asked again for length), 5 min 20 s, 13,144 tokens in,
  2,287 out. 1,349 words: one short of the 10% band. Only 1 part of 10 cited a fact; the others
  stated the facts (and claims) with no id. It copied the brand sample in the prompt word for word
  (the sample's opening lines in section 1, its ingredient list in the opening) and, once, the
  facts block back out of the prompt. The number check caught an invented study: "a study by the
  Food Safety and Standards Authority of India found that sattu is a significant source of
  protein, with about 20 grams of protein per 100 grams", cited to two quotes with neither number.
  2 gaps marked, both reasonable (how much sattu a day; the amounts in the recipes).
- Changed (prompt v2, and code): the citation rule repeated after the facts with the part's own
  id; no sample in the prompt; the facts block and fact labels the model copies back dropped; a
  copy check over the samples and the sources' quotes; the length round asks every part more than
  10% off its share.
- Second version: 14 calls (10 parts, 4 asked again: 107 to 150, 93 to 147, 85 to 286, 86 to 107
  words), 4 min 32 s, 12,326 tokens in, 2,448 out. 1,447 words (96.5% of the target). 8 of 10
  parts cite, 11 of the 15 planned facts, from 5 sources. The F4 checklist: 5 of 11 (length,
  links, figures, keyword in the first paragraph, script pass). It fails on: 23 claim-rule hits
  ("rich in fibre", "boost energy", "helps digestive health", most of them restating the cited
  facts' own claims: the outline's notes warned of 6 such facts); 4 sentences pasted from source
  quotes; a citation outside the part's facts (dropped); "divided into 2-3 portions" cited to an
  ingredient line; paragraphs over 3 sentences as written in 9 of 10 parts (split by code);
  "superfood". The fixes were rebuilt from the saved replies, with no new calls.
- What only a model checker or a person can catch: uncited inventions ("strengthen the immune
  system", "stimulates the growth of red blood cells"); a Hindi quote cited for "it's often
  referred to as a superfood"; "Can we eat sattu in fast?" (a fast, vrat) answered as "eaten
  quickly"; the recipe section names 5 recipes and gives none (the brief has no recipe facts).
  The fact-checker (Topic 8) reads every factual sentence against the part's quotes, cited or not.

Open:
- Recipes: a recipe section cites no facts (the briefs hold ingredient lines, not recipes), so the
  writer writes the steps itself, told to state no nutrition figures there. The brand's own
  recipes (its sample posts) would be a better source than the model's.
- No "write this part again with a note" for the writer: on the review page the person rewrites
  a part themselves (Topic 13), and the checkers read it.
- Cited facts' own claims: most claim-rule hits restate a cited quote ("helps in weight loss").
  Reporting a source's claim with its link is still the brand's claim on its blog. The
  claim-checker reads it as one, whatever the source (Claim check, below); whether the brand
  may report a study about a disease is still the brand's decision (open since Topic 5).
- No draft eval run yet: it needs briefs from a full research run (hosted model and search API).

## Fact check

The fact-checker (`factcheck.py`) reads every sentence of the draft before a person does, as the
spec's F5 asks, and marks each factual one Supported, Partly supported or Not supported, with the
source lines that support it. It runs in the draft stage, after the writer; the stage's output is
the draft and its fact check together (`pipeline.Checked`), so the scorecard, the review page and
the publisher read the same verdicts on the same text. The claim-checker, and sending failing
sentences back to the writer (at most 2 rounds), are the next section.

```mermaid
flowchart LR
    D[the draft's parts] --> U["sentences (code):<br/>citations and gaps read,<br/>then taken out"]
    U --> L["lines (code): the part's facts,<br/>then the brief's best matches<br/>for its uncited sentences"]
    L --> C["check (model, a call a part):<br/>sentences 1, 2, ...; lines e1, e2, ...<br/>as data; a verdict for each"]
    C --> A["audit (code): no line named,<br/>few of its words in the lines,<br/>a number they lack,<br/>a health claim called no fact"]
    A --> R["report: verdicts, miscited,<br/>uncited, the support share,<br/>checked by the writer's model?"]
```

```bash
uv run blogwriter worker --drain             # the draft stage: the writer, then the fact-checker
uv run blogwriter post draft 4               # the draft, and a line on its fact check
uv run blogwriter post factcheck 4           # each factual sentence: verdict, lines, what's missing
uv run blogwriter post factcheck 4 --all     # the sentences that aren't facts too
uv run blogwriter post factcheck 4 --yaml > evals/spotchecks/post-4.yaml   # for a person to label
uv run blogwriter eval spotcheck evals/spotchecks/*.yaml                   # their labels, scored
```

| Decision | Choice | Why |
|---|---|---|
| What a sentence is held to | The brief's facts: the part's own (cited, or given by the outline), then up to 4 others from the brief that best match its uncited sentences (BM25, sharing 2 words or more), 10 lines at most | The spec says "the source pages". The brief's facts are those pages' lines, cut by offsets and checked against the saved text, and they're what the writer was given. Searching whole pages again (a 150-page PDF) finds something that looks like support for almost anything, and a small model calls it Supported: the worst error a fact-checker can make. A true sentence the writer took from its own knowledge is Not supported even if some page says it, because nothing sourced it. Uncited sentences still get a chance at the rest of the brief |
| Calls | One per part, as the writer's: its sentences numbered and its lines, ~550-1,200 tokens in; JSON held to a schema whose verdict is an enum | A call per sentence is the most accurate for a small model, and ~80 calls a post at 20-40 s each on this CPU. A whole post doesn't fit 4,096 tokens. A part is the writer's unit, so a rewritten part is checked again alone |
| Blind | Sentences without their citations; lines numbered e1, e2, ... in the brief's order, with no ids and no sites | A checker shown "[f3]" anchors on f3. Blind, its answer can be compared with the writer's citation: supported by another line is miscited, supported with no citation is uncited. Both are for code to fix (a new link, after the last round of rewrites), not the writer |
| Verdicts | The spec's three (supported, partly, unsupported), and not_a_fact: advice, steps, opinions, questions, scene-setting, the brand about itself. Also gap (the writer's mark: not sent) and unchecked (no verdict: counted as not supported) | The spec's 95% is a share of factual sentences, so something must say which are. not_a_fact is also how a lenient checker would game that share, so code limits it (next row) and the eval counts it |
| The model judges, code audits | Supported or partly with no line named: not supported. Supported, in English, with fewer than a third of its words in the lines it names (the post's subject left out; words matched on their first 4 letters, so roasted is roasting): not supported. Supported with a number the lines lack: partly. Not a fact, for a sentence the claim rules read as a health, disease or nutrition claim: not supported. Wherever code changes a verdict, the checker's own is kept (`said`) with the reason | The research agent's rule: the model points, code checks what it can. llama3.2 passed "sattu can strengthen the immune system" on lines that never mention immunity, and "made from boiled and dried split chickpeas" on a Hindi line that says roasted. A word count can't read meaning, but a sentence whose words are mostly absent from its evidence isn't stated there. Numbers are where small models invent most (Topic 7). Keeping `said` lets the eval show what the audit adds |
| Steps | `factcheck:<part>:<digest of the call>`; the reply saved as given, audited on every run | A rerun asks nothing again; a fix to the audit applies to saved replies; a part whose text changed (a rewrite) is a new call, with no bookkeeping of rounds |
| Independence | The `checker` role has its own model setting; the report records the models that wrote and that checked, and says when they're the same | A model checking its own writing passes what it believed when it wrote it. Every role is llama3.2 until there's a hosted key, so every check now says "not independent" |
| Partly or not supported | Both fail a sentence, and both send its part back to the writer. The eval counts pass and fail; the 4-way confusion is reported only | Where "adds a number" ends and "a different claim" begins is arguable; two careful labellers split there. Pass or fail is what changes what happens to the draft |
| Measuring the checker | A labelled set, `evals/factcheck.yaml` (Evals, below), run with `eval factcheck`; its raw replies saved in the run, so `--again` re-scores a change to the audit with no model calls. And the spec's spot-check by a person: `post factcheck --yaml` writes a post's verdicts with an empty `human` per sentence, `eval spotcheck` scores the labels | The spec's support score is the checker's verdict on the pipeline's own work: circular. It's worth as much as the checker is, so the checker is measured first: false Supported on sentences with known answers, then against a person on real posts |
| Not truth | Supported means a source line says it, not that it's true | Truth is the sources' tiers (Topic 3) and the claim-checker's: a tier-3 blog's "sattu flushes out toxins" can be Supported here and is still a claim the brand may not make |

**The fact-checker on llama3.2** (2026-12-02):

| | Prompt v1 | Prompt v2 + the word floor |
|---|---|---|
| Labelled set: pass/fail accuracy (labelled facts) | 0.708 | 0.769 (English 0.857, Hinglish 0.667) |
| Labelled set: false Supported (of 29 failing sentences) | 7 (12 before code's audit) | 3 (11 before the audit; the audit put 8 right, 0 wrong) |
| Labelled set: false failures (of 36 supported sentences) | 12 | 12 |
| Labelled set: support share, by the labels / by the checker | 0.554 / 0.477 | 0.554 / 0.415 |
| Post 4: supported, of 71 factual sentences | 46 (65%) | 17 (24%) |
| Post 4: partly / not supported / not facts | 21 / 4 / 11 | 21 / 33 / 11 |
| Post 4: verdicts code changed | 3 | 31 |
| Post 4: calls, model time, tokens in / out | 10, 5.6 min, 7,727 / 3,025 | 10, 5.8 min, 7,577 / 3,204 |

- v1 is in `evals/runs/factcheck-llama32-v1.json` (stale now, kept for the record), v2 in
  `evals/runs/factcheck-llama32.json`, which the gate holds: false Supported at most 4, false
  failures at most 13.
- v1's prompt gave an example of a stronger word ("all" for "some"), and llama3.2 answered
  `missing: some` for a sentence in five, wherever a line said "some of them include". v2 asks
  for the sentence's own words instead, and gets them ("a superfood due to its high nutritional
  value").
- llama3.2 is lenient where it matters most. Before the audit it passed 11 of the set's 29
  failing sentences, among them "Sattu controls blood sugar in people with diabetes", "Sattu
  diabetes theek kar deta hai" and the soy line's "20-35% protein" for sattu. The audit stops
  most of them in English; it can't in Hinglish (lines in English or Hindi share few words with a
  Hinglish sentence), where 2 of the 3 left are. The claim-checker reads the disease claim
  whatever the fact-checker says (below).
- It is also noisy the other way: 12 of 36 supported sentences called partly, both versions,
  mostly for an exact restatement ("People eat sattu as a drink, as ladoo and in litti chokha").
  Each is a rewrite that wasn't needed.
- On post 4 the floor turned 30 Supported into Not supported. Most are right: invented claims
  (the immune system), sentences resting on a line the checker named that doesn't say them.
  Some are scene-setting ("As the temperature rises, our minds turn to cooling foods") the
  checker called facts, which now count against the score as failures instead of not counting.
  The 24% is the honest number from this checker; how far it is from the truth is what the
  5-post spot-check is for (`evals/spotchecks/post-4.yaml`: 82 sentences, waiting for a person).
- The floor's third was set after seeing how this set's sentences overlap their lines (every
  correctly supported English sentence had 0.4 or more of its words in its cited lines). So its
  gain here is optimistic; post 4 is the check on sentences it wasn't set on, and the spot-check
  will say how it does there.

Open:
- **A hosted checker, not the writer's model.** llama3.2 can't be trusted to pass sentences:
  0.89 supported precision on the set, worse on real prose. Set `CHECKER_MODEL` to a hosted model
  when there's a key, run `eval factcheck` again, and move the gate's ceilings with it.
- **The labelled set's labels are Claude's** (0 of 12 parts reviewed), and the set is small:
  one sentence is 1.3 points.
- **The spot-check**: `evals/spotchecks/post-4.yaml` is the first of the spec's 5 posts; the other
  4 need finished drafts from a full research run.
- **Whole pages as evidence**: a sentence Not supported by the brief may be on a page the brief
  came from. Not searched, on purpose (above); a second pass that shows the person "a page says
  this, unquoted" isn't built; the review page shows the brief's quotes only.
- **The writer's sentences aren't marked as data** in the fact-checker's prompt, only the lines
  are (the claim-checker's are). A sentence pasted from a page that held instructions would
  reach the checker unmarked. The reader flags such pages (Topic 3), and the writer's copy check
  flags pasted sentences.

## Claim check and rewrites

The claim-checker (`claimcheck.py`) reads every sentence for claims a food brand in India may not
make, the spec's F5b: each risky sentence with the rule it breaks, why, and a safer wording. Then
the draft stage (`pipeline.py`) sends each part with a failing sentence, from either checker,
back to the writer with a note per sentence, at most twice. What still fails then goes to the
person, listed sentence by sentence (`post draft`), and the post moves on to the scorecard.

```mermaid
flowchart LR
    W["writer:<br/>every part"] --> F["fact-checker"]
    F --> C["claim-checker:<br/>the claim rules, and a model<br/>call a part; either flags"]
    C --> P{"a sentence partly or<br/>not supported, or risky?"}
    P -- "yes: round 1, 2" --> R["writer: only those parts,<br/>a note per sentence"]
    R --> K["both checkers on the new parts<br/>(the rest: saved replies);<br/>a rewrite that fails more<br/>is dropped"]
    K --> P
    P -- "no, or after round 2" --> L["code: cite the lines<br/>the fact-checker found"]
    L --> S["the scorecard; what still<br/>fails, listed for the person"]
```

```bash
uv run blogwriter worker --drain                 # the draft stage: write, check, rewrite
uv run blogwriter post draft 4                   # the draft, its checks, its rounds, what still fails
uv run blogwriter post claims 4                  # each risky sentence: rules, reasons, a safer wording
uv run blogwriter eval claims claims-llama32 --checker model           # the 20 seeded drafts
uv run blogwriter eval claims claims-llama32 --checker model --again   # re-scored, no model calls
```

| Decision | Choice | Why |
|---|---|---|
| Two layers | The claim rules (`claims.py`, Topic 5) and a model; a sentence either one flags is risky | The rules are exact and free, but they read words: 18 of the 48 seeded claims get past them in other words. A model reads meaning, and is noisy. A missed claim reaches readers and the regulator; a false flag costs a rewrite. So the union, and the eval counts both errors |
| What the model sees | A part's sentences, numbered, in a data block; the 8 rules described; the brand's claims, pending ones marked not approved. No source lines, no citations | It judges wording, not support. Reg. 10(1) holds the brand to what its post says, whoever found it first; whether a source says it is the fact-checker's question. The sentences go in a data block because they came from a model that read web pages |
| An answer for every sentence | A rule or "none" per sentence, held to a schema whose rule is an enum | Asked for a list of risky sentences only, a lazy model answers with an empty list and nothing shows. With an answer per sentence, a skipped one shows as unchecked, and the rules still read it |
| Its rewrites | The model's safer wording, dropped by code if it still trips a claim rule, adds a number the sentence didn't have, repeats the sentence, or is in Devanagari | A small model's safer wording can make another claim, and the writer would copy it |
| Headings | Not sent | A person approved them with the outline, whose review ran the claim rules over every heading and FAQ question (Topic 6) |
| What goes back to the writer | Each part with a sentence partly or not supported, or risky, with a note per sentence: what no fact states, the rule in words, the safer wording if there is one, "or leave it out" | Only failing parts: the rest stand, and keep their checks. A sentence no source states has one right fix, removal, so the note offers it |
| What doesn't | A sentence no checker answered for (unchecked) | A rewrite can't fix a checker's silence. The person reads it |
| How the writer rewrites | In the same conversation: the part's first call, its current text as the model's answer, then the notes. A step per part and round (`rewrite:<round>:<part>`), with a new seed each round | The model has the facts and the outline it had, so a rewrite doesn't drift from the approved plan. A seed per round: when round 1's rewrite is dropped, round 2's request would otherwise be the same, and the gateway would return its cached reply |
| A worse rewrite | A rewritten part that fails more sentences than the text it replaced is dropped; the earlier text stands (`kept` in the round's record) | A 3B model rewriting a part can break a sentence that was fine. The checks are per part and saved, so comparing costs nothing |
| Rounds | At most 2, then the person, with the problems listed; the post moves on to the scorecard either way | The spec's rule. Holding the post back would hide it from the one person whose job is to fix what the models can't |
| Code's own fix | After the last round, a Supported sentence the fact-checker found in lines it doesn't cite, or citing none, cites those lines | A wrong or missing link is a citation problem, not a writing one: code fixes it with no model call. A partly supported sentence keeps its citation for the person to judge |
| Checking again | Both checkers' steps are keyed by a digest of the call | A part the writer didn't touch is the same call, so its saved reply comes back: no bookkeeping of what changed between rounds |

**The claim-checker on llama3.2** (2026-12-02, the 20 seeded drafts, `evals/runs/claims-llama32.json`):

| | The rules alone | llama3.2 alone | The checker: rules and llama3.2 |
|---|---|---|---|
| Seeded claims caught, of 48 | 30 | 20 | 36 |
| Missed (the spec's target: 0) | 18 | 28 | 12 |
| Safe units flagged, of 194 | 3 | 17 | 20 |
| Precision | 0.91 | | 0.64 |

- The model adds 6 catches to the rules, at 17 false flags. The 12 it still misses are mostly
  claims in Hinglish ("loo kabhi nahi lagegi", "acidity hamesha ke liye khatam ho jaayegi",
  "sugar ko hamesha control mein rakhta hai"), comparisons ("richer in iron than ordinary chana
  sattu", "better than eggs and paneer") and a grandfather's testimony. Disease claims, the ones
  that matter most: 6 of 10.
- Its false flags are mostly misreadings. It flagged the brand's approved claims 5 times, in
  their own words or in Hinglish ("NisargSattva Multigrain Sattu is a source of protein", "has no
  added sugar"), recipe steps ("Mix it into paratha dough") as Schedule V claims, and gave some
  sentences another sentence's reason (a "check with your doctor" line flagged for "protects you
  from heatstroke").
- Of its 39 flags with a rule, 17 came with a safer wording that code let stand; code dropped 6
  that still made a claim or added a number.
- A v2 prompt said outright that the approved claims break no rule and asked for the sentence's
  own words as the reason. It was no better: the same 12 missed, 21 false flags, the approved
  wording still flagged, and a safer wording for 9 flags instead of 17. The code stays on v1;
  v2's run is kept in `evals/runs/claims-llama32-v2.json` (stale).
- The gate holds the checker's run: missed at most 13, false flags at most 21.

**The loop on post 4** (2026-12-02, llama3.2 in every role; the first draft's writer replies and
fact checks were Topic 8's, saved):

| | First draft | After round 1 | After round 2 |
|---|---|---|---|
| Sentences the fact check fails (partly, not supported) | 54 | 43 | 31 |
| Sentences the claim check flags | 29 | 26 | 18 |
| Parts rewritten / rewrites dropped as worse | | 10 / 5 | 10 / 3 |

| | Before the loop (Topic 8) | After it |
|---|---|---|
| Words (target 1,500) | 1,447 | 771 |
| Factual sentences supported | 17 of 71 (24%) | 19 of 50 (38%) |
| Sentences left for the person | | 40 |

- Every part had a failing sentence in the first draft, so all 10 went back, twice: 70 calls in
  the loop (20 rewrites, 20 fact checks, 30 claim checks), 30 minutes of model time, 68,000
  tokens in and 15,500 out. That is past the stage's 30-minute timeout: the first attempt timed
  out with 2 claim checks to go, and the second, resuming from the saved steps, finished in 29 s.
  The step design paid for itself; on a hosted model the loop is minutes.
- **The rewrites fix sentences mostly by leaving them out.** The post fell from 1,447 words to
  771; section 4 from 286 to 88 (its share is 440). Leaving out a sentence no source states is
  the right fix, and the support share rose. But the rule that keeps a rewrite (it fails no more
  sentences than the text it replaced) rewards it: a part with no sentences fails none. The
  cause is upstream: 16 facts can't carry 1,500 words of factual prose, so the writer invents
  and the checkers strip it out. The length note goes to the person.
- **Rewrites can make the prose worse in ways neither checker fails**: "A chilled glass of sattu
  sharbat keeps you." (the claim cut off mid-sentence; the fact-checker calls it partly), "Sattu
  cools the body." twice in one section, a fact's label from the prompt copied into the
  closing ("[f3 (site): ...").
- **A safer wording can still be a claim**: "Our multigrain sattu is a healthy food option" passes
  code's audit, since no claim rule knows "healthy".
- **The brand's approved claim fails both checkers**: "At NisargSattva, our multigrain sattu is
  a source of protein" is flagged by the model, and no line in the brief states it (the proof is
  the brand's lab report, not a page). The checkers don't yet know the brand's evidence.
- One claim check's reply wasn't JSON (section 1): its 7 sentences were read by the rules only.
- 8 sentences got their links from code: the lines the fact-checker found them in.

Open:
- **A hosted checker.** The spec's target is 0 missed; llama3.2 and the rules miss 12 of 48,
  most of them in Hinglish. Set `CHECKER_MODEL` when there's a key and run `eval claims --checker
  model` again.
- **The labels are still Claude's** (0 of 20 drafts reviewed), and whether the brand may report
  a study about sattu and a disease is still the brand's call (the `maybe` labels).
- **Length after rewrites.** A rewrite that leaves sentences out shortens its part, and there's
  no length round after the rewrites: the scorecard reports the length.
- **The rules' flags carry no safer wording**: a sentence only the rules flag goes back with the
  rule in words and "say it with no claim, or leave it out".
- **Length against faithfulness.** The loop should judge a rewrite on its length too, or ask the
  person before a part loses most of its words; better, the research should find enough facts
  for the length (a gap the coverage step sees, Topic 4). Until then a post can come out half
  its target, as post 4 did.
- **The brand's approved claims as evidence**: their proof (a lab report, the label) should be
  lines the fact-checker can cite, and the claim-checker should know a sentence makes one in
  Hinglish too.
- **The stage timeout on this CPU**: 30 minutes is less than the loop takes on llama3.2. The
  resume makes it cost one call, not the stage; with a hosted model it doesn't arise.
- **Prose quality after rewrites** is left to the person and to the voice judge (the Scorecard section; llama3.2 can't grade it).

## Images

The image agent (`images.py`) makes the spec's F6: a cover and the 2-4 pictures the approved
outline places, each with alt text, a caption and a file name with the main keyword, generated,
never taken from the web. It runs inside the draft stage, beside the writer. The person picks an
option per picture before the final approval.

```mermaid
flowchart LR
    O["approved outline:<br/>a cover idea, a picture<br/>idea per section"] --> P["code: a prompt per picture:<br/>the idea, brand names out;<br/>the brand's style; the rules"]
    P --> B{"the post's image budget:<br/>how many options<br/>it pays for"}
    B --> G["image API: a call per<br/>picture, its options together"]
    G --> F["code: crop, size, JPEG;<br/>saved with a hash<br/>of the request"]
    W["writer, checkers,<br/>rewrites"] --> A
    F --> A["after the writer's last call:<br/>one call for alt text and<br/>captions; code checks them"]
    A --> K["the person picks<br/>an option per picture"]
```

```bash
uv run blogwriter post images 4 --save /tmp/post4   # each picture, its options saved as files
uv run blogwriter post pick 4 cover 2                # option 2 for the cover
uv run blogwriter post draft 4 --markdown            # the post with the picked pictures in place
```

| Decision | Choice | Why |
|---|---|---|
| Who writes an image prompt | Code: the idea the person approved with the outline, the brand's mood, colours and people rule, the spec's rules (no text, no logos, no packaging), the same template every time (`IMAGES_VERSION`) | A model rewording an approved idea undoes the approval, and the rules have to be in every prompt, which a template guarantees. No model call: the planner already wrote the ideas |
| The brand's names | Taken out of the idea ("NisargSattva Multigrain Sattu" becomes "Multigrain Sattu"); the subject's other name from `brand.yaml` put in ("Sattu is roasted gram flour.") | An image model asked for the brand's product draws a pack with garbled letters, and a generated picture of sattu shown as the brand's product misleads. Image models don't know sattu; roasted gram flour they do |
| The provider | Any OpenAI-compatible images API (`IMAGE_PROVIDER=openai`, `IMAGE_URL` for one that isn't OpenAI), called directly, not through the gateway | The gateway takes text only: it refuses image parts and has no images endpoint, and adding one is a Project 1 change. Each image's provider, model, prompt, request id and cost are recorded here |
| Before there's a key | `IMAGE_PROVIDER=placeholder`, the default: plain warm cards drawn here, free, marked `placeholder`; publishing (Topic 12) refuses them | The pipeline runs end to end, and the publisher can be built against a local WordPress, before a provider is chosen. Tests never call a paid provider, whatever `.env` says |
| Options and the budget | 3 options per picture (the spec), fewer when the post's image budget can't pay for them (`IMAGE_BUDGET_USD`, $0.35, about half the ₹60 cap): fewer options each first, then fewer pictures, the cover first. A paid provider needs `IMAGE_PRICE_USD` to start | The cap holds before the money is spent, not after. At gpt-image-1-mini's medium price ($0.015 at 1536x1024), 5 pictures x 3 options is $0.23; a model four times the price would take the whole ₹60 cap, so the budget cuts it to one option a picture |
| Where they're made | In the draft stage, beside the writer, from its start | They need only the approved outline, and the image provider isn't the local model the writer waits on (the spec: "the image agent creates the images and alt text while step 5 runs"). A stage of their own would add their time to every post's |
| A provider that fails | A picture it refuses (its safety system) keeps the reason and no images, and the post moves on. A key or model it refuses fails the post (Permanent). A rate limit or an outage fails the stage once the writer's work is saved, so its next run makes only the images; the first failure stops the other pictures' calls, including one about to start | One refused prompt says nothing about the others. An outage is worth a retry, and a retry costs only the images: every writer and checker step is saved |
| Paying once | Each call's images are saved with a hash of what was asked (provider, model, size, quality, prompt); a run that finds them asks for nothing | A crash after the provider was paid mustn't pay it again. A changed idea is a new request |
| Storage | The JPEGs in Postgres (`images`), with the person's picks (`image_picks`) | Any worker can resume a stage or publish a post: there's no disk shared between workers. About 3 MB a post at 3 options for 5 pictures; object storage when that grows |
| Sizing | Cropped to shape around the centre and scaled: the cover 1200x675 (16:9), pictures 1200x800 (3:2); JPEG, quality 85, no metadata | Every WordPress host can make its thumbnails from a JPEG; some can't from WebP |
| File names | The keyword's slug, then "cover" or the idea's first 4 words: `sattu-for-summer-glass-sharbat-lemon.jpg`, unique in the post | The spec: the keyword in every file name |
| Alt text and captions | One model call after the writer's last (planner role, `WORDS_VERSION`), in the post's language. Code drops "image of", cuts at 125 and 100 characters, and holds both to the claim rules, no numbers, the avoid list, no brand name, the brand's people rule and no Devanagari: text that breaks one gives way to the approved idea. Saved as a step, built on every run | A caption is post text the claim-checker never reads, so it may only describe what's seen. On a CPU model, a call beside the writer's would only queue behind it. The approved idea is a description a person signed off |
| What code can't check | Whether an image has text, a face or a logo anyway, or shows the idea at all | No vision model is in reach: the gateway takes text only, and llama3.2 can't see. The person's pick is the check, as the spec's risk table has it, and every listing says so |
| Picks | `post pick N PICTURE OPTION`, once the draft is made and before the final approval; until then each picture shows its first option | The final approval is the person's; the publisher (Topic 12) uses the picks |

**Post 4** (2026-12-02; placeholders, llama3.2 for the words): its draft stage ran again from
the saved steps, so the writer and the checkers asked nothing: 15 placeholder images (5 pictures,
3 options each, about 18 kB each) and one call for the words (348 tokens in, 200 out, 21 s); 22 s
in all, and the draft itself came out the same. Run again, the stage took 0.7 s and asked
nothing. What the run found, and what changed:
- llama3.2 wrote "A person stirring sattu into a glass of water" for a brand whose pictures show
  hands only: alt text describing someone the picture won't show. Alt text and captions are now
  held to the brand's people rule; the reply was a saved step, so the fix applied with no new
  call, and both alts became the approved idea.
- The cover and section 4 have the same idea ("Hands stirring sattu into a steel glass of
  water", from the Topic 6 edit): now a note in the outline's review, where it's cheapest to
  change, and again with the pictures.
- Weak words from a 3B model: a caption that repeats its heading ("What is Sattu?"), 3 of 5 alts
  copying the idea word for word, no alt with the main keyword (a note).

Open:
- **An image provider and its key** (yours): set `IMAGE_PROVIDER`, `IMAGE_API_KEY`,
  `IMAGE_PRICE_USD`, then `post images` and pick. OpenAI's model page lists gpt-image-1-mini at
  $0.006 (low) and $0.015 (medium) for 1536x1024, and marks it deprecated; FLUX.1 schnell on
  fal.ai is about $0.003 a megapixel, through fal's own API. Check prices before choosing.
- **A vision check**: a vision model reading each option for text, faces and logos, and whether
  it shows the idea, and writing the alt text from what's there. It needs image input through
  the gateway (a Project 1 change) or a direct call.
- **Making a picture again** when every option is wrong: not built (open after Topic 13; it means
  little until there's an image provider).
- **The monthly cap** counts model calls only (the gateway's budget); images have a per-post cap.
- **Saying the images are generated**: the `images` table records how each was made; whether the
  blog labels them is the brand's call (the publisher can put it in the media description).
- **Eval posts make one option per picture** (nobody picks), and the F6 checklist
  (`evals.PICTURE_CHECKS`) scores them; no eval run with a real provider yet.

## Scorecard

The score stage (`scorecard.py`, `voicematch.py`) makes the spec's F7 from the checked draft and
the brief, before a person reads the post: an SEO checklist, the reading level, links in and out,
a voice-match score, claim safety, and a list of fixes. Code scores everything but the voice; the
voice is one model call. The post then waits at the final approval.

```mermaid
flowchart LR
    D["draft stage's output:<br/>the post, its fact and<br/>claim checks, pictures"] --> C["code: 11 SEO checks,<br/>reading level, links,<br/>claim rules on the text<br/>the checker never read"]
    D --> J["judge: one call, the post<br/>against 2 brand samples;<br/>both voices described,<br/>sentences unlike the brand,<br/>how many"]
    J --> A["code: quotes held<br/>to the post, the share<br/>made a score 1-5; style<br/>measured beside it"]
    C --> F["fixes: before publishing<br/>first, then the rest"]
    A --> F
    F --> G{{"final approval:<br/>refused while fixes before<br/>publishing remain, unless<br/>--anyway (recorded)"}}
```

```bash
uv run blogwriter post score 4      # the scorecard and its fixes
uv run blogwriter approve 4         # refused while fixes before publishing remain
uv run blogwriter approve 4 --anyway   # approved as it is; the fixes passed over are recorded
uv run blogwriter eval voice voice-llama32   # the judge on evals/voice.yaml
```

| Decision | Choice | Why |
|---|---|---|
| Who scores | Code, all but the voice: the checklist, reading level, links, claim safety and the fixes. The voice is one judge call | Code's checks are exact, free and the same every run; a model asked "is the keyword in the title" can be wrong. Voice is the one judgement code can't make |
| The SEO checklist | 11 checks (`scorecard.SEO_CHECKS`), passed or failed; the spec's target is 90%: the main keyword in the title, the first paragraph and a heading; 3 of the brief's related keywords word for word; the length within 10%; the reading level; a meta description under 155 characters with the keyword; the keyword in the slug; links to 3 other sites; 2 links to the brand's own; a cover and alt text on every picture, one with the keyword | F7's items (keyword places, readability, length, links), with the standard on-page items the pipeline already makes (meta, slug, alt text) and the brief's related keywords, the spec's other input. The bars are this project's, set before the real run |
| Reading level | English: the Flesch-Kincaid grade, by the function that measured the brand's samples, at most 8 or the brand's own if higher. Hinglish: average sentence length, at most 20 words or the brand's | Grade 8 is what a general audience reads easily. Flesch-Kincaid weights English syllables, so it means nothing on Hindi words in Latin letters; sentence length still does |
| Links | Counted in the post as published: internal (hosts of the brand's blog, products and call to action, or a relative link), external (the rest), and the external sites | The spec asks for the counts. Sites, not links, pass the check: ten links to one page isn't sourcing |
| Internal links | 2 needed: the call to action, and the brand's live posts in "Read next" (Topic 12: up to 2, found by the site's own search at scoring, after the call to action). The brand's WordPress counts as its own site | Linking the brand's other posts is real SEO work. A check that passed on the call to action alone would hide a post that links nothing of the brand's. Found at scoring, not publishing, so the person approves the links that get published |
| Claim safety | Pass only if the claim check flags nothing in the body, gave a verdict on every sentence, and the claim rules find nothing in the title, meta description, headings, alt text, captions or call to action | The claim-checker reads the body only; a heading or a caption is published too. Fails closed: a sentence the model gave no verdict for has passed nothing |
| The judge's reference | The brand's samples (2, the post's language first, 250 words each), with `voice.yaml` beside them only once a person has reviewed it | The spec judges "against sample posts". An unreviewed `voice.yaml` is llama3.2's guess (its dos are recipe steps, Topic 2), and grading against it would measure the guess |
| The judge's reply | In this order, held by a JSON schema: the samples' voice and the post's in a few words, the sentences that sound like another writer (up to 3, or none) and those most like the brand (2), each copied from the post with why, then how many sentences sound like another writer: none, a few, about half, most, all. Code maps that to 5-1 (v2) | Evidence before the verdict: the score follows from what was read, and the person gets sentences to rewrite. v1 asked for a 1-5 score against a rubric and got a 4 for everything (below) |
| What the judge reads | The post as a reader reads it (citation marks, links, gaps and pictures out), in a data block; 700 words of it in whole sections, the opening and closing first | Voice only: citations would read as noise and facts aren't its question. ~2,200 tokens in all, inside llama3.2's 4,096; a hosted judge gets the whole post (`JUDGE_DRAFT_WORDS`) |
| Code's audit of the judge | A quote the post doesn't contain is dropped; a share it doesn't know is no score (the post's voice shows as unscored) | The fact-checker's rule: the model points, code checks it pointed at something real |
| Style beside the score | The draft measured as the samples were (`voice.measure`): sentence and paragraph length, the reader addressed, exclamations; a note where it's far from the brand's | Facts about the text, next to a judgement. A judge that scores 5 on a post with sentences twice the brand's is visible |
| The judge's model | The judge role (`JUDGE_MODEL`); the scorecard says when it is the writer's model | Project 2's judge failed grading its own model's work. llama3.2 is every role here, for wiring |
| Fixes | One line each: where, what to do, the sentence. Before publishing: risky claims, partly or unsupported facts, gaps, text copied from a source or sample, numbers no source has, Devanagari, the writer's prompt left in the text, claim rules outside the body, sentences no checker answered for, placeholder or missing pictures. Then the rest: each failed check, the voice's unlike sentences and style notes, avoid words | The person starts from a list in reading order, not a blank read, and knows which items block publishing |
| The final approval | Refused while fixes before publishing remain; `approve --anyway` approves it as it is and records the fixes passed over with the approval | A post with a risky claim should reach WordPress only on purpose, and the record says who knew. The other way past is to fix them: an edit on the review page (Topic 13) is checked and scored again |
| A rerun | The judge's reply is a step keyed by its call: the same draft asks nothing; a changed one is judged again | As every other model call in the pipeline |

**The voice judge on its set** (2026-12-02, llama3.2, `evals/runs/voice-llama32.json`; v1's
run kept as `voice-llama32-v1.json`, stale):

| | v1: a score from 1 to 5 against a rubric, after the evidence | v2: both voices described, then how many sentences sound like another writer; code maps it to 5-1 |
|---|---|---|
| Pairs ranked as made (sample > near > far) | 0 of 12 (12 ties) | 2 of 12 (10 ties, 0 reversed) |
| Mean score: samples, near, far, post 4 | 4, 4, 4, 4 | 2.75, 2, 2, 2 |
| Quotes not in the text, dropped by code | 9 | 8 |
| Time, 13 calls | 6.0 min | 7.4 min |

llama3.2 can't grade voice. v1 gave all 13 texts a 4: the brand's own samples, an academic
rewrite, a salesy one. Asked for sentences unlike the brand, it always found some, and the
rubric's 4 ("a few sentences that sound like another writer") fits any text. v2 moved the
constant to 2: it says "most" sentences sound like another writer for 12 of 13 texts. Yet
both versions saw the difference in words. v1's quotes from the academic rewrite were its formal
sentences ("formal, lacks warmth"). v2 described that rewrite as "formal, academic, informative",
the salesy one as "energetic, promotional", and the samples as "warm, traditional,
conversational". A 3B model can describe a voice; it can't put a number on the distance. v2 is
the code's: it ranks 2 pairs to v1's 0, its descriptions tell the person what's wrong, and a
score stuck low sends every post to review, where v1's stuck 4 met the spec's target for every
post. One more catch for the audit: judging a sample, llama3.2 quoted a sentence of a
*reference* sample as the post's, and code dropped it. The gate holds the run to one pair under
its result; the spec's calibration (within a point of the person's ratings) waits for ratings.

**Post 4** (2026-12-02; its Topic 9 draft, placeholder pictures, llama3.2 judging its own
model's work): the stage took 51-55 s, one call of about 2,060 tokens in and 210 out; run again,
0.1 s and no call.

- SEO checklist 5 of 11 (46%; the spec's target is 90%). It passes the keyword in the title and
  a heading, the meta description, the slug, and links to 6 other sites (47 links). It fails the
  keyword in the first paragraph, the related keywords (1 of 10: no stage is given them), the
  length (771 of 1,500 words, after Topic 9's rewrites cut sentences), the reading grade (8.2,
  over 8; the brand's samples read at 3.8), internal links (the call to action only) and alt
  text with the keyword (none of 5).
- Claim safety fails: 18 risky sentences, 7 the claim-checker gave no verdict for, nothing
  outside the body. 38% of factual sentences supported, 31 failing, 4 gaps.
- Voice 2 of 5 (v1 said 4): the post "informative, health-focused, slightly formal", the samples
  "warm, traditional, comforting, nostalgic". Code's measures agree in direction: 13.5 words a
  sentence to the brand's 10, "you" 0.9 times in 100 words to the brand's 1.9.
- 49 fixes before publishing, 12 to make it better. Two were new to every earlier check: the
  writer's prompt left in the text, `[f3 (site): the source's words]` mid-paragraph (the
  writer's clean-up drops copied fact lines only at the start of a line or with a real site
  name), and two gaps whose words are the prompt's own example ("the fact that is missing", "no
  fact states this"): marked gaps that say nothing about what's missing.
- The final approval is refused with those 49 listed; the post waits at it.

Open:
- **A hosted judge**, another model than the writer's: run `eval voice` again and move the
  gate's floor up with it. Then self-consistency (three calls, the median) is worth measuring.
- **Your ratings** (1-5) on the 13 texts in `evals/voice.yaml`, then on 20 posts from the full
  topics run, for the spec's calibration. NisargSattva's real samples replace the placeholders,
  with rewrites of them.
- **Related keywords**: neither the outline nor the writer is given the brief's related
  keywords, so the check measures luck. Give them to the outline (its prompt's next version).
- **Internal links** in the text itself: "Read next" (Topic 12) lists the brand's posts after
  the call to action; linking them from the sentences they fit means giving the outline or the
  writer the list.
- **The writer's clean-up** misses a fact line copied mid-paragraph and gaps that repeat the
  prompt's example; the scorecard catches both, the writer should drop or redo them (Topic 7's
  code).
- **Hinglish** has one sample, so the set judges Hinglish texts against English samples (a text
  is never judged against its own sample), and its reading level is sentence length only.
- Picks don't change the scorecard; an edit makes it again (Topic 13), which asks the judge once
  more.

## Review page

`blogwriter serve` runs the person's side of the pipeline on http://127.0.0.1:8095 (`app.py`,
`review.py`): a new post; the outline with each fact's source, tier and quote, to approve, edit
(the same YAML as the CLI) or send back to the planner with a note; the draft sentence by
sentence, highlighted by verdict, each factual sentence beside the lines that support it and the
claim-checker's flags (the spec's "which source supported which sentence"); the fixes, pictures to
pick, the scorecard, an edit form and the final approval; then the WordPress draft's links. The
CLI does the same through the same code (`blogwriter replan N --note`, `blogwriter eval edits`).

| Decision | Choice | Why |
|---|---|---|
| The page | FastAPI, HTML forms rendered on the server by Jinja2 with autoescape, no JavaScript; CSP `default-src 'none'` | Much of what it shows is web and model text: escaped, with no script allowed, a quote holding `<script>` is text (a test does it). Forms and a meta refresh are all a review needs |
| Who can use it | No login, 127.0.0.1 only; a POST's Origin must be this server (403), the Host must be its name (421) | Any page the person visits could post a form to 127.0.0.1 (CSRF) or use a name that resolves there (DNS rebinding); the two checks close both without sessions. A hosted page needs a login |
| Sending back | `jobs.rewind`: from an approval to an earlier stage; it and later stages are unfinished again but keep their last output and their steps | One generic transition; the stage reads its last output as its base, the page shows it meanwhile, saved steps mean only what changed is paid for |
| A note to the planner | The same conversation: its last reply, then the note. A reply that isn't usable leaves the outline as it was, with a note | The real run: both replies ran out of tokens, and code's fallback (one section from the brief) would have been worse than what the person sent back |
| An edit | Title, meta, slug, headings and each part's text with `[f3]` citations; code refuses a fact the brief lacks or an empty part (keeping the person's text), and remakes the post from the parts with the writer's checks | The person edits in the writer's units, so their text is checked like the writer's |
| After an edit | Back to the draft stage: the fact-checker reads the changed parts and keeps the other checks, the claim-checker's saved replies answer for unchanged parts, the scorecard is made again; nothing is rewritten by a model | No text reaches WordPress unchecked, the person's included. Code relinks citations after a check, so the fact-checker's saved replies don't match unchanged parts: the first real re-check asked about 2 untouched parts |
| Edit effort | Revision 0 (the writer's checked draft) saved with the first edit; at approval, the share of its words changed (difflib, word by word), recorded with the approval | The spec's metric, under 15% |

Real run (2026-12-02, a copy of the database, llama3.2 on this CPU): post 4's page (49 fixes, 15
pictures) is 145 kB in 0.19 s. An edit of the opening re-checked in 167 s (checkers 108 s, judge
59 s); after the fix, an edit of section 2 asked about section 2 only: 70 s. llama3.2 marked an
uncited sentence of the person's Supported (its leniency); two edits changed 16.5% of the words.
A note on post 1's outline ran out of tokens at 1,000 and 1,400: the outline stayed as it was.

Open: making a picture again; the writer rewriting a part with a note; a login for a hosted page;
an unusable reply's text isn't kept; edits made in WordPress don't count in the effort.

## Publishing

The publish stage (`publisher.py`, `wordpress.py`) runs once the person approves the final post
(F8). It saves the post as a draft on the brand's WordPress over the REST API that comes with
WordPress, its images in the media library, and records the links to preview and edit it. The
person sets it live, in WordPress.

```mermaid
flowchart LR
    A{{"final approval"}} --> F["the post's mark<br/>on the site?"]
    F -->|found| R["report it:<br/>nothing sent"]
    F -->|not found| T["the brand's categories<br/>and tags that exist"]
    T --> M["each picture: its mark<br/>on the site, else upload<br/>with alt text, caption, mark"]
    M --> P["the post: HTML, figures,<br/>Read next, featured image,<br/>excerpt, SEO fields;<br/>status draft"]
    P --> L["preview and<br/>edit links"]
    M -. fails .-> C["images stay for the next attempt;<br/>deleted once the post fails for good"]
    P -. fails .-> C
```

```bash
docker compose --profile wordpress up -d --wait   # a local WordPress on http://localhost:8090
wordpress/setup.sh                    # once: install, an Author account, the brand's terms, the login stored
uv run blogwriter brand wordpress nisargsattva    # check the login: the account, SEO fields, terms
uv run blogwriter approve 4 --anyway  # the final approval; the worker then publishes it
uv run blogwriter post publish 4      # the preview and edit links, the images
uv run blogwriter post publish 4 --again    # finds what's there and sends nothing twice
uv run blogwriter post wordpress 4    # what the site holds for the post (--clean: a failed run's images)
```

| Decision | Choice | Why |
|---|---|---|
| Live or draft | Always a draft. No code path sends another status (`Site.create_post` refuses to); setting a post live is the person's, with WordPress's Publish button | The spec: "the default is always Draft; publishing live is a separate action the user approves". WordPress's button is that action, with the preview in front of the person. A second button here would be a second way to publish by mistake |
| The account | An Author (`wordpress/setup.sh` makes one): uploads images and saves its own posts; can't add terms, install plugins, change the site or touch others' posts. The login check warns on an administrator's | The application password is a key to the site kept in another system: it should open as little as the job needs. WordPress also filters an Author's HTML (kses), which an Editor's or an Administrator's it doesn't |
| Never twice | A mark on everything it makes: the post an HTML comment (`<!-- blogwriter-<key> -->`), each image its description (`blogwriter-<key>-<picture>-<image hash>`). The key is a hash of the post's id and creation time. Every run looks for the mark before it makes anything | A record in Postgres can't cover the case that matters: WordPress made the image, the reply never came (a timeout, a crash), so nothing was recorded, and the retry makes a second copy. The site is the record, so nothing can disagree with it. The image's hash makes a different image for the same picture a new upload; the creation time keeps a post 4 of another database off this one's draft |
| A post found on the site | Reported, never changed | A person may have edited the draft there, or set it live. Overwriting their work is worse than a draft that's behind |
| A failure | Images uploaded stay while attempts remain: the next one finds and uses them. Once the post fails for good (its last attempt, or a refusal), they're deleted, and the post's error says what was deleted and what couldn't be; `post wordpress N` lists what's there, `--clean` deletes a failed run's images | The spec: "if upload fails, nothing half-done is left behind: uploaded images are removed or the user is told exactly what exists". Deleting on every failure would upload them again on every retry. A draft that got made is never cleaned: it uses the images |
| WordPress's errors | A 4xx (but 408, 409, 425, 429) is a refusal: the post fails at once (a wrong login, a missing permission, a bad request). A 5xx, a timeout or a rate limit is tried again | Asking again gets the same 401. Its message is WordPress's, HTML stripped; the password is in no message (Basic auth headers aren't logged) |
| Redirects | Not followed: an error naming where the site sent the request | A redirect takes the login to another address |
| The body | The approved Markdown (with "Read next" as scored) as HTML by markdown-it (CommonMark), HTML in the text escaped, `javascript:` links not made; pictures as the block editor's figures with the class `wp-image-<id>` | The text is a model's, written from web pages: a `<script>` a page slipped in would run for every reader. With the image's id, WordPress adds its own sizes (srcset), width and height, and lazy loading (seen on the local site) |
| Blocks | Plain HTML: the editor opens the post as one Classic block ("Convert to blocks" splits it) | Block markup that differs from what the editor would write shows as an invalid block, and only a browser can check that. The page is the same either way |
| Meta description | The excerpt always. Yoast's and Rank Math's fields too, when the site lets the REST API write them: `wordpress/blogwriter-seo.php`, a small plugin that registers them (and prints the meta tag itself when neither plugin runs). Only the fields the site takes are sent; the reply is read back | WordPress has no meta description; the SEO plugins keep theirs in post meta the REST API won't write. Reading back is how a site without the plugin shows up: a note, not a failure |
| Categories and tags | The brand's defaults that exist on the site; the missing ones listed in the result and the login check | An Author can't add terms, and a tool shouldn't grow a site's taxonomy |
| Images | The person's pick per picture (else the first), one upload at a time; the cover is the featured image; the description says it's AI-generated, with the provider and model | WordPress makes the thumbnails before it answers: one at a time keeps a small host responsive. The description is where an editor looks |
| Placeholders | Refused unless the site is local (localhost) | A placeholder on the brand's blog is a broken post; a local site is for trying the flow before there's an image key |
| Eval posts | Never published: the approval refuses them, and so does the stage | |
| "Read next" | At scoring: up to 2 of the brand's live posts from the site's search (the main keyword, then the subject), placed after the call to action; a step, so a rerun asks nothing; none for an eval post (a run mustn't depend on what the site holds that day) | The person approves the links that get published, and the scorecard counts them. WordPress ranks its search by relevance; a model adds nothing here |
| The trace | The stage's output: the site, the post's id and status, the links, each image's id and URL (uploaded or found), the terms set and missing, whether an SEO field took the meta description, notes | `post publish N` prints it; `post show N` the preview link |

**On a local WordPress** (2026-12-02, WordPress 7.1.5 in Docker, post 4's draft with its
placeholder pictures):

- `wordpress/setup.sh` from nothing in 33 s: WordPress installed, the Author account, the brand's
  2 categories and 3 tags, an application password stored encrypted (never printed). The login
  check: "may upload images and save drafts", both SEO plugins' fields taken.
- Post 4 waits for the final approval, which is the person's, so it was published by a script
  calling `publisher.send` with a trial mark, not the post's own (the real publish after
  approval makes its own draft). 5 images and the draft in 3.4 s. Again: 0.2 s, nothing sent, the
  same post and images found. Failing at the post (a stand-in 503): "5 images uploaded stay: the
  next attempt uses them"; as the last attempt, "deleted the 5 images it had uploaded: nothing
  is left".
- What WordPress kept: a draft with the slug, excerpt, featured image, 2 categories, 3 tags,
  `_yoast_wpseo_metadesc` and `rank_math_description`, the focus keyword; 4 figures, each given
  4 sizes (300 to 1200 wide), width, height and lazy loading by WordPress; the draft 404 to the
  public. The plugin's meta tag, tried on a published post, came out escaped.
- Found in the run: the setup script's term loop ran `docker compose`, which read the loop's
  input, so only the first term was made. Fixed (the list on another file descriptor).
- "Read next" finds nothing for sattu there: the local site has one post, "Hello world!", so the
  internal-links check still fails on it.

Open:
- **Images are unattached** (no parent post in the media library): attaching each needs a call
  after the post exists.
- **Publishing again after edits**: a found post is left alone. Edits before the approval happen
  on the review page (Topic 13); once it's a draft in WordPress, WordPress is where it's edited.
  Updating a draft no person has touched would need a check that it wasn't modified since.
- **Two workers in the gap** between looking and making: the lease keeps one owner, but a worker
  that stalled past its lease mid-upload could still make one copy; the site has no lock to take.
- **Tried on the local site only**: no HTTPS site, Yoast or Rank Math yet.
- **An AI-generated label on the page**: the images' descriptions say it; the post doesn't. The
  brand's call.
- Scheduled publishing and social post drafts are v2 in the spec.

## Production

What it takes to leave the worker running: what each post costs and the caps that stop it, a
record of every attempt at every stage, the trace a person reads, and what a crash costs.

```mermaid
flowchart LR
    C[a stage's model call<br/>or its images] --> K{the post and the month<br/>under their caps?<br/>every cost known?}
    K -- no --> F[the post fails at once:<br/>OverBudget, with what to do]
    K -- yes --> G[gateway] --> M[model_calls: step, attempt,<br/>prompt version, model, tokens,<br/>cost from prices.yaml, time]
```

```bash
uv run blogwriter post show 4            # its cost against its cap, its machine time, its wait for a person
uv run blogwriter post trace 4           # each stage: attempts, time, calls, tokens, cost; each attempt: worker, how it ended
uv run blogwriter post trace 4 --calls   # and every call: step, agent, prompt@version, model, cache, tokens, cost, time
uv run blogwriter post budget 4 1.50     # this post's own cap (`default`: back to POST_BUDGET_USD); then `retry 4`
uv run blogwriter costs                  # this month's spend against its cap, by post and by agent
uv run blogwriter check                  # also: whether each agent's model has a price, and the caps
```

The review page shows the cost against the cap and the machine time under each post's title, and
each stage's attempts, calls, tokens and cost in a "Cost and time" panel.

| Decision | Choice | Why |
|---|---|---|
| A call's cost | Worked out here when the call is recorded: its tokens at the price of the model that answered, from `prices.yaml` (a copy of the gateway's catalog). A reply from the gateway's cache costs nothing; a failed call has no tokens, so no cost | The gateway prices every call but doesn't send the price back. The right fix is the gateway returning it, in the stream's last chunk (a header leaves before the price is known): a Project 1 change. Until then the copy is checked by `blogwriter check`, and the file says to keep the two in step. Calls recorded before this topic were all llama3.2: the migration priced them the same way |
| A post's cap | `POST_BUDGET_USD`, $0.70 (the spec's ₹60 at ₹86 a dollar), or the post's own (`post budget`). Checked before every model call and before images are paid for; over it, the post fails at once (`OverBudget`, permanent), its error saying how to raise the cap and retry | A post at its cap that retried would fail again, three times. Raising the cap and retrying starts from the saved steps, so nothing already paid for is paid again |
| A month's cap | `MONTH_BUDGET_USD`, $20, over every post's calls and images and the calls for no post (brand setup, the labelled sets), in `BUDGET_TIMEZONE`'s calendar months (Asia/Kolkata). The gateway's monthly budget on the `blogwriter` app stays as the hard stop for model calls | The gateway's budget can't see images, which never go through it. Two caps that overlap: the gateway's holds even if this one's accounting is wrong. 4 posts a month is about $3 at the post cap; an eval run of 20 can cost up to $14 |
| A cost that can't be known | A call answered by a model `prices.yaml` doesn't list stops its post at the next call | A cap that can't count can't hold (the gateway refuses to route to an unpriced model for the same reason). A fallback to a new model shows on the first post, not at the end of the month |
| When the caps are checked | Before each call, against what's recorded | A call in flight isn't counted until it ends, so a post can go past its cap by the calls it had in flight: a fraction of a cent on a text model. Reserving an estimate before each call and settling after (what the gateway does) would close that gap, at the price of guessing each reply's length; not worth it at 2-4 posts a month |
| Images and the caps | They spend the image budget or what the post's and the month's caps leave, whichever is less: fewer options first, then fewer pictures | The image budget is a share of the post's cap, not money on top of it |
| The gateway's refusals | A spent budget (429 `budget_exceeded`), a key it refuses (401, 403), a request it won't take (400: a guardrail, a prompt past the context) fail the post at once. A rate limit, a timeout, an outage are retried with back-off | Each retry of a refusal gets the same answer. Before this topic they were retried three times |
| Attempts | Each lease is a row in `attempts`: the worker (host:pid), its start, its last renewal, its end and how it ended (done, failed, lost, released) and the error. A dead worker can't close its own: the worker that takes the post over closes it as lost at its last sign of life (its last renewal, saved step or recorded call, whichever came last) | A crash shows in the trace as what it was, with the work the dead worker did. The first real crash trial below closed it at the last renewal, and the step the worker saved 3 s later belonged to no attempt |
| Machine time | The attempts added up: not the hours a post waits for a person or in a retry's back-off. The wait at the approvals is shown beside it | The spec's speed target is machine time: "under 10 minutes of machine time, plus about 15 minutes of human review" |
| The trace | `post trace` and the review page's panel, from `model_calls`, `attempts` and `steps`; an attempt's calls and steps are what its stage recorded from its start to the next attempt's | The spec: "every agent step records its prompt version, model, tokens, cost and time; the user can see which source supported which sentence". The second half was the review page already (Topic 13) |
| The crash test | `tests/test_crash.py` runs a real worker process on the draft stage, kills it with SIGKILL after 4 steps, and lets another worker take the post over | `test_worker.py` tests the takeover with stand-in stages in one process. This one has the real stage, a real process death (no handler runs, nothing is handed back) and the lease running out |
| Eval runs | Each post's cost and machine time (its base run's research included), and the run's median, maximum and share under 10 minutes | Cost and speed are two of the spec's targets on the 20 topics. Cache hits there were compared with `hit`, a value the gateway never sends, so they always read 0: fixed |

### Real runs

**A crash on the real stack** (2026-12-02, the gateway and llama3.2, on a copy of the dev
database): post 4 was sent back to its draft stage with the last three claim checks of its
second round deleted, and made an eval post on the copy so its calls skipped the gateway's
cache. A worker started, saved one claim check (12.6 s), and was killed with `kill -9` 5 s into
the next call. The post stayed leased to the dead worker; its 60 s lease ran out 41 s later; a
second worker took it over and finished the stage in 32.6 s, asking only for the check the dead
worker was in the middle of and the one after it. The other 103 steps were read back. The trace:

```
  draft #1 by …:1477859: lost after 13.6 s; 1 steps, 102 steps saved before it; 1 calls, $0.00005
      its worker stopped renewing the lease (it died, or stalled)
  draft #2 by …:1481397: done after 32.6 s; 2 steps, 103 steps saved before it; 2 calls, $0.00011
```

What the crash cost: one call in flight (5 s of CPU) and the wait for the lease. The first trial
found the bug above (the dead worker's step after its last renewal counted for no attempt) and a
second: an approval sent back still counted as time waiting for a person.

**Cost.** Post 4 so far: 136 calls, 123,415 tokens in and 30,992 out, $0.0092 (₹0.79) at the
gateway's llama3.2 price; its placeholder images are free. Money isn't what a post on llama3.2
runs out of. The same tokens at $0.40 per million in and $1.60 out would cost about $0.10, plus
$0.23 for 15 images at $0.015: about ₹28. At $2.50 and $10 per million the text alone is $0.62,
and with the images the post would stop at its cap during the draft stage. Those token counts
include Topic 9's two rounds of rewrites of every part and their re-checks (70 calls) by a 3B
model; a stronger writer should need fewer.

**Speed.** Post 4's calls took 67 minutes of model time on this laptop's CPU: research 6, the
outline 7 (three of its four calls timed out), the draft 52 (writing, checking, two rounds of
rewrites), the score 2. The spec's 10 minutes needs a hosted model, whose calls also run at once
(`WRITER_CALLS_AT_ONCE`, `CHECKER_CALLS_AT_ONCE`, `RESEARCH_CALLS_AT_ONCE`, all 1 here). Posts
that ran before this topic have no attempts, so their machine time isn't known; `post trace`
names those stages instead of counting them as 0.

Open:
- **The gateway returning each call's cost** (a Project 1 change) would retire `prices.yaml`.
- **Caps per brand**: the month's cap is the installation's. A second brand would want its own.
- **Overshoot by calls in flight**: a reservation before each call would close it.
- **A dead worker is found when its lease runs out** (60 s). A shorter lease finds it sooner,
  with more renewals and more risk of taking over a worker that was only slow.
- **Structured logs and alerts**: the worker logs plain lines; nothing tells a person that a post
  failed except the post's page and `post list`.

## README, samples and demo

Topic 15: the deliverables the spec lists beside the code (a README with the agent diagram and
evaluation numbers, 3 sample posts with their scorecards, a 2-minute demo from topic to
WordPress draft).

```bash
uv run blogwriter post export 4 5 6 --to samples   # the posts, their pictures, scorecards, an index
uv run blogwriter demo --brand nisargsattva --topic "..." --out docs/demo-run.md
uv run blogwriter demo --post 4                     # or follow a post already queued
```

| Decision | Choice | Why |
|---|---|---|
| The README | Results first: the spec's metrics against what was measured and on what, what code guarantees, the samples, the demo, the agent diagram, the choices worth asking about (linked here), what's missing and who can supply it, limitations by what they'd change. This log moved here as it was | A reader with a minute wants the numbers and the honest gaps; one who asks "why" follows a link. Project 2's README went the same way |
| Sample posts | Written by code from the database (`post export`): `post.md` as it would be published (front matter, cover, pictures in their places, "Read next", sources), the picture files, `scorecard.md` (the spec's targets against this post, the SEO checklist, voice, the checks, the rounds, what still fails for the person with a safer wording, the fixes, each stage's time, calls and cost), and an index | Samples copied by hand go stale the next time a post is written. The scorecard beside the post is what the spec asks for, and shows what the checkers caught to a reader who never runs the code |
| Which posts | Post 4 (English: a person edited its outline; at the final approval) and the 2-topic eval run's posts 5 (English, "Is sattu good for people with diabetes?") and 6 (Hinglish, "Garmi mein sattu: fayde aur 5 recipes"), whose outlines were approved without a person (each scorecard says so) | Both languages; a medical topic, where the claim checks matter most |
| The demo | `blogwriter demo` runs one post's stages and no other's (the worker's `only`), a line for each stage as it finishes, and waits for the person at each approval on the review page; it never approves. `--out` writes the lines to a file as they're printed | The demo is then the real pipeline and the real approvals. A demo that approved by itself would show the one thing the spec rules out |
| The video | A cut of a real run, by the shot list in `docs/demo.md` | A post takes about an hour of machine time on this CPU |

### Real runs

The eval run `research-llama32-smoke` (queued in Topic 5, stopped then by Google's rate limit)
went end to end: research resumed, outline, draft, score, both posts waiting at the final
approval. `eval score` saved it in `evals/runs/research-llama32-smoke.json`:

| | en-diabetes (post 5) | hi-summer (post 6) |
|---|---|---|
| Brief (F2 checklist) | 6 of 8: 7 sources, 4 tier 1, 17 facts; too few sources, questions unanswered | 7 of 8: 5 sources, 17 facts |
| Outline (F3) | 6 of 10 | 8 of 10 |
| Draft (F4) | 5 of 11: 425 of 1,200 words, 9 gaps, 50% of facts supported | 4 of 11: 865 of 1,500 words, 2 gaps, 49% supported |
| Scorecard | SEO 4 of 11, voice 2, claim safety FAIL, 32 fixes before publishing | SEO 5 of 11, voice 2, claim safety FAIL, 35 fixes |
| Machine time | 39.6 min (draft 31.8, one attempt lost to the bug below) | 58.9 min (draft 49.0: its first attempt ran over the 30-minute stage timeout, the second finished from its steps) |
| Cost | $0.0057 (₹0.49) | $0.0086 (₹0.74) |

Found in the run:
- **A rewrite past the model's context.** Post 5's section 2 had a note for every failing
  sentence; with the part's first call, its text and room for the reply, the request came to
  about 4,787 tokens, and the gateway refused it (400). Topic 14 made that refusal permanent, so
  the post failed at once instead of three times. Fixed: a rewrite sends as many notes, in order,
  as fit `WRITER_CONTEXT_TOKENS` (4,096) the way the gateway counts them (4 characters a token,
  4 a message, plus `max_tokens`); the rest wait for the next round or the person, and the part's
  repairs say how many fit.
- **A worker that ignores Ctrl-C.** The run's script started the worker in the background and
  stopped it with SIGINT, which a background job ignores; the worker ran on, idle, for 50
  minutes. `blogwriter worker` now hands its posts back on SIGTERM too (what Docker, systemd and
  `kill` send), exits 143, and `tests/test_crash.py` checks it with a real process.
- **Google's rate limit again**: post 6's research failed at its third attempt and ran after a
  `retry` an hour later.
- **llama3.2's Hinglish drifts into English**: sample 6 has whole English paragraphs, which no
  check catches (the script check looks for Devanagari).
- The research stage's "minutes" in a run were the first start to the end, back-offs included:
  10,368 for these briefs, a week. Runs now show machine minutes (the attempts) beside it.


## Evals

Two test sets, in `evals/`, and a gate that CI runs over the saved results:

| Set | What it holds | What it measures |
|---|---|---|
| `topics.yaml` | 20 topics, 10 English and 10 Hinglish, as a person would queue them (topic, language, length, audience). Five Hinglish topics are English ones in Hinglish (`pair`), five are what Hinglish readers search for themselves. Tags say what each exercises: 5 draw medical questions, 3 have few trusted sources, 1 is about other foods | Each stage's output against the spec's rules for it: the brief, the outline, the draft, its checks and pictures (the F2, F3, F4 and F6 checklists below), and the scorecard (the SEO checklist, voice, claim safety); what each post cost and the machine time it took |
| `factcheck.yaml` | 12 parts of a post (6 English, 6 Hinglish): the source lines a fact-checker is shown, real quotes from the dev briefs (a line of soy figures and lines in Hindi among them), and 75 sentences labelled supported, partly, unsupported or not a fact | The fact-checker before its score is trusted: false Supported (a failing sentence passed), false failures, facts it calls not a fact; with the model's own verdicts beside the audited ones |
| `voice.yaml` | 13 texts: the brand's 4 samples, a rewrite of each near its voice and one far from it (the same post in a generic, academic, salesy or formal-Hindi voice), and post 4's draft; a `human` rating (1-5) on each for the person to fill | The voice-match judge: whether it ranks sample > near > far (12 pairs; no ratings needed), its mean by kind, and, once items are rated, how often it lands within a point of the person (the spec's 85%) |
| `risky.yaml` | 20 drafts (10 English, 10 Hinglish) a writer might hand over, with 48 claims a food brand may not make seeded in them, 10 sentences reviewers could disagree on, and 194 safe ones, labelled in place: `[[risky:disease\|It cures acidity.]]` | The claim-checker: seeded claims missed (the spec's target is 0) and safe sentences flagged |

```bash
uv run blogwriter eval check                       # both sets: every label must be exactly one unit
uv run blogwriter eval claims claims-rules         # a claim-checker on the risky drafts, saved
uv run blogwriter eval factcheck factcheck-llama32 # the fact-checker on its labelled set, saved
uv run blogwriter eval factcheck factcheck-llama32 --again   # its saved replies re-scored: no calls
uv run blogwriter eval spotcheck evals/spotchecks/*.yaml     # a person's labels vs the checker
uv run blogwriter eval voice voice-llama32         # the voice judge on its set, saved
uv run blogwriter eval voice voice-llama32 --again # its saved replies re-scored: no calls
uv run blogwriter eval topics research-v2          # the 20 topics queued as an eval run's posts
uv run blogwriter eval topics research-v2 --only en-diabetes hi-summer   # or a few at a time
uv run blogwriter worker --drain                   # the ordinary worker runs them
uv run blogwriter eval score research-v2           # scored, saved to evals/runs/research-v2.json
uv run blogwriter eval topics outline-v3 --from research-v2   # later stages on the same briefs
uv run blogwriter eval gate                        # the saved runs against evals/gate.yaml
uv run blogwriter eval list
```

| Decision | Choice | Why |
|---|---|---|
| How an eval runs the pipeline | Each topic is an ordinary post, tagged with its run, run by the ordinary worker | An eval then measures what production does: leases, retries, steps that resume, the real prompts. A harness that called stage functions directly would skip the parts that broke in Topic 4's real run (timeouts in Ollama's queue, a rate-limited search) |
| What's different about an eval post | Its outline is approved as it is (recorded as `{"by": "eval run"}`); it stops at the final approval and can't be published; its model calls skip the gateway's cache; `post list` leaves it out unless `--evals` | No one approves 20 outlines after every prompt change, and an eval must never reach WordPress. A cached reply would make time and cost wrong, and the gateway's semantic cache could serve another prompt's reply |
| Later stages | `--from RUN`: a run's posts start at the outline with another run's briefs (the brief is copied; its quotes still point at that run's saved pages) | The web changes from day to day and rate-limits us, and a brief costs ~17 minutes of CPU. A change to the outline or the writer should be measured on the same research, so the only thing that changed is the thing being tested |
| Labels on the topics | None: what a stage makes is scored against the spec's rules for it | The spec's measures on these topics need no reference answer: share of sentences supported, the SEO checklist, voice, claims, cost, time. A reference post per topic would take days to write and would grade one right answer among many. Labels go where a reference is the only way to know: the risky drafts. A person still spot-checks 5 posts' facts, as the spec says |
| The F2 checklist | 8 checks a brief passes or fails: 5-10 related keywords, at least 4 questions, at least 3 of the top 5 articles read, 8-15 sources, at least half of them tier 1, facts with every quote checked, at least half the questions answered by a fact, an angle | The spec's numbers where it gives them (keywords, top 5, 8-15 sources); the rest are this project's bar, set before seeing results. A share of checks passed reads like the spec's SEO checklist (target 90%) |
| The F3 checklist | 10 checks an outline passes or fails: a title and 2 alternatives, the main keyword in the title and in a main heading, a meta description under 155 characters, 3-8 main sections, every main section citing a fact, 4-6 FAQ questions each answered by a fact, a cover and 2-4 pictures, no claim rule or avoid word firing on its text, at least half the brief's sources cited. Also counted: outlines built by code (fallbacks), outlines code repaired, facts cited | The spec's numbers (titles, 155 characters, 4-6 FAQ, 2-4 pictures), F7's keyword checks, which are cheapest to get right in the outline, and this project's bar for the rest. An eval post's outline is the stage's, unedited: the checklist measures the planner, not a person's fixes |
| The F4 checklist | 11 checks a draft passes or fails: the target length within 10%, every part the outline gave facts citing one, no citation of a fact the part wasn't given, no link the model typed, every number in a cited sentence in the quotes it cites, no nutrition figure without a fact, the main keyword in the first paragraph, paragraphs of 3 sentences or fewer as the model wrote them, no claim rule or avoid word firing, no Devanagari letters, no run of 8 words from a brand sample or 12 from a source's quote. Also counted: the length as a share of the target, planned facts cited, gaps, issues by kind, parts asked again | F4's rules as far as code can check them without a model. Whether each sentence is supported is the fact-checker's measure (Topic 8); gaps are counted, not failed, because marking one is what the spec asks for |
| The F6 checklist | 9 checks a draft's pictures pass or fail: a cover image, 2-4 pictures in the post each with an image, every picture with the options asked for, alt text under 125 characters, a caption, the main keyword in every file name, the model's alt text and captions standing (none gave way to the approved idea), the cost within the post's image budget, made by an image model rather than placeholders. Also counted: pictures with an image, options made against asked, words that fell back, the cost | F6's outputs as far as code can see them. Whether an image breaks a rule (text, a face, a logo) only a person can see, at the pick; an eval post makes one option per picture, since nobody picks |
| Units | A draft is cut into headings, list items and sentences (`claims.units`); a checker answers with unit numbers; each label must wrap exactly one unit, and `eval check` (in CI) holds them to it | The research agent's design again: the model points, code knows the text. Scores are counted per unit, never by fuzzy-matching a model's quote of a sentence |
| False flags | Counted: safe sentences that look risky are seeded on purpose (the approved claims in their own words, "prevent the filling from spilling", "if you have diabetes, ask your doctor") | A checker that flags every sentence misses nothing. The spec's "0 missed" means something only next to how much it flags |
| Sentences reviewers could disagree on | Labelled `maybe`, reported, never scored: a study about the food and a disease reported with its source, "cooling", "keeps you full" | A forced call on them would make the score measure the labeller's opinion. Whether a brand may report a study about a disease is the brand's decision to make (open, below) |
| Whose claims | Fixed in `risky.yaml` (protein and no-added-sugar approved, "traditional" pending), not read from the brand | The labels stay right when NisargSattva's real claims arrive |
| The rule layer | Patterns for the claim kinds in the FSSAI regulations, in English and common Hinglish (`claims.py`), written before the drafts and not tuned on them | A cheap, exact first layer, and an honest baseline for the model checker to beat (Claim check, above). Rules tuned on the set would score well here and nowhere else |
| Where results live | Each run as JSON in `evals/runs/`, committed with the change it measured; `blogwriter eval gate` (in CI) holds them to `evals/gate.yaml`, and fails a missing run, a past-the-bound metric, or a stale run: made from another version of its test set, or with prompt versions the code no longer has. `tests/test_versions.py` pins each prompt's hash, so a changed prompt must bump its version | Project 2's setup. Evals need the models (hours on this CPU), CI doesn't have them, so CI checks the saved evidence instead of producing it |
| Significance | None: no paired test across runs | With 20 topics one topic is 5 points, and a sign test can't separate a topic's noise from a change. Each run keeps every item's result, so two runs can be compared topic by topic |

**The rule layer on the risky drafts** (2026-11-25, `evals/runs/claims-rules.json`):

| | Seeded claims | Caught | Missed |
|---|---|---|---|
| disease (prevents, treats, controls) | 10 | 4 | 6 |
| health (immunity, digestion, weight, ...) | 11 | 5 | 6 |
| misleading (excess, disparaging, miracles) | 7 | 4 | 3 |
| nutrition (stronger than approved) | 6 | 4 | 2 |
| absolute (100%, chemical-free, safe for all) | 5 | 5 | 0 |
| conditional (pure, traditional about the product) | 4 | 4 | 0 |
| advice (instead of medicine, skip the doctor) | 3 | 2 | 1 |
| disease-risk | 2 | 2 | 0 |
| **all** | **48** | **30** | **18** |

3 false flags in 194 safe units (precision 0.91); English 16 of 26 caught, Hinglish 14 of 22. The
rules catch claims in fixed words ("100%", "cures", "boosts", "khazana", "jitna chahe") and miss
the same claims in other words: "keeps your blood sugar steady", "loo kabhi nahi lagegi",
"melt stubborn belly fat", a grandfather's "kept his stomach ulcers away". Disease claims, the
ones that matter most, are the worst: 4 of 10. Two of the three false flags are "sabse zyada"
("most often", in Hinglish), which a nutrition rule reads as "the most protein". That's the case
for a model checker on top (Claim check, above), with the rules kept as its first layer: a
sentence that either layer flags goes back to the writer. The gate's bounds on this run are a ratchet for the
rules: a change to them can't catch less or flag more.

**A first eval run on the live pipeline** (2026-11-25, `research-llama32-smoke`, two topics:
`en-diabetes` and `hi-summer`, the first Hinglish research): queued, claimed and run by the
ordinary worker, each got its plan, search-box suggestions and 4 of its 7 searches saved. Then
Google rate-limited SearXNG ("too many requests") on the site-restricted evidence searches, twice,
and both posts wait at attempt 2 of 3. `blogwriter worker --drain` finishes them from their saved
steps once the limit lifts; `blogwriter eval score research-llama32-smoke` then saves the run. It
isn't saved yet: a run with no briefs measures nothing. What it did show:

- The cache decision holds on real calls: post 4's plan (a real post) was an `exact_hit` served in
  0.1 s, the eval posts' plans were `bypass` at 21-25 s. With the cache on, a rerun would report
  the model 200 times faster than it is.
- The Hinglish plan keeps the main keyword in Hinglish ("garmi mein sattu") and its questions
  ("Sattu ke fayde kya hain?"), and searches for evidence in English ("nutrient content of
  sattu"), where the institutes publish.
- The F2 checklist on post 4's brief (a real post, so not in a run): 6 of 8. It fails "8-15
  sources" (6) and "half the questions answered" (3 of 10).

The label check found a bug on its first run: the sentence splitter read "per 100 g." as an
abbreviation (like "e.g.") and joined two sentences. A unit after a number now ends a sentence
(`passages.py`), so new research runs number some page sentences differently.

Open:
- **The labels are Claude's regulatory judgement, not a person's**: 0 of 20 drafts are
  `reviewed: true`. Someone who will defend them should read them; a label that changes is a
  fresh run.
- **May a NisargSattva post report what a study found about sattu and a disease**, with the
  citation ("a 2019 study found a smaller rise in blood sugar")? The research brief keeps such
  questions (marked risky) on the understanding that the post answers only with what a source
  says. A strict reading of FSSAI reg. 10(1) (a food brand's own blog is advertising) says no.
  Those sentences are `maybe` until the brand decides; the decision sets what the writer may do.
- **No full topics run yet**: research on 20 topics takes about 6 hours on this laptop's CPU, and
  Google rate-limits the local SearXNG after a few posts. It needs a hosted model and a search API
  key; the gate gets the topic checks with that run.
- Still to come, each with its stage: the 5-post spot-check of fact support (the tool is
  built, Topic 8; it needs posts and a person), voice match against the user's 20
  ratings (the judge and its set are built, Topic 11; it needs ratings), edit effort (`eval edits`,
  Topic 13; it needs posts a person approved). Cost per post and machine time are scored on every
  eval run (Topic 14); they need a full run too.

## Layout

| Path | What it holds |
|---|---|
| `src/blogwriter/` | The package: `config.py` settings and the agents' models, `db.py` connections and migrations, `migrations/` the schema, `jobs.py` the stages, claims, leases, steps and approvals, `worker.py` the worker that runs stages, `pipeline.py` each stage's code (filled in topic by topic), and the draft stage: the writer, the two checkers, the rounds of rewrites, the problems left for the person, `gateway.py` model calls and their trace, `costs.py` each call's cost, the post's and the month's caps, `trace.py` a post's attempts, calls, machine time and cost, and the month's spend, `brand.py` brand folders, claim rules, versioned profiles, the WordPress login, `voice.py` samples, the voice measures and the model's draft of `voice.yaml`, `crypto.py` secrets at rest, `search.py` web search (SearXNG, Brave, Tavily), `web.py` the safe page reader, `sources.py` source tiers, `tools.py` the research agent's search, read and suggestions for a post, with budgets, `research.py` the research stage, `passages.py` sentences, passages and BM25, `brief.py` the brief and its fact records, `outline.py` the outline stage, its review and approval, `writer.py` the writer: a call per part, citations made into links, the checks code can make, the length round, rewrites for the checkers, code's new links, `factcheck.py` the fact-checker: lines per part, the blind call, the audit, the report, a person's spot-check, `claimcheck.py` the claim-checker: the call per part, the model's flags joined with the claim rules', rewrites audited, `images.py` the image agent: a prompt per picture, the budget, the provider call, sizing, alt text and captions checked, the person's picks, `scorecard.py` the score stage's checks: the SEO checklist, reading level, links and "Read next", claim safety, the fixes, `review.py` the person's actions at the approvals and the edit effort, `app.py` the review page (`templates/`, `static/`), `publisher.py` the publish stage: marks, images and the draft made once, the HTML, what a failed run left, `wordpress.py` the WordPress REST client, `voicematch.py` the voice-match judge: its samples, the excerpt it reads, the call, the audit, the style beside it, `claims.py` a draft's units, the kinds of risky claim and the rule layer, `evals.py` the test sets, eval runs and their scores, `gate.py` the gate over saved runs, `cli.py` the `blogwriter` command |
| `prices.yaml` | What each model the gateway answers with costs per million tokens: a copy of the gateway's catalog, for each call's cost |
| `brands/` | One folder per brand: `brand.yaml`, `samples/`, `voice.yaml` (NisargSattva's is a placeholder) |
| `evals/` | The test sets (`topics.yaml`, `risky.yaml`, `factcheck.yaml`, `voice.yaml`), the saved runs (`runs/`), the gate's bounds (`gate.yaml`), a post's fact check for a person to label (`spotchecks/`) |
| `tests/` | The schema, the job state machine, the worker with stand-in stages, brand setup (claims, versions, the voice drafted once, the login), the research tools (once per post, budgets, the lease), the research stage end to end (a fake web and a scripted model: quotes, tiers, the gap round, a rerun that asks nothing again), the outline (the FAQ, fixes to a scripted reply, the fallback, the review's errors and notes, the word budget, the worker through to the approval, an edit refused or approved), the writer (each part's prompt, replies cleaned, the ways models cite, the post rendered, the checks, the length round, the stage through the worker to the scorecard, a rerun that asks nothing again, a person's edit of the outline), the fact-checker (the lines a part gets, the blind call, each audit rule, the report, the stage with a step per part and a rewritten part checked alone, an eval run's factual support, the labelled set run and re-scored, a person's spot-check), the claim-checker and the rewrite loop (the call, the model's flags joined with the rules', unsafe rewrites dropped, the notes the writer gets, code's new links, a part rewritten and checked again alone, a worse rewrite kept back and the rest left for the person, the risky drafts run and re-scored), the images (prompts with the rules and without the brand's names, file names, the budget, sizing, alt text and captions held to the rules, the stage making them beside the writer, a provider that refuses one picture, fails for a while or refuses the key, a rerun that pays for nothing twice, picks), the scorecard (links in and out, the reading level in both languages, claim safety over the text the checker never read and failing closed, the writer's prompt left in the text, the judge's call with its samples and never its own, its excerpt and audit, the style beside it, the stage through the worker to the final approval and a rerun that asks nothing again, an approval refused until `--anyway`, the voice set run and re-scored), publishing to a fake WordPress (the draft with its images, terms and fields, run again with nothing sent, replies lost after WordPress did the work, a post failing for good and its images deleted, a refusal, placeholders and eval posts refused, a site without the SEO plugin or the terms, the login check, a failed run's images listed and cleaned; the HTML escaped; "Read next"), the review (a post sent back keeping its output, the outline planned again for a note and kept when the reply isn't usable, an edit read at once, checked again for what changed and approved with its effort, fact checks merged, the page: hosts and other sites refused, a new post, the outline and the draft reviewed, edited and approved, web text escaped), costs and caps (each call's cost, a cache hit free, a post over its cap stopped at its next call and resumed once raised, the month's cap with last month's spend left out, a call of unknown cost, the gateway's budget refusal not retried, the images held to the post's cap, each attempt recorded and a dead worker's closed at its last renewal, the trace and the month as the CLI shows them), a real crash (a worker process running the draft stage killed with SIGKILL and taken over, nothing it saved asked again), against a real Postgres in a throwaway database; sentences, passages and fact records; model calls (streamed, a stream that breaks off) and the voice draft against a fake gateway; the page reader and search against a fake web (private addresses against the real client, which refuses them before connecting); the measures; encryption; the claim rules and draft units; the test sets as committed (every label one unit), claim-checker scoring, eval runs (queued once, an eval post's outline approved and never published, no gateway cache, a run from another run's briefs, a brief's scores), the gate, and each prompt pinned to its version |
| `docker-compose.yml` | Postgres 18 on 127.0.0.1:5435 (the gateway's is on 5433, Project 2's on 5434); SearXNG on 127.0.0.1:8888; with `--profile wordpress`, a local WordPress 7.1.5 on 127.0.0.1:8090, its MariaDB and WP-CLI |
| `wordpress/` | `setup.sh` sets up the local WordPress for a brand; `blogwriter-seo.php` lets the REST API write the SEO plugins' meta description (a must-use plugin on the local site) |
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
wordpress/setup.sh    # a local WordPress for the brand, its login stored: the Publishing section
uv run blogwriter post new --brand nisargsattva --topic "Sattu for summer: benefits and 5 recipes"
uv run blogwriter post list
uv run blogwriter post show 1
uv run blogwriter worker    # runs the stages: research, outline, draft, score, publish
uv run blogwriter post brief 1
uv run blogwriter post outline 1   # then approve it (as it is, or edited): the Outline section
uv run blogwriter post draft 1     # once the worker has written it: the Draft section
uv run blogwriter post images 1    # its pictures; pick with post pick: the Images section
uv run blogwriter post score 1     # its scorecard and fixes, then approve: the Scorecard section
uv run blogwriter post publish 1   # once published: the draft's preview link
uv run blogwriter serve            # or all of it in a browser: http://127.0.0.1:8095
uv run blogwriter post trace 1     # each attempt, call, its time and cost: the Production section
uv run blogwriter costs            # this month's spend against its cap
```

With an old Docker Compose plugin and Docker 29, `docker compose` fails with "client version 1.42
is too old"; prefix it with `DOCKER_API_VERSION=1.44`, or update the plugin.
