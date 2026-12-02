"""The writer (F4): from the approved outline, the brief's facts and the brand profile to the post,
in the post's language, at the target length (within 10%), with inline links to its sources and
the brand's call to action at the end.

The model writes the prose; code does the rest.

- One call per part: the opening, each section, each FAQ answer, the closing. A call gets only
  its part's facts (their quotes, as data) and the outline as a map of the whole post, so it
  fits a small model's 4,096 tokens, a crash costs one part, and a part can be written again on
  its own (rewrite(), for the checkers). Parts don't see each other's text, so on a hosted
  model they can run at once.
- The model cites a fact by its id after the sentence that uses it, "[f3]", and marks a fact it
  needs but wasn't given, "[gap: ...]", instead of guessing it. It never types a link: code turns
  the ids into links to the page, opened at the quote. An id it wasn't given is dropped; a link
  it typed loses its address.
- Code writes the headings (the approved outline's, word for word), the FAQ and sources
  headings, the places the pictures go, and the call to action.
- Code checks what it can, and keeps what it finds as issues for the fact- and claim-checkers
  (Topics 8-9): a number in a cited sentence that the cited quotes don't have, a nutrition
  figure with no source, the claim rules and the brand's avoid words, Devanagari letters, gaps.
  Notes for the person: the length, the keyword in the first paragraph, planned facts unused.
- Length: each part has its share of the target, from the outline. If the post lands outside
  10% of the target, every part more than 10% off its share in that direction is asked once
  more for its share, and the reply closer to it is kept.
- Rewrites (pipeline.py runs them): a part the checkers failed is asked again in the same
  conversation: its first call, the text it has now as its answer, then the checkers' notes,
  sentence by sentence. relink() is code's own fix: a sentence the fact-checker found in other
  lines than it cites, or citing none, cites those lines."""

import asyncio
import math
import re
from collections.abc import Mapping, Sequence
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from blogwriter import brand, claims, jobs, outline, passages, voice, web
from blogwriter import brief as briefs

LENGTH_TOLERANCE = 0.1  # the spec: the target length, within 10%
MAX_PARAGRAPH_SENTENCES = 3  # the spec asks for short paragraphs
MAX_AVOID = 30  # avoid words in the prompt
COPIED_WORDS = 8  # words in a row from a brand sample: copied, not written in its voice
# From a source's quote: restating a short fact word for word is fine, a sentence isn't (the
# spec rules out copying text from other sites).
QUOTE_COPIED_WORDS = 12
TOKENS_PER_WORD = 2.0  # max_tokens for a part: room for its share and some over (Hinglish
TOKEN_ROOM = 100  # takes more tokens a word than English)
# How the gateway sizes a request against a model's context window before sending it
# (llm_gateway limits/tokens.py): about 4 characters a token, 4 tokens around each message,
# plus max_tokens. Over the window, it refuses the request.
CHARS_PER_TOKEN = 4
TOKENS_PER_MESSAGE = 4
# Prose at temperature 0 from a small model loops and repeats. 0.7 reads better; the seed keeps
# a call reproducible, so the gateway still caches it, and a rerun of the same prompt (after a
# crash before the step was saved) gets the same text.
TEMPERATURE = 0.7
SEED = 7

