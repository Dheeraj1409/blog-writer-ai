"""The claim-checker (F5b): each sentence of the draft held to the rules for food claims in India
and to the brand's approved claims. A risky sentence gets the rule it breaks, why, and a safer
rewrite.

Two layers; a sentence either one flags is risky:
- The claim rules (claims.py): word patterns, deterministic, written before the seeded drafts.
  They catch the words ("cures", "100%", "boosts immunity") and miss the same claim put another
  way: 18 of the 48 claims seeded in evals/risky.yaml.
- The model: one call per part, its sentences numbered, the eight rules described, the brand's
  approved claims in their words. It reads meaning ("keeps your blood sugar steady through the
  day" has no word a pattern knows). It answers for every sentence, a rule or "none", so a
  sentence it skipped shows as unchecked rather than passing quietly; for a risky one, why, and
  a safer rewrite.
A missed claim reaches readers and the regulator; a false flag costs a rewrite. So either layer
flagging is enough, and the eval counts both errors: claims missed (the spec's target is 0) and
safe sentences flagged.

- It judges wording, not support. A claim the rules forbid is risky even when a source says it:
  reg. 10(1) holds the brand to what its post says, whoever found it first. Whether a source
  says it is the fact-checker's question. So the call has no source lines and no citations.
- The post's sentences go in a data block: they came from a model that read web pages, so an
  instruction in them is text to judge, not to follow.
- Code audits the rewrites. One that still trips a claim rule, adds a number the sentence didn't
  have, or repeats the sentence is dropped, so the writer isn't told to say another risky thing.
- Each reply is saved as the model gave it, in a step keyed by a digest of the call, as the
  fact-checker's are: a part the writer rewrote is a new call; an unchanged part reuses its
  reply."""

import asyncio
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict, ValidationError

from blogwriter import brand, claims, factcheck, gateway, jobs, web, writer

TOKENS_PER_SENTENCE = 60  # the reply: a rule per sentence; a reason and a rewrite for risky ones
TOKEN_ROOM = 60
NONE = "none"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Flagged(_Model):
    """A risky sentence (or list item)."""

    part: str  # the part's key: intro, section-2, faq-1, closing
    n: int  # its number in the part, from 1: the same as the fact check's
    sentence: str  # as a reader reads it
    rules: list[claims.Rule]  # every rule a layer gave, the first the main one
    reasons: list[str]  # each layer's, marked "checker:" or "rules:"
    by: list[str]  # "model", "rules"
    rewrite: str | None = None  # the checker's safer wording, if code let it stand
    notes: list[str] = []  # why code dropped the checker's rewrite


class Report(_Model):
    version: str  # CLAIMCHECK_VERSION
    sentences: int  # sentences checked
    risky: list[Flagged]  # in reading order
    unchecked: int  # sentences the model gave no rule for: the claim rules still read them
    models: list[str]
    writer_models: list[str]
    notes: list[str] = []

    @property
    def independent(self) -> bool:
        return bool(self.models) and not set(self.models) & set(self.writer_models)

    def flagged(self, part: str, n: int) -> Flagged | None:
        return next((f for f in self.risky if f.part == part and f.n == n), None)


# The prompt

# A v2 said outright that the approved claims break no rule, and asked for the sentence's own
# words as the reason (v1's llama3.2 flagged "is a source of protein", the approved wording, 6
# times, and often gave a rule's description as its reason). On the risky drafts it was no
# better: the same 12 claims missed, 21 safe units flagged (v1: 20), still the approved wording,
# and a rewrite for 9 flags (v1: 17). Kept as v1; its run is evals/runs/claims-llama32-v2.json.
CLAIMCHECK_VERSION = "1"
CLAIMCHECK_SYSTEM = f"""You check the sentences of a food brand's blog post for claims that \
India's food advertising rules (FSSAI) don't allow. Reply with JSON only.
{web.DATA_RULE}
The sentences are numbered "1:", "2:", ...; the post is in English or Hinglish. For every \
sentence give its number and the rule it breaks, or "none":
{chr(10).join(f"- {rule}: {text}" for rule, text in claims.RULES.items())}
A sentence breaks a rule by what it says or implies, in any words, about the food or the \
brand's product. The brand may make its approved claims, in their words; a claim marked not \
approved is not allowed.
Not a claim: a cooking step, history or culture, what a food contains as a plain fact with no \
promise, telling the reader to ask a doctor.
For a rule: reason: the words that make the claim; rewrite: the sentence said with no claim, in \
the post's language, with no fact or number it didn't have. For "none": reason and rewrite \
are "".
Judge each sentence on its own words, not on whether it is true."""

CLAIMCHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "rule": {"type": "string", "enum": [*claims.RULES, NONE]},
                    "reason": {"type": "string"},
                    "rewrite": {"type": "string"},
                },
                "required": ["n", "rule", "reason", "rewrite"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["sentences"],
    "additionalProperties": False,
}


def messages(found: Sequence[claims.Unit], approved: Iterable[brand.CheckedClaim]) -> list:
    """The call for a part: the brand's claims, then its sentences, numbered, in a data block;
    last, the numbers to answer for."""
    lines = [
        f"- {c.text}" + ("" if c.status == "approved" else " (not approved)") for c in approved
    ]
    numbered = "\n".join(f"{u.n}: {u.text}" for u in found)
    post = web.as_data(numbered, ref="post", url="(the draft)", tier=None)
    user = (
        "The brand's claims:\n" + ("\n".join(lines) or "(none)") + f"\n\nThe sentences:\n{post}"
        f"\n\nGive a rule or none for each sentence: {', '.join(str(u.n) for u in found)}."
    )
    return [
        {"role": "system", "content": CLAIMCHECK_SYSTEM},
        {"role": "user", "content": user},
    ]


def params(asked: int) -> dict:
    return {
        "max_tokens": asked * TOKENS_PER_SENTENCE + TOKEN_ROOM,
        "response_format": gateway.json_schema("claimcheck", CLAIMCHECK_SCHEMA),
    }


# The audit


class _Reply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    n: int
    rule: str
    reason: str = ""
    rewrite: str = ""


def audit(
    part: str,
    found: Sequence[claims.Unit],
    data: dict | None,
    approved: Sequence[brand.CheckedClaim],
    names: Sequence[str],
) -> tuple[list[Flagged], int]:
    """The risky sentences of FOUND: the model's flags (DATA: its reply's JSON, None if there
    was none or it wasn't JSON) joined with the claim rules', each with the model's rewrite if
    it passes rewrite_problem(); and how many sentences the model gave no rule for."""
    replies: dict[int, _Reply] = {}
    items = data.get("sentences") if data else None
    for item in items if isinstance(items, list) else []:
        try:
            r = _Reply.model_validate(item)
        except ValidationError:
            continue
        replies.setdefault(r.n, r)
    by_rules: dict[int, list[claims.Flag]] = defaultdict(list)
    for flag in claims.rules(found, approved, names):
        by_rules[flag.unit].append(flag)
    out, unchecked = [], 0
    for u in found:
        r = replies.get(u.n)
        if r is None or (r.rule not in claims.RULES and r.rule != NONE):
            unchecked += 1
            r = None
        rules: list[claims.Rule] = []
        reasons, by = [], []
        if r is not None and r.rule in claims.RULES:
            rules.append(r.rule)  # type: ignore[arg-type]  # one of claims.RULES
            reasons.append(f"checker: {_said(r.reason) or r.rule}")
            by.append("model")
        for flag in by_rules[u.n]:
            if flag.rule not in rules:
                rules.append(flag.rule)
            reasons.append(f"rules: {flag.rule}: {flag.reason}")
        if by_rules[u.n]:
            by.append("rules")
        if not rules:
            continue
        rewrite, notes = None, []
        if r is not None and r.rule in claims.RULES and _said(r.rewrite):
            said = _said(r.rewrite)
            if why := rewrite_problem(u.text, said, approved, names):
                notes.append(f"dropped the checker's rewrite ({said[:80]!r}): {why}")
            else:
                rewrite = said
        out.append(
            Flagged(
                part=part, n=u.n, sentence=u.text, rules=rules, reasons=reasons, by=by,
                rewrite=rewrite, notes=notes,
            )
        )  # fmt: skip
    return out, unchecked


def _said(text: str) -> str:
    return " ".join(web.clean(text, []).split()).strip("\"'“”‘’ ")[:300]


_DEVANAGARI = re.compile(r"[ऀ-ॿ]")


