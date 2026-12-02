"""Publishing (F8) to a fake WordPress (fakes.WordPress): the approved post saved as a draft with
its images, terms, featured image, excerpt and SEO fields; run again, nothing sent twice; a reply
lost after WordPress did the work, no second copy; a post that fails for good, its images
deleted; placeholders refused on a real site and eval posts never published; the body's HTML
escaped; "Read next" found at scoring and published; the login check; what's on the site, listed
and cleaned."""

import argparse
import dataclasses
import html
import logging

import fakes
import psycopg
import pytest
from pydantic import SecretStr
from test_scorecard import _drafted, model

from blogwriter import (
    brand,
    cli,
    crypto,
    gateway,
    jobs,
    pipeline,
    publisher,
    scorecard,
    wordpress,
    worker,
)
from blogwriter.config import Settings

pytestmark = pytest.mark.anyio

PASSWORD = "abcd" * 6  # an application password's shape: 24 letters and digits
PUBLISHING = {"publish": pipeline.publish}


@pytest.fixture
def wp_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"secret_keys": SecretStr(crypto.new_key("test"))})


async def _approved(
    conn: psycopg.AsyncConnection,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    site: fakes.WordPress,
    url: str = "http://localhost:8090",
) -> int:
    """A post drafted, scored with SITE's live posts in "Read next", and approved."""
    requests: list[dict] = []
    monkeypatch.setattr(
        gateway, "make_client", lambda *_, **__: fakes.fake_gateway(requests, reply=model)
    )
    monkeypatch.setattr(
        wordpress, "connect", lambda login, s: wordpress.Site(login, 5, transport=site.transport)
    )
    assert settings.secret_keys is not None
    keys = crypto.Keys(settings.secret_keys.get_secret_value())
    await brand.set_wordpress(conn, keys, "acme", url, "blogwriter", PASSWORD)
    post_id = await _drafted(conn, settings, requests)
    await worker.run(settings, {"score": pipeline.score}, drain=True)
    await jobs.approve(conn, post_id, {"approved": True, "by": "person", "anyway": []})
    del site.requests[:]
    return post_id


def _sent(site: fakes.WordPress, method: str, path: str) -> int:
    return site.requests.count((method, path))


# The body


def test_the_body_escapes_html_in_the_text_and_puts_figures_in_the_picture_places() -> None:
    md = (
        "Stir it in. <script>alert('x')</script> [a link](javascript:alert(1))\n\n"
        "<!-- picture: a steel glass -->\n\n"
        "## Recipes\n\nMore text.\n\n"
        "<!-- picture: a bowl -->\n\n"
        "**[Try Acme Sattu](https://acme.test/sattu)**\n"
    )
    out = publisher.to_html(md, ['<figure class="wp-block-image">one</figure>\n', None])
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert 'href="javascript' not in out
    assert out.count("<figure") == 1 and out.index("<figure") < out.index("<h2>Recipes</h2>")
    assert "bwpicture" not in out and "picture:" not in out  # the second place had no image
    assert '<strong><a href="https://acme.test/sattu">Try Acme Sattu</a></strong>' in out


def test_read_next_goes_after_the_call_to_action_and_its_links_are_the_brands() -> None:
    md = "Text.\n\n**[Try Acme Sattu](https://acme.test/sattu)**\n\n## Sources\n\n- [x](https://a.test)\n"
    related = [scorecard.Related(title="Sattu [laddoos]", url="http://localhost:8090/laddoos/")]
    out = scorecard.with_related(md, related, "en")
    assert out.index("**[Try") < out.index("## Read next") < out.index("## Sources")
    assert "- [Sattu laddoos](http://localhost:8090/laddoos/)" in out
    links = scorecard.count_links(out, fakes.profile(), "http://localhost:8090")
    assert (links.internal, links.external) == (2, 1)
    assert scorecard.with_related(md, [], "en") == md


async def test_a_post_is_saved_as_a_draft_only() -> None:
    login = brand.Login("http://localhost:8090", "blogwriter", SecretStr(PASSWORD))
    async with wordpress.Site(login, 5, transport=fakes.WordPress().transport) as site:
        with pytest.raises(ValueError, match="drafts only"):
            await site.create_post({"status": "publish", "title": "Live"})


# The stage


