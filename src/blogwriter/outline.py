"""The outline stage (F3): from the brief and the brand profile to the plan a person approves
before anything is written. The spec calls it the cheapest place to change direction: a person
reads it in a minute and edits it or approves it, and only then does the writer spend its calls.

A model plans; code checks and fixes.

- The model writes the titles, the meta description, the headings and one line on what each part
  does, and points at the brief's facts by id. It doesn't restate them: the points under a heading
  are those facts, each with its source and quote, so the plan can't misquote a source, and the
  person reviewing it sees the evidence, not a 3B model's summary of it.
- Code picks the FAQ: 4-6 of the questions readers ask (the search box's first) that a fact
  answers, and none about a disease (FSSAI reg. 10(1)); a person can add one back. A fact
  counts as an answer only if its quote shares a word with the question: the brief's tags are a
  model's, and often wrong.
- Code fixes what it can check: fact ids that aren't in the brief are dropped (a fact line
  copied whole is read as its id), headings for parts code adds (a conclusion, the FAQ) are
  dropped, the main keyword
  goes in the title (an alternative that has it is swapped in), the meta description is held
  under 155 characters, 2-4 pictures follow distinct sections, each part gets its share of the
  target length so the draft can land within 10% of it, and the slug comes from the keyword.
- Code notes what it can't fix, for the person: the claim rules over every heading and line (a
  heading that says "cures" is cheapest to catch here) and over the quotes of the facts cited,
  the brand's avoid words, sections that cite nothing, picture ideas against the image rules,
  unused facts.

An edited outline (`blogwriter approve N --outline FILE`) goes through the same review: errors (a
fact the brief doesn't have, a meta description too long) refuse the approval, notes are shown.

A person may instead send the outline back with a note (`blogwriter replan N --note`, or the
review page): the stage runs again and asks the planner in the same conversation, its last reply
then the note, and code builds and reviews the reply as it did the first."""

import json
import re
from collections.abc import Iterable, Sequence
from typing import Any, Literal

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict

from blogwriter import brand, claims, gateway, jobs, passages, web
from blogwriter import brief as briefs

MIN_FAQ, MAX_FAQ = 4, 6  # the spec
FAQ_FACTS = 3  # an FAQ answer is short: its question's first facts
MIN_PICTURES, MAX_PICTURES = 2, 4  # the spec: 2-4 in-post images, besides the cover
MAX_META = 154  # the spec: under 155 characters
MAX_TITLE = 60  # longer titles are cut off in search results
MIN_SECTIONS, MAX_SECTIONS = 3, 8  # main (H2) sections: this project's bar, not the spec's
MAX_HEADINGS = 12  # H2s and H3s kept from the model's reply
MAX_FACTS_SHOWN = 45  # facts in the prompt (~25 tokens each): llama3.2 has 4,096 tokens
MAX_SLUG = 60
MAX_REPLY = 1400  # tokens the planner may answer with
# Shares of the target length; the sections share the rest, by how many facts each cites.
INTRO_SHARE, CLOSING_SHARE, FAQ_SHARE = 0.08, 0.07, 0.2
FAQ_WORDS = 60  # per answer, at most


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Part(_Model):
    """The opening or the closing paragraphs."""

    about: str = ""  # what it does, for the writer
    facts: list[str] = []
    words: int = 0


class Section(_Model):
    level: Literal[2, 3]  # an H3 belongs to the H2 before it
    heading: str
    about: str = ""
    facts: list[str] = []  # the brief's fact ids, in the order to use them
    words: int = 0  # its share of the target length
    picture: str | None = None  # what a picture after the section shows; None: no picture


class Faq(_Model):
    question: str | None = None  # the brief's question id; None: a person's own question
    text: str
    facts: list[str] = []
    words: int = 0


class Outline(_Model):
    title: str
    alternatives: list[str] = []
    meta_description: str
    slug: str
    cover: str  # what the cover picture shows
    intro: Part
    sections: list[Section]
    faq: list[Faq]
    closing: Part
    cta: brand.Cta  # the brand's call to action, after the closing
    # Who made it: the model; code, from the brief, when the model's reply had no usable
    # sections; or a person who edited it.
    made_by: Literal["model", "fallback", "person"] = "model"
    repairs: list[str] = []  # what code changed in the model's reply
    notes: list[str] = []  # for the person approving it

    def plan(self) -> dict:
        """The outline without who made it and the notes: what an edit changes."""
        return self.model_dump(mode="json", exclude={"made_by", "repairs", "notes"})


# The stage


async def run(ctx: jobs.StageContext) -> dict:
    """The stage's runner: the outline, as JSON."""
    return (await plan(ctx)).model_dump(mode="json")


