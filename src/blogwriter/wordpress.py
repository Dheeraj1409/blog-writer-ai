"""A brand's WordPress, over the REST API that comes with it (/wp-json/wp/v2), logged in with an
application password (Users > Profile > Application Passwords), sent as HTTP Basic auth.

What blogwriter does there, and no more: reads the login's account, finds terms, finds and
uploads images, finds and creates draft posts, deletes images it uploaded, lists published posts.
It never sets a post live, and never changes a post or an image it didn't make.

An Author account is enough: Authors upload images and save their own posts, and can't install
plugins, change the site or touch other people's posts. An Author can't add categories or tags
either, so blogwriter uses only terms that exist and lists the rest for an editor.

The site's address is the person's, so the client is a plain one: no check for private
addresses as in web.py (a local WordPress is on localhost). It follows no redirects: one would
take the login to another address, so it's an error that names where the site went."""

import html
import re
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx2 as httpx
import psycopg

from blogwriter import brand, jobs
from blogwriter.config import Settings
from blogwriter.crypto import Keys

API = "/wp-json/wp/v2"
# The post meta Yoast SEO and Rank Math read, which wordpress/blogwriter-seo.php lets the REST API
# write. Both are sent: whichever plugin the site runs reads its own.
SEO_DESCRIPTION = ("_yoast_wpseo_metadesc", "rank_math_description")
SEO_KEYWORD = ("_yoast_wpseo_focuskw", "rank_math_focus_keyword")
# Every status a post blogwriter made may have now: a person may have published or scheduled it.
ANY_STATUS = "draft,pending,private,publish,future"


class WordPressError(Exception):
    """WordPress answered with an error that may pass (a 5xx, a rate limit): try again later."""


class Refused(WordPressError, jobs.Permanent):
    """WordPress refused (a wrong login, a missing permission, a bad request, REST switched off):
    asking again gets the same answer."""


Taxonomy = Literal["categories", "tags"]