Kind = Literal["intro", "section", "faq", "closing"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Part(_Model):
    """One call's work, from the outline."""

    key: str  # intro, section-1, faq-1, closing: its step is write:<key>
    kind: Kind
    heading: str | None = None  # a section's heading, or an FAQ question
    level: int | None = None  # a section's: 2 or 3
    about: str = ""  # what it does, from the outline
    planned: list[str] = []  # the facts the outline gives it
    target: int  # its share of the target length, in words
    picture: str | None = None  # a picture after it


class Written(Part):
    text: str  # Markdown, with [f3] where a sentence uses a fact and [gap: ...] marks
    words: int
    cited: list[str] = []  # in order of first use
    gaps: list[str] = []
    dropped: list[str] = []  # ids it cited that it wasn't given
    unlinked: int = 0  # links the model typed, their addresses removed
    long_paragraphs: int = 0  # over MAX_PARAGRAPH_SENTENCES as the model wrote them (code split)
    asked_again: bool = False  # for its length
    rewritten: int = 0  # rounds it was written again for the checkers
    repairs: list[str] = []
    edited: bool = False  # a person changed its text or heading (review.py)


IssueKind = Literal["number", "figure", "claim", "avoid", "script", "copied", "gap"]


class Issue(_Model):
    """Something code found in a sentence, for the checkers and the person. number: a number
    in a cited sentence the cited quotes don't have. figure: a nutrition figure no fact backs.
    claim: a claim rule fired. avoid: a word on the brand's avoid list. script: Devanagari in a
    post written in Latin letters. copied: a run of COPIED_WORDS words from a brand sample, or of
    QUOTE_COPIED_WORDS from a source's quote. gap: the writer marked a fact it needed and didn't
    have."""

    part: str
    kind: IssueKind
    sentence: str
    detail: str


class Draft(_Model):
    title: str
    meta_description: str
    slug: str
    language: str
    main_keyword: str
    outline_by: Literal["model", "fallback", "person"]  # who made the outline it follows
    target: int
    words: int  # the parts' words: no headings, links, call to action or sources
    parts: list[Written]
    markdown: str  # the post as it would be published: body only, the title is separate
    sources: list[str]  # the ids of the sources cited, in order of first citation
    issues: list[Issue]
    notes: list[str]

    @property
    def gaps(self) -> list[tuple[str, str]]:
        return [(p.key, g) for p in self.parts for g in p.gaps]


# The stage: pipeline.draft() runs the writer, then the checkers and the rewrites they ask for.


async def write(ctx: jobs.StageContext) -> Draft:
    research = briefs.Brief.model_validate(await ctx.output("research"))
    made = await outline.approved(ctx.conn, ctx.post.post_id)
    profile = await ctx.profile()
    todo = parts(made)
    gate = asyncio.Semaphore(ctx.settings.writer_calls_at_once)
    done = 0

    async def first(part: Part) -> dict:
        nonlocal done
        sent = messages(part, made, research, profile)
        async with gate:
            reply = await ctx.step(f"write:{part.key}", lambda: _ask(ctx, sent, part))
        done += 1
        await ctx.say(f"wrote {done} of {len(todo)} parts")
        return reply

    # Each reply is saved as the model gave it and built on every run: a rerun asks nothing
    # again, and a fix to the code below applies to saved replies too.
    replies = await asyncio.gather(*(first(p) for p in todo))
    written = [
        build(p, r["reply"], r["finish"], research) for p, r in zip(todo, replies, strict=True)
    ]

    again = length_round(written, research.target_words)
    if again:
        await ctx.say(f"asking {len(again)} parts again for length")

    async def second(i: int) -> tuple[int, dict]:
        part, before = todo[i], written[i]
        sent = [
            *messages(part, made, research, profile),
            {"role": "assistant", "content": replies[i]["reply"]},
            {"role": "user", "content": shorter_or_longer(before)},
        ]
        async with gate:
            return i, await ctx.step(f"length:{part.key}", lambda: _ask(ctx, sent, part))

    for i, reply in await asyncio.gather(*(second(i) for i in again)):
        written[i] = closer(written[i], build(todo[i], reply["reply"], reply["finish"], research))
    return assemble(made, written, research, profile)


def max_tokens(part: Part) -> int:
    return max(200, int(part.target * TOKENS_PER_WORD) + TOKEN_ROOM)


def tokens(sent: list) -> int:
    """SENT's size as the gateway reckons it, before max_tokens."""
    chars = sum(len(m["content"]) for m in sent)
    return -(-chars // CHARS_PER_TOKEN) + TOKENS_PER_MESSAGE * len(sent)


def fitting(base: list, notes: Sequence[str], part: Part, window: int) -> list[str]:
    """As many of NOTES, in order, as fit in WINDOW tokens with BASE (the part's first call and
    its text now) and the part's max_tokens; one at least. The rest wait for the next round, or
    the person: a part with many failing sentences on a 4,096-token model can't take a note for
    each (a 1,200-word post's section with 15 notes came to about 4,800)."""
    kept: list[str] = []
    for note in notes:
        asked = "\n".join(f"- {n}" for n in [*kept, note])
        ask = {"role": "user", "content": REWRITE.format(notes=asked, target=part.target)}
        if kept and tokens([*base, ask]) + max_tokens(part) > window:
            break
        kept.append(note)
    return kept


async def _ask(
    ctx: jobs.StageContext,
    sent: list,
    part: Part,
    prompt: str = "write",
    version: str | None = None,  # the prompt's: WRITE_VERSION for "write"
    seed: int = SEED,
) -> dict:
    reply = await ctx.chat(
        sent,
        role="writer",
        prompt=prompt,
        version=version or WRITE_VERSION,
        max_tokens=max_tokens(part),
        temperature=TEMPERATURE,
        seed=seed,
    )
    choice = reply.choices[0]
    return {"reply": choice.message.content or "", "finish": choice.finish_reason}


# The parts


def parts(made: outline.Outline) -> list[Part]:
    """What the writer is asked for, in reading order."""
    out = [
        Part(
            key="intro", kind="intro", about=made.intro.about, planned=made.intro.facts,
            target=made.intro.words,
        )
    ]  # fmt: skip
    for i, s in enumerate(made.sections, 1):
        out.append(
            Part(
                key=f"section-{i}", kind="section", heading=s.heading, level=s.level,
                about=s.about, planned=s.facts, target=s.words, picture=s.picture,
            )
        )  # fmt: skip
    for i, item in enumerate(made.faq, 1):
        out.append(
            Part(
                key=f"faq-{i}", kind="faq", heading=item.text, planned=item.facts,
                target=item.words,
            )
        )  # fmt: skip
    out.append(
        Part(key="closing", kind="closing", about=made.closing.about, target=made.closing.words)
    )
    return out


def label(part: Part) -> str:
    if part.kind == "intro":
        return "the opening"
    if part.kind == "closing":
        return "the closing"
    n = part.key.split("-")[1]
    return f"section {n} ({part.heading})" if part.kind == "section" else f"FAQ {n}"


# The prompt

WRITE_VERSION = "2"
WRITE_SYSTEM = f"""You write one part of a blog post for a brand, in the brand's voice. Reply \
with the part's text only: Markdown paragraphs, or a list for steps. No heading, no title, no \
links.
{web.DATA_RULE}
The facts you may use are listed as "f3 (site): the source's words". State a fact only if it is \
in that list, with its numbers exactly as the source gives them, and put its id in square \
brackets at the end of the sentence that uses it: "Sattu has 20 g of protein in 100 g [f3]." A \
quote in another language: say it in the post's language.
If the part needs a fact that isn't in the list, write [gap: the fact that is missing] instead \
of guessing it.
Report what a source says as the source's finding, not as the brand's promise. Never say the \
food prevents, treats or cures a disease, or replaces medicine.
Keep paragraphs short: one to three sentences."""

LANGUAGES = {
    "en": "English. Hindi food words (sattu, jeera, sharbat) stay as they are.",
    "hinglish": "Hinglish: Hindi in Latin letters mixed with English, as Indian readers write it"
    ' ("Garmi mein ek glass sattu sharbat se behtar kuch nahi"). Never Devanagari letters.',
}

TASKS: dict[Kind, str] = {
    "intro": "the opening paragraphs, before the first heading: {about} Use the words"
    ' "{keyword}" in the first two sentences.',
    "section": 'the section under the heading "{heading}": {about}',
    "faq": 'the answer to the reader\'s question "{heading}". Answer it in the first sentence,'
    " then add what helps.",
    "closing": 'the last paragraph: {about} The call to action "{cta}" follows it as a link, so'
    " lead up to it, without a link.",
}
# After the facts: the first version said it only in the system prompt, and llama3.2 cited in 1
# part of 10.
CITE = (
    'Cite as you write: a sentence that uses {id} ends with "[{id}]." before its full stop. Every'
    " fact you use needs its id in brackets."
)
NO_FACTS = (
    " This part has no facts: write practical steps or the brand's own view, and state no"
    " figures about nutrition or health."
)


def messages(
    part: Part, made: outline.Outline, research: briefs.Brief, profile: brand.Profile
) -> list:
    """The call for PART: the system prompt, and a user message with the post, the voice, the
    outline as a map with the part marked, the task, and the part's facts as data, then how to
    cite them, last, where a small model looks. No sample of the brand's writing: llama3.2 copied
    one into the post word for word (its opening lines, its ingredient list)."""
    task = TASKS[part.kind].format(
        about=part.about.rstrip(".") + "." if part.about else "",
        keyword=research.main_keyword,
        heading=part.heading,
        cta=made.cta.text,
    )
    task = " ".join(task.split())
    if not part.planned and part.kind in ("section", "faq"):
        task += NO_FACTS
    if part.kind == "faq" and not part.planned:
        task += " If you can't answer it without a fact, write [gap: what would answer it]."

    g = profile.voice
    voice_lines = [
        f"Voice: {g.summary} Tone: {', '.join(g.tone)}. The reader: {g.reader}. Sentences:"
        f" {g.sentences}."
    ]
    if g.reviewed:  # a model's draft lists recipe steps as dos (Topic 2): only a person's
        voice_lines += [f"Do: {'; '.join(g.dos)}.", f"Don't: {'; '.join(g.donts)}."]

    lines = [
        f"Post: {made.title}",
        f"Language: {LANGUAGES.get(research.language, research.language)}",
        f"Readers: {research.audience}",
        f"Brand: {profile.name}.",
        *voice_lines,
        f"Spell these as they are: {', '.join(profile.words.use) or '(none)'}",
        f"Never use these words: {', '.join(profile.words.avoid[:MAX_AVOID])}",
        "",
        "The post, part by part (you write the one marked >>):",
        *_map(made, part.key),
        "",
        f"Write {task} About {part.target} words.",
    ]
    lines.append("")
    facts = _facts(part, research)
    if facts:
        data = "\n".join(f"{f.id} ({_site(f, research)}): {f.quote}" for f in facts)
        lines.append(web.as_data(data, ref="facts", url="(the research brief)", tier=None))
        lines.append(CITE.format(id=facts[0].id))
    else:
        lines.append("Facts: none for this part.")
    return [
        {"role": "system", "content": WRITE_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _map(made: outline.Outline, key: str) -> list[str]:
    rows = [("intro", "opening")]
    rows += [
        (f"section-{i}", f"{'#' * s.level} {s.heading}") for i, s in enumerate(made.sections, 1)
    ]
    rows += [(f"faq-{i}", f"FAQ: {item.text}") for i, item in enumerate(made.faq, 1)]
    rows.append(("closing", f"closing, then the call to action: {made.cta.text}"))
    return [f"{'>>' if k == key else '  '} {text}" for k, text in rows]


def _facts(part: Part, research: briefs.Brief) -> list[briefs.Fact]:
    by_id = {f.id: f for f in research.facts}
    return [by_id[f] for f in part.planned if f in by_id]


def _site(fact: briefs.Fact, research: briefs.Brief) -> str:
    source = next((s for s in research.sources if s.id == fact.source), None)
    return host(source.url) if source else fact.source


def host(url: str) -> str:
    name = urlsplit(url).hostname or url
    return name.removeprefix("www.")


def shorter_or_longer(part: Written) -> str:
    """The second ask, for length."""
    return (
        f"That is {part.words} words; this part needs about {part.target}. Write it again in"
        f" about {part.target} words: the same facts with their ids in brackets, the same gaps"
        " marked, no heading."
    )


# Rewrites for the checkers

REWRITE_VERSION = "1"
REWRITE = (
    "Checkers found problems in these sentences of what you wrote:\n{notes}\n\nWrite the part"
    " again: fix each of these sentences or leave it out, and keep the other sentences as they"
    " are. The same facts with their ids in brackets, the gaps marked, no heading, about"
    " {target} words."
)


async def rewrite(
    ctx: jobs.StageContext,
    made: outline.Outline,
    research: briefs.Brief,
    profile: brand.Profile,
    draft: Draft,
    notes: Mapping[str, Sequence[str]],
    round: int,
) -> Draft:
    """DRAFT with each part named in NOTES (part key -> what the checkers found, a line per
    sentence) written again; a step per part and ROUND. The model sees the part's first call,
    the text it has now as its own answer, and the notes: as many as fit the writer's context
    window (`fitting`)."""
    todo = {p.key: p for p in parts(made)}
    gate = asyncio.Semaphore(ctx.settings.writer_calls_at_once)

    async def one(old: Written) -> Written:
        part = todo[old.key]
        base = [
            *messages(part, made, research, profile),
            {"role": "assistant", "content": old.text},
        ]
        told = fitting(base, notes[old.key], part, ctx.settings.writer_context_tokens)
        asked = "\n".join(f"- {n}" for n in told)
        sent = [*base, {"role": "user", "content": REWRITE.format(notes=asked, target=part.target)}]
        async with gate:
            reply = await ctx.step(
                f"rewrite:{round}:{old.key}",
                # A seed per round: round 2's request would otherwise be round 1's (when round
                # 1's rewrite was worse and its earlier text stands), and the gateway's cache
                # would hand back the same reply.
                lambda: _ask(ctx, sent, part, "rewrite", REWRITE_VERSION, SEED + round),
            )
        new = build(part, reply["reply"], reply["finish"], research)
        failed = len(notes[old.key])
        note = f"written again in round {round} for {failed} sentences the checkers failed" + (
            f" ({len(told)} of their notes fit the model's context)" if len(told) < failed else ""
        )
        return new.model_copy(
            update={
                "asked_again": old.asked_again,
                "rewritten": old.rewritten + 1,
                "repairs": [*new.repairs, note],
            }
        )

    again = await asyncio.gather(*(one(p) for p in draft.parts if p.key in notes))
    return swap(made, research, profile, draft, again)


def swap(
    made: outline.Outline,
    research: briefs.Brief,
    profile: brand.Profile,
    draft: Draft,
    new: Sequence[Written],
) -> Draft:
    """DRAFT with NEW in place of the parts with their keys, put together again."""
    by_key = {p.key: p for p in new}
    return assemble(made, [by_key.get(p.key, p) for p in draft.parts], research, profile)


def relink(part: Written, cite: Mapping[int, Sequence[str]]) -> Written:
    """PART with its sentence N (as sentences() numbers them) citing CITE[N] in place of what
    it cites."""
    text, pos, changed = part.text, 0, 0
    for n, (_, _, raw) in enumerate(sentences(part.text), 1):
        at = text.find(raw, pos)
        if at < 0:
            continue
        pos = at + len(raw)
        if n not in cite:
            continue
        bare = _tidy_marks(_MARK.sub("", raw))
        marks = "".join(f"[{i}]" for i in cite[n])
        end = re.search(r"[.!?।][\"'”’)]*$", bare)
        new = f"{bare[: end.start()]} {marks}{end.group(0)}" if end else f"{bare} {marks}"
        text = text[:at] + new + text[pos:]
        pos = at + len(new)
        changed += 1
    if not changed:
        return part
    cited = list(dict.fromkeys(m.group(0)[1:-1] for m in _MARK.finditer(text)))
    note = f"cited the lines the fact-checker found {changed} sentences in"
    return part.model_copy(update={"text": text, "cited": cited, "repairs": [*part.repairs, note]})


# Building a part from the reply

# A citation as models write it: [f3], [F3, f5], [f3][f5], (f3), [facts: f3 and 5], [f 3].
_CITATION = re.compile(
    r"[\[(]\s*(?:(?:facts?|sources?|ref)\s*:?\s*)?"
    r"([fF]\s?\d+(?:\s*(?:,|;|&|/|and)\s*[fF]?\s?\d+)*)\s*[\])]"
)
_GAP = re.compile(r"\[\s*gap\s*[:\-–]\s*([^\]\n]{1,200}?)\s*\]", re.I)
_MARK = re.compile(r"\[f\d+\]")  # a citation once code has written it
_LINK = re.compile(r"\[([^\]\n]+)\]\(\s*[^)\s]*\s*\)")
_URL = re.compile(r"(?:https?://|www\.)[^\s)\]]+")
_HEADING_LINE = re.compile(r"^\s{0,3}#{1,6}\s.*$", re.M)
_PREAMBLE = re.compile(r"^\s*(?:here(?:'s| is)|sure|certainly|okay|ok)\b[^\n]{0,120}:\s*\n", re.I)
_FENCE = re.compile(r"^\s*```[^\n]*$", re.M)
# The data block of the prompt, copied back: its marks, and fact lines ("f1 (site): quote").
_ECHO = re.compile(r"PAGE (?:START|END) [0-9a-f]{16}[^\n]*|^[ \t]*f\d+ \([^)\n]*\):[^\n]*$", re.M)
# A fact's label from the prompt inside a line, its quote pasted after it: the label goes, the
# text stays, cited or not, and the copy check sees it.
_LABEL = re.compile(r"\bf\d+ \((?:[\w-]+\.)+[a-z]{2,}\):\s*")
_LIST_LINE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")


def build(part: Part, reply: str, finish: str | None, research: briefs.Brief) -> Written:
    """PART as the model wrote it in REPLY, cleaned: its citations read and kept only if it was
    given them, links it typed unlinked, a heading or preamble it added dropped, an unfinished
    last sentence dropped, long paragraphs split. Every change is in `repairs`."""
    repairs: list[str] = []
    text = web.clean(reply, [])
    text = _FENCE.sub("", text)
    if (m := _PREAMBLE.match(text)) is not None:
        text = text[m.end() :]
        repairs.append(f"dropped the model's preamble: {m.group(0).strip()[:60]!r}")
    text, echoed = _ECHO.subn("", text)
    if echoed:
        repairs.append("dropped the facts list the model copied from its prompt")
    text, labels = _LABEL.subn("", text)
    if labels:
        repairs.append(f"dropped {labels} fact labels the model copied from its prompt")
    text, n = _HEADING_LINE.subn("", text)
    if n:
        repairs.append(f"dropped {n} headings the model wrote: code writes them")
    lines = text.strip().split("\n")
    if lines and part.heading and _bare(lines[0]) == _bare(part.heading):
        text = "\n".join(lines[1:])
        repairs.append("dropped the heading the model repeated as its first line")

    text, links = _LINK.subn(r"\1", text)
    text, urls = _URL.subn("", text)
    if links + urls:
        repairs.append(f"unlinked {links + urls} links the model typed: code makes the links")

    gaps: list[str] = []

    def gap(m: re.Match) -> str:
        gaps.append(" ".join(m.group(1).split()))
        return f"[gap: {gaps[-1]}]"

    text = _GAP.sub(gap, text)

    given = set(part.planned)
    dropped: list[str] = []

    def citation(m: re.Match) -> str:
        ids = [f"f{n}" for n in re.findall(r"\d+", m.group(1))]
        kept = [i for i in dict.fromkeys(ids) if i in given]
        dropped.extend(i for i in ids if i not in given)
        return "".join(f"[{i}]" for i in kept)

    text = _CITATION.sub(citation, text)
    if dropped:
        repairs.append(
            f"dropped {len(dropped)} citations of facts it wasn't given: {', '.join(dropped[:8])}"
        )
    text = _tidy_marks(text)

    if finish == "length":
        cut = _last_sentence_end(text)
        if cut is not None and cut < len(text.rstrip()):
            text = text[:cut]
            repairs.append("the reply hit its token limit: dropped the unfinished sentence")

    text, long = _short_paragraphs(text)
    if long:
        repairs.append(f"split {long} paragraphs of more than {MAX_PARAGRAPH_SENTENCES} sentences")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    cited = list(dict.fromkeys(m.group(0)[1:-1] for m in _MARK.finditer(text)))
    return Written(
        **part.model_dump(),
        text=text,
        words=count(text),
        cited=cited,
        gaps=gaps,
        dropped=list(dict.fromkeys(dropped)),
        unlinked=links + urls,
        long_paragraphs=long,
        repairs=repairs,
    )


def edited(
    part: Written, text: str, heading: str | None, research: briefs.Brief
) -> tuple[Written, list[str]]:
    """PART with a person's TEXT and HEADING (the review page), and what keeps it from being
    published. Their words stand as they typed them, links included; only the marks are read as
    the writer's are: [f3] or [f3, f5] cites facts, [gap: ...] marks one that's missing. A fact
    the brief doesn't have, or an empty part, is an error: the person fixes it, code doesn't
    guess."""
    errors: list[str] = []
    text = re.sub(r"\n{3,}", "\n\n", text.replace("\r\n", "\n").replace("\r", "\n")).strip()
    where = label(part)
    if not text:
        errors.append(f"{where}: the text is empty")
    if heading is not None and not heading.strip():
        errors.append(f"{where}: the heading is empty")
    known = {f.id for f in research.facts}
    unknown: list[str] = []

    def citation(m: re.Match) -> str:
        ids = [f"f{n}" for n in re.findall(r"\d+", m.group(1))]
        unknown.extend(i for i in ids if i not in known)
        return "".join(f"[{i}]" for i in dict.fromkeys(ids))

    gaps: list[str] = []

    def gap(m: re.Match) -> str:
        gaps.append(" ".join(m.group(1).split()))
        return f"[gap: {gaps[-1]}]"

    text = _tidy_marks(_CITATION.sub(citation, _GAP.sub(gap, text)))
    if unknown:
        errors.append(f"{where}: the brief has no fact {', '.join(dict.fromkeys(unknown))}")
    changed = part.model_copy(
        update={
            "text": text,
            "heading": " ".join(heading.split()) if heading is not None else None,
            "words": count(text),
            "cited": list(dict.fromkeys(m.group(0)[1:-1] for m in _MARK.finditer(text))),
            "gaps": gaps,
            "dropped": [],
            "unlinked": 0,
            "long_paragraphs": 0,
            "repairs": [],
            "edited": True,
        }
    )
    return changed, errors


def _bare(line: str) -> str:
    return re.sub(r"[\W_]+", " ", line).strip().lower()


def _tidy_marks(text: str) -> str:
    """Citations inside the sentence they back, before its full stop, a space before them:
    "100 g. [f3]" and "100 g[f3]." both become "100 g [f3]."."""
    text = re.sub(
        r"([.!?।])[ \t]*((?:\[f\d+\][ \t]*)+)",
        lambda m: " " + re.sub(r"\s+", "", m.group(2)) + m.group(1) + " ",
        text,
    )
    text = re.sub(r"(?<=[^\s\]])\[(f\d+|gap:)", r" [\1", text)
    text = re.sub(r"[ \t]+([.,;:!?])", r"\1", text)  # "[f3] ." left by a removed citation
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


def _last_sentence_end(text: str) -> int | None:
    ends = list(re.finditer(r"[.!?।][\"'”’)]*(?=\s|$)", text))
    return ends[-1].end() if ends else None


def _short_paragraphs(text: str) -> tuple[str, int]:
    """Paragraphs of more than MAX_PARAGRAPH_SENTENCES sentences split into even pieces at
    sentence ends; lists stay as they are. The words don't change."""
    out, long = [], 0
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.strip().splitlines() if line.strip()]
        if not lines:
            continue
        if any(_LIST_LINE.match(line) for line in lines):
            out.append("\n".join(lines))
            continue
        para = " ".join(lines)
        sents = passages.sentences(para)
        if len(sents) <= MAX_PARAGRAPH_SENTENCES:
            out.append(para)
            continue
        long += 1
        pieces = math.ceil(len(sents) / MAX_PARAGRAPH_SENTENCES)
        size = math.ceil(len(sents) / pieces)
        for i in range(0, len(sents), size):
            group = sents[i : i + size]
            out.append(para[group[0].start : group[-1].end])
    return "\n\n".join(out), long


def plain(text: str) -> str:
    """A part's text as a reader would read its words: no citation or gap marks."""
    text = _MARK.sub("", text)
    text = re.sub(r"\[gap: [^\]]*\]", "", text)
    return re.sub(r"[ \t]+([.,;:!?])", r"\1", text)


def count(text: str) -> int:
    return len(voice.words(claims.plain(plain(text))))


# Length


def length_round(written: Sequence[Written], target: int) -> list[int]:
    """The parts to ask again, by index: none if the post is within LENGTH_TOLERANCE of TARGET;
    else every part off its share by more than that, in the direction the post is off. (The
    first version asked only the furthest off, until the post would be within 5%: its parts came
    back short again, and the post missed 1,350 by one word.)"""
    total = sum(p.words for p in written)
    if abs(total - target) <= target * LENGTH_TOLERANCE:
        return []
    short = total < target
    return [
        i
        for i, p in enumerate(written)
        if (
            p.words < p.target * (1 - LENGTH_TOLERANCE)
            if short
            else p.words > p.target * (1 + LENGTH_TOLERANCE)
        )
    ]


def closer(before: Written, after: Written) -> Written:
    """The second reply if it's nearer the part's share, else the first, with a note either way."""
    if abs(after.words - after.target) < abs(before.words - before.target):
        note = f"asked again for length: {before.words} words, then {after.words}"
        return after.model_copy(update={"asked_again": True, "repairs": [*after.repairs, note]})
    note = (
        f"asked again for length: {before.words} words, then {after.words}, further off its"
        f" {before.target}: the first reply stands"
    )
    return before.model_copy(update={"asked_again": True, "repairs": [*before.repairs, note]})


# The post

FAQ_HEADING = {"en": "Frequently asked questions", "hinglish": "Aksar poochhe jaane waale sawaal"}
SOURCES_HEADING = {"en": "Sources", "hinglish": "Sources"}


def assemble(
    made: outline.Outline,
    written: Sequence[Written],
    research: briefs.Brief,
    profile: brand.Profile,
) -> Draft:
    markdown, cited_sources = render(made, written, research)
    issues = review(written, research, profile)
    draft = Draft(
        title=made.title,
        meta_description=made.meta_description,
        slug=made.slug,
        language=research.language,
        main_keyword=research.main_keyword,
        outline_by=made.made_by,
        target=research.target_words,
        words=sum(p.words for p in written),
        parts=list(written),
        markdown=markdown,
        sources=cited_sources,
        issues=issues,
        notes=[],
    )
    return draft.model_copy(update={"notes": notes(draft)})


def render(
    made: outline.Outline, written: Sequence[Written], research: briefs.Brief
) -> tuple[str, list[str]]:
    """The post's body as Markdown, and the ids of the sources it cites. Citations become links
    to the page at the quote, named by the site; a gap stays visible, in bold."""
    facts = {f.id: f for f in research.facts}
    by_source = {s.id: s for s in research.sources}
    cited: list[str] = []

    def links(m: re.Match) -> str:
        ids = re.findall(r"f\d+", m.group(0))
        shown: dict[str, str] = {}  # one link per source, to the first fact cited from it
        for i in ids:
            f = facts.get(i)
            if f is not None and f.source not in shown:
                shown[f.source] = f.link
        for s in shown:
            if s not in cited:
                cited.append(s)
        named = [
            f"[{host(by_source[s].url) if s in by_source else s}]({md_url(url)})"
            for s, url in shown.items()
        ]
        return f" ({', '.join(named)})" if named else ""

    def body(text: str) -> str:
        text = re.sub(r"\s*(?:\[f\d+\])+", links, text)
        return re.sub(r"\[gap: ([^\]]*)\]", r"**[GAP: \1]**", text)

    language = research.language
    out: list[str] = []
    in_faq = False
    for p in written:
        if p.kind == "section":
            out.append(f"{'#' * (p.level or 2)} {p.heading}")
        elif p.kind == "faq":
            if not in_faq:
                out.append(f"## {FAQ_HEADING.get(language, FAQ_HEADING['en'])}")
                in_faq = True
            out.append(f"### {p.heading}")
        if p.text:
            out.append(body(p.text))
        if p.picture:
            out.append(f"<!-- picture: {p.picture.replace('--', '-')} -->")
    out.append(f"**[{made.cta.text}]({md_url(made.cta.url)})**")
    if cited:
        out.append(f"## {SOURCES_HEADING.get(language, 'Sources')}")
        rows = []
        for s in cited:
            source = by_source[s] if s in by_source else None
            if source is None:
                continue
            title = re.sub(r"[\[\]]", "", source.title or "").strip()[:90]
            name = f"{title} ({host(source.url)})" if title else host(source.url)
            rows.append(f"- [{name}]({md_url(source.url)})")
        out.append("\n".join(rows))
    return "\n\n".join(out) + "\n", cited


def md_url(url: str) -> str:
    """URL safe inside a Markdown link: a bracket or a space in it would end the link."""
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


# The checks

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
# A nutrition figure: an amount of something in the food, or a share.
_FIGURE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:%|per\s?cent\b|percent\b|g\b|gm\b|grams?\b|mg\b|mcg\b|µg\b|kcal\b|"
    r"calories\b|cal\b|kj\b)",
    re.I,
)


def sentences(text: str) -> list[tuple[str, list[str], str]]:
    """A part's sentences (a list item is one), each as plain text, with the facts it cites and
    as written (its marks in)."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if any(_LIST_LINE.match(line) for line in lines):
            units = [_LIST_LINE.sub("", line) for line in lines]
        else:
            units = [s.text for s in passages.sentences(" ".join(lines))]
        for unit in units:
            ids = [m.group(0)[1:-1] for m in _MARK.finditer(unit)]
            if words := claims.plain(plain(unit)).strip():
                out.append((words, list(dict.fromkeys(ids)), unit))
    return out


def blocks(text: str) -> list[tuple[bool, list[tuple[str, list[str], str]]]]:
    """A part's paragraphs and lists in order, each with its sentences as sentences() gives
    them (so numbered alike), and whether it's a list."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        found = sentences(block)
        if found:
            out.append((any(_LIST_LINE.match(line) for line in block.splitlines()), found))
    return out


def numbers(text: str) -> set[str]:
    """The numbers in TEXT, as written ("1,000" as 1000; "1⁄4" as 1 and 4)."""
    return {n.replace(",", "") for n in _NUMBER.findall(text.replace("⁄", "/"))}


def review(
    written: Sequence[Written], research: briefs.Brief, profile: brand.Profile
) -> list[Issue]:
    """What code finds in each part's sentences."""
    quotes = {f.id: f.quote for f in research.facts}
    names = [profile.name, *(p.name for p in profile.products)]
    samples: dict[tuple[str, ...], str] = {}  # a run of words -> the first sample that has it
    for sample in profile.samples:
        for run in _runs(claims.plain(sample.text), COPIED_WORDS):
            samples.setdefault(run, f"the sample {sample.file}")
    sites = {s.id: host(s.url) for s in research.sources}
    pasted: dict[tuple[str, ...], str] = {}
    for f in research.facts:
        for run in _runs(f.quote, QUOTE_COPIED_WORDS):
            pasted.setdefault(run, f"{f.id}'s quote ({sites.get(f.source, f.source)})")
    issues: list[Issue] = []
    for p in written:
        found = sentences(p.text)
        for sentence, ids, _ in found:
            if ids:
                have = set().union(*(numbers(quotes.get(i, "")) for i in ids))
                if missing := sorted(numbers(sentence) - have):
                    issues.append(
                        Issue(
                            part=p.key, kind="number", sentence=sentence,
                            detail=f"{', '.join(missing)} not in the quotes of"
                            f" {', '.join(ids)}",
                        )
                    )  # fmt: skip
            elif m := _FIGURE.search(sentence):
                issues.append(
                    Issue(
                        part=p.key, kind="figure", sentence=sentence,
                        detail=f"'{m.group(0)}' with no fact cited",
                    )
                )  # fmt: skip
            if _DEVANAGARI.search(sentence):  # both languages are in Latin letters
                issues.append(
                    Issue(
                        part=p.key, kind="script", sentence=sentence,
                        detail="Devanagari letters in a post written in Latin letters",
                    )
                )  # fmt: skip
            for runs, n in ((samples, COPIED_WORDS), (pasted, QUOTE_COPIED_WORDS)):
                if copied := next((runs[r] for r in _runs(sentence, n) if r in runs), None):
                    issues.append(
                        Issue(
                            part=p.key, kind="copied", sentence=sentence,
                            detail=f"{n} words or more in a row from {copied}",
                        )
                    )  # fmt: skip
            for word in profile.words.avoid:
                if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", sentence, re.I):
                    issues.append(
                        Issue(
                            part=p.key, kind="avoid", sentence=sentence,
                            detail=f"'{word}' is on the brand's avoid list",
                        )
                    )  # fmt: skip
        units = [claims.Unit(n, "sentence", s) for n, (s, _, _) in enumerate(found, 1)]
        for flag in claims.rules(units, profile.claims, names):
            issues.append(
                Issue(
                    part=p.key, kind="claim", sentence=units[flag.unit - 1].text,
                    detail=f"{flag.rule}: {flag.reason}",
                )
            )  # fmt: skip
        for g in p.gaps:
            where = next((s for s, _, raw in found if f"[gap: {g}]" in raw), "")
            issues.append(Issue(part=p.key, kind="gap", sentence=where, detail=g))
    return issues


def _runs(text: str, n: int) -> set[tuple[str, ...]]:
    """TEXT's runs of N words, lower case."""
    ws = [w.lower() for w in voice.words(text)]
    return {tuple(ws[i : i + n]) for i in range(len(ws) - n + 1)}


def keyword_first(draft: Draft) -> bool:
    """Whether the main keyword is in the post's first paragraph (F7 checks it)."""
    intro = next((p for p in draft.parts if p.kind == "intro"), None)
    first = plain(intro.text.split("\n\n")[0]) if intro and intro.text else ""
    return outline.has_phrase(first, draft.main_keyword)


def notes(draft: Draft) -> list[str]:
    """For the person: the length, the keyword's place, planned facts the writer left out."""
    out = []
    low = math.ceil(draft.target * (1 - LENGTH_TOLERANCE))
    high = math.floor(draft.target * (1 + LENGTH_TOLERANCE))
    if not low <= draft.words <= high:
        out.append(f"{draft.words} words; the target is {draft.target} ({low}-{high})")
    again = [p.key for p in draft.parts if p.asked_again]
    if again:
        out.append(f"asked again for length: {', '.join(again)}")
    if not keyword_first(draft):
        out.append(f"the first paragraph lacks the main keyword ({draft.main_keyword})")
    for p in draft.parts:
        if unused := [f for f in p.planned if f not in p.cited]:
            out.append(f"{label(p)}: planned facts not cited: {', '.join(unused)}")
        if not p.text:
            out.append(f"{label(p)}: the model wrote nothing usable")
    if gaps := draft.gaps:
        out.append(f"{len(gaps)} gaps marked: facts the writer needed and the brief doesn't have")
    return out
