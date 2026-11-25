"""Brand setup: the folder checked, claims held to the FSSAI rules, profiles versioned and kept
by each post, the voice drafted once and then taken from the file, and the WordPress login
stored encrypted, bound to its brand, and kept out of the profile."""

import json
import shutil
from pathlib import Path

import psycopg
import pytest
from fakes import brand_file, fake_gateway, guide, profile, sample
from pydantic import ValidationError

from blogwriter import brand, crypto, jobs
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

NISARG = Path(__file__).parent.parent / "brands" / "nisargsattva"
PROOF = [{"type": "lab-report", "ref": "lab.pdf"}]


def _claim(text: str, kind: str = "health", evidence: list | None = None) -> brand.Claim:
    return brand.Claim.model_validate(
        {"id": "c", "text": text, "kind": kind, "evidence": PROOF if evidence is None else evidence}
    )


def test_the_nisargsattva_folder_loads_as_placeholders() -> None:
    given, samples = brand.load(NISARG)

    assert given.slug == "nisargsattva" and given.placeholder
    assert len(samples) == 4 and all(s.placeholder for s in samples)
    assert {s.language for s in samples} == {"en", "hinglish"}
    assert [brand.check_claim(c).status for c in given.claims] == ["pending"] * 3


def test_a_folder_needs_three_samples(tmp_path: Path) -> None:
    shutil.copytree(NISARG, tmp_path / "b")
    for path in sorted((tmp_path / "b" / "samples").glob("*.md"))[2:]:
        path.unlink()
    with pytest.raises(ValueError, match="2 sample posts"):
        brand.load(tmp_path / "b")


def test_a_claim_must_name_known_products() -> None:
    claim = {"id": "c", "text": "Rich in protein", "kind": "nutrition", "products": ["ghee"]}
    with pytest.raises(ValidationError, match="no product ghee"):
        brand_file(claims=[claim])


@pytest.mark.parametrize(
    "text", ["Cures acidity", "Helps prevent diabetes", "A treatment for anaemia", "Heals the gut"]
)
def test_a_claim_to_prevent_or_cure_a_disease_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match=r"regulation 10\(1\)"):
        brand.check_claim(_claim(text))


def test_a_100_percent_claim_is_refused() -> None:
    with pytest.raises(ValueError, match="100%"):
        brand.check_claim(_claim("100% natural", "conditional"))


def test_a_summer_treat_is_not_a_treatment() -> None:
    assert brand.check_claim(_claim("A cooling summer treat", "conditional")).status == "approved"


def test_a_claim_without_proof_is_pending() -> None:
    checked = brand.check_claim(_claim("A source of protein", "nutrition", evidence=[]))
    assert (checked.status, checked.notes) == ("pending", ["no proof given"])


def test_a_disease_risk_claim_needs_fssai_approval() -> None:
    text = "A diet rich in fibre may reduce the risk of heart disease"
    held = brand.check_claim(_claim(text, "disease-risk"))
    assert held.status == "pending" and "prior approval" in held.notes[0]

    approved = [*PROOF, {"type": "fssai-approval", "ref": "approval.pdf"}]
    assert brand.check_claim(_claim(text, "disease-risk", approved)).status == "approved"


def test_conditional_words_are_noted() -> None:
    checked = brand.check_claim(_claim("Pure, traditional sattu", "conditional"))
    assert checked.status == "approved"
    assert checked.notes == [
        "'pure' is held to the conditions in Schedule V",
        "'traditional' is held to the conditions in Schedule V",
    ]


def test_the_profile_merges_the_words_and_warns() -> None:
    samples = [sample(1), sample(2)]
    given = brand_file(placeholder=True, words={"avoid": ["Superfood", "miracle"]})

    built, warnings = brand.build(given, samples, guide(samples, reviewed=False))

    assert built.words.avoid[:2] == ["Superfood", "miracle"]
    assert "delve" in built.words.avoid and "superfood" not in built.words.avoid
    assert built.images.rules == list(brand.IMAGE_RULES)
    assert built.style.words > 0
    assert warnings == [
        "brand.yaml is a placeholder: replace it before writing real posts",
        "every sample is en: posts in the other language get its voice",
        "voice.yaml isn't reviewed: read it, correct it, set reviewed: true",
    ]


def test_changed_samples_are_noticed() -> None:
    samples = [sample(1), sample(2, "hinglish")]
    _, warnings = brand.build(brand_file(), samples, guide(samples, drafted_from="old"))
    assert warnings == ["the samples changed since voice.yaml was drafted (--redraft-voice)"]


async def test_profiles_are_versioned_only_when_they_change(conn: psycopg.AsyncConnection) -> None:
    assert await brand.save(conn, profile("acme")) == (1, False)  # conftest saved it

    assert await brand.save(conn, profile("acme", audience="students")) == (2, True)

    version, latest = await brand.get(conn, "acme")
    assert (version, latest.audience) == (2, "students")
    assert (await brand.get(conn, "acme", 1))[1].audience == "home cooks"
    with pytest.raises(ValueError, match="no version 9"):
        await brand.get(conn, "acme", 9)