class Site:
    """One brand's WordPress. `async with` it, or call close()."""

    def __init__(
        self,
        login: brand.Login,
        timeout: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = login.url
        self._client = httpx.AsyncClient(
            base_url=login.url + API,
            auth=(login.user, login.password.get_secret_value()),
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": "blogwriter"},
            transport=transport,
        )

    async def __aenter__(self) -> "Site":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        r = await self._client.request(method, path, **kwargs)
        if r.is_redirect:
            raise Refused(
                f"{self.url} sends the REST API to {r.headers.get('location')}: store the site's"
                " address as it is there (`blogwriter brand wordpress`)"
            )
        if r.status_code >= 400:
            code, message = _said(r)
            # A conflict, a timeout or a rate limit can pass; any other 4xx won't.
            passes = r.status_code >= 500 or r.status_code in (408, 409, 425, 429)
            raise (WordPressError if passes else Refused)(
                f"WordPress answered {r.status_code} {code}: {message}"
            )
        return r.json() if r.content else None

    # The login

    async def me(self) -> dict:
        """The login's account: name, roles, capabilities."""
        return await self._call("GET", "/users/me", params={"context": "edit"})

    async def post_meta(self) -> set[str]:
        """The post meta keys the REST API takes (registered for it), from the posts schema."""
        schema = await self._call("OPTIONS", "/posts")
        meta = schema.get("schema", {}).get("properties", {}).get("meta", {})
        return set(meta.get("properties", {}))

    # Terms

    async def terms(self, taxonomy: Taxonomy, names: list[str]) -> tuple[list[int], list[str]]:
        """The ids of the terms named NAMES (any case) that exist, and the names that don't."""
        ids, missing = [], []
        for name in names:
            query = {"search": name, "per_page": 100, "_fields": "id,name"}
            found = await self._call("GET", f"/{taxonomy}", params=query)
            match = next((t for t in found if _text(t["name"]).casefold() == name.casefold()), None)
            if match is None:
                missing.append(name)
            elif match["id"] not in ids:
                ids.append(match["id"])
        return ids, missing

    # Images

    async def find_media(self, marker: str) -> dict | None:
        """The image whose description carries MARKER, if one does."""
        found = [m for m in await self.media(marker) if _has(raw(m, "description"), marker)]
        return found[0] if found else None

    async def media(self, search: str) -> list[dict]:
        """Images whose title, caption or description has SEARCH (WordPress's search: every word
        somewhere), as an editor sees them."""
        return await self._call(
            "GET",
            "/media",
            params={"search": search, "per_page": 100, "context": "edit"},
        )

    async def upload(
        self, data: bytes, file_name: str, *, title: str, alt: str, caption: str, description: str
    ) -> dict:
        """Adds a JPEG to the media library. WordPress may rename the file if the name is taken
        (-1, -2...): its source_url has the name it got."""
        return await self._call(
            "POST",
            "/media",
            files={"file": (file_name, data, "image/jpeg")},
            data={"title": title, "alt_text": alt, "caption": caption, "description": description},
        )

    async def delete_media(self, media_id: int) -> None:
        # Images have no bin: force is the only way WordPress deletes one.
        await self._call("DELETE", f"/media/{media_id}", params={"force": "true"})

    # Posts

    async def find_post(self, marker: str) -> dict | None:
        """The post whose content carries MARKER (an HTML comment), whatever its status now; not
        one in the bin. Two of them: someone copied it, and which is blogwriter's is a guess, so
        it's an error."""
        found = await self._call(
            "GET",
            "/posts",
            params={"search": marker, "status": ANY_STATUS, "per_page": 100, "context": "edit"},
        )
        found = [p for p in found if f"<!-- {marker} -->" in raw(p, "content")]
        if len(found) > 1:
            ids = ", ".join(str(p["id"]) for p in found)
            raise Refused(f"posts {ids} on {self.url} all carry {marker}: delete the copies")
        return found[0] if found else None

    async def create_post(self, fields: dict) -> dict:
        """A new post, as an editor sees it (meta included)."""
        if fields.get("status") != "draft":
            raise ValueError("blogwriter saves drafts only: a person sets a post live")
        return await self._call("POST", "/posts", params={"context": "edit"}, json=fields)

    async def published(self, search: str, n: int) -> list[dict]:
        """Up to N live posts matching SEARCH, WordPress's most relevant first."""
        query = {"search": search, "status": "publish", "per_page": n, "_fields": "id,title,link"}
        return await self._call("GET", "/posts", params=query)


def connect(login: brand.Login, settings: Settings) -> Site:
    """The brand's site. Tests swap this for a fake WordPress."""
    return Site(login, settings.wordpress_timeout_s)


async def login(conn: psycopg.AsyncConnection, settings: Settings, slug: str) -> brand.Login:
    """The brand's WordPress login, its password decrypted. ValueError if there's none, or no
    SECRET_KEYS to read it with."""
    if settings.secret_keys is None:
        raise ValueError("SECRET_KEYS isn't set: the WordPress login can't be read")
    return await brand.wordpress_login(conn, Keys(settings.secret_keys.get_secret_value()), slug)


def local(url: str) -> bool:
    """A site on this machine: a place to try things, not the brand's blog."""
    return urlsplit(url).hostname in ("localhost", "127.0.0.1")


def text(value: Any) -> str:
    """A rendered field ({"rendered": "Sattu &amp; summer"}) or a string, as plain text."""
    if isinstance(value, dict):
        value = value.get("raw") or value.get("rendered") or ""
    return _text(str(value))


def _text(value: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


def raw(item: dict, field: str) -> str:
    """A field as stored (an editor's view: {"raw": ...}), or "" if it isn't there."""
    value = item.get(field)
    return value.get("raw", "") if isinstance(value, dict) else ""


def _has(text: str, marker: str) -> bool:
    """MARKER in TEXT as itself: blogwriter-x-section-1 isn't in blogwriter-x-section-10."""
    return re.search(rf"(?<![\w-]){re.escape(marker)}(?![\w-])", text) is not None


def _said(r: httpx.Response) -> tuple[str, str]:
    """WordPress's error code and message ({"code": ..., "message": ...}), or the response's."""
    try:
        body = r.json()
        return str(body.get("code", r.reason_phrase)), _text(str(body.get("message", "")))[:300]
    except (ValueError, AttributeError):
        return r.reason_phrase, _text(r.text)[:200]