async def plan(ctx: jobs.StageContext) -> Outline:
    research = briefs.Brief.model_validate(await ctx.output("research"))
    profile = await ctx.profile()
    faq, _ = pick_faq(research)
    asked = await notes_for(ctx.conn, ctx.post.post_id)
    await ctx.say("planning the outline again, for your note" if asked else "planning the outline")
    # The reply is saved as the model gave it, and built on every run: a rerun asks nothing
    # again, and a fix to the code below applies to a saved reply too.
    saved = await ctx.step("outline", lambda: _ask(ctx, research, profile, faq))
    unusable = False
    for n, note in enumerate(asked, 1):
        sent = [*messages(research, profile, faq), *again(saved, note)]
        reply = await ctx.step(f"outline:note:{n}", lambda sent=sent: _call(ctx, sent))
        # A reply to a note that isn't usable (cut off at its token limit, say) leaves the
        # outline as it was: code's fallback from the brief would be worse than what the person
        # sent back.
        unusable = reply["reply"] is None and saved["reply"] is not None
        if not unusable:
            saved = reply
    made = build(saved["reply"], research, profile)
    if asked:
        said = (
            f"the planner's reply to your note wasn't usable, so the outline is as it was: edit"
            f" it yourself, or send a shorter note. Your note: {asked[-1]}"
            if unusable
            else f"planned again for your note: {asked[-1]}"
        )
        made = made.model_copy(update={"notes": [said, *made.notes]})
    errors, _ = review(made, research, profile)
    if errors:  # build() makes a valid outline from any reply: this is a bug
        raise jobs.Permanent("the outline code built doesn't hold: " + "; ".join(errors))
    return made


# The FAQ


def pick_faq(research: briefs.Brief) -> tuple[list[Faq], list[str]]:
    """Up to MAX_FAQ questions a fact answers, and the ids of those left out because no fact
    the brief tags to them looks like an answer. The search box's questions first (what readers
    type), then the model's, each in the brief's order. None about a disease: the post may
    report what a source says, never that the food prevents, treats or cures one, and an FAQ
    answer is where that line is easiest to cross."""
    by_id = {f.id: f for f in research.facts}
    usable = [q for q in research.questions if q.facts and not q.risky]
    usable.sort(key=lambda q: q.origin != "autocomplete")  # stable: the brief's order within
    faq, unmatched = [], []
    for q in usable:
        facts = answers(q, [by_id[f] for f in q.facts if f in by_id], research)
        if not facts:
            unmatched.append(q.id)
        elif len(faq) < MAX_FAQ:
            faq.append(Faq(question=q.id, text=q.text, facts=facts[:FAQ_FACTS]))
    return faq, unmatched


def answers(q: briefs.Question, tagged: Sequence[briefs.Fact], research: briefs.Brief) -> list[str]:
    """The ids of the TAGGED facts whose quote shares a word with Q besides the subject's names.
    The research model tagged them, and Topic 4 found its tags often wrong ("how to make sattu
    powder" answered by a ladoo recipe). A tag is dropped only on evidence: some facts in the
    brief use the question's words and this one doesn't. Where no fact does (an answer in other
    words, a Hinglish question with English sources) or the question is only the subject ("What
    is sattu?"), words can't tell, and the tags stand; the review notes them."""
    asked = _asked(q, research)
    if not checkable(q, research):
        return [f.id for f in tagged]
    return [f.id for f in tagged if asked & set(passages.terms(f.quote))]


def checkable(q: briefs.Question, research: briefs.Brief) -> bool:
    """Whether words can check Q's answers: it asks about more than the subject, and some fact
    in the brief uses one of those words."""
    asked = _asked(q, research)
    return bool(asked & {t for f in research.facts for t in passages.terms(f.quote)})


def _asked(q: briefs.Question, research: briefs.Brief) -> set[str]:
    return set(passages.terms(q.text)) - set(passages.terms(" ".join(research.subject)))


# The model's plan


OUTLINE_VERSION = "1"
OUTLINE_SYSTEM = f"""You plan a blog post from its research brief. Reply with JSON only.
{web.DATA_RULE}
The facts are listed as "f12 [s3, tier 1]: what it says". The post may state a fact only if it \
is in that list: cite facts by their ids, and add none of your own.
- title: the post's title in the post's language, under 60 characters, with the main keyword.
- alternatives: 2 other titles.
- meta_description: what a searcher sees under the title: one or two sentences, under 150 \
characters, with the main keyword.
- intro: what the opening paragraph does, in one sentence, and the ids of the facts it uses.
- sections: 4 to 7 headings in reading order, in the post's language. level 2 for a main \
heading, 3 for a heading under the one before it. Put the main keyword in one heading. For \
each: about, one sentence on what the section covers; facts, the ids of the facts it uses, \
each fact in one section at most.
- pictures: 2 to 4 pictures inside the post. after: the number of the section a picture \
follows (1 is the first section). shows: what it shows, in a few words. No words, faces, logos \
or packaging in a picture.
- cover: what the cover picture shows.
- closing: what the last paragraph does before the call to action, in one sentence.
Make no heading of a question the FAQ answers. No heading or line may say the food prevents, \
treats or cures a disease."""

