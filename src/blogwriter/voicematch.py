"""The voice-match judge (F7): a 1-5 score for how much a draft sounds like the brand, judged
against the brand's sample posts, with the sentences that sound least and most like it.

- A model judges (the judge role: JUDGE_MODEL should be another model than the writer's, or it
  grades its own model's work), at temperature 0, one call per draft.
- It reads the brand's samples, never a description alone. voice.yaml is a model's draft until
  a person reviews it, and grading against an unreviewed guess would measure the guess; a
  reviewed guide goes in beside the samples.
- The reply works up to its verdict: the samples' voice and the post's in a few words each, the
  sentences that sound like another writer and those most like the brand, copied from the
  draft, then how many of its sentences sound like another writer: none, a few, about half,
  most, all. Code turns that into the score (SHARES: 5 to 1), so the score follows from what it
  read, and the person gets sentences to rewrite.
- Voice only: not facts, claims, SEO or length, which other checks own. The draft goes in as a
  reader reads it, citations and gap marks out, between data markers: a model that read web
  pages wrote it.
- It fits llama3.2's 4,096 tokens: JUDGE_SAMPLES samples of JUDGE_SAMPLE_WORDS each (the post's
  language first), and JUDGE_DRAFT_WORDS of the draft as whole sections, the opening and the
  closing first. A hosted model gets the whole post with larger settings.
- Code audits the reply: a quote the draft doesn't contain is dropped, and a share it doesn't
  know is no score. Code also measures the draft's style the way it measured the samples
  (voice.measure) and sets it beside the brand's: facts about the text, next to a judgement.

Calibration is the spec's: the judge against the person's own 1-5 ratings on 20 posts, within a
point 85% of the time. Until 20 posts are rated, evals/voice.yaml tests whether it can tell the
brand's voice from another at all (evals.py)."""

import re
import statistics
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from blogwriter import brand, factcheck, gateway, jobs, voice, web, writer

MAX_UNLIKE, MAX_LIKE = 3, 2
REPLY_TOKENS = 400  # two descriptions, five quotes and their reasons, the share

LANGUAGE_NAMES = {"en": "English", "hinglish": "Hinglish"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Quote(_Model):
    quote: str  # a sentence of the draft, as the judge copied it
    why: str


class Verdict(_Model):
    """The judge's reply, audited."""

    score: int | None  # 1-5, from the share (SHARES); None: the reply had none
    unlike: list[Quote]  # sentences that sound least like the brand
    like: list[Quote]
    dropped: int  # quotes the draft doesn't contain
    post_voice: str = ""  # the post's voice in the judge's words
    samples_voice: str = ""


class Voice(_Model):
    """The scorecard's voice match."""

    score: int | None
    unlike: list[Quote]
    like: list[Quote]
    dropped: int
    post_voice: str = ""
    samples_voice: str = ""
    models: list[str]  # the judge's
    writer_models: list[str]
    samples: list[str]  # the files of the samples it was judged against
    excerpt_words: int  # of the draft, as the judge read it
    draft_words: int
    style: voice.Style  # the draft's, measured as the samples were
    brand_style: voice.Style
    notes: list[str]  # where the style is far from the brand's

    @property
    def independent(self) -> bool:
        return bool(self.models) and not set(self.models) & set(self.writer_models)


# The prompt

# v1 asked for a score from 1 to 5 against a rubric, after the sentences least and most like the
# brand. llama3.2 gave every text of evals/voice.yaml a 4, samples and academic rewrites alike:
# asked for "unlike" sentences it always finds some, and the rubric's 4 ("a few sentences that
# sound like another writer") then fits everything. v2 has it describe both voices first, lets
# "unlike" be empty, and asks how many sentences sound like another writer; code maps that to
# the score (SHARES).
JUDGE_VERSION = "2"
SHARES = {"none": 5, "a few": 4, "about half": 3, "most": 2, "all": 1}
JUDGE_SYSTEM = f"""You judge whether a blog post sounds like a brand. The brand's own posts are \
its samples: compare the post's voice with theirs. Reply with JSON only.
{web.DATA_RULE}
Voice is how a post is written: its tone, how it talks to the reader, sentence length and \
rhythm, the kind of words. Not what it says: ignore facts, accuracy, health claims, length, \
topic and headings. The post may be an excerpt. Work in this order:
- samples_voice: the samples' voice, in a few words.
- post_voice: the post's voice, in a few words.
- unlike: up to {MAX_UNLIKE} sentences of the post that sound like another writer than the \
brand, each copied exactly, with why in a few words; none if every sentence sounds like the brand.
- like: up to {MAX_LIKE} sentences of the post that sound most like the brand, copied exactly, \
with why; none if none does.
- share: how many of the post's sentences sound like another writer than the brand: \
{", ".join(SHARES)}."""

_QUOTES = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"quote": {"type": "string"}, "why": {"type": "string"}},
        "required": ["quote", "why"],
        "additionalProperties": False,
    },
}
# The descriptions and the evidence come before the verdict: models write JSON in the schema's
# order.
JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "samples_voice": {"type": "string"},
        "post_voice": {"type": "string"},
        "unlike": _QUOTES,
        "like": _QUOTES,
        "share": {"type": "string", "enum": list(SHARES)},
    },
    "required": ["samples_voice", "post_voice", "unlike", "like", "share"],
    "additionalProperties": False,
}


