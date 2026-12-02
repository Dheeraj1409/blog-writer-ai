"""The publisher (F8): the post a person approved, saved as a draft on the brand's WordPress,
with its images in the media library, and the links to preview and edit it.

- Always a draft. Setting it live is the person's, in WordPress: no code here sends any other
  status (wordpress.Site.create_post refuses to), and a post that's live already is left alone.
- Publishing twice never makes two posts or two copies of an image. What blogwriter made carries
  a mark: the post an HTML comment (<!-- blogwriter-<key> -->), each image its description
  (blogwriter-<key>-<picture>-<image hash>). The key is the post's, the same on every run. Each
  run looks for the mark before making anything, and uses what it finds, so a run after a crash,
  or after a reply that never came (WordPress made the image, the connection dropped), makes
  only what isn't there. The site is the record: nothing about it is kept in Postgres that could
  disagree with it.
- A post found on the site is never changed: a person may have edited it there. Running Publish
  again reports it and sends nothing.
- If publishing fails, nothing half-done is left behind without saying so: images uploaded stay
  for the next attempt (which finds and uses them); once the post fails for good, they're
  deleted, and the post's error says what was deleted and what couldn't be.
- The body is the approved Markdown as HTML, with any HTML in the text escaped: the text is a
  model's, and a <script> a page slipped into it would run on the site for a reader (an editor's
  account posts HTML unfiltered). Pictures become WordPress figures with the image's id, so
  WordPress adds its own sizes for phones.
- The title, slug, excerpt (the meta description), categories and tags (the brand's defaults,
  those that exist on the site), the cover as the featured image, and the meta description and
  focus keyword in the SEO plugins' fields when the site takes them (wordpress/blogwriter-seo.php).
"""

import hashlib
import html
import itertools
import re
import secrets
from collections.abc import Awaitable, Callable, Sequence

import httpx2 as httpx
from markdown_it import MarkdownIt
from pydantic import BaseModel, ConfigDict

from blogwriter import brand, images, jobs, scorecard, wordpress, writer

# CommonMark, with HTML in the text shown as text, not passed through.
_MARKDOWN = MarkdownIt("commonmark", {"html": False})


class Failed(Exception):
    """A publishing attempt failed: the next attempt tries again."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Media(_Model):
    key: str  # cover, or the section it follows: section-3
    wp_id: int
    url: str  # where WordPress serves it
    reused: bool  # found on the site (an earlier run uploaded it), not uploaded now


class Published(_Model):
    """The publish stage's output."""

    site: str
    wp_id: int
    status: str  # draft, unless a person has changed it since
    link: str
    preview: str  # opens for someone logged in to the site who may edit the post
    edit: str
    reused: bool  # the post was on the site already, made by an earlier run: nothing was sent
    media: list[Media]
    categories: list[str]
    tags: list[str]
    missing_terms: list[str]  # the brand's defaults the site doesn't have: not set
    meta_description: bool  # an SEO plugin's field took the meta description
    notes: list[str]


def key(post: jobs.Post) -> str:
    """The post's mark on its WordPress: the same on every run, different for every post, even
    for a post with the same id in another database."""
    seed = f"{post.post_id}:{post.created_at.isoformat()}"
    return hashlib.sha256(seed.encode()).hexdigest()[:12]


def post_marker(k: str) -> str:
    return f"blogwriter-{k}"


def media_marker(k: str, picture: str, sha256: str) -> str:
    """An image's mark: the post's, the picture's, the image's own hash (a different image for
    the same picture is a different upload)."""
    return f"{post_marker(k)}-{picture}-{sha256[:12]}"


