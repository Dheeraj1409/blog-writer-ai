"""A post's trace (the spec: every agent step records its prompt version, model, tokens, cost
and time): each attempt at each stage, the model calls it made, and what the post took in all.

- Machine time: the attempts added up, each from its start to its end (a dead worker's to its
  last sign of life: a lease renewal, a saved step, a recorded call). Not the time the post
  waits for a person, or in a retry's back-off: the spec's speed target is machine time ("under
  10 minutes of machine time, plus about 15 minutes of human review").
- Waiting for a person: the approvals, from when the post got there to the yes (or now, while it
  waits there).
- Cost: the post's model calls and images (costs.py).

Which source supports which sentence is the review page's (app.py) and `post draft --sources`."""

from dataclasses import dataclass, field
from datetime import UTC, datetime

import psycopg

from blogwriter import costs, jobs
from blogwriter.config import Settings


@dataclass(frozen=True, slots=True)
class Call:
    stage: str
    step: str | None
    attempt: int | None
    role: str
    prompt: str
    version: str
    model: str | None  # the one that answered
    cache: str | None
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    ms: int
    error: str | None
    at: datetime


@dataclass
class Attempt:
    stage: str
    n: int
    worker: str
    started_at: datetime
    ended_at: datetime | None  # None: running
    alive_at: datetime
    outcome: str | None  # None: running
    error: str | None
    steps_before: int = 0  # the stage's steps saved before it started: a resumed attempt skips them
    steps_made: int = 0
    calls: list[Call] = field(default_factory=list)

    @property
    def seconds(self) -> float:
        end = self.ended_at or self.alive_at
        return max(0.0, (end - self.started_at).total_seconds())


@dataclass
class Stage:
    stage: str
    attempts: int = 0
    seconds: float = 0.0  # machine time; for an approval, the wait for the person
    calls: int = 0
    failed: int = 0
    cache_hits: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0  # its calls', and the draft's images'
    unpriced: int = 0  # calls that answered with no cost


@dataclass
class Trace:
    post_id: int
    attempts: list[Attempt]
    stages: list[Stage]  # in the order of jobs.STAGES, those the post has entered
    calls: list[Call]
    images: int
    images_usd: float

    @property
    def machine_s(self) -> float:
        return sum(s.seconds for s in self.stages if s.stage not in jobs.GATES)

    @property
    def waited_s(self) -> float:
        """Waiting for a person, at the approvals."""
        return sum(s.seconds for s in self.stages if s.stage in jobs.GATES)

    @property
    def cost_usd(self) -> float:
        return round(sum(s.cost_usd for s in self.stages), 6)

    @property
    def unpriced(self) -> int:
        return sum(s.unpriced for s in self.stages)

    @property
    def crashes(self) -> int:
        """Attempts a worker didn't finish: it died, stalled, or the post was cancelled."""
        return sum(a.outcome == "lost" for a in self.attempts)

    @property
    def unrecorded(self) -> list[str]:
        """Stages that ran before attempts were recorded (Topic 14): their time isn't known."""
        return [
            s.stage for s in self.stages
            if s.stage not in jobs.GATES and not s.attempts and s.calls
        ]  # fmt: skip