def references(
    samples: Sequence[voice.Sample], language: str, n: int, leave_out: str | None = None
) -> list[voice.Sample]:
    """The N samples the judge compares with: the post's language first, by file name; never
    LEAVE_OUT (a sample being judged itself, or the one a text rewrites)."""
    pool = sorted((s for s in samples if s.file != leave_out), key=lambda s: s.file)
    return (
        [s for s in pool if s.language == language] + [s for s in pool if s.language != language]
    )[:n]


def messages(
    post: str,
    language: str,
    refs: Sequence[voice.Sample],
    *,
    name: str,
    audience: str,
    guide: voice.Guide | None,
    sample_words: int,
) -> list:
    """The call: the brand, its reviewed guide if any, its samples as data, then the post as
    data. POST: the draft as a reader reads it, already excerpted."""
    lines = [f"The brand: {name}. Its readers: {audience}"]
    if guide is not None and guide.reviewed:
        lines.append(
            f"The brand describes its voice: {guide.summary} Tone: {', '.join(guide.tone)}. The"
            f" reader: {guide.reader}. Sentences: {guide.sentences}."
        )
    lines += ["", "The brand's samples:"]
    for i, s in enumerate(refs, 1):
        text = voice.excerpt(s.text, sample_words)
        url = f"(the brand's sample: {s.title}, {LANGUAGE_NAMES.get(s.language, s.language)})"
        lines.append(web.as_data(text, ref=f"sample-{i}", url=url, tier=None))
    lines += [
        "",
        f"The post to judge ({LANGUAGE_NAMES.get(language, language)}):",
        web.as_data(post, ref="post", url="(the draft)", tier=None),
        "",
        "Judge the post's voice against the samples.",
    ]
    return [
        {"role": "system", "content": JUDGE_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


def params() -> dict:
    return {
        "max_tokens": REPLY_TOKENS,
        "response_format": gateway.json_schema("voice_match", JUDGE_SCHEMA),
    }


# The draft as the judge reads it

_HEADING = re.compile(r"^#{1,6}\s")


def body(draft: writer.Draft) -> str:
    """The draft as a reader reads its words: headings and each part's text, no citation or gap
    marks, no pictures, call to action or sources."""
    out: list[str] = []
    faq = False
    for p in draft.parts:
        if p.kind == "section":
            out.append(f"{'#' * (p.level or 2)} {p.heading}")
        elif p.kind == "faq":
            if not faq:
                out.append(f"## {writer.FAQ_HEADING.get(draft.language, writer.FAQ_HEADING['en'])}")
                faq = True
            out.append(f"### {p.heading}")
        if text := re.sub(r"[ \t]{2,}", " ", writer.plain(p.text)).strip():  # a mark mid-line
            out.append(text)
    return "\n\n".join(out)


def excerpt(markdown: str, limit: int) -> str:
    """Whole sections of MARKDOWN (a heading and what follows it) up to about LIMIT words: the
    opening, then the closing, then the rest from both ends inward, in the post's order. An
    opening longer than LIMIT is cut at a paragraph."""
    sections: list[list[str]] = []
    for block in re.split(r"\n\s*\n", markdown.strip()):
        if not sections or _HEADING.match(block):
            sections.append([])
        sections[-1].append(block.strip())
    texts = ["\n\n".join(s) for s in sections]
    sizes = [len(voice.words(t)) for t in texts]
    if sum(sizes) <= limit:
        return markdown.strip()
    order, lo, hi = [], 0, len(texts) - 1
    while lo <= hi:
        order += [lo] if lo == hi else [lo, hi]
        lo, hi = lo + 1, hi - 1
    kept: set[int] = set()
    n = 0
    for i in order:
        if not kept and sizes[i] > limit:
            return voice.excerpt(texts[i], limit)
        if n + sizes[i] <= limit:
            kept.add(i)
            n += sizes[i]
    return "\n\n".join(texts[i] for i in sorted(kept))


# The audit


def audit(data: dict | None, post: str) -> Verdict:
    """DATA (the reply's JSON, None if there was none) held to POST: quotes it doesn't contain
    dropped; the score from its share, none if it gave none we know."""
    seen = _norm(post)
    dropped = 0

    def quotes(key: str, most: int) -> list[Quote]:
        nonlocal dropped
        out: list[Quote] = []
        items = data.get(key) if data else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            q, why = _said(item.get("quote")), _said(item.get("why"))
            if not q:
                continue
            if not _norm(q) or _norm(q) not in seen:
                dropped += 1
            elif len(out) < most and all(_norm(q) != _norm(o.quote) for o in out):
                out.append(Quote(quote=q, why=why))
        return out

    unlike, like = quotes("unlike", MAX_UNLIKE), quotes("like", MAX_LIKE)
    share = data.get("share") if data else None
    score = SHARES.get(share) if isinstance(share, str) else None
    return Verdict(
        score=score, unlike=unlike, like=like, dropped=dropped,
        post_voice=_said(data.get("post_voice")) if data else "",
        samples_voice=_said(data.get("samples_voice")) if data else "",
    )  # fmt: skip


def _said(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(web.clean(value, []).split()).strip("\"'“”‘’ ")[:300]


def _norm(text: str) -> str:
    return " ".join(voice.words(text)).lower()


# The style, measured


def style(text: str, language: str) -> voice.Style:
    """TEXT's style, measured as voice.measure measured the brand's samples (all 0 for a draft
    with no words: a writer whose every reply was unusable)."""
    if not voice.words(text):
        return voice.Style(
            words=0, reading_grade=None, sentence_words=0.0, paragraph_sentences=0.0,
            you_per_100_words=0.0, exclamations_per_100_sentences=0.0,
        )  # fmt: skip
    draft = voice.Sample(file="draft", title="draft", language=language, text=text)  # type: ignore[arg-type]
    return voice.measure([draft])


def style_notes(draft: voice.Style, brand_style: voice.Style) -> list[str]:
    """Where the draft's measures are far from the brand's: the person's cue, and the judge's
    evidence's check."""
    out = []
    if draft.sentence_words > 1.3 * brand_style.sentence_words and (
        draft.sentence_words - brand_style.sentence_words >= 3
    ):
        out.append(
            f"sentences average {draft.sentence_words:g} words, the brand's"
            f" {brand_style.sentence_words:g}: shorter ones sound more like the brand"
        )
    if draft.paragraph_sentences > brand_style.paragraph_sentences + 1:
        out.append(
            f"paragraphs average {draft.paragraph_sentences:g} sentences, the brand's"
            f" {brand_style.paragraph_sentences:g}"
        )
    if brand_style.you_per_100_words >= 1 and (
        draft.you_per_100_words < brand_style.you_per_100_words / 2
    ):
        out.append(
            f"talks to the reader less than the brand: 'you' {draft.you_per_100_words:g} times"
            f" in 100 words, the brand {brand_style.you_per_100_words:g}"
        )
    if draft.exclamations_per_100_sentences > brand_style.exclamations_per_100_sentences + 5:
        out.append(
            f"{draft.exclamations_per_100_sentences:g}% of sentences end in '!', the brand's"
            f" {brand_style.exclamations_per_100_sentences:g}%"
        )
    return out


# The stage's step


async def judge(ctx: jobs.StageContext, draft: writer.Draft, profile: brand.Profile) -> Voice:
    """DRAFT judged against the brand's samples: one call, saved as a step keyed by the call,
    so the same draft is never judged twice and an edited one is judged again."""
    s = ctx.settings
    text = body(draft)
    shown = excerpt(text, s.judge_draft_words)
    refs = references(profile.samples, draft.language, s.judge_samples)
    sent = messages(
        shown, draft.language, refs, name=profile.name, audience=profile.audience,
        guide=profile.voice, sample_words=s.judge_sample_words,
    )  # fmt: skip
    reply = await ctx.step(f"voice:{factcheck.digest(sent)}", lambda: _ask(ctx, sent))
    verdict = audit(factcheck.parse(reply["reply"]), shown)
    wrote = await factcheck.answered(ctx.conn, ctx.post.post_id, ("write", "rewrite"))
    return assemble(verdict, [reply["model"]], wrote, refs, shown, text, draft.language, profile)


async def _ask(ctx: jobs.StageContext, sent: list) -> dict:
    reply = await ctx.chat(
        sent, role="judge", prompt="voice-match", version=JUDGE_VERSION, **params()
    )
    choice = reply.choices[0]
    return {
        "reply": choice.message.content or "",
        "model": reply.model,
        "finish": choice.finish_reason,
    }


def assemble(
    verdict: Verdict,
    models: list[str],
    writer_models: list[str],
    refs: Sequence[voice.Sample],
    shown: str,
    text: str,
    language: str,
    profile: brand.Profile,
) -> Voice:
    measured = style(text, language)
    notes = style_notes(measured, profile.style)
    if verdict.score is None:
        notes.append("the judge's reply had no share of sentences: the voice is unscored")
    if verdict.dropped:
        notes.append(f"code dropped {verdict.dropped} quotes the draft doesn't contain")
    if same := sorted(set(models) & set(writer_models)):
        notes.append(
            f"judged by {', '.join(same)}, the model that wrote the draft: it grades its own"
            " model's work (set JUDGE_MODEL to another model)"
        )
    if profile.placeholder or any(s.placeholder for s in refs):
        notes.append("judged against placeholder samples, not the brand's own writing")
    return Voice(
        score=verdict.score,
        unlike=verdict.unlike,
        like=verdict.like,
        dropped=verdict.dropped,
        post_voice=verdict.post_voice,
        samples_voice=verdict.samples_voice,
        models=sorted(models),
        writer_models=writer_models,
        samples=[s.file for s in refs],
        excerpt_words=len(voice.words(shown)),
        draft_words=len(voice.words(text)),
        style=measured,
        brand_style=profile.style,
        notes=notes,
    )


def mean(scores: Sequence[int | None]) -> float | None:
    given = [s for s in scores if s is not None]
    return round(statistics.fmean(given), 2) if given else None