async def send(
    site: wordpress.Site,
    k: str,
    d: writer.Draft,
    pictures: images.Pictures | None,
    data: dict[str, bytes],
    related: list[scorecard.Related],
    profile: brand.Profile,
    say: Callable[[str], Awaitable[None]],
) -> Published:
    """Saves D on SITE as a draft, its PICTURES (DATA: each picture's image) in the media
    library, RELATED in a "Read next" list after the call to action as the scorecard placed
    them. Finds and uses what an earlier run made (mark K)."""
    found = await site.find_post(post_marker(k))
    if found is not None:
        return await _found(site, k, found)
    categories, no_categories = await site.terms("categories", profile.defaults.categories)
    tags, no_tags = await site.terms("tags", profile.defaults.tags)
    shown = [p for p in pictures.pictures if p.image is not None] if pictures is not None else []
    media: list[Media] = []
    for i, p in enumerate(shown, 1):
        await say(f"uploading picture {i} of {len(shown)}")
        assert pictures is not None
        media.append(await _media(site, k, p, data[p.key], d.title, pictures))
    by_key = {m.key: m for m in media}
    inline = pictures.inline if pictures is not None else []
    figures = [figure(p, by_key[p.key]) if p.key in by_key else None for p in inline]
    body = to_html(scorecard.with_related(d.markdown, related, d.language), figures)
    takes = await site.post_meta()
    meta = {f: d.meta_description for f in wordpress.SEO_DESCRIPTION if f in takes}
    meta |= {f: d.main_keyword for f in wordpress.SEO_KEYWORD if f in takes}
    fields: dict = {
        "status": "draft",
        "title": html.escape(d.title, quote=False),
        "content": f"{body}<!-- {post_marker(k)} -->\n",
        "slug": d.slug,
        "excerpt": html.escape(d.meta_description, quote=False),
        "categories": categories,
        "tags": tags,
        "meta": meta,
    }
    if (cover := by_key.get("cover")) is not None:
        fields["featured_media"] = cover.wp_id
    await say("saving the draft")
    made = await site.create_post(fields)
    missing = [f"category {c}" for c in no_categories] + [f"tag {t}" for t in no_tags]
    notes = []
    if missing:
        notes.append(
            f"not on the site, so not set: {', '.join(missing)} (an Author account can't add"
            " terms: an editor adds them in WordPress and sets them on the draft)"
        )
    if pictures is None:
        notes.append("no pictures: drafted before images were built")
    else:
        if pictures.placeholder:
            notes.append("placeholder pictures: fine on a local site, refused on a real one")
        left_out = [p.key for p in pictures.pictures if p.image is None]
        if left_out:
            notes.append(f"no image for {', '.join(left_out)}: left out")
    if cover is None:
        notes.append("no cover image: the draft has no featured image")
    return _published(
        site,
        made,
        media,
        reused=False,
        categories=[c for c in profile.defaults.categories if c not in no_categories],
        tags=[t for t in profile.defaults.tags if t not in no_tags],
        missing=missing,
        meta_description=d.meta_description,
        notes=notes,
    )


async def _media(
    site: wordpress.Site,
    k: str,
    p: images.Picture,
    data: bytes,
    title: str,
    pictures: images.Pictures,
) -> Media:
    option = p.image
    assert option is not None
    marker = media_marker(k, p.key, option.sha256)
    found = await site.find_media(marker)
    if found is None:
        made = (
            "A placeholder drawn by blogwriter, not a photograph: replace it"
            if pictures.placeholder
            else f"An AI-generated image ({pictures.provider} {pictures.model})"
        )
        found = await site.upload(
            data,
            p.file_name,
            title=p.alt,
            alt=p.alt,
            caption=p.caption,
            description=f"{made}, for the post “{title}”. {marker}",
        )
        return Media(key=p.key, wp_id=found["id"], url=found["source_url"], reused=False)
    return Media(key=p.key, wp_id=found["id"], url=found["source_url"], reused=True)


async def _found(site: wordpress.Site, k: str, post: dict) -> Published:
    media = [
        Media(key=picture, wp_id=m["id"], url=m["source_url"], reused=True)
        for picture, m in await ours(site, k)
    ]
    notes = ["the post was on the site already, made by an earlier run: nothing sent or changed"]
    if post["status"] != "draft":
        notes.append(f"a person has made it {post['status']} since")
    return _published(
        site, post, media, reused=True, categories=[], tags=[], missing=[],
        meta_description=None, notes=notes,
    )  # fmt: skip


