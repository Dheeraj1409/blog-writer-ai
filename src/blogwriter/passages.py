"""Page text cut into numbered sentences, and the passages most about a post picked by code.

The research agent shows a model a few passages of a page, one sentence per line with its
number, and the model answers with sentence numbers. Code then cuts the quote out of the page
text by the sentences' offsets, so every quote in a brief is the page's own text, exactly: the
model points, code quotes. A small model asked to copy a sentence changes words.

Passages are picked by BM25 (word overlap, weighted by rarity) against the post's keywords and
questions, among those that name the post's subject. That's cheap, needs no model or index, and
keeps a 150-page PDF down to ~300 words in a prompt."""

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

MAX_SENTENCE_WORDS = 60  # longer (a table, a list run together): cut into pieces
PIECE_WORDS = 40
WINDOW_WORDS = (80, 120)  # a passage: sentences in a row until the first, never past the second


@dataclass(frozen=True, slots=True)
class Sentence:
    n: int  # its number in the page, from 1
    start: int  # where it is in the page text: text[start:end]
    end: int
    text: str  # with its whitespace collapsed, as a quote shows it

    @property
    def words(self) -> int:
        return len(self.text.split())


def quote(text: str, start: int, end: int) -> str:
    """Page text from START to END as a quote: whitespace collapsed (a PDF breaks lines inside
    sentences), nothing else changed."""
    return " ".join(text[start:end].split())


# Sentence ends: . ! ? or the Devanagari danda, then closing quotes or brackets, then space, then
# what starts a sentence. A lower-case start isn't one: "approx. two cups".
_END = re.compile(r"[.!?।]+[\"'”’)\]]*")
_NEXT = re.compile(r"\s+(?=[\"'“‘(\[]?[A-Z0-9ऀ-ॿ])")
# Words a full stop follows without ending a sentence. Single lower-case letters too (e.g., i.e.),
# but not a unit after a number ("per 100 g. It..."); single capitals aren't, so "vitamin C.
# It..." splits and initials ("A. Kumar") sometimes do.
_ABBREVIATIONS = frozenset(
    "al approx ca cf co dr eds ed etc fig figs inc jr ltd mr mrs ms no nos pp prof sr st viz vol"
    " vs".split()
)
_WORD_BEFORE = re.compile(r"([A-Za-z]+)$")
_UNIT_AFTER_NUMBER = re.compile(r"\d\s?[a-z]$")
# A reference list at the end of a paper: its lines name the subject and score well, but they're
# titles of other papers, not facts.
_REFERENCES = re.compile(r"(?im)^(?:references|bibliography|literature cited|works cited)\s*$")


def sentences(text: str, fmt: str | None = None) -> list[Sentence]:
    """TEXT's sentences, numbered, with their offsets. A PDF's lines are joined into sentences
    (pypdf breaks lines where the page did); other text has a paragraph per line. A reference
    list in the second half of the text is left out."""
    if (cut := _references_start(text)) is not None:
        text = text[:cut]
    spans: list[tuple[int, int]] = []
    for start, end in _blocks(text, fmt):
        for a, b in _split(text, start, end):
            spans.extend(_cap(text, a, b))
    out = []
    for a, b in spans:
        if re.search(r"\w", text[a:b]):
            out.append(Sentence(len(out) + 1, a, b, quote(text, a, b)))
    return out


def _references_start(text: str) -> int | None:
    found = [m.start() for m in _REFERENCES.finditer(text)]
    return found[-1] if found and found[-1] > len(text) * 0.4 else None


def _blocks(text: str, fmt: str | None) -> list[tuple[int, int]]:
    lines = [(m.start(), m.end()) for m in re.finditer(r"[^\n]+", text)]
    if fmt != "pdf":
        return lines
    blocks: list[tuple[int, int]] = []
    for a, b in lines:
        # A line that follows on the next line (one newline) continues the paragraph, unless the
        # one before ended a sentence; a blank line or a page break starts a new one.
        if blocks and a == blocks[-1][1] + 1 and text[blocks[-1][1] - 1] not in ".!?:;।":
            blocks[-1] = (blocks[-1][0], b)
        else:
            blocks.append((a, b))
    return blocks


def _split(text: str, start: int, end: int) -> Iterable[tuple[int, int]]:
    begin = start
    for m in _END.finditer(text, start, end):
        gap = _NEXT.match(text, m.end(), end)
        if gap is None:
            continue
        if m.group().startswith(".") and m.end() - m.start() == 1:
            word = _WORD_BEFORE.search(text, begin, m.start())
            if word and (
                word.group(1).lower() in _ABBREVIATIONS
                or (
                    len(word.group(1)) == 1
                    and word.group(1).islower()
                    and not _UNIT_AFTER_NUMBER.search(text, begin, m.start())
                )
            ):
                continue
        yield _strip(text, begin, m.end())
        begin = gap.end()
    if begin < end:
        yield _strip(text, begin, end)


