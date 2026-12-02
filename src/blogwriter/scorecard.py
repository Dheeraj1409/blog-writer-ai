"""The scorecard (F7): the final draft scored before a person reads it, with a list of what to
fix, so the review starts from the problems instead of a blank read.

Code scores almost all of it, the same way every time and for nothing:
- The SEO checklist (SEO_CHECKS: 11 checks, the spec's target is 90% passed): the main keyword
  in the title, the first paragraph and a heading; the brief's related keywords used; the
  length within 10%; the reading level; the meta description; the slug; links out to other
  sites and in to the brand's own; alt text.
- Reading level: the Flesch-Kincaid grade for English, by the function that measured the brand's
  samples (voice.reading_grade), so the two compare. Its weights are English syllables, so for
  Hinglish the average sentence length stands in.
- Links, counted in the post as published: internal (the brand's blog and WordPress site,
  products and call to action) and external (every other site). Internal links beyond the call
  to action come from "Read next": up to MAX_RELATED of the brand's live posts on the subject,
  found by the site's own search when the brand has a WordPress login (pipeline.score), placed
  after the call to action. They're found here, before the final approval, so the person
  approves the links that get published.
- Claim safety, pass or fail: the claim-checker's verdicts on the body (the draft stage), and the
  claim rules over the text that checker never read: the title, the meta description, headings,
  alt text, captions and the call to action. It fails closed: a sentence the claim-checker gave
  no verdict for fails it, since a checker that didn't answer passed nothing.
- Fixes: every problem as a line saying where it is and what to do. The ones to fix before
  publishing come first (risky claims, unsupported facts, gaps, copied text, the writer's prompt
  left in the post, placeholder pictures), then the ones that make it better (the checklist, the
  voice).

The model does the one part code can't: the voice match (voicematch.py), a 1-5 score judged
against the brand's samples, beside code's measures of the draft's style."""

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from blogwriter import brand, claims, factcheck, images, outline, voice, voicematch, writer
from blogwriter import brief as briefs

if TYPE_CHECKING:
    from blogwriter import pipeline

READING_GRADE = 8.0  # US school grade: what a general audience reads easily
SENTENCE_WORDS = 20.0  # for Hinglish: plain-language guides keep sentences to 15-20 words
MIN_SITES = 3  # other sites linked: a post built on sources cites more than one or two
MIN_INTERNAL = 2  # the call to action, and one more page of the brand's: a post or a product
MAX_RELATED = 2  # the brand's live posts in "Read next"
READ_NEXT = {"en": "Read next", "hinglish": "Yeh bhi padhein"}
# The brief's related keywords (search-box phrases) the post uses word for word. No stage is
# given them yet (the outline and the writer see the main keyword only), so this measures luck.
MIN_RELATED = 3
VOICE_FIX_BELOW = 4  # a voice score under the spec's average target gets a fix