_STRINGS = {"type": "array", "items": {"type": "string"}}
OUTLINE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "alternatives": _STRINGS,
        "meta_description": {"type": "string"},
        "intro": {
            "type": "object",
            "properties": {"about": {"type": "string"}, "facts": _STRINGS},
            "required": ["about", "facts"],
            "additionalProperties": False,
        },
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "heading": {"type": "string"},
                    "level": {"type": "integer"},
                    "about": {"type": "string"},
                    "facts": _STRINGS,
                },
                "required": ["heading", "level", "about", "facts"],
                "additionalProperties": False,
            },
        },
        "pictures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"after": {"type": "integer"}, "shows": {"type": "string"}},
                "required": ["after", "shows"],
                "additionalProperties": False,
            },
        },
        "cover": {"type": "string"},
        "closing": {"type": "string"},
    },
    "required": [
        "title",
        "alternatives",
        "meta_description",
        "intro",
        "sections",
        "pictures",
        "cover",
        "closing",
    ],
    "additionalProperties": False,
}

LANGUAGES = {
    "en": "English",
    "hinglish": "Hinglish (Hindi in Latin letters, mixed with English, as Indian readers write"
    " it): the titles, meta description and headings in Hinglish; the about lines in English",
}


def prompt(research: briefs.Brief, profile: brand.Profile, faq: Sequence[Faq]) -> str:
    """The user message: the post, the brand, the questions, and the brief's facts as data (the
    points and the angle are a model's words about page text)."""
    tiers = {s.id: s.tier for s in research.sources}
    shown = research.facts[:MAX_FACTS_SHOWN]
    facts = [
        f"{f.id} [{f.source}, tier {tiers.get(f.source, '?')}]: {f.point[:120]}" for f in shown
    ]
    in_faq = {item.question for item in faq}
    open_questions = [
        q.text for q in research.questions if q.facts and not q.risky and q.id not in in_faq
    ]
    data = "\n".join(
        [
            f"Angle: {research.angle or '(none)'}",
            "What the top articles leave out: " + ("; ".join(research.gaps.other) or "(not known)"),
            "",
            "Facts:",
            *facts,
        ]
    )
    products = ", ".join(p.name for p in profile.products)
    lines = [
        f"Topic: {research.topic}",
        f"Language: {LANGUAGES.get(research.language, research.language)}",
        f"Readers: {research.audience}",
        f"Length: {research.target_words} words",
        f"Main keyword: {research.main_keyword}",
        f"Brand: {profile.name}, which sells {products}. Voice: {profile.voice.summary[:300]}",
        f"The post ends with this call to action: {profile.defaults.cta.text}",
        "",
        "The FAQ answers these (no sections on them):",
        *(f"- {item.text}" for item in faq),
        "",
        "Other reader questions a section may answer:",
        *(f"- {q}" for q in open_questions or ["(none)"]),
        "",
        web.as_data(data, ref="brief", url="(the research brief)", tier=None),
    ]
    return "\n".join(lines)


def messages(research: briefs.Brief, profile: brand.Profile, faq: Sequence[Faq]) -> list[dict]:
    return [
        {"role": "system", "content": OUTLINE_SYSTEM},
        {"role": "user", "content": prompt(research, profile, faq)},
    ]


# What the planner is told when a person sends the outline back. Only the last reply and the
# latest note: on a 4,096-token model the first call already takes about half.
AGAIN = (
    "The person who approves the outline sent it back with this note:\n{note}\n\nWrite the"
    " whole outline again as JSON in the same shape, changed as the note asks and otherwise as"
    " it was. The rules above still hold: cite only the facts listed, and no heading or line"
    " may say the food prevents, treats or cures a disease."
)


def again(saved: dict, note: str) -> list[dict]:
    """The planner's last reply (SAVED, a step's), then the person's NOTE."""
    last = saved["reply"]
    compact = json.dumps(last, ensure_ascii=False, separators=(",", ":"))  # tokens are scarce
    return [
        {"role": "assistant", "content": compact if last is not None else "{}"},
        {"role": "user", "content": AGAIN.format(note=note)},
    ]


async def _ask(
    ctx: jobs.StageContext, research: briefs.Brief, profile: brand.Profile, faq: Sequence[Faq]
) -> dict:
    return await _call(ctx, messages(research, profile, faq))


async def _call(ctx: jobs.StageContext, sent: list) -> dict:
    reply = await ctx.chat(
        sent,
        role="planner",
        prompt="outline",
        version=OUTLINE_VERSION,
        # Post 1's first outline took 962 tokens, and a note asking for more headings ran out
        # at 1,000; a reply to a note gets about 2,600 tokens in, so 1,400 out still fits
        # llama3.2's 4,096.
        max_tokens=MAX_REPLY,
        response_format=gateway.json_schema("outline", OUTLINE_SCHEMA),
    )
    return {"reply": gateway.json_reply(reply)}


# Building the outline from the reply