def _strip(text: str, a: int, b: int) -> tuple[int, int]:
    while a < b and text[a].isspace():
        a += 1
    while b > a and text[b - 1].isspace():
        b -= 1
    return a, b


def _cap(text: str, a: int, b: int) -> Iterable[tuple[int, int]]:
    """A sentence over MAX_SENTENCE_WORDS words (a table's cells, a PDF list without full
    stops) in pieces of PIECE_WORDS words, so no quote is a page long."""
    words = [(m.start(), m.end()) for m in re.finditer(r"\S+", text[a:b])]
    if len(words) <= MAX_SENTENCE_WORDS:
        yield a, b
        return
    for i in range(0, len(words), PIECE_WORDS):
        piece = words[i : i + PIECE_WORDS]
        yield a + piece[0][0], a + piece[-1][1]


# Words that say nothing about a topic: they'd match every passage.
_STOP = frozenset(
    """a about above after again all also am an and any are as at be because been before being
    best between both but by can could did do does doing during each eat eating few for from good
    had has have having he her here how i if in into is it its just like make many may me more
    most much my no not now of on once one only or other our out over own same she should so some
    such than that the their them then there these they this those through to too under until
    up use used using very was we were what when where which while who why will with would you
    your aap ka ke ki kya hai hain kaise""".split()
)


def stem(word: str) -> str:
    """Plural to singular, roughly: recipes -> recipe, berries -> berry, boxes -> box."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("es") and word[-3] in "sxz":
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def terms(text: str) -> list[str]:
    """TEXT's words for matching: lower case, letters only, singular, no stop words."""
    return [
        stem(w) for w in re.findall(r"[^\W\d_]+", text.lower()) if len(w) > 1 and w not in _STOP
    ]


class Subject:
    """The names a passage must use to be about the post: "sattu", "roasted gram", ...
    Matched as whole words, so "sattu" doesn't match "satsuma"."""

    def __init__(self, names: Iterable[str]) -> None:
        names = [" ".join(n.lower().split()) for n in names if n.strip()]
        self.names = tuple(dict.fromkeys(names))
        alternatives = "|".join(
            r"\s+".join(re.escape(w) for w in n.split())
            for n in sorted(self.names, key=len, reverse=True)
        )
        self._pattern = re.compile(rf"(?<!\w)(?:{alternatives})(?:e?s)?(?!\w)", re.I)

    def named_in(self, text: str) -> bool:
        return bool(self.names) and self._pattern.search(text) is not None


def windows(sents: Sequence[Sentence]) -> list[range]:
    """Sentences in a row, WINDOW_WORDS long: the passages a page is cut into."""
    low, high = WINDOW_WORDS
    out = []
    i = 0
    while i < len(sents):
        j, n = i, sents[i].words
        while j + 1 < len(sents) and n < low and n + sents[j + 1].words <= high:
            j += 1
            n += sents[j].words
        out.append(range(i, j + 1))
        i = j + 1
    return out


def best(sents: Sequence[Sentence], query: Iterable[str], subject: Subject, k: int) -> list[range]:
    """The K passages that score highest (BM25) for QUERY's terms, among those that name the
    subject and share at least two terms with the query, in page order. None: nothing on the
    page is about the subject."""
    wins = windows(sents)
    texts = [" ".join(sents[i].text for i in w) for w in wins]
    bags = [Counter(terms(t)) for t in texts]
    wanted = set(terms(" ".join(query)))
    eligible = [
        i for i, t in enumerate(texts) if subject.named_in(t) and len(wanted & bags[i].keys()) >= 2
    ]
    if not eligible:
        return []
    scores = bm25(bags, wanted)
    top = sorted(eligible, key=lambda i: (-scores[i], i))[:k]
    return [wins[i] for i in sorted(top)]


def bm25(bags: Sequence[Counter[str]], wanted: set[str]) -> list[float]:
    """Each bag of terms' BM25 score for the WANTED terms, against the others as the corpus."""
    n = len(bags)
    if not n:
        return []
    average = sum(sum(b.values()) for b in bags) / n or 1.0
    df = {t: sum(t in b for b in bags) for t in wanted}
    k1, b = 1.2, 0.75

    def score(bag: Counter[str]) -> float:
        length = sum(bag.values())
        total = 0.0
        for t in wanted:
            if tf := bag.get(t):
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                total += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / average))
        return total

    return [score(bag) for bag in bags]


def excerpt(sents: Sequence[Sentence], picked: Sequence[range]) -> str:
    """The picked passages for a prompt, one sentence per line after its number ("s12: ...");
    "..." where the page skips ahead."""
    lines: list[str] = []
    last = None
    for window in picked:
        if last is not None and window.start != last + 1:
            lines.append("...")
        lines += [f"s{sents[i].n}: {sents[i].text}" for i in window]
        last = window.stop - 1
    return "\n".join(lines)