SEO_CHECKS = {
    "keyword_title": "the main keyword in the title",
    "keyword_first": "the main keyword in the first paragraph",
    "keyword_heading": "the main keyword in a heading",
    "keywords": f"at least {MIN_RELATED} of the brief's related keywords, word for word",
    "length": "the target length, within 10%",
    "readability": f"reading grade {READING_GRADE:g} or the brand's own if higher (Hinglish:"
    f" sentences of {SENTENCE_WORDS:g} words or fewer on average, or the brand's)",
    "meta": "a meta description under 155 characters, with the main keyword",
    "slug": "the main keyword in the slug",
    "links_out": f"links to at least {MIN_SITES} other sites",
    "links_in": f"at least {MIN_INTERNAL} links to the brand's own site",
    "images": "a cover and every picture with alt text, one naming the main keyword",
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Check(_Model):
    name: str  # a key of SEO_CHECKS
    passed: bool
    found: str  # what code found: "grade 9.1, at most 8"


class Links(_Model):
    internal: int
    external: int
    sites: list[str]  # the other sites linked, in order of first link


class Related(_Model):
    """One of the brand's live posts, for "Read next"."""

    title: str
    url: str


class Safety(_Model):
    passed: bool
    risky: int  # the body's sentences the claim check flags
    unchecked: int  # the body's sentences the claim-checker gave no verdict for
    elsewhere: list[str]  # the claim rules on the title, meta, headings, alt text, captions, CTA


class Fix(_Model):
    must: bool  # before publishing; else it makes the post better
    where: str
    what: str
    sentence: str = ""


class Scorecard(_Model):
    title: str
    language: str
    main_keyword: str
    words: int
    target: int
    reading_grade: float | None  # English only
    sentence_words: float
    links: Links
    checks: list[Check]
    voice: voicematch.Voice
    claim_safety: Safety
    support: float | None  # the fact check's share of factual sentences supported
    failing_facts: int
    gaps: int
    fixes: list[Fix]
    related: list[Related] = []  # "Read next", as published
    notes: list[str] = []

    @property
    def seo(self) -> float:
        """The share of the SEO checklist passed (the spec's target: 90%)."""
        return round(sum(c.passed for c in self.checks) / len(self.checks), 3)

    @property
    def must(self) -> list[Fix]:
        return [f for f in self.fixes if f.must]

    def check(self, name: str) -> Check:
        return next(c for c in self.checks if c.name == name)


def score(
    checked: "pipeline.Checked",
    research: briefs.Brief,
    profile: brand.Profile,
    pictures: images.Pictures | None,
    voice_match: voicematch.Voice,
    related: list[Related] | None = None,
    site: str | None = None,
    notes: list[str] | None = None,
) -> Scorecard:
    """The scorecard of CHECKED (the draft stage's output), with PICTURES as the person picked
    them, the voice as the judge found it, and RELATED in "Read next". SITE: the brand's
    WordPress, whose links are the brand's own."""
    d = checked.draft
    related = related or []
    published = images.place(d.markdown, pictures) if pictures is not None else d.markdown
    published = with_related(published, related, d.language)
    text = voicematch.body(d)
    measured = voicematch.style(text, d.language)
    links = count_links(published, profile, site)
    safety = claim_safety(checked, profile, pictures, published)
    own = _hosts(profile, site)
    checks = seo_checks(d, research, text, measured, profile, pictures, links, own)
    card = Scorecard(
        title=d.title,
        language=d.language,
        main_keyword=d.main_keyword,
        words=d.words,
        target=d.target,
        reading_grade=measured.reading_grade,
        sentence_words=measured.sentence_words,
        links=links,
        checks=checks,
        voice=voice_match,
        claim_safety=safety,
        support=checked.fact_check.support,
        failing_facts=len(checked.fact_check.failing),
        gaps=len(d.gaps),
        fixes=[],
        related=related,
        notes=notes or [],
    )
    return card.model_copy(update={"fixes": fixes(card, checked, pictures, published)})


# The checklist


def headings(d: writer.Draft) -> list[str]:
    """The headings a reader sees that the post wrote: sections and FAQ questions."""
    return [p.heading for p in d.parts if p.heading and p.kind in ("section", "faq")]


def seo_checks(
    d: writer.Draft,
    research: briefs.Brief,
    text: str,
    measured: voice.Style,
    profile: brand.Profile,
    pictures: images.Pictures | None,
    links: Links,
    own: list[str],
) -> list[Check]:
    kw = d.main_keyword
    low = round(d.target * (1 - writer.LENGTH_TOLERANCE))
    high = round(d.target * (1 + writer.LENGTH_TOLERANCE))
    in_heading = next((h for h in headings(d) if outline.has_phrase(h, kw)), None)
    kw_slug = outline.slugify(kw)
    related = [k.text for k in research.keywords if k.text.lower() != kw.lower()]
    used = [k for k in related if outline.has_phrase(text, k)]
    out = [
        Check(
            name="keyword_title", passed=outline.has_phrase(d.title, kw), found=f"{d.title!r}"
        ),
        Check(
            name="keyword_first", passed=writer.keyword_first(d),
            found="in the first paragraph" if writer.keyword_first(d) else "not in it",
        ),
        Check(
            name="keyword_heading", passed=in_heading is not None,
            found=f"{in_heading!r}" if in_heading else f"in none of {len(headings(d))} headings",
        ),
        Check(
            name="keywords", passed=bool(related) and len(used) >= min(MIN_RELATED, len(related)),
            found=f"{len(used)} of {len(related)}"
            + (f": not {', '.join(repr(k) for k in related if k not in used)}" if used != related
               else ""),
        ),
        Check(
            name="length", passed=abs(d.words - d.target) <= d.target * writer.LENGTH_TOLERANCE,
            found=f"{d.words} words of {d.target} ({low}-{high})",
        ),
        readability(measured, profile.style),
        Check(
            name="meta",
            passed=0 < len(d.meta_description) <= outline.MAX_META
            and outline.has_phrase(d.meta_description, kw),
            found=f"{len(d.meta_description)} characters, "
            + ("with" if outline.has_phrase(d.meta_description, kw) else "without")
            + " the keyword",
        ),
        Check(
            name="slug", passed=f"-{kw_slug}-" in f"-{d.slug}-", found=f"{d.slug!r}"
        ),
        Check(
            name="links_out", passed=len(links.sites) >= MIN_SITES,
            found=f"{links.external} links to {len(links.sites)} sites",
        ),
        Check(
            name="links_in", passed=links.internal >= MIN_INTERNAL,
            found=f"{links.internal} links to {', '.join(own) or '-'}",
        ),
        images_check(pictures, kw),
    ]  # fmt: skip
    return out


def readability(measured: voice.Style, brand_style: voice.Style) -> Check:
    if measured.reading_grade is not None:
        limit = max(READING_GRADE, brand_style.reading_grade or 0.0)
        return Check(
            name="readability", passed=measured.reading_grade <= limit,
            found=f"grade {measured.reading_grade:g}, at most {limit:g} (the brand's"
            f" {brand_style.reading_grade if brand_style.reading_grade is not None else '-'})",
        )  # fmt: skip
    limit = max(SENTENCE_WORDS, brand_style.sentence_words)
    return Check(
        name="readability", passed=measured.sentence_words <= limit,
        found=f"{measured.sentence_words:g} words a sentence, at most {limit:g} (no grade for"
        " Hinglish)",
    )  # fmt: skip


def images_check(pictures: images.Pictures | None, kw: str) -> Check:
    if pictures is None:
        return Check(name="images", passed=False, found="no pictures (drafted before images)")
    with_alt = sum(bool(p.alt) for p in pictures.pictures)
    named = sum(outline.has_phrase(p.alt, kw) for p in pictures.pictures)
    return Check(
        name="images",
        passed=pictures.cover is not None and with_alt == len(pictures.pictures) and named > 0,
        found=f"{with_alt} of {len(pictures.pictures)} with alt text, {named} naming the keyword",
    )


_LINK = re.compile(r"(?<!!)\[[^\]\n]*\]\(\s*([^)\s]+)\s*\)")


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def _hosts(profile: brand.Profile, site: str | None = None) -> list[str]:
    """The brand's own sites: its blog, its WordPress, its products', its call to action's."""
    urls = [profile.site, site or "", *(p.url for p in profile.products if p.url)]
    urls.append(profile.defaults.cta.url)
    return list(dict.fromkeys(h for u in urls if (h := _host(u))))


def count_links(markdown: str, profile: brand.Profile, site: str | None = None) -> Links:
    own = set(_hosts(profile, site))
    internal = external = 0
    sites: list[str] = []
    for m in _LINK.finditer(markdown):
        host = _host(m.group(1))
        if not host or host in own:  # a relative link is the site's own
            internal += 1
            continue
        external += 1
        if host not in sites:
            sites.append(host)
    return Links(internal=internal, external=external, sites=sites)


def with_related(markdown: str, related: list[Related], language: str) -> str:
    """MARKDOWN with "Read next" (RELATED) after the call to action, before the sources."""
    if not related:
        return markdown
    rows = "\n".join(
        f"- [{re.sub(r'[\[\]]', '', r.title)}]({writer.md_url(r.url)})" for r in related
    )
    block = f"## {READ_NEXT.get(language, READ_NEXT['en'])}\n\n{rows}"
    ctas = list(_CTA.finditer(markdown))
    if not ctas:
        return f"{markdown.rstrip()}\n\n{block}\n"
    end = markdown.find("\n", ctas[-1].start())
    end = len(markdown) if end == -1 else end
    return f"{markdown[:end]}\n\n{block}{markdown[end:]}"


# Claim safety

_CTA = re.compile(r"^\*\*\[([^\]\n]+)\]\(", re.M)


def outside_the_body(
    d: writer.Draft, pictures: images.Pictures | None, published: str
) -> list[tuple[str, str]]:
    """The text a reader sees that the claim-checker doesn't read, with where it is."""
    found = [("title", d.title), ("meta description", d.meta_description)]
    found += [(f"heading {h!r}", h) for h in headings(d)]
    for p in pictures.pictures if pictures is not None else []:
        found += [(f"{p.key} alt text", p.alt), (f"{p.key} caption", p.caption)]
    if m := _CTA.search(published):
        found.append(("call to action", m.group(1)))
    return [(where, text) for where, text in found if text.strip()]


def claim_safety(
    checked: "pipeline.Checked",
    profile: brand.Profile,
    pictures: images.Pictures | None,
    published: str,
) -> Safety:
    cc = checked.claim_check
    found = outside_the_body(checked.draft, pictures, published)
    units = [claims.Unit(n, "sentence", text) for n, (_, text) in enumerate(found, 1)]
    names = [profile.name, *(p.name for p in profile.products)]
    elsewhere = [
        f"{found[f.unit - 1][0]}: {f.rule} claim ({f.reason})"
        for f in claims.rules(units, profile.claims, names)
    ]
    return Safety(
        passed=not cc.risky and not cc.unchecked and not elsewhere,
        risky=len(cc.risky),
        unchecked=cc.unchecked,
        elsewhere=elsewhere,
    )


# Fixes

# A gap whose words are the writer prompt's own example: the writer marked a gap without saying
# what was missing.
_TEMPLATE_GAPS = {"the fact that is missing", "what would answer it", "no fact states this"}
# A citation mark or a fact line that survived the writer's clean-up: "[f3 (site): ...]".
_LEFTOVER = re.compile(r"\[f\d+\b[^\]\n]{0,80}\](?!\()|\bPAGE (?:START|END) [0-9a-f]{16}")


def fixes(
    card: Scorecard,
    checked: "pipeline.Checked",
    pictures: images.Pictures | None,
    published: str,
) -> list[Fix]:
    d = checked.draft
    parts = {p.key: p for p in d.parts}

    def where(key: str) -> str:
        return writer.label(parts[key]) if key in parts else key

    must: list[Fix] = []
    listed: set[tuple[str, str]] = set()
    for p in checked.problems:
        what = []
        if p.rules:
            safer = f'; safer: "{p.rewrite}"' if p.rewrite else ""
            what.append(f"a {', '.join(p.rules)} claim: say it with no claim, or cut it{safer}")
        if p.fact in ("partly", "unsupported"):
            missing = f" ({p.missing})" if p.missing else ""
            what.append(
                f"{factcheck.LABELS[p.fact].lower()}{missing}: cite a source that states it, or"
                " cut it"
            )
        elif p.fact == "unchecked":
            what.append("no fact-checker verdict: check it against its source")
        must.append(Fix(must=True, where=where(p.part), what="; ".join(what), sentence=p.sentence))
        listed.add((p.part, p.sentence))
    for key, gap in d.gaps:
        template = " (the writer copied the prompt's example: it didn't say which fact)"
        must.append(
            Fix(
                must=True, where=where(key),
                what=f"a gap: {gap}{template if gap.strip().lower() in _TEMPLATE_GAPS else ''}:"
                " find a source for it, or cut the sentence",
            )
        )  # fmt: skip
    for m in _LEFTOVER.finditer(published):
        must.append(
            Fix(must=True, where="the post", what="the writer's prompt left in the text: cut it",
                sentence=m.group(0))
        )  # fmt: skip
    for issue in d.issues:
        if (issue.part, issue.sentence) in listed:
            continue
        if issue.kind in ("copied", "script", "number", "figure"):
            what = {
                "copied": f"copied ({issue.detail}): say it in the post's own words",
                "script": "Devanagari letters: write it in Latin letters",
                "number": f"a number its sources don't have ({issue.detail}): fix it or cut it",
                "figure": f"a figure with no source ({issue.detail}): cite one or cut it",
            }[issue.kind]
            must.append(Fix(must=True, where=where(issue.part), what=what, sentence=issue.sentence))
            listed.add((issue.part, issue.sentence))
    for text in card.claim_safety.elsewhere:
        at, _, what = text.partition(": ")
        must.append(Fix(must=True, where=at, what=f"{what}: reword it"))
    if card.claim_safety.unchecked:
        must.append(
            Fix(
                must=True, where="the post",
                what=f"the claim-checker gave no verdict on {card.claim_safety.unchecked}"
                " sentences (only the claim rules read them): read them for claims",
            )
        )  # fmt: skip
    if pictures is not None:
        if pictures.placeholder:
            must.append(
                Fix(
                    must=True, where="pictures",
                    what="placeholders, not images: make them with an image model"
                    " (IMAGE_PROVIDER) before publishing",
                )
            )  # fmt: skip
        for p in pictures.pictures:
            if not p.options:
                why = f" ({p.error})" if p.error else ""
                must.append(Fix(must=True, where=p.key, what=f"no image{why}: make one or drop it"))

    should: list[Fix] = [
        Fix(must=False, where="SEO", what=f"{SEO_CHECKS[c.name]}: {c.found}; {_SEO_FIX[c.name]}")
        for c in card.checks
        if not c.passed
    ]
    v = card.voice
    if v.score is not None and v.score < VOICE_FIX_BELOW:
        should.append(
            Fix(
                must=False, where="voice",
                what=f"scored {v.score} of 5 against the brand's samples"
                + (f" (the post: {v.post_voice}; the samples: {v.samples_voice})"
                   if v.post_voice and v.samples_voice else "")
                + ": rewrite the sentences below in the brand's voice",
            )
        )  # fmt: skip
    if v.score is not None and v.score < 5:
        for q in v.unlike:
            should.append(
                Fix(must=False, where="voice", what=f"unlike the brand: {q.why}", sentence=q.quote)
            )
    should += [Fix(must=False, where="voice", what=note) for note in voicematch.style_notes(
        v.style, v.brand_style
    )]  # fmt: skip
    for issue in d.issues:
        if issue.kind == "avoid" and (issue.part, issue.sentence) not in listed:
            should.append(
                Fix(must=False, where=where(issue.part), what=f"{issue.detail}: use another word",
                    sentence=issue.sentence)
            )  # fmt: skip
    return must + should


_SEO_FIX = {
    "keyword_title": "put it in the title",
    "keyword_first": "use it in the first two sentences",
    "keyword_heading": "use it in one heading",
    "keywords": "use more of them where they fit",
    "length": "add or cut a section",
    "readability": "shorter sentences and plainer words",
    "meta": "rewrite the meta description",
    "slug": "make the slug from the keyword",
    "links_out": "cite more of the brief's sources",
    "links_in": "link another post or product page of the brand's",
    "images": "write alt text for each picture, one with the keyword",
}