def build(data: dict | None, research: briefs.Brief, profile: brand.Profile) -> Outline:
    """The outline from the model's reply (DATA, None if it wasn't JSON), every fix recorded in
    `repairs`, and reviewed: `notes` hold what a person should look at."""
    repairs: list[str] = []
    faq, unmatched = pick_faq(research)
    if unmatched:
        repairs.append(
            f"left out of the FAQ: {', '.join(unmatched)}; no fact the brief tags to them shares a"
            " word with the question"
        )
    known = {f.id for f in research.facts}
    unknown: list[str] = []
    copied = 0

    def ids(value: Any) -> list[str]:
        nonlocal copied
        found = []
        for item in value if isinstance(value, list) else []:
            text = str(item).strip()
            # "f12", "F12" or "12"; or a fact line copied whole: "f12 [s3, tier 1]: ..."
            m = re.match(r"[fF]?\s*(\d+)(?!\d)(.*)", text, re.S)
            fact = f"f{m.group(1)}" if m else text
            if fact not in known:
                unknown.append(text[:20])
                continue
            copied += bool(m and m.group(2).strip())
            if fact not in found:
                found.append(fact)
        return found

    data = data if isinstance(data, dict) else {}
    made_by: Literal["model", "fallback"] = "model"
    sections = _sections(data.get("sections"), ids)
    if added := [s.heading for s in sections if _ADDED_BY_CODE.fullmatch(s.heading)]:
        sections = [s for s in sections if not _ADDED_BY_CODE.fullmatch(s.heading)]
        repairs.append(
            "dropped the headings for parts code adds (the intro, the FAQ, the closing):"
            f" {'; '.join(added)}"
        )
    pictures = data.get("pictures")
    if len(sections) > MAX_HEADINGS:
        repairs.append(f"kept the first {MAX_HEADINGS} of {len(sections)} headings")
        sections = sections[:MAX_HEADINGS]
    if not sections:
        repairs.append(
            "the model's reply had no usable sections, so code built them from the brief's"
            " questions: rewrite the headings"
            if data
            else "the model's reply wasn't JSON, so code built the outline from the brief:"
            " rewrite the title, meta description and headings"
        )
        made_by = "fallback"
        backup = _fallback(research, faq, unmatched)
        # The model's title, meta description and the rest are kept if it gave them; its
        # pictures pointed at its own sections, so they go.
        data = backup | {k: v for k, v in data.items() if v and k not in ("sections", "pictures")}
        sections, pictures = _sections(backup["sections"], ids), None

    _place_pictures(sections, pictures, repairs)
    title, alternatives = _titles(data, research, repairs)
    meta = _meta(data.get("meta_description"), research, repairs)
    intro = data.get("intro") if isinstance(data.get("intro"), dict) else {}
    cover = _text(data.get("cover"), 200)
    if not cover:
        cover = f"a picture for: {title}"
        repairs.append("no cover idea: code made one from the title")
    if copied:
        repairs.append(f"read {copied} fact lines the model copied whole as their ids")
    if unknown:
        repairs.append(
            f"dropped {len(unknown)} fact ids the brief doesn't have: {', '.join(unknown[:8])}"
        )
    made = Outline(
        title=title,
        alternatives=alternatives,
        meta_description=meta,
        slug=slugify(research.main_keyword or title),
        cover=cover,
        intro=Part(about=_text(intro.get("about"), 300), facts=ids(intro.get("facts"))),
        sections=sections,
        faq=list(faq),
        closing=Part(about=_text(data.get("closing"), 300)),
        cta=profile.defaults.cta,
        made_by=made_by,
        repairs=repairs,
    )
    made = budget(made, research.target_words)
    _, notes = review(made, research, profile)
    return made.model_copy(update={"notes": notes})


def _sections(value: Any, ids: Any) -> list[Section]:
    out = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        heading = _heading(item.get("heading"))
        if not heading:
            continue
        level = 3 if item.get("level") == 3 and out else 2  # an H3 needs an H2 before it
        out.append(
            Section(
                level=level,
                heading=heading,
                about=_text(item.get("about"), 300),
                facts=ids(item.get("facts")),
            )
        )
    return out


# Headings for parts the outline has already: a model adds them out of habit.
_ADDED_BY_CODE = re.compile(
    r"(?:introduction|intro|conclusion|in conclusion|final thoughts|summary|wrapping up|"
    r"faqs?|frequently asked questions|questions and answers)[.:!]?",
    re.I,
)


def _heading(value: Any) -> str:
    """A heading without the Markdown marks, numbering or quotes a model adds."""
    text = _text(value, 120)
    text = re.sub(r"^(?:\s*(?:#+|h[23]:|\d+[.)](?=\s)))+\s*", "", text, flags=re.I)
    return text.strip(" \"'*").strip()


def _place_pictures(sections: list[Section], value: Any, repairs: list[str]) -> None:
    """The model's pictures on the sections they follow (one per section, at most MAX_PICTURES),
    then, if fewer than MIN_PICTURES, more after the main sections citing the most facts."""
    dropped = 0
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        after, shows = item.get("after"), _text(item.get("shows"), 200)
        placed = sum(s.picture is not None for s in sections)
        if (
            not isinstance(after, int)
            or not 1 <= after <= len(sections)
            or not shows
            or sections[after - 1].picture is not None
            or placed == MAX_PICTURES
        ):
            dropped += 1
            continue
        sections[after - 1] = sections[after - 1].model_copy(update={"picture": shows})
    if dropped:
        repairs.append(
            f"dropped {dropped} picture ideas: after a section that isn't there or has one, or"
            f" past {MAX_PICTURES}"
        )
    need = min(MIN_PICTURES, len(sections)) - sum(s.picture is not None for s in sections)
    if need > 0:
        free = [i for i, s in enumerate(sections) if s.picture is None]
        free.sort(key=lambda i: (sections[i].level, -len(sections[i].facts), i))
        for i in sorted(free[:need]):
            shows = f"a picture for: {sections[i].heading}"
            sections[i] = sections[i].model_copy(update={"picture": shows})
        repairs.append(f"added {need} picture ideas from headings: describe what they show")


