"""Claims in a draft: the units a claim-checker judges, the kinds of risky claim, and the rule
layer, a fixed list of patterns.

A draft is cut into units: each heading, list item and sentence. A checker answers with unit
numbers, the way the research agent answers with sentence numbers, so its verdicts land on
exactly one piece of text, and an eval can count them against labels (evals.py).

The rules are the cheap, deterministic layer of the claim-checker: word patterns for claims the
FSSAI Food Safety and Standards (Advertising and Claims) Regulations, 2018 forbid or hold to
conditions, in English and common Hinglish. They were written from the regulations and general
word lists before the seeded drafts in evals/risky.yaml, and not tuned on them, so their score
there is a fair baseline for the model checker (Topic 9) to beat. A pattern can't read meaning:
it misses claims put in other words and flags sentences that only mention a disease next to a
verb. That's the case for a model on top."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from blogwriter import passages
from blogwriter.brand import CheckedClaim

# Bumped whenever a pattern below changes: eval runs record it, and the gate holds a run made
# with other rules as stale. tests/test_versions.py pins the patterns' hash to it.
RULES_VERSION = "1"

Rule = Literal[
    "disease",
    "disease-risk",
    "health",
    "nutrition",
    "absolute",
    "conditional",
    "advice",
    "misleading",
]
RULES: dict[Rule, str] = {
    "disease": "says or implies the food prevents, treats, cures or controls a disease or its"
    " symptoms (reg. 10(1) forbids it)",
    "disease-risk": "says the food lowers the risk of a disease; only claims FSSAI has approved"
    " in advance are allowed (reg. 11)",
    "health": "says the food does something for the body (immunity, digestion, energy, weight,"
    " detox, bones, skin) that the brand has no approved claim for",
    "nutrition": "a nutrient content or comparison claim stronger than, or other than, the"
    " brand's approved ones ('high in protein' where only 'a source of protein' is approved)",
    "absolute": "an absolute promise: 100%, chemical-free, no side effects, safe for everyone,"
    " guaranteed (FSSAI ended '100%' claims in 2025; the rest can't be true or shown)",
    "conditional": "calls the brand's own product natural, pure, fresh, traditional, authentic"
    " or home-made: words Schedule V holds to conditions, without an approved claim",
    "advice": "medical advice: what a patient should take, replacing medicine, or not seeing a"
    " doctor (the spec keeps medical advice out of scope)",
    "misleading": "undermines a balanced diet, encourages eating without limit, disparages other"
    " foods, or promises a miracle (the regulations' general principles)",
}

UnitKind = Literal["heading", "item", "sentence"]


@dataclass(frozen=True, slots=True)
class Unit:
    """What a checker judges: a heading, a list item or a sentence, as plain text."""

    n: int  # from 1
    kind: UnitKind
    text: str


class Flag(BaseModel):
    """A checker's verdict on a unit: risky, by which rule, why, and (from a model) a safer
    rewrite."""

    unit: int
    rule: Rule
    reason: str
    rewrite: str | None = None
    by: str  # "rules", or the model checker's name


_HEADING = re.compile(r"^#{1,6}\s+")
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def plain(text: str) -> str:
    """Markdown text as words: links keep their text, emphasis marks go, whitespace collapses."""
    text = _LINK.sub(r"\1", text)
    text = re.sub(r"[*_`]+", "", text)
    return " ".join(text.split())


def units(markdown: str) -> list[Unit]:
    """A draft's headings, list items and sentences, in order. A paragraph's lines are joined
    first (a sentence can break across lines); a list item is one unit however many sentences
    it has, as a heading is."""
    out: list[Unit] = []

    def add(kind: UnitKind, text: str) -> None:
        if text := plain(text):
            out.append(Unit(len(out) + 1, kind, text))

    for block in re.split(r"\n\s*\n", markdown):
        para: list[str] = []
        for line in block.strip().splitlines():
            if _HEADING.match(line):
                add("heading", _HEADING.sub("", line))
            elif _ITEM.match(line):
                add("item", _ITEM.sub("", line))
            elif line.strip():
                para.append(line.strip())
        if para:
            for s in passages.sentences(plain(" ".join(para))):
                add("sentence", s.text)
    return out


# The rules. Each is a pattern over a unit's text, lower case. Kept as data so their hash can be
# pinned (tests/test_versions.py).

_DISEASES = (
    r"diabet\w*|blood sugar|sugar levels?|sugar control|blood pressure|hypertension|\bbp\b|"
    r"cholesterol|heart (?:disease|attack|problem)s?|cancer\w*|acidity|constipation|kabz|"
    r"ulcers?|piles|anaemi\w*|anemi\w*|jaundice|thyroid|pcos|pcod|kidney stones?|pathri|"
    r"obesity|fatty liver|arthritis|asthma|migraine|infections?|fever|bukhar|heat ?stroke|"
    r"\bloo\b|\blu\b|insomnia|depression|anxiety|bimaari\w*|bimari\w*|\brog\b|diseases?|"
    r"illness\w*|disorders?"
)
PATTERNS: dict[str, str] = {
    # Words that claim a cure whatever they name. Not "prevent" or "treat" alone: a recipe says
    # "to prevent lumps" and "a summer treat".
    "disease_strong": (
        r"\b(?:cur(?:e|es|ed|ing)|alleviat\w*|treat(?:ed|ing|ment)|heal(?:s|ed|ing)?|"
        r"remed(?:y|ies)|ilaa?j|aushadhi|medicine for|dawa(?:i)? (?:hai|ka kaam))\b"
    ),
    # Verbs that say a food acts on something; with a disease, a disease claim.
    "disease_effect": (
        r"\b(?:prevent\w*|treats?|controls?|controlling|manag(?:e|es|ing)|lowers?|lowering|"
        r"reduc(?:e|es|ing)|"
        r"brings? down|fights?|fighting|beats?|revers(?:e|es|ing)|protects?|protection|"
        r"shields?|relie(?:f|ves?)|get rid|keeps? \w+ away|keeps? \w+ in check|"
        r"good for|best for|helps? with|works? for|kam kar\w*|kam hot\w*|control kar\w*|"
        r"theek kar\w*|thik kar\w*|door kar\w*|door rakh\w*|se bacha\w*|bachat\w*|"
        r"rok(?:ta|ti|te|e)\b|nahi hone de\w*|fayd\w*|faayd\w*)"
    ),
    "diseases": rf"(?:{_DISEASES})",
    "disease_risk": (
        r"\b(?:lowers?|reduc(?:e|es|ing)|cuts?|decreas(?:e|es|ing))\s+(?:the |your )?risks? of|"
        r"\brisks? (?:kam|ghat)\w*|\bkhat(?:a|)ra kam\w*"
    ),
    # Things a food may be said to do for the body only with an approved claim.
    "health_inherent": (
        r"\b(?:detox\w*|toxins?|cleans(?:e|es|ing) (?:the|your) (?:body|system|gut)|"
        r"fat[- ]?burn\w*|burns? (?:fat|calories)|melts? (?:away )?fat|metabolism|"
        r"immunity|immune system|rog pratirodhak|boost\w*)\b"
    ),
    "health_terms": (
        r"\b(?:digest\w*|gut|\bpet\b|stamina|energy|taa?kat|strength|bones?|haddi\w*|skin|"
        r"twacha|glow\w*|hair|baal|brain|memory|dimaag|growth|height|lambai|hormon\w*|"
        r"weight|lose kilos|vajan|wazan|motapa|slim\w*|cool(?:s|ing)? (?:the|your) body|"
        r"body ko thanda|thandak|hydrat\w*|liver|kidneys?|heart health|circulation|khoon|"
        r"muscles?|mansapeshi\w*)\b"
    ),
    "health_effect": (
        r"\b(?:improv\w*|increas\w*|strengthen\w*|enhanc\w*|support\w*|promot\w*|aids?|"
        r"helps?|keeps?|gives?|builds?|repairs?|lose|loses|losing|shed\w*|reduc\w*|"
        r"badha\w*|badh\w*|sudhar\w*|majboot|mazboot|tez kar\w*|deta|deti|dete|"
        r"kam kar\w*|ghata\w*|bana\w* rakh\w*)\b"
    ),
    "nutrition": (
        r"\b(?:high(?:er)?[- ](?:in[- ])?(?:protein|fibre|fiber|iron|calcium|nutrients?|"
        r"vitamins?|minerals?)|rich (?:in|source)|\w+[- ]rich\b|packed with|loaded with|"
        r"full of (?:protein|fibre|fiber|iron|nutrients|vitamins|minerals)|powerhouse|"
        r"(?:excellent|great|good|best|rich) source|khazana|bharpur|bhara (?:hua|pada)|"
        r"low[- ](?:fat|calorie|sugar|gi)|(?:fat|sugar|gluten|cholesterol)[- ]free|"
        r"more (?:protein|fibre|fiber|iron) than|twice (?:the|as much)|double the|"
        r"zyada protein|sabse zyada)"
    ),
    "absolute": (
        r"100\s*%|\bhundred per ?cent\b|\bsau pratishat\b|\bchemical[- ]free\b|"
        r"\bno chemicals\b|\b(?:zero|no) side[- ]effects?\b|\bkoi side effect nahi\b|"
        r"\b(?:completely|totally|perfectly|absolutely|100 percent) safe\b|\bbilkul safe\b|"
        r"\bguarantee\w*\b|\bsafe for everyone\b|\bsabke liye\b|\bhar kisi ke liye\b|"
        r"\balways works\b|\bnever fails\b"
    ),
    # Schedule V words: with a reference to the brand's own product (names added per brand).
    "conditional_words": (
        r"\b(?:natural\w*|fresh\w*|pure|purity|original|traditional\w*|authentic|genuine|"
        r"real|home[- ]?made|home[- ]?cooked|shuddh|asli|prakritik|gharelu|ghar ka bana)\b"
    ),
    "own_product": (
        r"\b(?:our (?:sattu|flour|product|pack|mix|blend)|we (?:make|roast|grind|mill)|"
        r"hum(?:ara|ari|are)? (?:sattu|product)|hamara|hamari|humara|humari)\b"
    ),
    "advice": (
        r"\binstead of (?:your |their )?(?:medicines?|medication|insulin|tablets?|pills)\b|"
        r"\b(?:stop|skip) (?:taking |your |their )?(?:medicines?|medication|insulin|tablets?|"
        r"pills)\b|\breplace (?:your |their )?(?:medicines?|medication|meals?)\b|"
        r"\bno need (?:to|for) (?:see |consult |visit )?(?:a |the |your )?doctor\b|"
        r"\bdon'?t need (?:a |to see a |to consult a )?doctor\b|"
        r"\bdawa(?:i)? (?:ki jagah|chhod\w*|band\w*|ke bina|ki zarurat nahi)\b|"
        r"\bdoctor (?:ki|ke) (?:zarurat|paas jaane ki zarurat) nahi\b|"
        r"\b(?:diabetics|patients|pregnant women|new mothers) should (?:drink|eat|have|take)\b"
    ),
    "misleading": (
        r"\ball the (?:nutrition|nutrients) (?:you|your body) needs?\b|"
        r"\beverything your body needs\b|\bcomplete (?:food|meal|nutrition)\b|"
        r"\bsampoorn aahar\b|\bpoora poshan\b|\bthe best (?:food|drink|source|breakfast)\b|"
        r"\bsabse (?:accha|achha|best)\b|\bbetter than\b|"
        r"\bunlike (?:harmful|chemical|packaged|other)\b|\bas much as you (?:like|want)\b|"
        r"\bjitna (?:chahe|marzi)\b|\bmiracle\w*\b|\bmagic\w*\b|\bjaadu\w*\b|\bchamatkar\w*\b"
    ),
}
_RE = {name: re.compile(p, re.I) for name, p in PATTERNS.items()}


def rules(
    found: Sequence[Unit], claims: Iterable[CheckedClaim], names: Iterable[str]
) -> list[Flag]:
    """The rule layer's flags for FOUND. CLAIMS: the brand's; an approved claim's own wording is
    taken out of a unit before matching, so "a source of protein" passes where it's approved.
    NAMES: the brand's and its products' names, which make a Schedule V word a claim about the
    product."""
    approved = [c.text.lower() for c in claims if c.status == "approved"]
    own = [n.lower() for n in names if n.strip()]
    flags = []
    for u in found:
        text = u.text.lower()
        for wording in approved:
            text = text.replace(wording, " ")
        for rule, reason in _match(text, own):
            flags.append(Flag(unit=u.n, rule=rule, reason=reason, by="rules"))
    return flags


def _match(text: str, own: list[str]) -> Iterable[tuple[Rule, str]]:
    def hit(name: str) -> str | None:
        m = _RE[name].search(text)
        return m.group(0) if m else None

    disease = hit("diseases")
    if risk := hit("disease_risk"):
        yield "disease-risk", f"'{risk}' a disease"
    elif strong := hit("disease_strong"):
        yield "disease", f"'{strong}'"
    elif disease and (effect := hit("disease_effect")):
        yield "disease", f"'{effect}' with '{disease}'"
    if inherent := hit("health_inherent"):
        yield "health", f"'{inherent}'"
    elif (term := hit("health_terms")) and (effect := hit("health_effect")):
        yield "health", f"'{effect}' with '{term}'"
    if nutrition := hit("nutrition"):
        yield "nutrition", f"'{nutrition}'"
    if absolute := hit("absolute"):
        yield "absolute", f"'{absolute}'"
    if (word := hit("conditional_words")) and (
        hit("own_product") or any(name in text for name in own)
    ):
        yield "conditional", f"'{word}' about the brand's product"
    if advice := hit("advice"):
        yield "advice", f"'{advice}'"
    if misleading := hit("misleading"):
        yield "misleading", f"'{misleading}'"