async def test_a_post_keeps_the_profile_it_was_queued_with(conn: psycopg.AsyncConnection) -> None:
    await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=1500)
    await brand.save(conn, profile("acme", audience="students"))

    post = await jobs.claim(conn, jobs.STAGES, lease_s=60, max_attempts=3)

    assert post is not None and post.profile_version == 1
    ctx = jobs.StageContext(conn, post, client=None, settings=None)  # type: ignore[arg-type]
    assert (await ctx.profile()).audience == "home cooks"
    newer = await jobs.create(conn, brand="acme", topic="Sattu", language="en", target_words=900)
    assert (await jobs.get(conn, newer)).profile_version == 2  # type: ignore[union-attr]


DRAFT = {
    "summary": "Warm and practical, like a friend in the kitchen.",
    "tone": ["warm", "practical", "nostalgic"],
    "reader": "you, like a friend",
    "sentences": "short, plain",
    "dos": ["opens with a kitchen scene"],
    "donts": ["no hype"],
    "signature_phrases": ["steel dabba", "Elevate your mornings"],
    "hindi_words": ["nani", "dabba"],
}


async def test_setup_drafts_the_voice_once_then_reads_the_file(
    conn: psycopg.AsyncConnection, tmp_path: Path
) -> None:
    folder = tmp_path / "nisargsattva"
    shutil.copytree(NISARG, folder, ignore=shutil.ignore_patterns("voice.yaml"))
    requests: list[dict] = []
    client = fake_gateway(requests, content=json.dumps(DRAFT))
    settings = Settings(gateway_api_key="unused")  # pyright: ignore[reportArgumentType]

    done = await brand.setup(conn, client, settings, folder)

    assert (done.slug, done.version, done.added, done.drafted) == ("nisargsattva", 1, True, True)
    assert done.dropped == ["Elevate your mornings"]
    assert "voice.yaml isn't reviewed: read it, correct it, set reviewed: true" in done.warnings
    assert any(w.startswith("claim protein-source is pending") for w in done.warnings)
    again = await brand.setup(conn, client, settings, folder)
    assert (again.version, again.added, again.drafted, len(requests)) == (1, False, False, 1)

    path = folder / "voice.yaml"  # the person corrects the voice
    path.write_text(path.read_text().replace("reviewed: false", "reviewed: true"))
    edited = await brand.setup(conn, client, settings, folder)
    assert (edited.version, edited.added, edited.drafted) == (2, True, False)
    assert not any("isn't reviewed" in w for w in edited.warnings)

    redrafted = await brand.setup(conn, client, settings, folder, redraft_voice=True)
    assert (redrafted.version, redrafted.drafted, len(requests)) == (3, True, 2)
    cur = await conn.execute("SELECT role, prompt, post_id FROM model_calls")
    assert await cur.fetchall() == [("planner", "voice", None)] * 2


KEYS = crypto.Keys(crypto.new_key("k1"))
APP_PASSWORD = "abcd EFGH 1234 ijkl MNOP 5678"


async def test_the_wordpress_login_is_stored_encrypted(conn: psycopg.AsyncConnection) -> None:
    await brand.set_wordpress(conn, KEYS, "acme", "https://acme.test/", "editor", APP_PASSWORD)

    cur = await conn.execute("SELECT wp_url, wp_user, wp_password FROM brands")
    url, user, sealed = await cur.fetchone()  # type: ignore[misc]
    assert (url, user) == ("https://acme.test", "editor")
    assert sealed.startswith("k1:") and "abcd" not in sealed
    login = await brand.wordpress_login(conn, KEYS, "acme")
    assert login.password.get_secret_value() == "abcdEFGH1234ijklMNOP5678"
    assert "abcd" not in repr(login)
    assert (await brand.list_all(conn))[0][4] is True
    _, stored = await brand.get(conn, "acme")
    assert "editor" not in stored.model_dump_json()


async def test_a_login_copied_to_another_brand_doesnt_decrypt(
    conn: psycopg.AsyncConnection,
) -> None:
    await brand.save(conn, profile("other"))
    await brand.set_wordpress(conn, KEYS, "acme", "https://acme.test", "editor", APP_PASSWORD)
    await conn.execute(
        "UPDATE brands o SET wp_url = a.wp_url, wp_user = a.wp_user, wp_password = a.wp_password"
        " FROM brands a WHERE a.slug = 'acme' AND o.slug = 'other'"
    )

    with pytest.raises(ValueError, match="can't decrypt"):
        await brand.wordpress_login(conn, KEYS, "other")


@pytest.mark.parametrize(
    ("site", "password", "match"),
    [
        ("http://acme.test", APP_PASSWORD, "https"),
        ("acme.test", APP_PASSWORD, "https"),
        ("https://acme.test", "my login password", "not an application password"),
    ],
)
async def test_a_bad_login_is_refused(
    conn: psycopg.AsyncConnection, site: str, password: str, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        await brand.set_wordpress(conn, KEYS, "acme", site, "editor", password)


async def test_a_local_site_may_use_http(conn: psycopg.AsyncConnection) -> None:
    await brand.set_wordpress(conn, KEYS, "acme", "http://localhost:8081", "admin", APP_PASSWORD)
    assert (await brand.wordpress_login(conn, KEYS, "acme")).url == "http://localhost:8081"


async def test_no_login_and_no_brand_are_errors(conn: psycopg.AsyncConnection) -> None:
    with pytest.raises(ValueError, match="no WordPress login"):
        await brand.wordpress_login(conn, KEYS, "acme")
    with pytest.raises(ValueError, match="no brand 'nope'"):
        await brand.set_wordpress(conn, KEYS, "nope", "https://x.test", "u", APP_PASSWORD)