def _titles(data: dict, research: briefs.Brief, repairs: list[str]) -> tuple[str, list[str]]:
    """The title and its alternatives; if the title lacks the main keyword and an alternative
    has it, they swap."""
    raw = [data.get("title"), *(data.get("alternatives") or [])]
    titles = list(dict.fromkeys(t for t in (_heading(v) for v in raw) if t))
    if not titles:
        titles = [_text(research.topic, 100)]
        repairs.append("no title: the topic is the title")
    if not has_phrase(titles[0], research.main_keyword):
        with_keyword = next((t for t in titles[1:] if has_phrase(t, research.main_keyword)), None)
        if with_keyword is not None:
            titles.remove(with_keyword)
            titles.insert(0, with_keyword)
            repairs.append("the title lacked the main keyword: an alternative that has it is first")
    return titles[0], titles[1:3]


def _meta(value: Any, research: briefs.Brief, repairs: list[str]) -> str:
    text = _text(value, 1000)
    if not text:
        text = _text(research.angle, 1000)
        repairs.append("no meta description: code took the angle's words; rewrite it")
    if len(text) > MAX_META:
        cut = text[: MAX_META + 1]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        text = cut[: end + 1] if end >= 60 else cut.rsplit(" ", 1)[0].rstrip(",;:-")
        repairs.append(f"cut the meta description to {len(text)} characters: check it reads well")
    return text


def _fallback(research: briefs.Brief, faq: Sequence[Faq], unmatched: Sequence[str]) -> dict:
    """An outline from the brief alone: a section per question a fact answers that isn't in the
    FAQ, then one for the facts left. Plain, but grounded, and the person approving rewrites it.
    UNMATCHED: questions whose tagged facts don't look like answers: no section of their own."""
    skip = {item.question for item in faq} | set(unmatched)
    sections = [
        {"heading": q.text, "level": 2, "about": f"answers: {q.text}", "facts": q.facts}
        for q in research.questions
        if q.facts and not q.risky and q.id not in skip
    ]
    used = {f for s in sections for f in s["facts"]} | {f for item in faq for f in item.facts}
    rest = [f.id for f in research.facts if f.id not in used] or [f.id for f in research.facts]
    subject = research.subject[0] if research.subject else research.main_keyword
    sections.append(
        {
            "heading": f"What the sources say about {subject}",
            "level": 2,
            "about": "the facts no other section uses",
            "facts": rest[:8],
        }
    )
    return {
        "title": research.topic,
        "alternatives": [],
        "meta_description": research.angle,
        "intro": {"about": research.angle, "facts": []},
        "sections": sections,
        "pictures": [],
        "cover": "",
        "closing": "",
    }


def budget(made: Outline, target: int) -> Outline:
    """Each part's share of TARGET words: the opening and closing a fixed share, each FAQ answer
    up to FAQ_WORDS, the sections the rest, by how many facts each cites. Rounded to tens; the
    last section takes the remainder, so the parts add up to TARGET."""
    intro = _tens(target * INTRO_SHARE)
    closing = _tens(target * CLOSING_SHARE)
    per_faq = _tens(min(FAQ_WORDS, target * FAQ_SHARE / len(made.faq))) if made.faq else 0
    rest = target - intro - closing - per_faq * len(made.faq)
    weights = [1 + len(s.facts) for s in made.sections]
    shares = [_tens(rest * w / sum(weights)) for w in weights]
    shares[-1] += rest - sum(shares)
    return made.model_copy(
        update={
            "intro": made.intro.model_copy(update={"words": intro}),
            "closing": made.closing.model_copy(update={"words": closing}),
            "faq": [f.model_copy(update={"words": per_faq}) for f in made.faq],
            "sections": [
                s.model_copy(update={"words": n})
                for s, n in zip(made.sections, shares, strict=True)
            ],
        }
    )


def _tens(n: float) -> int:
    """N to the nearest ten, halves up (round() takes halves to the even ten: 105 -> 100)."""
    return int(n / 10 + 0.5) * 10