async def test_the_approved_post_is_saved_once_as_a_draft_however_often_it_runs(
    conn: psycopg.AsyncConnection,
    wp_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = fakes.WordPress()
    post_id = await _approved(conn, wp_settings, monkeypatch, site)
    card = await pipeline.scored(conn, post_id)
    # Scoring found the brand's live posts on the subject: the keyword found none, "sattu" two.
    assert [r.url for r in card.related] == [
        "https://acme.test/blog/sattu-laddoos",
        "https://acme.test/blog/sattu-parathas",
    ]
    assert card.related[0].title == "Sattu & jaggery laddoos" and card.check("links_in").passed

    await worker.run(wp_settings, PUBLISHING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.stage, post.state) == ("publish", "done")
    assert jobs.status(post) == "Drafted"
    done = await pipeline.published(conn, post_id)
    checked = await pipeline.drafted(conn, post_id)
    d, pictures = checked.draft, checked.pictures
    assert pictures is not None
    [made] = site.posts.values()
    assert made["status"] == "draft" == done.status and done.wp_id == made["id"]
    assert done.preview == f"http://localhost:8090/?p={made['id']}&preview=true"
    assert done.edit.endswith(f"/wp-admin/post.php?post={made['id']}&action=edit")
    # Every picture's image, uploaded once, with its alt text, caption and mark.
    assert len(site.media) == len(pictures.pictures) == len(done.media)
    assert _sent(site, "POST", "/media") == len(pictures.pictures)
    for p, m in zip(pictures.pictures, done.media, strict=True):
        uploaded = site.media[m.wp_id]
        assert uploaded["alt_text"] == p.alt and uploaded["caption"]["raw"] == p.caption
        assert p.image is not None
        mark = publisher.media_marker(publisher.key(post), p.key, p.image.sha256)
        assert mark in uploaded["description"]["raw"]
        assert "placeholder" in uploaded["description"]["raw"]
    cover = next(m for m in done.media if m.key == "cover")
    assert made["featured_media"] == cover.wp_id
    assert made["slug"] == d.slug and made["title"]["raw"] == html.escape(d.title, quote=False)
    assert made["excerpt"]["raw"] == html.escape(d.meta_description, quote=False)
    assert made["categories"] == [site.terms["categories"]["Recipes"]] and made["tags"] == []
    assert made["meta"] == {f: d.meta_description for f in wordpress.SEO_DESCRIPTION} | {
        f: d.main_keyword for f in wordpress.SEO_KEYWORD
    }
    assert done.meta_description and done.categories == ["Recipes"]
    content = made["content"]["raw"]
    assert content.count("<figure") == len(pictures.inline)
    for m in done.media:
        if m.key != "cover":
            assert f'class="wp-image-{m.wp_id}"' in content and m.url in content
    assert "<!-- picture" not in content and "bwpicture" not in content
    assert content.rstrip().endswith(f"<!-- blogwriter-{publisher.key(post)} -->")
    assert "<h2>Read next</h2>" in content and "https://acme.test/blog/sattu-laddoos" in content
    assert any("placeholder" in n for n in done.notes)
    assert PASSWORD not in done.model_dump_json()

    # Publish again: it finds the post and sends nothing.
    before = len(site.requests)
    await jobs.again(conn, post_id)
    await worker.run(wp_settings, PUBLISHING, drain=True)
    again = await pipeline.published(conn, post_id)
    assert [r for r in site.requests[before:] if r[0] != "GET"] == []
    assert again.reused and again.wp_id == done.wp_id and len(site.posts) == 1
    assert {(m.key, m.wp_id) for m in again.media} == {(m.key, m.wp_id) for m in done.media}

    # A person sets it live in WordPress: publishing again leaves it so.
    made["status"] = "publish"
    await jobs.again(conn, post_id)
    await worker.run(wp_settings, PUBLISHING, drain=True)
    live = await pipeline.published(conn, post_id)
    assert live.status == "publish" and "a person has made it publish since" in live.notes
    assert made["status"] == "publish" and len(site.posts) == 1

    assert await cli._publish(conn, post_id, again=False) == 0
    out = capsys.readouterr().out
    assert f"as post {made['id']}, publish" in out and "preview: http://localhost:8090/?p=" in out


async def test_a_reply_lost_after_wordpress_did_the_work_makes_no_second_copy(
    conn: psycopg.AsyncConnection,
    wp_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    site = fakes.WordPress()
    post_id = await _approved(conn, wp_settings, monkeypatch, site)
    # The first image is made, its reply lost; then the post is made, its reply lost.
    site.fail[("POST", "/media")] = ["lost"]
    site.fail[("POST", "/posts")] = ["lost"]

    with caplog.at_level(logging.ERROR, logger="blogwriter.worker"):
        await worker.run(wp_settings, PUBLISHING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and (post.state, post.attempts) == ("done", 0)
    checked = await pipeline.drafted(conn, post_id)
    assert checked.pictures is not None
    n = len(checked.pictures.pictures)
    assert len(site.posts) == 1 and len(site.media) == n
    # The lost image was found, not sent again; the lost post too.
    assert _sent(site, "POST", "/media") == n and _sent(site, "POST", "/posts") == 1
    errors = [str(r.exc_info[1]) for r in caplog.records if r.exc_info]
    assert len(errors) == 2
    assert "1 images uploaded" in errors[0] and "stay: the next attempt uses them" in errors[0]
    assert "the draft is on the site" in errors[1]
    done = await pipeline.published(conn, post_id)
    assert done.reused and done.wp_id == next(iter(site.posts))


async def test_a_post_that_fails_for_good_leaves_no_images_behind(
    conn: psycopg.AsyncConnection, wp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = fakes.WordPress()
    post_id = await _approved(conn, wp_settings, monkeypatch, site)
    site.fail[("POST", "/posts")] = [503, 503, 503]

    await worker.run(wp_settings, PUBLISHING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and post.state == "failed" and post.error is not None
    assert "WordPress answered 503 fake_error: it broke" in post.error
    assert "deleted the 3 images it had uploaded" in post.error
    assert site.media == {} and site.posts == {}
    # Uploaded once; the second and third attempts found them.
    assert _sent(site, "POST", "/media") == 3
    assert sum(1 for m, _ in site.requests if m == "DELETE") == 3


async def test_a_refusal_fails_at_once_and_cleans_up(
    conn: psycopg.AsyncConnection, wp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = fakes.WordPress()
    post_id = await _approved(conn, wp_settings, monkeypatch, site)
    site.fail[("POST", "/posts")] = [400]

    await worker.run(wp_settings, PUBLISHING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and post.state == "failed" and post.attempts == 1
    assert post.error is not None and post.error.startswith("Permanent: Refused: WordPress")
    assert site.media == {} and _sent(site, "POST", "/posts") == 1


async def test_placeholders_go_to_a_local_site_only_and_eval_posts_nowhere(
    conn: psycopg.AsyncConnection, wp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = fakes.WordPress()
    post_id = await _approved(conn, wp_settings, monkeypatch, site, url="https://acme.test")

    await worker.run(wp_settings, PUBLISHING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and post.state == "failed" and post.error is not None
    assert "placeholders, and https://acme.test isn't a local site" in post.error
    assert site.requests == []

    post = dataclasses.replace(post, eval_run=1, state="running")
    ctx = jobs.StageContext(conn, post, None, wp_settings)  # type: ignore[arg-type]
    with pytest.raises(jobs.Permanent, match="never published"):
        await pipeline.publish(ctx)


async def test_without_the_seo_plugin_or_the_terms_it_says_what_it_left_out(
    conn: psycopg.AsyncConnection, wp_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = fakes.WordPress(meta_fields=(), categories=())
    post_id = await _approved(conn, wp_settings, monkeypatch, site)

    await worker.run(wp_settings, PUBLISHING, drain=True)

    done = await pipeline.published(conn, post_id)
    [made] = site.posts.values()
    assert made["meta"] == {} and made["categories"] == [] and not done.meta_description
    assert done.missing_terms == ["category Recipes"]
    assert any(n.startswith("not on the site, so not set: category Recipes") for n in done.notes)
    assert any("it's the excerpt only" in n for n in done.notes)


async def test_the_login_check_says_what_the_account_may_do_and_what_the_site_lacks(
    conn: psycopg.AsyncConnection,
    wp_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = fakes.WordPress(roles=("administrator",), meta_fields=(), categories=())
    monkeypatch.setattr(
        wordpress, "connect", lambda login, s: wordpress.Site(login, 5, transport=site.transport)
    )
    monkeypatch.setenv("WP_APP_PASSWORD", PASSWORD)
    args = argparse.Namespace(
        action="wordpress", slug="acme", url="http://localhost:8090", user="blogwriter"
    )

    assert await cli._brand(wp_settings, args) == 0

    out = capsys.readouterr().out
    assert "stored acme's WordPress login" in out
    assert "ok   wordpress: http://localhost:8090 as blogwriter (administrator)" in out
    assert "warn the login is an administrator's" in out
    assert "warn SEO fields: none the REST API takes" in out
    assert "warn not on the site, so posts won't get them: category Recipes" in out
    assert PASSWORD not in out


async def test_what_a_failed_publishing_left_is_listed_and_cleaned(
    conn: psycopg.AsyncConnection,
    wp_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    site = fakes.WordPress()
    post_id = await _approved(conn, wp_settings, monkeypatch, site)
    site.fail[("POST", "/posts")] = [503]
    waiting = wp_settings.model_copy(update={"retry_backoff_s": 60})  # one attempt, then a wait

    await worker.run(waiting, PUBLISHING, drain=True)

    post = await jobs.get(conn, post_id)
    assert post is not None and post.state == "queued" and len(site.media) == 3
    assert await cli._on_site(conn, wp_settings, post_id, clean=False) == 0
    out = capsys.readouterr().out
    assert out.count("  image ") == 3 and "cover" in out and "  post " not in out
    assert await cli._on_site(conn, wp_settings, post_id, clean=True) == 0
    assert "deleted 3 images" in capsys.readouterr().out and site.media == {}