def _published(
    site: wordpress.Site,
    post: dict,
    media: list[Media],
    *,
    reused: bool,
    categories: list[str],
    tags: list[str],
    missing: list[str],
    meta_description: str | None,
    notes: list[str],
) -> Published:
    link = post["link"]
    saved = post.get("meta") or {}
    took = any(saved.get(f) for f in wordpress.SEO_DESCRIPTION) and (
        meta_description is None
        or any(saved.get(f) == meta_description for f in wordpress.SEO_DESCRIPTION)
    )
    if not took and not reused:
        notes = [
            *notes,
            "no SEO plugin field took the meta description: it's the excerpt only (add"
            " wordpress/blogwriter-seo.php to the site)",
        ]
    return Published(
        site=site.url,
        wp_id=post["id"],
        status=post["status"],
        link=link,
        preview=f"{link}{'&' if '?' in link else '?'}preview=true",
        edit=f"{site.url}/wp-admin/post.php?post={post['id']}&action=edit",
        reused=reused,
        media=media,
        categories=categories,
        tags=tags,
        missing_terms=missing,
        meta_description=took,
        notes=notes,
    )


# The body


def to_html(markdown: str, figures: Sequence[str | None]) -> str:
    """MARKDOWN as HTML, any HTML in it escaped, each picture place (images.PLACE, in order)
    given its figure, or nothing if it has none."""
    nonce = secrets.token_hex(6)  # a place's stand-in no text can already contain
    n = itertools.count()
    marked = images.PLACE.sub(lambda _: f"\n\nbwpicture{nonce}n{next(n)}\n\n", markdown)

    def place(m: re.Match) -> str:
        i = int(m.group(1))
        return (figures[i] or "") if i < len(figures) else ""

    return re.sub(rf"<p>bwpicture{nonce}n(\d+)</p>\n", place, _MARKDOWN.render(marked))


def figure(p: images.Picture, m: Media) -> str:
    """A picture as the block editor writes one: the class wp-image-<id> lets WordPress add the
    image's other sizes (srcset), so a phone loads a small one."""
    return (
        f'<figure class="wp-block-image size-large"><img src="{html.escape(m.url)}"'
        f' alt="{html.escape(p.alt)}" class="wp-image-{m.wp_id}"/>'
        f'<figcaption class="wp-element-caption">{html.escape(p.caption, quote=False)}'
        "</figcaption></figure>\n"
    )


# What's on the site


async def ours(site: wordpress.Site, k: str) -> list[tuple[str, dict]]:
    """The images on SITE that carry post K's marks, with the picture each is for, in the order
    they were uploaded."""
    mark = re.compile(
        rf"(?<![\w-]){re.escape(post_marker(k))}-([a-z0-9-]+)-[0-9a-f]{{12}}(?![\w-])"
    )
    found = []
    for m in await site.media(post_marker(k)):
        if (hit := mark.search(wordpress.raw(m, "description"))) is not None:
            found.append((hit.group(1), m))
    return sorted(found, key=lambda f: f[1]["id"])


async def left_behind(site: wordpress.Site, k: str, post_id: int, *, delete: bool) -> str:
    """What a failed publishing left on SITE, said for the post's error. DELETE (the post has
    failed for good): the images it uploaded are deleted first, unless the draft got made (it
    uses them)."""
    try:
        post = await site.find_post(post_marker(k))
        media = await ours(site, k)
    except (httpx.HTTPError, wordpress.WordPressError) as e:
        return (
            f"couldn't see what's on the site ({str(e) or type(e).__name__}):"
            f" `blogwriter post wordpress {post_id}` lists it"
        )
    if post is not None:
        return (
            f"the draft is on the site (id {post['id']}): `blogwriter post publish {post_id}"
            " --again` records it"
        )
    if not media:
        return "nothing is left on the site"
    ids = ", ".join(str(m["id"]) for _, m in media)
    if not delete:
        return f"{len(media)} images uploaded (ids {ids}) stay: the next attempt uses them"
    failed = []
    for _, m in media:
        try:
            await site.delete_media(m["id"])
        except (httpx.HTTPError, wordpress.WordPressError) as e:
            failed.append(f"{m['id']} ({str(e) or type(e).__name__})")
    if failed:
        return (
            f"deleted {len(media) - len(failed)} of the {len(media)} images it uploaded; still"
            f" there: {'; '.join(failed)}: `blogwriter post wordpress {post_id} --clean` tries"
            " again"
        )
    return f"deleted the {len(media)} images it had uploaded (ids {ids}): nothing is left"