async def of(conn: psycopg.AsyncConnection, post_id: int) -> Trace:
    """POST_ID's trace. Calls made before attempts were recorded (Topic 14) belong to no
    attempt, and their stages' time isn't known (Trace.unrecorded)."""
    cur = await conn.execute("SELECT stage, state FROM posts WHERE post_id = %s", (post_id,))
    at, state = await cur.fetchone() or (None, None)
    cur = await conn.execute(
        "SELECT stage, n, worker, started_at, ended_at, alive_at, outcome, error"
        " FROM attempts WHERE post_id = %s ORDER BY started_at",
        (post_id,),
    )
    attempts = [Attempt(*row) for row in await cur.fetchall()]
    cur = await conn.execute(
        "SELECT stage, step, attempt, role, prompt, prompt_version, model, cache, input_tokens,"
        " output_tokens, cost_usd, ms, error, created_at FROM model_calls WHERE post_id = %s"
        " ORDER BY call_id",
        (post_id,),
    )
    calls = [
        Call(*row[:10], float(row[10]) if row[10] is not None else None, *row[11:])
        for row in await cur.fetchall()
    ]
    cur = await conn.execute("SELECT stage, finished_at FROM steps WHERE post_id = %s", (post_id,))
    steps = await cur.fetchall()
    # An attempt's work is what its stage recorded from its start to the next attempt's: one
    # lease at a time. (Not to its end: a dead worker's work after its last renewal is its own.)
    now = datetime.now(UTC)
    for i, a in enumerate(attempts):
        end = attempts[i + 1].started_at if i + 1 < len(attempts) else now
        a.steps_before = sum(st == a.stage and t < a.started_at for st, t in steps)
        a.steps_made = sum(st == a.stage and a.started_at <= t < end for st, t in steps)
        a.calls = [c for c in calls if c.stage == a.stage and a.started_at <= c.at < end]

    cur = await conn.execute(
        "SELECT stage, started_at, finished_at FROM stage_runs WHERE post_id = %s", (post_id,)
    )
    runs = {stage: (started, finished) for stage, started, finished in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT count(*), coalesce(sum(cost_usd), 0) FROM images WHERE post_id = %s", (post_id,)
    )
    n_images, images_usd = await cur.fetchone()  # type: ignore[misc]

    stages: list[Stage] = []
    for name in jobs.STAGES:
        if name not in runs and not any(c.stage == name for c in calls):
            continue
        s = Stage(name)
        if name in jobs.GATES:
            started, finished = runs.get(name, (None, None))
            waiting = at == name and state == "waiting"  # else unfinished: sent back, not waiting
            if started is not None and (finished is not None or waiting):
                s.seconds = ((finished or now) - started).total_seconds()
        mine = [a for a in attempts if a.stage == name]
        s.attempts = len(mine)
        s.seconds += sum(a.seconds for a in mine)
        for c in calls:
            if c.stage != name:
                continue
            s.calls += 1
            s.failed += c.error is not None
            s.cache_hits += c.cache in costs.HITS
            s.tokens_in += c.tokens_in or 0
            s.tokens_out += c.tokens_out or 0
            s.cost_usd += c.cost_usd or 0
            s.unpriced += c.cost_usd is None and c.error is None
        if name == "draft":
            s.cost_usd += float(images_usd)
        s.cost_usd = round(s.cost_usd, 6)
        stages.append(s)
    return Trace(post_id, attempts, stages, calls, n_images, float(images_usd))


@dataclass(frozen=True, slots=True)
class Month:
    start: datetime
    usd: float
    cap: float
    images_usd: float
    by_post: list[tuple[int | None, str | None, float]]  # post (None: no post), topic, cost
    by_role: list[tuple[str, int, float]]  # agent, calls, cost


async def month(conn: psycopg.AsyncConnection, settings: Settings) -> Month:
    """This month's spend (BUDGET_TIMEZONE's), every post's, against MONTH_BUDGET_USD."""
    tz = {"tz": settings.budget_timezone}
    cur = await conn.execute("SELECT date_trunc('month', now(), %(tz)s)", tz)
    (start,) = await cur.fetchone()  # type: ignore[misc]
    cur = await conn.execute(
        """
        SELECT x.post_id, p.topic, sum(x.cost) FROM (
            SELECT post_id, cost_usd AS cost FROM model_calls WHERE created_at >= %(start)s
            UNION ALL
            SELECT post_id, cost_usd FROM images WHERE made_at >= %(start)s) x
        LEFT JOIN posts p USING (post_id)
        GROUP BY x.post_id, p.topic ORDER BY x.post_id NULLS FIRST
        """,
        {"start": start},
    )
    by_post = [(p, t, float(c or 0)) for p, t, c in await cur.fetchall()]
    cur = await conn.execute(
        "SELECT role, count(*), coalesce(sum(cost_usd), 0) FROM model_calls"
        " WHERE created_at >= %s GROUP BY role ORDER BY role",
        (start,),
    )
    by_role = [(r, n, float(c)) for r, n, c in await cur.fetchall()]
    cur = await conn.execute(
        "SELECT coalesce(sum(cost_usd), 0) FROM images WHERE made_at >= %s", (start,)
    )
    (images_usd,) = await cur.fetchone()  # type: ignore[misc]
    return Month(
        start=start,
        usd=round(sum(c for _, _, c in by_post), 6),
        cap=settings.month_budget_usd,
        images_usd=float(images_usd),
        by_post=by_post,
        by_role=by_role,
    )


def took(seconds: float) -> str:
    """12.3 s, 4 min 05 s, 2 h 10 min."""
    if seconds < 60:
        return f"{seconds:.1f} s"
    if seconds < 3600:
        return f"{seconds // 60:.0f} min {seconds % 60:02.0f} s"
    return f"{seconds // 3600:.0f} h {seconds % 3600 // 60:02.0f} min"
