"""What a post costs, and the caps that stop it: per post and per month (the spec's limits).

The gateway prices every call it makes but doesn't send the price back, so each call's cost is
worked out here when it's recorded (gateway.py), from the tokens the gateway reports and the
price of the model that answered (prices.yaml, a copy of the gateway's catalog). A reply from
the gateway's cache costs nothing. Images are priced by IMAGE_PRICE_USD when they're made
(images.py).

The caps are checked before every model call a stage makes (jobs.StageContext.chat) and before
images are paid for (images.py), against what is recorded:

- A post's cap: POST_BUDGET_USD (the spec's ₹60), or the post's own (`blogwriter post budget`).
- A month's cap: MONTH_BUDGET_USD over every post's calls and images, in BUDGET_TIMEZONE's
  calendar months. The gateway's monthly budget on the app stays the hard stop for model calls;
  this one counts the images too, which never go through the gateway.
- An unknown cost: a call answered by a model prices.yaml doesn't list stops its post at the
  next call. A cap that can't count can't hold (the gateway won't route to an unpriced model
  for the same reason).

A call in flight isn't counted until it ends, so a post can go past its cap by the calls it had
in flight when it got there: a few cents at most. A failed call has no cost: the gateway
reports no tokens for it."""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict, Field, RootModel

from blogwriter.config import Settings

# The gateway's x-gateway-cache values for a reply served from its cache.
HITS = frozenset({"exact_hit", "semantic_hit"})


class Price(BaseModel):
    """US dollars per million tokens, the unit providers publish prices in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: float = Field(ge=0)
    output: float = Field(ge=0)


class Prices(RootModel[dict[str, Price]]):
    def of(self, model: str | None) -> Price | None:
        """MODEL's price. Ollama's `name:latest` is `name`."""
        if model is None:
            return None
        return self.root.get(model) or self.root.get(model.removesuffix(":latest"))


@lru_cache
def load(path: Path) -> Prices:
    """PATH's prices; none if there's no file (every call's cost is then unknown)."""
    if not path.exists():
        return Prices({})
    return Prices.model_validate(yaml.safe_load(path.read_text()) or {})


def of_call(
    prices: Prices | None,
    model: str | None,
    cache: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
) -> float | None:
    """A call's cost in dollars; None if it can't be known (no price for MODEL, no PRICES)."""
    if cache in HITS:
        return 0.0
    price = prices.of(model) if prices is not None else None
    if price is None:
        return None
    usd = ((input_tokens or 0) * price.input + (output_tokens or 0) * price.output) / 1e6
    return round(usd, 6)


@dataclass(frozen=True, slots=True)
class Spend:
    """What a post has cost so far, what the month has, and their caps."""

    post_id: int
    post_usd: float  # its model calls and images
    unpriced: tuple[str, ...]  # models whose calls for it have no cost
    month_usd: float  # every post's, this month
    post_cap: float
    month_cap: float

    @property
    def left(self) -> float:
        """What the post may still spend under both caps."""
        return max(0.0, min(self.post_cap - self.post_usd, self.month_cap - self.month_usd))

    def over(self) -> str | None:
        """Why the post may spend nothing more; None if it may."""
        p = self.post_id
        if self.unpriced:
            return (
                f"the cost of post {p}'s calls to {', '.join(self.unpriced)} is unknown: add the"
                f" price to prices.yaml, then `blogwriter retry {p}`"
            )
        if self.post_usd >= self.post_cap:
            return (
                f"post {p} has cost ${self.post_usd:.4f}, its cap is ${self.post_cap:.2f}: raise"
                f" it with `blogwriter post budget {p} USD`, then `blogwriter retry {p}`"
            )
        if self.month_usd >= self.month_cap:
            return (
                f"this month's posts have cost ${self.month_usd:.2f}, the cap is"
                f" ${self.month_cap:.2f} (MONTH_BUDGET_USD): `blogwriter retry {p}` next month,"
                " or once the cap is raised"
            )
        return None


async def spent(conn: psycopg.AsyncConnection, post_id: int, settings: Settings) -> Spend:
    """POST_ID's spend, the month's, and their caps."""
    cur = await conn.execute(
        """
        SELECT
            (SELECT coalesce(sum(cost_usd), 0) FROM model_calls WHERE post_id = %(p)s)
              + (SELECT coalesce(sum(cost_usd), 0) FROM images WHERE post_id = %(p)s),
            (SELECT coalesce(array_agg(DISTINCT model ORDER BY model), '{}') FROM model_calls
              WHERE post_id = %(p)s AND cost_usd IS NULL AND error IS NULL),
            (SELECT coalesce(sum(cost_usd), 0) FROM model_calls
              WHERE created_at >= date_trunc('month', now(), %(tz)s))
              + (SELECT coalesce(sum(cost_usd), 0) FROM images
              WHERE made_at >= date_trunc('month', now(), %(tz)s)),
            (SELECT budget_usd FROM posts WHERE post_id = %(p)s)
        """,
        {"p": post_id, "tz": settings.budget_timezone},
    )
    post_usd, unpriced, month_usd, own = await cur.fetchone()  # type: ignore[misc]
    return Spend(
        post_id=post_id,
        post_usd=float(post_usd),
        unpriced=tuple(m or "(no model)" for m in unpriced),
        month_usd=float(month_usd),
        post_cap=float(own) if own is not None else settings.post_budget_usd,
        month_cap=settings.month_budget_usd,
    )


async def set_cap(conn: psycopg.AsyncConnection, post_id: int, usd: float | None) -> None:
    """Gives POST_ID its own cap (None: back to POST_BUDGET_USD)."""
    if usd is not None and not 0 < usd < 1_000_000:
        raise ValueError(f"a cap of ${usd} isn't one")
    cur = await conn.execute(
        "UPDATE posts SET budget_usd = %s, updated_at = now() WHERE post_id = %s",
        (usd, post_id),
    )
    if cur.rowcount == 0:
        raise ValueError(f"no post {post_id}")


def rupees(usd: float, settings: Settings) -> str:
    """USD in rupees, as the spec states its cap: ₹60."""
    inr = usd * settings.inr_per_usd
    return f"₹{inr:.2f}" if inr < 10 else f"₹{inr:.0f}"
