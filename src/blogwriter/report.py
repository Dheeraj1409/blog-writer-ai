"""A post written out as files, for a person who never runs the code (the spec's deliverable: "3
sample posts with their scorecards"): the post as it would be published, its pictures, and a
scorecard that puts it against the spec's targets, lists what still fails the checkers for the
person, and says how it was made (each stage's time, calls and cost).

`blogwriter post export 4 5 6 --to samples` writes samples/<post>-<slug>/ for each post (post.md,
the picture files, scorecard.md) and samples/README.md, a table of them all."""

from dataclasses import dataclass
from pathlib import Path

import psycopg

from blogwriter import brief as briefs
from blogwriter import (
    claimcheck,
    costs,
    factcheck,
    images,
    jobs,
    outline,
    pipeline,
    review,
    scorecard,
    trace,
    writer,
)
from blogwriter.config import Settings

LANGUAGES = {"en": "English", "hinglish": "Hinglish"}


def fact_line(fc: factcheck.Report) -> str:
    n = fc.counts()
    support = f"{fc.support:.0%}" if fc.support is not None else "-"
    return (
        f"{len(fc.facts)} factual sentences, {n.get('supported', 0)} supported ({support}; the"
        f" spec's target 95%), {n.get('partly', 0)} partly, {n.get('unsupported', 0)} not"
        f" supported, {n.get('unchecked', 0)} unchecked; {n.get('not_a_fact', 0)} not facts,"
        f" {n.get('gap', 0)} gaps; {sum(c.miscited for c in fc.checks)} miscited,"
        f" {sum(c.uncited for c in fc.checks)} uncited; by {', '.join(fc.models) or '-'}"
        + ("" if fc.independent else " (not independent of the writer)")
    )


def claim_line(cc: claimcheck.Report) -> str:
    by_model = sum("model" in f.by for f in cc.risky)
    by_rules = sum("rules" in f.by for f in cc.risky)
    independent = "" if cc.independent else " (not independent of the writer)"
    return (
        f"{len(cc.risky)} of {cc.sentences} sentences risky ({by_model} by the checker,"
        f" {by_rules} by the claim rules); {cc.unchecked} unchecked; by"
        f" {', '.join(cc.models) or '-'}{independent}"
    )


def pictures_line(made: images.Pictures | None) -> str:
    if made is None:
        return "none (drafted before images were built)"
    with_image = sum(p.image is not None for p in made.pictures)
    options = sum(len(p.options) for p in made.pictures)
    return (
        f"{with_image} of {len(made.pictures)} have an image ({options} options) by"
        f" {made.model}{' (placeholders)' if made.placeholder else ''}, ${made.cost_usd:.3f}"
    )


@dataclass
class Sample:
    """What the index of samples shows for a post."""

    post_id: int
    folder: str
    title: str
    language: str
    words: int
    target: int
    support: str
    problems: int  # sentences still failing a checker, for the person
    seo: str
    voice: str
    claim_safety: str
    cost: str
    status: str


async def export(
    conn: psycopg.AsyncConnection, settings: Settings, post_id: int, to: Path
) -> Sample:
    """Writes POST_ID to TO/<post>-<slug>/: post.md, its pictures and scorecard.md. The post
    must have a scorecard: a sample is a post a person could approve."""
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    checked = await pipeline.drafted(conn, post_id, last=True)
    card = await pipeline.scored(conn, post_id, last=True)
    d = checked.draft
    folder = to / f"{post_id}-{d.slug}"
    folder.mkdir(parents=True, exist_ok=True)

    made = None
    if checked.pictures is not None:
        made = await images.picked(conn, post_id, checked.pictures)
        for p in made.pictures:
            if p.image is not None:
                (folder / p.file_name).write_bytes(await images.image(conn, p.image.image_id))
    (folder / "post.md").write_text(post_markdown(d, card, made))

    research = await _brief(conn, post_id)
    t = await trace.of(conn, post_id)
    spend = await costs.spent(conn, post_id, settings)
    edited = bool(await review.revisions(conn, post_id))
    effort = await review.effort_of(conn, post_id, d) if edited else None
    (folder / "scorecard.md").write_text(
        scorecard_markdown(post, checked, card, made, research, t, spend, effort, settings)
    )
    return Sample(
        post_id=post_id,
        folder=folder.name,
        title=d.title,
        language=LANGUAGES.get(d.language, d.language),
        words=d.words,
        target=d.target,
        support=f"{card.support:.0%}" if card.support is not None else "-",
        problems=len(checked.problems),
        seo=f"{sum(c.passed for c in card.checks)}/{len(card.checks)}",
        voice=f"{card.voice.score}/5" if card.voice.score is not None else "-",
        claim_safety="pass" if card.claim_safety.passed else "FAIL",
        cost=f"${spend.post_usd:.4f} ({costs.rupees(spend.post_usd, settings)})",
        status=jobs.status(post),
    )