def slugify(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    slug = "-".join(words)
    if len(slug) > MAX_SLUG:
        slug = slug[: MAX_SLUG + 1].rsplit("-", 1)[0]
    return slug or "post"


def has_phrase(text: str, phrase: str) -> bool:
    """PHRASE's words, in order, in TEXT, whatever the case and punctuation."""
    words = re.findall(r"[^\W_]+", phrase.lower())
    if not words:
        return False
    return re.search(r"\b" + r"\W+".join(map(re.escape, words)) + r"\b", text.lower()) is not None


def _text(value: Any, chars: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(web.clean(value, []).split())[:chars]


# The review: errors refuse an approval; notes are for the person


PEOPLE = re.compile(
    r"\b(?:person|people|woman|women|man|men|girl|boy|child|children|kids?|family|mother|"
    r"grandmother|father|farmer|cook|chef)\b",
    re.I,
)
FACES = re.compile(r"\b(?:faces?|smil\w*|portrait|selfie)\b", re.I)
_TEXT_IN_PICTURE = re.compile(
    r"\b(?:text|words?|letters?|label\w*|logos?|brand\w*|packet|packag\w*|signs?|written|"
    r"infographic|chart|caption)\b",
    re.I,
)


def review(made: Outline, research: briefs.Brief, profile: brand.Profile) -> tuple[list, list]:
    """(errors, notes). Errors break what later stages rely on: facts the brief doesn't have,
    the meta description's length, pictures. Notes are for the person approving it."""
    errors: list[str] = []
    notes: list[str] = []
    known = {f.id for f in research.facts}
    questions = {q.id: q for q in research.questions}
    h2 = [s for s in made.sections if s.level == 2]
    keyword = research.main_keyword

    cited = cited_facts(made)
    if unknown := sorted(set(cited) - known, key=_order):
        errors.append(f"facts the brief doesn't have: {', '.join(unknown)}")
    if not made.title.strip():
        errors.append("no title")
    if not made.meta_description.strip():
        errors.append("no meta description")
    elif len(made.meta_description) > MAX_META:
        errors.append(
            f"the meta description is {len(made.meta_description)} characters; the spec says"
            f" under 155"
        )
    if not made.sections:
        errors.append("no sections")
    elif made.sections[0].level != 2:
        errors.append("the first heading must be an H2")
    pictures = sum(s.picture is not None for s in made.sections)
    if not min(MIN_PICTURES, len(made.sections)) <= pictures <= MAX_PICTURES:
        errors.append(f"{pictures} pictures in the post; the spec asks for 2 to 4")
    if not made.cover.strip():
        errors.append("no cover picture")
    for item in made.faq:
        if item.question is not None and item.question not in questions:
            errors.append(f"FAQ {item.text[:40]!r}: the brief has no question {item.question}")

    if not has_phrase(made.title, keyword):
        notes.append(f"the title lacks the main keyword ({keyword})")
    if len(made.title) > MAX_TITLE:
        notes.append(f"the title is {len(made.title)} characters; search results show about 60")
    if not any(has_phrase(s.heading, keyword) for s in made.sections):
        notes.append(f"no heading has the main keyword ({keyword})")
    if not has_phrase(made.meta_description, keyword):
        notes.append(f"the meta description lacks the main keyword ({keyword})")
    if len(made.alternatives) != 2:
        notes.append(f"{len(made.alternatives)} alternative titles; the spec asks for 2")
    if not MIN_SECTIONS <= len(h2) <= MAX_SECTIONS:
        notes.append(f"{len(h2)} main sections (H2)")
    if bare := [s.heading for s in main_sections(made) if not s.facts]:
        notes.append(
            "sections citing no fact (fine for a recipe or how-to; anything else is opinion):"
            f" {'; '.join(bare)}"
        )
    if not MIN_FAQ <= len(made.faq) <= MAX_FAQ:
        available = len(pick_faq(research)[0])
        notes.append(
            f"{len(made.faq)} FAQ questions; the spec asks for 4 to 6 (the brief answers"
            f" {available} questions that aren't about a disease)"
        )
    unchecked = [
        q.id
        for item in made.faq
        if (q := questions.get(item.question or "")) is not None
        and _asked(q, research)
        and not checkable(q, research)
    ]
    if unchecked:
        notes.append(
            f"FAQ answers words can't check: {', '.join(unchecked)} (no fact uses their words);"
            " read their facts' quotes"
        )
    for item in made.faq:
        if not item.facts:
            notes.append(f"FAQ {item.text[:50]!r} cites no fact: the writer will mark a gap")
        q = questions.get(item.question or "")
        if q is not None and q.risky:
            notes.append(
                f"FAQ {item.text[:50]!r} asks about a disease: answer only with what a source"
                " says, never that the food prevents, treats or cures it (FSSAI reg. 10(1))"
            )
    in_faq = {item.question for item in made.faq}
    if left := [q.id for q in research.questions if q.risky and q.facts and q.id not in in_faq]:
        notes.append(
            f"left out of the FAQ, as about a disease: {', '.join(left)} (add one back only if"
            " the brand reports what studies found)"
        )
    unused = [f for f in research.facts if f.id not in set(cited)]
    if unused:
        tiers = {s.id: s.tier for s in research.sources}
        trusted = [f.id for f in unused if tiers.get(f.source) == 1]
        notes.append(
            f"{len(unused)} of {len(research.facts)} facts unused"
            + (f", tier 1 among them: {', '.join(trusted[:10])}" if trusted else "")
        )
    total = (
        made.intro.words
        + made.closing.words
        + sum(s.words for s in made.sections)
        + sum(f.words for f in made.faq)
    )
    if abs(total - research.target_words) > research.target_words * 0.1:
        notes.append(f"the parts add up to {total} words; the target is {research.target_words}")
    notes.extend(wording(made, profile))
    if risky := risky_facts(made, research, profile):
        notes.append(
            "facts cited whose quotes make claims the brand can't make itself: "
            + "; ".join(risky)
            + ". The post may only report them, with their source, and the claim-checker will"
            " hold every sentence to the rules: drop the ones you don't need"
        )
    notes.extend(_picture_notes(made, profile))
    return errors, notes


def risky_facts(made: Outline, research: briefs.Brief, profile: brand.Profile) -> list[str]:
    """The cited facts whose quotes the claim rules flag, as "f2 (health: 'detox')". A tier-1
    page can say a food "flushes out toxins" (Topic 4's Rajasthan report did)."""
    by_id = {f.id: f for f in research.facts}
    cited = [f for f in dict.fromkeys(cited_facts(made)) if f in by_id]
    units = [claims.Unit(n, "sentence", by_id[f].quote) for n, f in enumerate(cited, 1)]
    names = [profile.name, *(p.name for p in profile.products)]
    first: dict[int, claims.Flag] = {}
    for flag in claims.rules(units, profile.claims, names):
        first.setdefault(flag.unit, flag)
    return [f"{cited[n - 1]} ({f.rule}: {f.reason})" for n, f in sorted(first.items())]


def cited_facts(made: Outline) -> list[str]:
    return [
        *made.intro.facts,
        *(f for s in made.sections for f in s.facts),
        *(f for item in made.faq for f in item.facts),
    ]


def main_sections(made: Outline) -> list[Section]:
    """Each H2 with its H3s' facts added: a main section cites what its subsections cite."""
    out: list[Section] = []
    for s in made.sections:
        if s.level == 2 or not out:
            out.append(s.model_copy())
        else:
            out[-1] = out[-1].model_copy(update={"facts": [*out[-1].facts, *s.facts]})
    return out


def _order(fact: str) -> tuple[int, str]:
    m = re.fullmatch(r"f(\d+)", fact)
    return (int(m.group(1)), "") if m else (10**9, fact)


def texts(made: Outline) -> list[tuple[str, str]]:
    """Every piece of text in the outline that could reach a reader, with where it is."""
    out = [("title", made.title)]
    out += [(f"alternative {i}", t) for i, t in enumerate(made.alternatives, 1)]
    out += [("meta description", made.meta_description), ("intro", made.intro.about)]
    for i, s in enumerate(made.sections, 1):
        out += [(f"heading {i}", s.heading), (f"section {i}", s.about)]
        if s.picture:
            out.append((f"picture after {i}", s.picture))
    out += [(f"FAQ {i}", item.text) for i, item in enumerate(made.faq, 1)]
    out += [("cover", made.cover), ("closing", made.closing.about)]
    return [(where, text) for where, text in out if text.strip()]


def wording(made: Outline, profile: brand.Profile) -> list[str]:
    """The claim rules and the brand's avoid words over the outline's text."""
    found = texts(made)
    units = [claims.Unit(n, "sentence", text) for n, (_, text) in enumerate(found, 1)]
    names = [profile.name, *(p.name for p in profile.products)]
    notes = [
        f"{found[f.unit - 1][0]}: {f.rule} claim ({f.reason}): {found[f.unit - 1][1][:80]!r}"
        for f in claims.rules(units, profile.claims, names)
    ]
    for where, text in found:
        for word in profile.words.avoid:
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I):
                notes.append(f"{where}: '{word}' is on the brand's avoid list")
    return notes


def _picture_notes(made: Outline, profile: brand.Profile) -> Iterable[str]:
    ideas = [("cover", made.cover)] + [
        (f"picture after {i}", s.picture) for i, s in enumerate(made.sections, 1) if s.picture
    ]
    people = profile.images.people
    seen: dict[str, str] = {}
    for where, idea in ideas:
        if (same := " ".join(idea.lower().split())) in seen:
            yield f"{where}: shows the same as the {seen[same]}"
        seen.setdefault(same, where)
        if m := _TEXT_IN_PICTURE.search(idea):
            yield f"{where}: '{m.group(0)}': no text, labels, logos or packaging in a picture"
        if people != "people" and (m := FACES.search(idea) or PEOPLE.search(idea)):
            shows = "no people" if people == "none" else "hands only, no faces"
            yield f"{where}: '{m.group(0)}': the brand's pictures show {shows}"


# Approval


async def output(
    conn: psycopg.AsyncConnection, post_id: int, stage: str, *, last: bool = False
) -> Any:
    """A stage's output once it has finished; LAST: its last one, finished or not (a stage sent
    back to run again keeps it meanwhile)."""
    cur = await conn.execute(
        "SELECT output FROM stage_runs"
        " WHERE post_id = %s AND stage = %s AND (%s OR finished_at IS NOT NULL)",
        (post_id, stage, last),
    )
    row = await cur.fetchone()
    return None if row is None else row[0]


async def notes_for(conn: psycopg.AsyncConnection, post_id: int) -> list[str]:
    """The notes a person sent the outline back with, in order."""
    cur = await conn.execute(
        "SELECT note FROM outline_notes WHERE post_id = %s ORDER BY n", (post_id,)
    )
    return [note for (note,) in await cur.fetchall()]


MAX_NOTE = 1000  # characters; a note is read by a 4,096-token model


async def replan(conn: psycopg.AsyncConnection, post_id: int, note: str) -> int:
    """Sends the outline POST_ID waits with back to the planner with NOTE, and returns the
    note's number. The worker plans it again; the post then waits for approval again."""
    note = note.strip()
    if not note:
        raise ValueError("say what to change: the note is empty")
    if len(note) > MAX_NOTE:
        raise ValueError(f"the note is {len(note)} characters; at most {MAX_NOTE}")
    async with conn.transaction():
        await jobs.rewind(conn, post_id, "outline", gate="approve_outline")
        cur = await conn.execute(
            "INSERT INTO outline_notes (post_id, n, note)"
            " SELECT %s, coalesce(max(n), 0) + 1, %s FROM outline_notes WHERE post_id = %s"
            " RETURNING n",
            (post_id, note, post_id),
        )
        (n,) = await cur.fetchone()  # type: ignore[misc]
    return n


async def current(conn: psycopg.AsyncConnection, post_id: int) -> tuple[Outline, str]:
    """The post's outline as it stands, and its state: the person's edit once approved with one,
    else the stage's."""
    approval = await output(conn, post_id, "approve_outline")
    if isinstance(approval, dict) and "outline" in approval:
        return Outline.model_validate(approval["outline"]), "approved, as edited by a person"
    made = await output(conn, post_id, "outline", last=True)
    if made is None:
        raise ValueError(f"post {post_id} has no outline yet")
    if approval is None:
        if await output(conn, post_id, "outline") is None:  # sent back with a note
            return Outline.model_validate(made), "being planned again for your note"
        return Outline.model_validate(made), "waiting for approval"
    by = approval.get("by", "a person") if isinstance(approval, dict) else "a person"
    return Outline.model_validate(made), f"approved by {by}"


async def approved(conn: psycopg.AsyncConnection, post_id: int) -> Outline:
    """The outline the writer works from: the person's edit if they made one, else the stage's.
    An eval post's outline is approved as it is."""
    if await output(conn, post_id, "approve_outline") is None:
        raise LookupError(f"post {post_id}'s outline isn't approved")
    return (await current(conn, post_id))[0]


async def approve(
    conn: psycopg.AsyncConnection, post_id: int, edited: Outline | None = None
) -> tuple[Outline, bool]:
    """Approves the outline POST_ID waits at, as it is or as EDITED, and returns it and whether
    it was edited. An edit is reviewed against the post's brief: errors refuse the approval."""
    post = await jobs.get(conn, post_id)
    if post is None or (post.stage, post.state) != ("approve_outline", "waiting"):
        raise ValueError(f"post {post_id} isn't waiting for its outline to be approved")
    made = Outline.model_validate(await output(conn, post_id, "outline"))
    if edited is None or edited.plan() == made.plan():
        plain = {"approved": True, "by": "person"}
        await jobs.approve(conn, post_id, plain, gate="approve_outline")
        return made, False
    research = briefs.Brief.model_validate(await output(conn, post_id, "research"))
    _, profile = await brand.get(conn, post.brand, post.profile_version)
    edited = Outline.model_validate(edited.plan() | {"made_by": "person"})
    errors, notes = review(edited, research, profile)
    if errors:
        raise ValueError("the edited outline can't be approved: " + "; ".join(errors))
    edited = edited.model_copy(update={"notes": notes})
    record = {"approved": True, "by": "person", "edited": True, "outline": edited.model_dump()}
    await jobs.approve(conn, post_id, record, gate="approve_outline")
    return edited, True


# The file a person edits

EDIT_HELP = """\
# The outline of post {post_id}: {topic}
# Edit it, save it, then: blogwriter approve {post_id} --outline <this file>
# facts: the brief's fact ids (`blogwriter post outline {post_id}` shows each one's source and
#   quote); one the brief doesn't have is refused. A section citing none states no facts.
# level: 2 for a main heading, 3 for one under the heading before it.
# picture: what a picture after the section shows (null: none); 2 to 4 in the post.
# words: the part's share of the target length ({words} words).
# meta_description: under 155 characters.
"""


def to_yaml(made: Outline, post_id: int, research: briefs.Brief) -> str:
    head = EDIT_HELP.format(post_id=post_id, topic=research.topic, words=research.target_words)
    body = yaml.safe_dump(made.plan(), sort_keys=False, allow_unicode=True, width=100)
    return head + body


def from_yaml(text: str) -> Outline:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(f"the outline file isn't YAML: {e}") from None
    if not isinstance(data, dict):
        raise ValueError("the outline file holds no outline")
    try:
        return Outline.model_validate(data)
    except ValueError as e:
        raise ValueError(f"the outline file doesn't hold an outline: {e}") from None
