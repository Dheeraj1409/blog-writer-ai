"""Brands: who the posts are written for.

A brand is a folder, brands/<slug>/: brand.yaml holds what only the brand can say (products,
audience, words to use and avoid, the claims it may make and their proof, default categories
and tags, image style); samples/*.md are posts in its voice; voice.yaml describes that voice
for the writer. `blogwriter brand setup` checks the folder, drafts voice.yaml if there's none,
and saves everything as a new profile version. Each post keeps the version it was queued with.

The WordPress login is kept out of the profile, so it can't reach a prompt or a log: the
application password is encrypted (crypto.py) and only the publisher decrypts it."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import psycopg
import yaml
from openai import AsyncOpenAI
from psycopg.types.json import Jsonb
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    model_validator,
)

from blogwriter import voice
from blogwriter.config import Settings
from blogwriter.crypto import Keys

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

# Words that make text read as machine-written, avoided in every brand's posts on top of its own
# list. The writer is told; the scorecard counts them.
AVOID_ALWAYS = (
    "delve",
    "in today's fast-paced world",
    "unlock",
    "unleash",
    "elevate",
    "game-changer",
    "tapestry",
    "it's important to note",
    "embark",
    "realm",
    "look no further",
    "revolutionize",
    "supercharge",
    "nestled",
    "superfood",
)

# The spec's rules for every generated image, whatever the brand's style.
IMAGE_RULES = (
    "no text, letters or numbers in the image",
    "no real people's faces",
    "no other brands' logos or packaging",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Product(_Strict):
    id: Slug
    name: Text
    description: Text
    url: str | None = None


class Words(_Strict):
    use: list[Text] = Field(default_factory=list)  # spellings and terms to keep
    avoid: list[Text] = Field(default_factory=list)


class Evidence(_Strict):
    type: Literal["lab-report", "label", "regulation", "study", "fssai-approval"]
    ref: Text  # a file in the brand's folder, or a URL
    note: str = ""


# The FSSAI Advertising and Claims Regulations, 2018 kinds.
ClaimKind = Literal[
    "nutrition",  # content or comparative: "source of protein"
    "non-addition",  # "no added sugar"
    "health",  # nutrient or other function
    "disease-risk",  # reduction of disease risk: needs the Food Authority's prior approval
    "conditional",  # "natural", "traditional", ...
    "dietary-guideline",
]


class Claim(_Strict):
    id: Slug
    text: Text  # the wording the brand may use
    kind: ClaimKind
    products: list[str] = Field(default_factory=list)  # product ids; empty: the brand
    evidence: list[Evidence] = Field(default_factory=list)


class Cta(_Strict):
    text: Text
    url: Text


class Defaults(_Strict):
    categories: list[Text] = Field(min_length=1)
    tags: list[Text] = Field(default_factory=list)
    cta: Cta  # the call to action that ends each post


class Images(_Strict):
    colours: list[Text] = Field(min_length=1)
    mood: Text
    people: Literal["none", "hands", "people"]  # hands: hands only, no faces


class BrandFile(_Strict):
    """brand.yaml."""

    slug: Slug
    name: Text
    placeholder: bool = False  # written to wire things up, not the brand's real details
    site: Text  # the blog's address
    audience: Text
    products: list[Product] = Field(min_length=1)
    words: Words = Field(default_factory=Words)
    # Other names sources use for exactly the foods the brand writes about: research counts a
    # passage as about the post only if it uses one. The brand owns these; a model's guesses
    # can be wrong (llama3.2 called besan, raw gram flour, sattu).
    names: dict[Text, list[Text]] = Field(default_factory=dict)
    claims: list[Claim] = Field(default_factory=list)
    defaults: Defaults
    images: Images

    @model_validator(mode="after")
    def _references(self) -> "BrandFile":
        products = [p.id for p in self.products]
        for kind, ids in (("product", products), ("claim", [c.id for c in self.claims])):
            if len(set(ids)) != len(ids):
                raise ValueError(f"two {kind}s share an id")
        for claim in self.claims:
            if unknown := set(claim.products) - set(products):
                raise ValueError(f"claim {claim.id}: no product {', '.join(sorted(unknown))}")
        return self


class CheckedClaim(Claim):
    # approved: the writer may use it. pending: no proof yet, or no FSSAI approval for a
    # disease-risk claim; the claim-checker treats it as not approved.
    status: Literal["approved", "pending"]
    notes: list[str] = Field(default_factory=list)


class ImageStyle(Images):
    rules: list[str] = Field(default_factory=lambda: list(IMAGE_RULES))


class Profile(_Strict):
    """What the agents get: brand.yaml checked, the voice described and measured, the samples.
    Never the WordPress login."""

    slug: Slug
    name: str
    placeholder: bool
    site: str
    audience: str
    products: list[Product]
    words: Words  # avoid: the brand's words and AVOID_ALWAYS
    names: dict[str, list[str]] = Field(default_factory=dict)  # lower case
    claims: list[CheckedClaim]
    defaults: Defaults
    images: ImageStyle
    voice: voice.Guide
    style: voice.Style
    samples: list[voice.Sample]


# Claims. Regulation 10(1): no claim that a food prevents, alleviates, treats or cures a
# disease. A 2025 FSSAI notice ended "100%" on labels and in promotion.
_PROHIBITED = re.compile(
    r"\b(?:cur(?:e|es|ed|ing)|prevent\w*|alleviat\w*|treatment|treating|heal(?:s|ed|ing)?|"
    r"remed(?:y|ies))\b",
    re.I,
)
_HUNDRED = re.compile(r"100\s*%|\bhundred per ?cent\b", re.I)
# Schedule V sets conditions for these words.
_CONDITIONAL = re.compile(
    r"\b(natural|fresh|pure|original|traditional|authentic|genuine|real|"
    r"home[- ]?made|home[- ]?cooked)\b",
    re.I,
)


def check_claim(claim: Claim) -> CheckedClaim:
    """Refuses a claim the regulations never allow; holds one without proof as pending."""
    if m := _PROHIBITED.search(claim.text):
        raise ValueError(
            f"claim {claim.id}: {m.group(0)!r} claims a food prevents, treats or cures a"
            " disease, which regulation 10(1) of the Advertising and Claims Regulations forbids"
        )
    if _HUNDRED.search(claim.text):
        raise ValueError(f"claim {claim.id}: FSSAI ended '100%' claims (notice of 2025-05-29)")
    notes = []
    status: Literal["approved", "pending"] = "approved"
    if not claim.evidence:
        status = "pending"
        notes.append("no proof given")
    if claim.kind == "disease-risk" and not any(e.type == "fssai-approval" for e in claim.evidence):
        status = "pending"
        notes.append("a reduction of disease risk claim needs FSSAI's prior approval (reg. 11)")
    for word in dict.fromkeys(m.lower() for m in _CONDITIONAL.findall(claim.text)):
        notes.append(f"'{word}' is held to the conditions in Schedule V")
    return CheckedClaim(**claim.model_dump(), status=status, notes=notes)


# Setup


def load(folder: Path) -> tuple[BrandFile, list[voice.Sample]]:
    """brand.yaml and samples/*.md, checked."""
    path = folder / "brand.yaml"
    if not path.is_file():
        raise ValueError(f"{path}: not found")
    try:
        given = BrandFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except ValidationError as e:
        raise ValueError(f"{path}: {e}") from None
    samples = [voice.read_sample(p) for p in sorted((folder / "samples").glob("*.md"))]
    if not 3 <= len(samples) <= 10:
        raise ValueError(f"{folder / 'samples'}: {len(samples)} sample posts; give 3 to 10")
    return given, samples


def build(
    given: BrandFile, samples: list[voice.Sample], guide: voice.Guide
) -> tuple[Profile, list[str]]:
    """The profile, and warnings for the person running setup."""
    claims = [check_claim(c) for c in given.claims]
    seen = {w.lower() for w in given.words.avoid}
    avoid = given.words.avoid + [w for w in AVOID_ALWAYS if w.lower() not in seen]
    profile = Profile(
        slug=given.slug,
        name=given.name,
        placeholder=given.placeholder,
        site=given.site,
        audience=given.audience,
        products=given.products,
        words=Words(use=given.words.use, avoid=avoid),
        names={k.lower(): [n.lower() for n in v] for k, v in given.names.items()},
        claims=claims,
        defaults=given.defaults,
        images=ImageStyle(**given.images.model_dump()),
        voice=guide,
        style=voice.measure(samples),
        samples=samples,
    )
    warnings = []
    if given.placeholder:
        warnings.append("brand.yaml is a placeholder: replace it before writing real posts")
    if n := sum(s.placeholder for s in samples):
        warnings.append(f"{n} of {len(samples)} samples are placeholders, not the brand's voice")
    if not {"en", "hinglish"} <= {s.language for s in samples}:
        have = samples[0].language
        warnings.append(f"every sample is {have}: posts in the other language get its voice")
    if not guide.reviewed:
        warnings.append("voice.yaml isn't reviewed: read it, correct it, set reviewed: true")
    if guide.drafted_from != voice.digest(samples):
        warnings.append("the samples changed since voice.yaml was drafted (--redraft-voice)")
    for claim in claims:
        if claim.status == "pending" or claim.notes:
            warnings.append(f"claim {claim.id} is {claim.status}: {'; '.join(claim.notes)}")
    return profile, warnings


async def save(conn: psycopg.AsyncConnection, profile: Profile) -> tuple[int, bool]:
    """Adds the brand if it's new and the profile as its next version, unless it equals the
    latest. Returns (version, whether it was added)."""
    data = profile.model_dump(mode="json")
    sha = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    async with conn.transaction():
        cur = await conn.execute(
            "INSERT INTO brands (slug, name) VALUES (%s, %s)"
            " ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name RETURNING brand_id",
            (profile.slug, profile.name),
        )  # the brand's row stays locked to the end: setups of one brand take turns
        (brand_id,) = await cur.fetchone()  # type: ignore[misc]
        cur = await conn.execute(
            "SELECT version, sha256 FROM brand_profiles WHERE brand_id = %s"
            " ORDER BY version DESC LIMIT 1",
            (brand_id,),
        )
        latest = await cur.fetchone()
        if latest is not None and latest[1] == sha:
            return latest[0], False
        version = latest[0] + 1 if latest else 1
        await conn.execute(
            "INSERT INTO brand_profiles (brand_id, version, profile, sha256)"
            " VALUES (%s, %s, %s, %s)",
            (brand_id, version, Jsonb(data), sha),
        )
    return version, True


@dataclass
class Setup:
    slug: str
    version: int
    added: bool  # False: nothing changed since the latest version
    drafted: bool  # voice.yaml was drafted this time
    dropped: list[str] = field(default_factory=list)  # phrases the samples don't contain
    warnings: list[str] = field(default_factory=list)


async def setup(
    conn: psycopg.AsyncConnection,
    client: AsyncOpenAI,
    settings: Settings,
    folder: Path,
    *,
    redraft_voice: bool = False,
) -> Setup:
    given, samples = load(folder)
    guide_path = folder / "voice.yaml"
    drafted, dropped = False, []
    if redraft_voice or not guide_path.exists():
        guide, dropped = await voice.draft(conn, client, settings, given.slug, samples)
        voice.write_guide(guide_path, guide)
        drafted = True
    profile, warnings = build(given, samples, voice.read_guide(guide_path))
    version, added = await save(conn, profile)
    return Setup(given.slug, version, added, drafted, dropped, warnings)


async def get(
    conn: psycopg.AsyncConnection, slug: str, version: int | None = None
) -> tuple[int, Profile]:
    """A brand's profile: VERSION, or the latest."""
    cur = await conn.execute(
        "SELECT p.version, p.profile FROM brand_profiles p JOIN brands b USING (brand_id)"
        " WHERE b.slug = %s AND (%s::integer IS NULL OR p.version = %s)"
        " ORDER BY p.version DESC LIMIT 1",
        (slug, version, version),
    )
    row = await cur.fetchone()
    if row is None:
        which = f"version {version}" if version else "profile"
        raise ValueError(f"brand {slug!r} has no {which}: run `blogwriter brand setup`")
    return row[0], Profile.model_validate(row[1])


async def list_all(conn: psycopg.AsyncConnection) -> list[tuple[str, str, int | None, int, bool]]:
    """(slug, name, latest profile version, posts, WordPress login stored) per brand."""
    cur = await conn.execute(
        "SELECT b.slug, b.name,"
        " (SELECT max(version) FROM brand_profiles p WHERE p.brand_id = b.brand_id),"
        " (SELECT count(*) FROM posts p WHERE p.brand_id = b.brand_id),"
        " b.wp_password IS NOT NULL"
        " FROM brands b ORDER BY b.slug"
    )
    return await cur.fetchall()


# WordPress login


@dataclass(frozen=True)
class Login:
    url: str
    user: str
    password: SecretStr  # shows as ********** if printed or logged


def _purpose(slug: str) -> str:
    return f"wordpress:{slug}"


async def set_wordpress(
    conn: psycopg.AsyncConnection, keys: Keys, slug: str, url: str, user: str, password: str
) -> None:
    """Stores the brand's WordPress login, the application password encrypted. WordPress
    offers application passwords over HTTPS only, or on a local site."""
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1")
    if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise ValueError(f"{url}: needs https:// (http:// only for a local site)")
    if not re.fullmatch(r"[A-Za-z0-9]{24}", password.replace(" ", "")):
        raise ValueError(
            "not an application password (24 letters and digits, shown in groups of four): make"
            " one under Users > Profile > Application Passwords; the login password won't work"
        )
    sealed = keys.encrypt(password.replace(" ", ""), _purpose(slug))
    cur = await conn.execute(
        "UPDATE brands SET wp_url = %s, wp_user = %s, wp_password = %s WHERE slug = %s",
        (url.rstrip("/"), user, sealed, slug),
    )
    if cur.rowcount == 0:
        raise ValueError(f"no brand {slug!r}: run `blogwriter brand setup` first")


async def wordpress_login(conn: psycopg.AsyncConnection, keys: Keys, slug: str) -> Login:
    cur = await conn.execute(
        "SELECT wp_url, wp_user, wp_password FROM brands WHERE slug = %s", (slug,)
    )
    row = await cur.fetchone()
    if row is None or row[2] is None:
        raise ValueError(f"brand {slug!r} has no WordPress login: `blogwriter brand wordpress`")
    return Login(row[0], row[1], SecretStr(keys.decrypt(row[2], _purpose(slug))))