def index(samples: list[Sample], settings: Settings) -> str:
    """samples/README.md: the sample posts side by side, against the spec's targets."""
    cap = settings.post_budget_usd
    rows = [
        f"| [{s.title}]({s.folder}/post.md) ([scorecard]({s.folder}/scorecard.md)) | {s.language}"
        f" | {s.words} of {s.target} | {s.support} | {s.problems} | {s.seo} | {s.voice}"
        f" | {s.claim_safety} | {s.cost} | {s.status} |"
        for s in samples
    ]
    return "\n".join(
        [
            "# Sample posts",
            "",
            "Posts the pipeline wrote, as they would be published, each with its scorecard: what"
            " it scored against the spec's targets, what still fails the checkers for the person"
            " to fix, and how it was made. Written by `blogwriter post export`; all on llama3.2"
            " (3B) on a laptop CPU, with placeholder pictures, so they show what the system"
            " catches more than what it writes.",
            "",
            "| Post | Language | Words (target) | Facts supported (95%) | Sentences left for the"
            f" person | SEO checklist (90%) | Voice (4/5) | Claim safety | Cost (${cap:.2f} cap)"
            " | Status |",
            "|---|---|---|---|---|---|---|---|---|---|",
            *rows,
            "",
        ]
    )


def post_markdown(d: writer.Draft, card: scorecard.Scorecard, made: images.Pictures | None) -> str:
    """The post as it would be published: its fields, the cover, the body with its pictures in
    their places and "Read next"."""
    body = d.markdown if made is None else images.place(d.markdown, made)
    body = scorecard.with_related(body, card.related, d.language)
    cover = made.cover if made is not None else None
    head = [
        "---",
        f"title: {_yaml(d.title)}",
        f"slug: {d.slug}",
        f"meta_description: {_yaml(d.meta_description)}",
        f"language: {d.language}",
        f"words: {d.words}",
        "---",
        "",
        f"# {d.title}",
        "",
    ]
    if cover is not None and cover.image is not None:
        head += [f"![{cover.alt}]({cover.file_name})", f"*{cover.caption}*", ""]
    return "\n".join(head) + "\n" + body.rstrip() + "\n"