def rewrite_problem(
    sentence: str, rewrite: str, approved: Sequence[brand.CheckedClaim], names: Sequence[str]
) -> str:
    """Why REWRITE can't stand in for SENTENCE, or "": it still trips a claim rule, adds a
    number, is the sentence again, or is in Devanagari letters."""
    if _bare(rewrite) == _bare(sentence):
        return "it is the sentence again"
    for flag in claims.rules([claims.Unit(1, "sentence", rewrite)], approved, names):
        return f"it still makes a {flag.rule} claim ({flag.reason})"
    if extra := sorted(writer.numbers(rewrite) - writer.numbers(sentence)):
        return f"it adds {', '.join(extra)}, which the sentence didn't have"
    if _DEVANAGARI.search(rewrite):
        return "it is in Devanagari letters; the post is in Latin letters"
    return ""


def _bare(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text).strip().lower()


def parse(reply: str) -> dict | None:
    return factcheck.parse(reply)


# The stage's step


def units(part: writer.Written) -> list[claims.Unit]:
    """A part's sentences as the claim rules read them, numbered as the fact check numbers
    them."""
    return [claims.Unit(u.n, "sentence", u.text) for u in factcheck.units(part.text)]


async def check(ctx: jobs.StageContext, draft: writer.Draft, profile: brand.Profile) -> Report:
    """Every part of DRAFT checked, a step per part, a few at once (checker_calls_at_once)."""
    names = [profile.name, *(p.name for p in profile.products)]
    gate = asyncio.Semaphore(ctx.settings.checker_calls_at_once)
    todo = [(p, units(p)) for p in draft.parts]
    asking = sum(bool(found) for _, found in todo)
    done = 0

    async def one(part: writer.Written, found: list[claims.Unit]) -> dict | None:
        nonlocal done
        if not found:
            return None
        sent = messages(found, profile.claims)
        async with gate:
            reply = await ctx.step(
                f"claimcheck:{part.key}:{factcheck.digest(sent)}",
                lambda: _ask(ctx, sent, len(found)),
            )
        done += 1
        await ctx.say(f"checked the claims of {done} of {asking} parts")
        return reply

    replies = await asyncio.gather(*(one(p, found) for p, found in todo))
    risky: list[Flagged] = []
    notes: list[str] = []
    models: set[str] = set()
    unchecked = 0
    for (part, found), reply in zip(todo, replies, strict=True):
        data = parse(reply["reply"]) if reply else None
        if reply is not None:
            models.add(reply["model"])
            if data is None:
                notes.append(
                    f"{part.key}: the checker's reply wasn't JSON; only the claim rules read it"
                )
        flagged, missing = audit(part.key, found, data, profile.claims, names)
        risky += flagged
        unchecked += missing
    wrote = await factcheck.answered(ctx.conn, ctx.post.post_id, ("write", "rewrite"))
    return report(sum(len(f) for _, f in todo), risky, unchecked, sorted(models), wrote, notes)


async def _ask(ctx: jobs.StageContext, sent: list, asked: int) -> dict:
    reply = await ctx.chat(
        sent, role="checker", prompt="claimcheck", version=CLAIMCHECK_VERSION, **params(asked)
    )
    choice = reply.choices[0]
    return {
        "reply": choice.message.content or "",
        "model": reply.model,
        "finish": choice.finish_reason,
    }


def report(
    sentences: int,
    risky: list[Flagged],
    unchecked: int,
    models: list[str],
    writer_models: list[str],
    notes: list[str],
) -> Report:
    out = list(notes)
    if same := sorted(set(models) & set(writer_models)):
        out.append(
            f"checked by {', '.join(same)}, the model that wrote the draft: not an independent"
            " check (set CHECKER_MODEL to another model)"
        )
    if unchecked:
        out.append(f"the checker gave no rule for {unchecked} sentences: only the claim rules read"
                   " them")  # fmt: skip
    if dropped := sum(bool(f.notes) for f in risky):
        out.append(f"code dropped {dropped} of the checker's rewrites that weren't safe")
    return Report(
        version=CLAIMCHECK_VERSION,
        sentences=sentences,
        risky=risky,
        unchecked=unchecked,
        models=models,
        writer_models=writer_models,
        notes=out,
    )