def _yaml(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def _brief(conn: psycopg.AsyncConnection, post_id: int) -> briefs.Brief | None:
    """The post's brief (an eval post started `--from` another run has it copied)."""
    made = await outline.output(conn, post_id, "research")
    return briefs.Brief.model_validate(made) if made is not None else None


def scorecard_markdown(
    post: jobs.Post,
    checked: "pipeline.Checked",
    card: scorecard.Scorecard,
    made: images.Pictures | None,
    research: briefs.Brief | None,
    t: trace.Trace,
    spend: costs.Spend,
    effort: review.Effort | None,
    settings: Settings,
) -> str:
    d, fc, cc = checked.draft, checked.fact_check, checked.claim_check
    v, cs = card.voice, card.claim_safety
    passed = sum(c.passed for c in card.checks)
    if not t.attempts:
        machine = "not recorded (it ran before attempts were)"
    else:
        machine = f"{trace.took(t.machine_s)} of machine time" + (
            f" ({', '.join(t.unrecorded)} ran before attempts were recorded)"
            if t.unrecorded else ""
        )  # fmt: skip
    by = ", ".join(v.models) + ("" if v.independent else ", the writer's own model")
    pictures = "placeholders" if made is not None and made.placeholder else f"${t.images_usd:.3f}"
    eval_note = " · an eval run's post (its outline approved without a person)"
    out = [
        f"# Scorecard: {d.title}",
        "",
        f"Post {post.post_id} · {post.brand} · {LANGUAGES.get(d.language, d.language)} · topic:"
        f' "{post.topic}" · {jobs.status(post)}' + (eval_note if post.eval_run else ""),
        "",
        "| Measure | This post | The spec's target |",
        "|---|---|---|",
        f"| Factual support | {_pct(fc.support)} of {len(fc.facts)} factual sentences supported"
        f" by the brief's quotes (by {', '.join(fc.models) or '-'}) | 95% |",
        f"| Unsafe claims | {len(cc.risky)} risky sentences found, listed below for the person"
        " | 0 missed (measured on the seeded drafts, not here) |",
        f"| Voice match | {v.score if v.score is not None else 'unscored'} of 5 (by {by}) | 4 or"
        " more |",
        f"| SEO checklist | {passed} of {len(card.checks)} ({card.seo:.0%}) | 90% |",
        f"| Human edit effort | {_effort(effort)} | under 15% |",
        f"| Cost | ${spend.post_usd:.4f} ({costs.rupees(spend.post_usd, settings)}), images"
        f" {pictures} | under ₹60 (${spend.post_cap:.2f}) |",
        f"| Speed | {machine} | under 10 minutes of machine time |",
        "",
        "## SEO checklist",
        "",
        "| | Check | Found |",
        "|---|---|---|",
        *[
            f"| {'pass' if c.passed else '**FAIL**'} | {scorecard.SEO_CHECKS[c.name]} |"
            f" {_cell(c.found)} |"
            for c in card.checks
        ],
        "",
        f"Reading: {f'grade {card.reading_grade:g}, ' if card.reading_grade is not None else ''}"
        f"{card.sentence_words:g} words a sentence. Links: {card.links.internal} to the brand's"
        f" site, {card.links.external} to {', '.join(card.links.sites) or 'no other site'}.",
        "",
        "## Voice",
        "",
        f"{v.score if v.score is not None else 'Unscored'} of 5 against the brand's samples"
        f" ({', '.join(v.samples)}), by {by}; it read {v.excerpt_words} of {v.draft_words} words."
        + (f" The post: {v.post_voice}." if v.post_voice else "")
        + (f" The samples: {v.samples_voice}." if v.samples_voice else ""),
        "",
        *[f'- Unlike the samples: "{q.quote}" ({q.why})' for q in v.unlike],
        *[f'- Like them: "{q.quote}" ({q.why})' for q in v.like],
        "",
        "## The checks",
        "",
        f"- Fact check: {fact_line(fc)}.",
        f"- Claim check: {claim_line(cc)}.",
        f"- Claim safety: **{'pass' if cs.passed else 'FAIL'}**: {cs.risky} risky sentences,"
        f" {cs.unchecked} the claim-checker gave no verdict, {len(cs.elsewhere)} outside the"
        " body.",
        f"- Pictures: {pictures_line(made)}.",
        "",
        *_rounds(checked),
        "",
        *_problems(checked),
        "## Fixes the scorecard lists",
        "",
        f"{len(card.must)} before publishing, {len(card.fixes) - len(card.must)} to make it"
        " better.",
        "",
        *[
            f"- {'**must**' if f.must else 'should'} {f.where}: {f.what}"
            + (f' ("{_cell(f.sentence, 140)}")' if f.sentence else "")
            for f in card.fixes
        ],
        "",
        *_how(research, t),
    ]
    return "\n".join(out).rstrip() + "\n"


def _rounds(checked: "pipeline.Checked") -> list[str]:
    out = ["Rounds of rewrites (the spec: at most 2, then the person):", ""]
    for r in checked.rounds:
        name = "First draft" if not r.round else f"Round {r.round}"
        did = ""
        if r.round:
            did = f"; rewrote {', '.join(r.rewritten) or 'nothing'}" + (
                f"; kept the earlier text of {', '.join(r.kept)}" if r.kept else ""
            )
        out.append(f"- {name}: {r.failing} failing facts, {r.risky} risky sentences{did}")
    return out


def _problems(checked: "pipeline.Checked") -> list[str]:
    left = checked.problems
    if not left:
        return ["Nothing fails the checkers.", ""]
    out = [
        f"## What still fails, for the person ({len(left)} sentences)",
        "",
        "| Part | Sentence | Found | Missing, or a safer wording |",
        "|---|---|---|---|",
    ]
    for p in left:
        what = [factcheck.LABELS[p.fact]] if p.fact else []
        what += [f"risky: {', '.join(p.rules)}"] if p.rules else []
        fix = p.rewrite or p.missing or ""
        out.append(f"| {p.part} | {_cell(p.sentence)} | {'; '.join(what)} | {_cell(fix)} |")
    return [*out, ""]


def _how(research: briefs.Brief | None, t: trace.Trace) -> list[str]:
    out = ["## How it was made", ""]
    if research is not None:
        tier1 = sum(s.tier == 1 for s in research.sources)
        out += [
            f"Research: {len(research.sources)} sources ({tier1} government, research or"
            f" institute), {len(research.facts)} facts quoted from them, main keyword"
            f' "{research.main_keyword}", {len(research.questions)} reader questions.'
            f" Angle: {research.angle}",
            "",
        ]
    out += [
        "| Stage | Attempts | Time | Model calls | Tokens in | Tokens out | Cost |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in t.stages:
        took = trace.took(s.seconds) if s.attempts or s.stage in jobs.GATES else "-"
        if s.stage in jobs.GATES:
            took += " waiting for a person"
        out.append(
            f"| {jobs.LABELS[s.stage]} | {s.attempts or '-'} | {took} | {s.calls} |"
            f" {s.tokens_in:,} | {s.tokens_out:,} | ${s.cost_usd:.4f} |"
        )
    if t.crashes:
        out += ["", f"{t.crashes} attempts were lost (a crash, a stall, a cancel) and taken over."]
    return out


def _pct(share: float | None) -> str:
    return f"{share:.0%}" if share is not None else "-"


def _effort(effort: review.Effort | None) -> str:
    if effort is None:
        return "no edits yet (the person hasn't edited it)"
    return f"{effort.share:.1%} ({effort.changed} of {effort.words} words changed)"


def _cell(text: str, limit: int = 200) -> str:
    """TEXT for a Markdown table cell: one line, no pipes, cut at LIMIT."""
    one = " ".join(text.split()).replace("|", "\\|")
    return one if len(one) <= limit else one[: limit - 1].rstrip() + "…"
