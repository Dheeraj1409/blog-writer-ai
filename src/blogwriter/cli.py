"""blogwriter: the project's commands.

blogwriter migrate      create or update the database schema
blogwriter check        check Postgres, the gateway, and the model each agent gets
blogwriter brand setup  check a brand's folder, draft its voice.yaml, save its profile
blogwriter brand show   a brand's profile: voice, measures, claims, defaults, image style
blogwriter brand wordpress  store a brand's WordPress login (the password encrypted), and check
                        it: the account, what it may do, the SEO fields, the brand's terms
blogwriter brand list   list the brands
blogwriter secret-key   make a key for SECRET_KEYS, which encrypts secrets at rest
blogwriter web search   search the web as the research agent does: what it sees, with tiers
blogwriter web read     read a page as the research agent does: the text kept, tier, flags
blogwriter post new     queue a post: a topic, a language, a length
blogwriter post list    the posts and their status
blogwriter post show    one post: its stages, steps and model calls, its cost against its cap,
                        its machine time and its wait for a person
blogwriter post trace   each attempt at each stage: its worker, time, steps, calls, cost, how it
                        ended (--calls: every model call, with its prompt version)
blogwriter post budget  give a post its own cost cap (`default`: back to POST_BUDGET_USD)
blogwriter post export  write posts out as sample posts: the post, its pictures, its scorecard
                        against the spec's targets, and an index (--to DIR, default samples)
blogwriter post brief   a post's research brief: keywords, questions, top articles, facts
blogwriter post outline a post's outline, each fact with its source and quote (--yaml: to edit)
blogwriter post draft   a post's draft: words, citations, gaps, issues, its checks, its rounds of
                        rewrites, and what still fails (--markdown: the post, --sources: each
                        cited sentence with its quotes)
blogwriter post factcheck  each factual sentence's verdict and the lines behind it (--all: the
                        sentences that aren't facts too, --yaml: a file to spot-check by hand)
blogwriter post claims  each risky sentence: the rules it breaks, why, a safer wording
blogwriter post images  a draft's pictures: each one's options, file name, alt text, caption
                        (--save DIR: every option as a file, to look at before picking)
blogwriter post pick    pick an option for a picture, before the final approval
blogwriter post score   a post's scorecard: the SEO checklist, reading level, links, voice match,
                        claim safety, and the fixes, the ones before publishing first
blogwriter post publish  where a post was published: the draft's preview and edit links, its
                        images (--again: publish again; it makes only what's missing)
blogwriter post wordpress  what the brand's WordPress holds for a post, found by its marks
                        (--clean: delete the images a failed publishing left there)
blogwriter approve      approve the outline (--outline FILE: as edited), or the final post (with
                        fixes it lists before publishing: --anyway); the worker then saves it as a
                        draft on the brand's WordPress
blogwriter replan       send the outline back to the planner with a note (--note)
blogwriter serve        the review page: posts, outlines, drafts sentence by sentence with their
                        sources, pictures to pick, edits checked again, approvals (127.0.0.1:8095)
blogwriter costs        this month's spend against its cap: by post and by agent
blogwriter demo         drive one post from its topic to a WordPress draft, a line a stage, the
                        person approving on the review page in between (--out FILE: the lines)
blogwriter retry        queue a failed post again, at the stage it failed
blogwriter cancel       stop a post
blogwriter worker       run the stages that are built (--drain: stop once nothing is runnable,
                        --stages: only these)
blogwriter eval check   check the test sets: the topics, and the labels in the risky drafts
blogwriter eval topics  queue the topics as an eval run's posts (the worker runs them)
blogwriter eval score   score an eval run's posts and save the run in evals/runs/
blogwriter eval claims  run the claim rules (--checker rules) or the claim-checker, rules and
                        model (--checker model), on the risky drafts and save the run
blogwriter eval factcheck  run the fact-checker on its labelled set and save the run
blogwriter eval spotcheck  score a person's labels on `post factcheck --yaml` files
blogwriter eval voice   run the voice-match judge on evals/voice.yaml and save the run
blogwriter eval edits   the human edit effort: each approved post's share of the writer's words
                        the person changed, and the average (the spec's target: under 15%)
blogwriter eval gate    hold the saved runs to evals/gate.yaml (no model, no database)
blogwriter eval list    the eval runs and their posts' states
"""

import argparse
import asyncio
import getpass
import json
import logging
import os
import signal
import sys
import time
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import httpx2 as httpx
import openai
import psycopg
import yaml

from blogwriter import (
    brand,
    claimcheck,
    claims,
    costs,
    crypto,
    db,
    demo,
    evals,
    factcheck,
    gate,
    gateway,
    images,
    jobs,
    outline,
    pipeline,
    publisher,
    report,
    review,
    scorecard,
    search,
    trace,
    voicematch,
    web,
    wordpress,
    worker,
    writer,
)
from blogwriter import brief as briefs
from blogwriter.config import ROLES, Settings, get_settings
from blogwriter.crypto import Keys


def main() -> None:
    parser = argparse.ArgumentParser(prog="blogwriter")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create or update the database schema")
    commands.add_parser("check", help="check Postgres, the gateway and each agent's model")

    brands = commands.add_parser("brand", help="set up, show or list brands")
    actions = brands.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("setup", help="check a brand folder and save its profile")
    setup.add_argument("folder", type=Path, help="e.g. brands/nisargsattva")
    setup.add_argument(
        "--redraft-voice", action="store_true", help="draft voice.yaml again from the samples"
    )
    show_brand = actions.add_parser("show", help="a brand's profile")
    show_brand.add_argument("slug")
    show_brand.add_argument("--version", type=int, help="default: the latest")
    wordpress = actions.add_parser(
        "wordpress",
        help="store the WordPress login (with --url and --user; the application password is read"
        " from WP_APP_PASSWORD or asked for), and check it",
    )
    wordpress.add_argument("slug")
    wordpress.add_argument("--url", help="the site, e.g. https://example.com")
    wordpress.add_argument("--user", help="the WordPress user name (an Author is enough)")
    actions.add_parser("list", help="list the brands")
    key = commands.add_parser("secret-key", help="make a key for SECRET_KEYS")
    key.add_argument("--id", default=f"k{date.today():%Y%m%d}", help="default: k<today>")

    webs = commands.add_parser("web", help="try the research agent's web tools")
    actions = webs.add_subparsers(dest="action", required=True)
    find = actions.add_parser("search", help="what the research agent sees for a query")
    find.add_argument("query")
    find.add_argument("--all", action="store_true", help="every result, in the provider's order")
    read = actions.add_parser("read", help="what the research agent keeps from a page")
    read.add_argument("url")
    read.add_argument("--chars", type=int, default=1200, help="text to print (default 1200)")

    posts = commands.add_parser("post", help="queue, list or show posts")
    actions = posts.add_subparsers(dest="action", required=True)
    new = actions.add_parser("new", help="queue a post")
    new.add_argument("--brand", required=True, help="the brand's slug")
    new.add_argument("--topic", required=True)
    new.add_argument("--lang", choices=["en", "hinglish"], default="en")
    new.add_argument("--words", type=int, default=1500, help="target length (default 1500)")
    new.add_argument("--audience", help="who it's for, if not the brand's usual readers")
    listed = actions.add_parser("list", help="the posts and their status")
    listed.add_argument("--evals", action="store_true", help="eval runs' posts too")
    show = actions.add_parser("show", help="one post's stages, steps and model calls")
    show.add_argument("post_id", type=int)
    traced = actions.add_parser("trace", help="each attempt at each stage, its calls and cost")
    traced.add_argument("post_id", type=int)
    traced.add_argument("--calls", action="store_true", help="every model call")
    exported = actions.add_parser("export", help="write posts out with their scorecards")
    exported.add_argument("post_ids", type=int, nargs="+", metavar="post_id")
    exported.add_argument("--to", type=Path, default=Path("samples"), help="default: samples")
    capped = actions.add_parser("budget", help="give a post its own cost cap")
    capped.add_argument("post_id", type=int)
    capped.add_argument("usd", help="the cap in US dollars, or `default` for POST_BUDGET_USD")
    shown = actions.add_parser("brief", help="a post's research brief, its quotes checked")
    shown.add_argument("post_id", type=int)
    shown.add_argument("--json", action="store_true", help="the brief as JSON")
    planned = actions.add_parser("outline", help="a post's outline, its facts' quotes shown")
    planned.add_argument("post_id", type=int)
    planned.add_argument(
        "--yaml", action="store_true", help="as a YAML file to edit and approve with --outline"
    )

    drafted = actions.add_parser("draft", help="a post's draft, its checks and its sources")
    drafted.add_argument("post_id", type=int)
    view = drafted.add_mutually_exclusive_group()
    view.add_argument("--markdown", action="store_true", help="the post as Markdown, nothing else")
    view.add_argument(
        "--sources", action="store_true", help="each cited sentence with the quotes it cites"
    )
    checked = actions.add_parser(
        "factcheck", help="a draft's fact check: each sentence's verdict and its lines"
    )
    checked.add_argument("post_id", type=int)
    checked_view = checked.add_mutually_exclusive_group()
    checked_view.add_argument("--all", action="store_true", help="sentences that aren't facts too")
    checked_view.add_argument(
        "--yaml", action="store_true", help="as a file to label by hand (`eval spotcheck`)"
    )
    flagged = actions.add_parser("claims", help="a draft's claim check: each risky sentence")
    flagged.add_argument("post_id", type=int)
    pictured = actions.add_parser("images", help="a draft's pictures and their options")
    pictured.add_argument("post_id", type=int)
    pictured.add_argument(
        "--save", type=Path, metavar="DIR", help="write every option to DIR, to look at"
    )
    picking = actions.add_parser("pick", help="pick a picture's option before the final approval")
    picking.add_argument("post_id", type=int)
    picking.add_argument("picture", help="cover, or the section it follows: section-3")
    picking.add_argument("option", type=int)
    scoring = actions.add_parser("score", help="a post's scorecard and its fixes")
    scoring.add_argument("post_id", type=int)
    publishing = actions.add_parser("publish", help="where a post was published: its links")
    publishing.add_argument("post_id", type=int)
    publishing.add_argument(
        "--again", action="store_true", help="publish again: it makes only what's missing"
    )
    on_site = actions.add_parser("wordpress", help="what the brand's WordPress holds for a post")
    on_site.add_argument("post_id", type=int)
    on_site.add_argument(
        "--clean", action="store_true", help="delete the images a failed publishing left there"
    )

    approval = commands.add_parser("approve", help="approve the outline, or final post")
    approval.add_argument("post_id", type=int)
    approval.add_argument(
        "--outline", type=Path, metavar="FILE", help="the outline as edited (`post outline --yaml`)"
    )
    approval.add_argument(
        "--anyway", action="store_true",
        help="approve the final post though its scorecard lists fixes before publishing",
    )  # fmt: skip
    replanning = commands.add_parser("replan", help="send the outline back with a note")
    replanning.add_argument("post_id", type=int)
    replanning.add_argument("--note", required=True, help="what to change, in a sentence or two")
    commands.add_parser("costs", help="this month's spend against its cap")
    demoing = commands.add_parser("demo", help="drive one post from its topic to a WordPress draft")
    demoing.add_argument("--brand", help="the brand's slug, for a new post")
    demoing.add_argument("--topic", help="a new post's topic")
    demoing.add_argument("--lang", choices=["en", "hinglish"], default="en")
    demoing.add_argument("--words", type=int, default=1500)
    demoing.add_argument("--post", type=int, help="follow this post instead of a new one")
    demoing.add_argument("--out", type=Path, help="write the lines to this Markdown file too")
    serving = commands.add_parser("serve", help="the review page")
    serving.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1: this computer")
    serving.add_argument("--port", type=int, help="default 8095")
    for name, text in [
        ("retry", "queue a failed post again, at the stage it failed"),
        ("cancel", "stop a post"),
    ]:
        commands.add_parser(name, help=text).add_argument("post_id", type=int)

    work = commands.add_parser("worker", help="run the stages that are built")
    work.add_argument("--concurrency", type=int, default=1, help="posts at once (default 1)")
    work.add_argument("--drain", action="store_true", help="stop once nothing is runnable")
    work.add_argument(
        "--stages", nargs="+", choices=list(pipeline.RUNNERS), help="only these (default: all)"
    )

    ev = commands.add_parser("eval", help="the test sets, eval runs and the gate")
    actions = ev.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="check evals/topics.yaml and the labels in evals/risky.yaml")
    queue = actions.add_parser("topics", help="queue the topics as eval run NAME's posts")
    queue.add_argument("name", help="the run's name, e.g. research-llama32 (letters, digits, .-_)")
    queue.add_argument("--only", nargs="+", default=[], metavar="ID", help="these topics only")
    queue.add_argument(
        "--from", dest="base", metavar="RUN", help="start at the outline, with RUN's briefs"
    )
    score = actions.add_parser("score", help="score run NAME and save it in evals/runs/")
    score.add_argument("name")
    check_claims = actions.add_parser("claims", help="run a claim-checker on the risky drafts")
    check_claims.add_argument("name", help="the run's name, e.g. claims-rules")
    check_claims.add_argument(
        "--checker", choices=["model", "rules"], default="rules",
        help="rules: the claim rules alone; model: the claim-checker, rules and model",
    )  # fmt: skip
    check_claims.add_argument(
        "--again", action="store_true", help="re-score the saved model run's replies: no calls"
    )
    check_facts = actions.add_parser(
        "factcheck", help="run the fact-checker on evals/factcheck.yaml and save the run"
    )
    check_facts.add_argument("name", help="the run's name, e.g. factcheck-llama32")
    check_facts.add_argument(
        "--again", action="store_true", help="re-score the saved run's replies: no model calls"
    )
    spot = actions.add_parser(
        "spotcheck", help="score a person's labels on `post factcheck --yaml` files"
    )
    spot.add_argument("files", nargs="+", type=Path, metavar="FILE")
    judged = actions.add_parser(
        "voice", help="run the voice-match judge on evals/voice.yaml and save the run"
    )
    judged.add_argument("name", help="the run's name, e.g. voice-llama32")
    judged.add_argument(
        "--again", action="store_true", help="re-score the saved run's replies: no model calls"
    )
    actions.add_parser("gate", help="hold the saved runs to evals/gate.yaml")
    actions.add_parser("list", help="the eval runs")
    actions.add_parser("edits", help="each approved post's edit effort, and the average")

    args = parser.parse_args()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("blogwriter").setLevel(logging.INFO)
    run = {
        "migrate": _migrate,
        "check": _check,
        "brand": _brand,
        "secret-key": _secret_key,
        "web": _web,
        "post": _post,
        "approve": _approve,
        "replan": _replan,
        "serve": _serve,
        "costs": _costs,
        "demo": _demo,
        "retry": _retry,
        "cancel": _cancel,
        "worker": _worker,
        "eval": _eval,
    }[args.command]
    try:
        sys.exit(asyncio.run(run(get_settings(), args)))
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
    except asyncio.CancelledError:  # SIGTERM (the worker)
        sys.exit(143)


async def _migrate(settings: Settings, args: argparse.Namespace) -> int:
    applied = await db.migrate(settings.database_url)
    print("applied " + ", ".join(applied) if applied else "up to date")
    return 0


async def _check(settings: Settings, args: argparse.Namespace) -> int:
    ok = await _check_postgres(settings)
    client = gateway.make_client(settings, max_retries=0)
    answered: dict[str, str | None] = {}  # model asked for -> the model that answered
    for requested in dict.fromkeys(settings.model_for(role) for role in ROLES):
        answered[requested] = await _check_chat(client, requested)
    ok = await _check_search(settings) and ok and all(answered.values())
    for role in ROLES:
        requested = settings.model_for(role)
        print(f"     {role:<9} {requested} -> {answered[requested] or 'failed'}")
    prices = costs.load(settings.prices_file)
    for model in sorted({m for m in answered.values() if m is not None}):
        price = prices.of(model)
        ok = _report(
            f"price {model}",
            price is not None,
            f"${price.input}/M tokens in, ${price.output}/M out" if price is not None
            else f"not in {settings.prices_file}: a post's call to it stops the post",
        ) and ok  # fmt: skip
    post_cap, month_cap = settings.post_budget_usd, settings.month_budget_usd
    print(
        f"     caps      ${post_cap:.2f} a post ({costs.rupees(post_cap, settings)}),"
        f" ${month_cap:.2f} a month ({settings.budget_timezone})"
    )
    if settings.image_provider == "placeholder":
        print(
            "warn images: placeholders, drawn here (set IMAGE_PROVIDER, IMAGE_API_KEY and"
            " IMAGE_PRICE_USD for an image model); only a local WordPress takes them"
        )
    else:
        print(
            f"     images    {settings.image_provider} {settings.image_model} at"
            f" ${settings.image_price_usd} an image, {settings.image_options} options a picture,"
            f" ${settings.image_budget_usd:.2f} a post (not called: images cost money)"
        )
    writer = answered[settings.writer_model]
    graders = [r for r in ("checker", "judge") if answered[settings.model_for(r)] == writer]
    if writer and graders:
        print(
            f"warn the {' and the '.join(graders)} run on the writer's model ({writer}): fine"
            " for wiring, but they'd be grading their own model's work"
        )
    return 0 if ok else 1


async def _check_postgres(settings: Settings) -> bool:
    try:
        async with await db.connect(settings.database_url) as conn:
            todo = await db.pending(conn)
    except psycopg.OperationalError as e:
        return _report("postgres", False, str(e).strip())
    if todo:
        return _report("postgres", False, f"{len(todo)} migrations pending: `blogwriter migrate`")
    return _report("postgres", True, "schema up to date")


async def _check_chat(client: openai.AsyncOpenAI, model: str) -> str | None:
    """The model that answered for MODEL (a tier resolves to one), or None if the call failed."""
    call = gateway.Call(role="check", prompt="check", version="1", user_id="check")
    start = time.perf_counter()
    try:
        reply = await gateway.chat(
            None,
            client,
            [{"role": "user", "content": "Reply with the single word: ok"}],
            call,
            model=model,
            cache="off",
            max_tokens=5,
        )
    except openai.OpenAIError as e:
        _report(f"chat {model}", False, str(e))
        return None
    text = (reply.choices[0].message.content or "").strip()
    seconds = time.perf_counter() - start
    _report(f"chat {model}", True, f"-> {reply.model}, {seconds:.2f} s: {text!r}")
    return reply.model


async def _check_search(settings: Settings) -> bool:
    name = f"search {settings.search_provider}"
    start = time.perf_counter()
    try:
        async with search.make_client() as client:
            hits = await search.search(client, settings, "sattu nutrition")
    except (httpx.HTTPError, search.SearchFailed, ValueError) as e:
        return _report(name, False, str(e) or type(e).__name__)
    seconds = time.perf_counter() - start
    return _report(name, bool(hits), f"{len(hits)} results in {seconds:.1f} s")


def _report(name: str, ok: bool, detail: str) -> bool:
    print(f"{'ok' if ok else 'FAIL':<4} {name}: {detail}")
    return ok


async def _brand(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        match args.action:
            case "setup":
                client = gateway.make_client(settings)
                done = await brand.setup(
                    conn, client, settings, args.folder, redraft_voice=args.redraft_voice
                )
                _print_setup(done, args.folder)
            case "show":
                version, profile = await brand.get(conn, args.slug, args.version)
                _print_profile(version, profile)
            case "wordpress":
                if args.url or args.user:
                    if not (args.url and args.user):
                        raise ValueError("a login takes both --url and --user")
                    if settings.secret_keys is None:
                        raise ValueError("set SECRET_KEYS in .env first (`blogwriter secret-key`)")
                    keys = Keys(settings.secret_keys.get_secret_value())
                    password = os.environ.get("WP_APP_PASSWORD") or getpass.getpass(
                        "application password: "
                    )
                    await brand.set_wordpress(conn, keys, args.slug, args.url, args.user, password)
                    print(
                        f"stored {args.slug}'s WordPress login, encrypted with key {keys.current}"
                    )
                return await _check_wordpress(conn, settings, args.slug)
            case _:
                for slug, name, version, posts, wp in await brand.list_all(conn):
                    profile = f"profile v{version}" if version else "no profile"
                    login = "WordPress login stored" if wp else "no WordPress login"
                    print(f"{slug:<20} {name:<24} {profile:<12} {posts:>4} posts  {login}")
    return 0


async def _check_wordpress(conn: psycopg.AsyncConnection, settings: Settings, slug: str) -> int:
    login = await wordpress.login(conn, settings, slug)
    _, profile = await brand.get(conn, slug)
    async with wordpress.connect(login, settings) as site:
        try:
            me = await site.me()
            takes = await site.post_meta()
            _, no_categories = await site.terms("categories", profile.defaults.categories)
            _, no_tags = await site.terms("tags", profile.defaults.tags)
        except (httpx.HTTPError, wordpress.WordPressError) as e:
            return int(not _report("wordpress", False, f"{login.url} as {login.user}: {e}"))
    roles, can = me.get("roles", []), me.get("capabilities", {})
    lacking = [c for c in ("upload_files", "edit_posts") if not can.get(c)]
    ok = _report(
        "wordpress",
        not lacking,
        f"{login.url} as {me.get('name')} ({', '.join(roles) or 'no role'})"
        + (f": may not {', '.join(lacking)}" if lacking else ": may upload images and save drafts"),
    )
    if can.get("manage_options"):
        print("warn the login is an administrator's: an Author account is enough, and can't change"
              " the site")  # fmt: skip
    fields = [f for f in wordpress.SEO_DESCRIPTION if f in takes]
    if fields:
        print(f"ok   SEO fields: the meta description goes in {', '.join(fields)}")
    else:
        print("warn SEO fields: none the REST API takes; the meta description goes in the excerpt"
              " only (add wordpress/blogwriter-seo.php to the site)")  # fmt: skip
    missing = [f"category {c}" for c in no_categories] + [f"tag {t}" for t in no_tags]
    if missing:
        print(f"warn not on the site, so posts won't get them: {', '.join(missing)}")
    if settings.image_provider == "placeholder" and not wordpress.local(login.url):
        print("warn the pictures are placeholders (IMAGE_PROVIDER): this site refuses them")
    return 0 if ok else 1


def _print_setup(done: brand.Setup, folder: Path) -> None:
    state = "saved" if done.added else "unchanged"
    print(f"{done.slug}: profile version {done.version} {state}")
    if done.drafted:
        print(f"     drafted {folder / 'voice.yaml'}: read it, correct it, set reviewed: true")
    if done.dropped:
        print(f"     dropped from the draft, not in the samples: {', '.join(done.dropped)}")
    for warning in done.warnings:
        print(f"warn {warning}")


def _print_profile(version: int, p: brand.Profile) -> None:
    v, s = p.voice, p.style
    print(
        f"{p.name} ({p.slug}), profile version {version}{' (placeholder)' if p.placeholder else ''}"
    )
    print(f"site:      {p.site}")
    print(f"audience:  {p.audience}")
    for product in p.products:
        print(f"product:   {product.name} ({product.id})")
    print(f"\nvoice:     {v.summary}")
    print(f"tone:      {', '.join(v.tone)}")
    print(f"reader:    {v.reader}")
    print(f"drafted by {v.drafted_by}, {'reviewed' if v.reviewed else 'not reviewed'}")
    grade = "n/a" if s.reading_grade is None else f"{s.reading_grade:.1f}"
    print(
        f"measured:  reading grade {grade}, {s.sentence_words} words a sentence,"
        f" {s.paragraph_sentences} sentences a paragraph, 'you' {s.you_per_100_words} per 100"
        f" words, {s.exclamations_per_100_sentences}% of sentences end in !"
    )
    placeholders = sum(x.placeholder for x in p.samples)
    print(f"samples:   {len(p.samples)} ({placeholders} placeholders), {s.words} words")
    print(f"\nuse:       {', '.join(p.words.use) or '-'}")
    print(f"avoid:     {', '.join(p.words.avoid)}")
    print("\nclaims:")
    for c in p.claims:
        notes = f"  ({'; '.join(c.notes)})" if c.notes else ""
        print(f"  {c.status:<8} {c.id}: {c.text!r} [{c.kind}]{notes}")
    d, i = p.defaults, p.images
    print(f"\ncategories: {', '.join(d.categories)}; tags: {', '.join(d.tags) or '-'}")
    print(f"call to action: {d.cta.text} -> {d.cta.url}")
    print(f"images:    {', '.join(i.colours)}; {i.mood}; people: {i.people}")
    print(f"           always: {'; '.join(i.rules)}")


async def _secret_key(settings: Settings, args: argparse.Namespace) -> int:
    print(f"SECRET_KEYS={crypto.new_key(args.id)}")
    print("# put it in .env; to rotate, put a new key first and keep the old one after a comma")
    return 0


async def _web(settings: Settings, args: argparse.Namespace) -> int:
    if args.action == "search":
        async with search.make_client() as client:
            hits = await search.search(client, settings, args.query)
        shown = hits if args.all else search.ranked(hits, settings.search_results)
        for h in shown:
            tier = "-" if h.tier is None else h.tier
            print(f"{h.rank:>3}  tier {tier}  {h.source:<10} {h.url}")
            print(f"     {h.title[:90]}")
        if not args.all:
            print(
                f"\n{len(shown)} of {len(hits)} results: sources only, by tier (--all: every one)"
            )
        return 0
    async with web.Reader(settings) as reader:
        page = await reader.read(args.url)
    print(f"{page.status}: {page.reason}" if page.reason else page.status)
    print(f"url:       {page.final_url or page.url}")
    print(f"source:    {page.source}, tier {'-' if page.tier is None else page.tier}")
    if page.status == "read":
        pdf = f", {len(page.page_starts)} pages" if page.page_starts else ""
        print(f"format:    {page.format}{pdf}, {page.bytes:,} bytes, {page.words:,} words")
        print(f"title:     {page.title}")
        print(f"site:      {page.site}; published {page.published or 'unknown'}")
    print(f"took:      {page.ms / 1000:.1f} s")
    for flag in page.flags:
        print(f"flag       {flag}")
    if page.text:
        print(f"\n{page.text[: args.chars]}")
    return 0 if page.status == "read" else 1


async def _post(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        if args.action == "new":
            post_id = await jobs.create(
                conn,
                brand=args.brand,
                topic=args.topic,
                language=args.lang,
                target_words=args.words,
                audience=args.audience,
            )
            print(f"queued post {post_id}")
        elif args.action == "list":
            for post in await jobs.list_all(conn, evals=args.evals):
                print(
                    f"{post.post_id:>4}  {post.brand:<14} {post.language:<8}"
                    f" {jobs.status(post)[:40]:<40} {post.state:<9} {post.topic[:50]}"
                )
        elif args.action == "brief":
            return await _brief(conn, args.post_id, as_json=args.json)
        elif args.action == "outline":
            return await _outline(conn, args.post_id, as_yaml=args.yaml)
        elif args.action == "draft":
            return await _draft(conn, args.post_id, args.markdown, args.sources)
        elif args.action == "factcheck":
            return await _factcheck(conn, args.post_id, every=args.all, as_yaml=args.yaml)
        elif args.action == "claims":
            return await _claims(conn, args.post_id)
        elif args.action == "images":
            return await _images(conn, args.post_id, args.save)
        elif args.action == "pick":
            return await _pick(conn, args.post_id, args.picture, args.option)
        elif args.action == "score":
            return await _score(conn, args.post_id)
        elif args.action == "publish":
            return await _publish(conn, args.post_id, again=args.again)
        elif args.action == "wordpress":
            return await _on_site(conn, settings, args.post_id, clean=args.clean)
        elif args.action == "export":
            made = [await report.export(conn, settings, n, args.to) for n in args.post_ids]
            (args.to / "README.md").write_text(report.index(made, settings))
            for m in made:
                print(f"post {m.post_id}: {args.to / m.folder}/ (post.md, scorecard.md)")
            print(f"index: {args.to / 'README.md'}")
        elif args.action == "trace":
            return await _trace(conn, settings, args.post_id, every=args.calls)
        elif args.action == "budget":
            usd = None if args.usd == "default" else _dollars(args.usd)
            await costs.set_cap(conn, args.post_id, usd)
            spend = await costs.spent(conn, args.post_id, settings)
            print(
                f"post {args.post_id}: cap ${spend.post_cap:.2f}"
                f" ({costs.rupees(spend.post_cap, settings)}), spent ${spend.post_usd:.4f}"
            )
        else:
            await _show(conn, settings, args.post_id)
    return 0


def _dollars(text: str) -> float:
    try:
        return float(text.removeprefix("$"))
    except ValueError:
        raise ValueError(f"{text!r} isn't an amount in dollars") from None


async def _brief(conn: psycopg.AsyncConnection, post_id: int, *, as_json: bool) -> int:
    cur = await conn.execute(
        "SELECT output FROM stage_runs WHERE post_id = %s AND stage = 'research'"
        " AND finished_at IS NOT NULL",
        (post_id,),
    )
    if (row := await cur.fetchone()) is None:
        raise ValueError(f"post {post_id} has no brief yet: its research hasn't finished")
    made = briefs.Brief.model_validate(row[0])
    problems = await briefs.check(conn, made)
    if as_json:
        print(made.model_dump_json(indent=2))
    else:
        _print_brief(post_id, made)
    if problems:
        for problem in problems:
            print(f"FAIL {problem}", file=sys.stderr)
        return 1
    ok = f"ok   all {len(made.facts)} quotes are the saved pages' own text"
    if as_json:
        print(ok, file=sys.stderr)  # stdout holds the JSON only, so it can be piped
    else:
        print(f"\n{ok}")
    return 0


def _print_brief(post_id: int, b: briefs.Brief) -> None:
    def tier(t: int | None) -> str:
        return "-" if t is None else str(t)

    u = b.usage
    print(f"brief for post {post_id}: {b.topic} ({b.language}, {b.target_words} words)")
    print(f"readers:      {b.audience}")
    print(f"main keyword: {b.main_keyword}   subject: {', '.join(b.subject)}")
    print("keywords:     " + ", ".join(
        k.text + ("" if k.origin == "autocomplete" else " (model)") for k in b.keywords
    ))  # fmt: skip
    print(
        f"research:     {u.searches} searches; {u.pages_read} pages read, {u.pages_failed}"
        f" failed, {u.pages_skipped} skipped"
    )
    print("\nquestions readers ask")
    for q in b.questions:
        answer = ", ".join(q.facts) if q.facts else "no source answers it"
        origin = "" if q.origin == "autocomplete" else " (model)"
        risky = " [disease: no claims]" if q.risky else ""
        print(f"  {q.id:<4} {q.text}{origin}{risky}  -> {answer}")
    print("\ntop articles for the main keyword")
    for c in b.competitors:
        state = "" if c.status == "read" else f"  [{c.status}: {c.reason}]"
        print(f"  {c.rank:>2}. tier {tier(c.tier)}  {c.url}{state}")
        if c.covers:
            print(f"      covers: {'; '.join(c.covers)}")
    left = [q for q in b.gaps.questions] + b.gaps.other
    print(f"  they leave out: {'; '.join(left) or '-'}")
    print("\nsources and facts")
    by_source: dict[str, list[briefs.Fact]] = {}
    for f in b.facts:
        by_source.setdefault(f.source, []).append(f)
    for s in b.sources:
        when = f", {s.published}" if s.published else ""
        print(f"  {s.id:<4} tier {s.tier} {s.source:<10} {s.site or s.url}{when}")
        print(f"       {(s.title or s.url)[:90]}")
        for f in by_source.get(s.id, []):
            answers = f" [{f.question}]" if f.question else ""
            print(f"       {f.id:<4}{answers} {f.point}")
            print(f'            "{f.quote[:160]}{"..." if len(f.quote) > 160 else ""}"')
            print(f"            {f.link}")
    print(f"\nangle: {b.angle or '-'}")
    for note in b.notes:
        print(f"note  {note}")


async def _outline(conn: psycopg.AsyncConnection, post_id: int, *, as_yaml: bool) -> int:
    made, state = await outline.current(conn, post_id)
    research = briefs.Brief.model_validate(await outline.output(conn, post_id, "research"))
    if as_yaml:
        print(outline.to_yaml(made, post_id, research), end="")
    else:
        _print_outline(post_id, made, state, research)
    return 0


def _print_outline(post_id: int, o: outline.Outline, state: str, b: briefs.Brief) -> None:
    facts = {f.id: f for f in b.facts}
    tiers = {s.id: s.tier for s in b.sources}

    def cite(ids: list[str], indent: str) -> None:
        for fact_id in ids:
            f = facts.get(fact_id)
            if f is None:
                print(f"{indent}{fact_id}  (not in the brief)")
                continue
            print(f"{indent}{f.id:<4} [{f.source}, tier {tiers.get(f.source, '-')}] {f.point}")
            print(f'{indent}     "{f.quote[:150]}{"..." if len(f.quote) > 150 else ""}"')

    made_by = {"model": "", "fallback": ", built by code (the model's reply was unusable)"}
    print(f"outline for post {post_id}: {b.topic} ({b.language}, {b.target_words} words)")
    print(f"state:        {state}{made_by.get(o.made_by, '')}")
    print(f"main keyword: {b.main_keyword}")
    print(f"title:        {o.title} ({len(o.title)} characters)")
    for alt in o.alternatives:
        print(f"         or   {alt}")
    print(f"meta:         {o.meta_description} ({len(o.meta_description)} characters)")
    print(f"slug:         {o.slug}")
    print(f"cover:        {o.cover}")
    print(f"\nintro ({o.intro.words} words): {o.intro.about or '-'}")
    cite(o.intro.facts, "    ")
    for s in o.sections:
        marks = "##" if s.level == 2 else "###"
        print(f"\n{marks} {s.heading} ({s.words} words)")
        if s.about:
            print(f"    {s.about}")
        cite(s.facts, "    ")
        if s.picture:
            print(f"    [picture: {s.picture}]")
    faq_words = sum(f.words for f in o.faq)
    print(f"\nFAQ ({len(o.faq)} questions, {faq_words} words)")
    for item in o.faq:
        print(f"  {item.question or 'own':<4} {item.text}")
        cite(item.facts, "       ")
    print(f"\nclosing ({o.closing.words} words): {o.closing.about or '-'}")
    print(f"call to action: {o.cta.text} -> {o.cta.url}")
    for repair in o.repairs:
        print(f"fixed {repair}")
    for note in o.notes:
        print(f"note  {note}")
    if state == "waiting for approval":
        print(
            f"\napprove it: blogwriter approve {post_id}; or edit it: blogwriter post outline"
            f" {post_id} --yaml > outline.yaml, then blogwriter approve {post_id} --outline"
            " outline.yaml"
        )


async def _draft(
    conn: psycopg.AsyncConnection, post_id: int, as_markdown: bool, with_sources: bool
) -> int:
    checked = await pipeline.drafted(conn, post_id)
    made = checked.draft
    if as_markdown:
        shown = made.markdown
        if checked.pictures is not None:
            shown = images.place(shown, await images.picked(conn, post_id, checked.pictures))
        print(shown, end="")
        return 0
    research = briefs.Brief.model_validate(await outline.output(conn, post_id, "research"))
    if with_sources:
        _print_sources(made, research)
    else:
        _print_draft(post_id, checked)
    return 0


def _print_draft(post_id: int, checked: pipeline.Checked) -> None:
    d, fc, cc = checked.draft, checked.fact_check, checked.claim_check
    low = round(d.target * (1 - writer.LENGTH_TOLERANCE))
    high = round(d.target * (1 + writer.LENGTH_TOLERANCE))
    print(f"draft of post {post_id}: {d.title} ({d.language})")
    print(f"words:   {d.words} of {d.target} ({low}-{high})")
    print(f"sources: {len(d.sources)} cited; gaps: {len(d.gaps)}; issues: {len(d.issues)}")
    print(f"\n{'part':<12} {'words':>11}  cited")
    for p in d.parts:
        again = " (asked again)" if p.asked_again else ""
        cited = ", ".join(p.cited) or "-"
        planned = f" of {', '.join(p.planned)}" if p.planned else ""
        print(f"{p.key:<12} {p.words:>5}/{p.target:<5}  {cited}{planned}{again}")
    if d.issues:
        print()
    for i in d.issues:
        print(f"issue {i.kind:<7} {i.part:<11} {i.detail}")
        if i.sentence:
            print(f"      {'':<7} {'':<11} {i.sentence[:110]!r}")
    for p in d.parts:
        for repair in p.repairs:
            print(f"fixed {p.key}: {repair}")
    for note in d.notes:
        print(f"note  {note}")
    print(f"\nfact check: {report.fact_line(fc)}")
    for note in fc.notes:
        print(f"note  {note}")
    print(f"claim check: {report.claim_line(cc)}")
    for note in cc.notes:
        print(f"note  {note}")
    print(f"pictures: {report.pictures_line(checked.pictures)}")
    print()
    for r in checked.rounds:
        did = ""
        if r.round:
            did = f"; rewrote {', '.join(r.rewritten) or 'none'}" + (
                f"; kept the earlier text of {', '.join(r.kept)} (its rewrite failed more)"
                if r.kept else ""
            )  # fmt: skip
        name = "first draft" if not r.round else f"round {r.round}"
        print(f"{name:<12} {r.failing} failing facts, {r.risky} risky sentences{did}")
    left = checked.problems
    if not left:
        print("\nnothing fails the checkers")
    else:
        print(f"\n{len(left)} sentences still fail the checkers, for the person to fix:")
    for p in left:
        what = [factcheck.LABELS[p.fact]] if p.fact else []
        what += [f"risky: {', '.join(p.rules)}"] if p.rules else []
        print(f"  {p.part:<11} {p.n:>2}. [{'; '.join(what)}] {p.sentence[:100]}")
        if p.missing:
            print(f"  {'':<15} missing: {p.missing}")
        if p.rewrite:
            print(f"  {'':<15} safer: {p.rewrite}")
    print(
        f"\nthe post: blogwriter post draft {post_id} --markdown; each cited sentence with its"
        f" quotes: blogwriter post draft {post_id} --sources; each sentence's verdict:"
        f" blogwriter post factcheck {post_id}; each risky sentence: blogwriter post claims"
        f" {post_id}; the pictures, to pick from: blogwriter post images {post_id}"
    )


async def _score(conn: psycopg.AsyncConnection, post_id: int) -> int:
    card = await pipeline.scored(conn, post_id)
    print(f"scorecard of post {post_id}: {card.title} ({card.language})")
    passed = sum(c.passed for c in card.checks)
    print(
        f"\nSEO checklist: {passed} of {len(card.checks)} ({card.seo:.0%}; the spec's target 90%)"
    )
    for c in card.checks:
        print(f"  {'pass' if c.passed else 'FAIL'}  {scorecard.SEO_CHECKS[c.name]}: {c.found}")
    grade = f"grade {card.reading_grade:g}, " if card.reading_grade is not None else ""
    print(f"\nreading: {grade}{card.sentence_words:g} words a sentence")
    print(f"links:   {card.links.internal} internal, {card.links.external} external to"
          f" {', '.join(card.links.sites) or 'no other site'}")  # fmt: skip
    v = card.voice
    by = ", ".join(v.models) + ("" if v.independent else " (not independent of the writer)")
    print(f"\nvoice match: {v.score if v.score is not None else 'unscored'} of 5 (the spec's"
          f" target: 4 or more on average), by {by}, against {', '.join(v.samples)};"
          f" read {v.excerpt_words} of {v.draft_words} words")  # fmt: skip
    print(
        f"  style:  {v.style.sentence_words:g} words a sentence (the brand"
        f" {v.brand_style.sentence_words:g}), {v.style.paragraph_sentences:g} sentences a"
        f" paragraph ({v.brand_style.paragraph_sentences:g}), 'you' {v.style.you_per_100_words:g}"
        f" per 100 words ({v.brand_style.you_per_100_words:g}),"
        f" {v.style.exclamations_per_100_sentences:g}% exclamations"
        f" ({v.brand_style.exclamations_per_100_sentences:g}%)"
    )
    if v.post_voice or v.samples_voice:
        print(f"  voices: the post {v.post_voice or '-'}; the samples {v.samples_voice or '-'}")
    for q in v.like:
        print(f"  like:   {q.quote[:90]!r} ({q.why})")
    for q in v.unlike:
        print(f"  unlike: {q.quote[:90]!r} ({q.why})")
    for note in v.notes:
        print(f"  note    {note}")
    cs = card.claim_safety
    print(f"\nclaim safety: {'pass' if cs.passed else 'FAIL'}: {cs.risky} risky sentences,"
          f" {cs.unchecked} the claim-checker gave no verdict, {len(cs.elsewhere)} outside the"
          " body")  # fmt: skip
    support = f"{card.support:.0%}" if card.support is not None else "-"
    print(f"facts:        {support} of factual sentences supported (the spec's target 95%),"
          f" {card.failing_facts} failing; {card.gaps} gaps")  # fmt: skip
    must = card.must
    print(
        f"\nfixes: {len(must)} before publishing, {len(card.fixes) - len(must)} to make it better"
    )
    for f in card.fixes:
        print(f"  {'MUST' if f.must else 'should'} {f.where}: {f.what}")
        if f.sentence:
            print(f"       {f.sentence[:110]!r}")
    return 0


async def _publish(conn: psycopg.AsyncConnection, post_id: int, *, again: bool) -> int:
    if again:
        await jobs.again(conn, post_id)
        print(f"post {post_id}: queued to publish again (the worker runs it)")
        return 0
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    if post.stage != "publish" or post.state != "done":
        print(f"post {post_id}: {jobs.status(post)}" + (f": {post.error}" if post.error else ""))
        return 1
    p = await pipeline.published(conn, post_id)
    how = "found there from an earlier run" if p.reused else "saved"
    print(f"post {post_id}: {how} on {p.site} as post {p.wp_id}, {p.status}")
    print(f"  preview: {p.preview}")
    print(f"  edit:    {p.edit}")
    for m in p.media:
        print(
            f"  image    {m.key:<11} {m.wp_id:>5} {'found' if m.reused else 'uploaded':<8} {m.url}"
        )
    if p.categories or p.tags:
        print(f"  terms:   {', '.join(p.categories) or 'no category'};"
              f" tags {', '.join(p.tags) or 'none'}")  # fmt: skip
    if not p.reused:
        where = "the SEO fields and the excerpt" if p.meta_description else "the excerpt only"
        print(f"  meta description: in {where}")
    for note in p.notes:
        print(f"  note     {note}")
    return 0


async def _on_site(
    conn: psycopg.AsyncConnection, settings: Settings, post_id: int, *, clean: bool
) -> int:
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    login = await wordpress.login(conn, settings, post.brand)
    k = publisher.key(post)
    async with wordpress.connect(login, settings) as site:
        found = await site.find_post(publisher.post_marker(k))
        media = await publisher.ours(site, k)
        print(f"post {post_id} on {site.url} (marks {publisher.post_marker(k)}...):")
        if found is not None:
            print(f"  post     {found['id']:>5} {found['status']:<8} {found['link']}")
        for picture, m in media:
            print(f"  image    {m['id']:>5} {picture:<11} {m['source_url']}")
        if found is None and not media:
            print("  nothing")
            return 0
        if not clean:
            return 0
        if found is not None:
            print("the draft is there and uses the images: delete it in WordPress first",
                  file=sys.stderr)  # fmt: skip
            return 1
        for _, m in media:
            await site.delete_media(m["id"])
        print(f"deleted {len(media)} images")
    return 0


async def _images(conn: psycopg.AsyncConnection, post_id: int, save: Path | None) -> int:
    made = (await pipeline.drafted(conn, post_id)).pictures
    if made is None:
        print(f"post {post_id} has no pictures: drafted before images were built")
        return 1
    made = await images.picked(conn, post_id, made)
    budget = f" of ${made.budget_usd:.2f}" if made.budget_usd is not None else ""
    print(
        f"pictures of post {post_id}: by {made.provider} {made.model}, ${made.cost_usd:.3f}"
        f"{budget}; alt text and captions by {made.words_by}"
    )
    for p in made.pictures:
        w, h = p.size
        print(f"\n{p.key:<10} {p.file_name} ({w}x{h})")
        if p.heading:
            print(f"{'':<10} after:   {p.heading}")
        print(f"{'':<10} shows:   {p.idea}")
        print(f"{'':<10} alt:     {p.alt}")
        print(f"{'':<10} caption: {p.caption}")
        shown = " ".join(f"{o.n}{'*' if o.n == p.chosen else ''}" for o in p.options) or "none"
        by = f" (* picked by {p.picked_by})" if p.chosen else ""
        print(f"{'':<10} options: {shown}{by}")
        if p.error:
            print(f"{'':<10} error:   {p.error}")
        for repair in p.repairs:
            print(f"{'':<10} fixed:   {repair}")
        if save is not None:
            await asyncio.to_thread(save.mkdir, parents=True, exist_ok=True)
            stem = p.file_name.removesuffix(".jpg")
            for o in p.options:
                data = await images.image(conn, o.image_id)
                await asyncio.to_thread((save / f"{stem}-option-{o.n}.jpg").write_bytes, data)
    print()
    for note in made.notes:
        print(f"note  {note}")
    if save is not None:
        print(f"\nsaved every option in {save}")
    print(f"\npick one: blogwriter post pick {post_id} PICTURE OPTION")
    return 0


async def _pick(conn: psycopg.AsyncConnection, post_id: int, key: str, n: int) -> int:
    made = (await pipeline.drafted(conn, post_id)).pictures
    if made is None:
        print(f"post {post_id} has no pictures: drafted before images were built")
        return 1
    try:
        picture = await images.pick(conn, post_id, made, key, n)
    except ValueError as e:
        print(f"error: {e}")
        return 1
    print(f"{picture.key}: option {n}, {picture.file_name}")
    return 0


async def _claims(conn: psycopg.AsyncConnection, post_id: int) -> int:
    cc = (await pipeline.drafted(conn, post_id)).claim_check
    part = None
    for f in cc.risky:
        if f.part != part:
            part = f.part
            print(f"\n{part}")
        print(f"{f.n:>3}. [{', '.join(f.rules)}] {f.sentence}")
        for reason in f.reasons:
            print(f"       {reason}")
        if f.rewrite:
            print(f"       safer: {f.rewrite}")
        for note in f.notes:
            print(f"       code: {note}")
    print(f"\n{report.claim_line(cc)}")
    for note in cc.notes:
        print(f"note  {note}")
    return 0


async def _factcheck(
    conn: psycopg.AsyncConnection, post_id: int, *, every: bool, as_yaml: bool
) -> int:
    fc = (await pipeline.drafted(conn, post_id)).fact_check
    research = briefs.Brief.model_validate(await outline.output(conn, post_id, "research"))
    if as_yaml:
        print(
            f"# Post {post_id}'s fact check, to label by hand: for each sentence, read its"
            " part's lines (open the links), then set\n# human: supported, partly,"
            " unsupported or not_a_fact. Score it: blogwriter eval spotcheck FILE"
        )
        print(yaml.safe_dump(factcheck.spotcheck(post_id, fc, research), allow_unicode=True,
                             sort_keys=False, width=100), end="")  # fmt: skip
        return 0
    facts = {f.id: f for f in research.facts}
    sources = {s.id: s for s in research.sources}
    marks = {"supported": "ok  ", "partly": "PART", "unsupported": "NO  ", "unchecked": "??  ",
             "not_a_fact": "-   ", "gap": "GAP "}  # fmt: skip
    part = None
    for c in fc.checks:
        if not every and not c.fact:
            continue
        if c.part != part:
            part = c.part
            print(f"\n{part} (lines: {', '.join(fc.lines.get(part, [])) or 'none'})")
        print(f"{marks[c.verdict]} {c.n:>2}. {c.sentence}")
        flags = [f"cites {', '.join(c.cited)}"] if c.cited else []
        flags += ["miscited"] if c.miscited else ["uncited"] if c.uncited else []
        if flags:
            print(f"         {'; '.join(flags)}")
        for fact_id in c.evidence:
            f = facts.get(fact_id)
            s = sources.get(f.source) if f else None
            where = f"{writer.host(s.url)}, tier {s.tier}" if s else "?"
            quote = f.quote[:160] if f else ""
            print(f'         {fact_id} [{where}] "{quote}"')
        if c.missing:
            print(f"         missing: {c.missing}")
        for note in c.notes:
            print(f"         code: {note}")
    print(f"\n{report.fact_line(fc)}")
    for note in fc.notes:
        print(f"note  {note}")
    return 0


def _print_sources(d: writer.Draft, b: briefs.Brief) -> None:
    """Which source supports which sentence: the spec's tracing requirement, for the person."""
    facts = {f.id: f for f in b.facts}
    sources = {s.id: s for s in b.sources}
    for p in d.parts:
        cited = [(s, ids) for s, ids, _ in writer.sentences(p.text) if ids]
        if not cited:
            continue
        print(f"{p.key}{f': {p.heading}' if p.heading else ''}")
        for sentence, ids in cited:
            print(f"  {sentence}")
            for fact_id in ids:
                f = facts.get(fact_id)
                if f is None:
                    print(f"    {fact_id}: not in the brief")
                    continue
                s = sources.get(f.source)
                where = f"{writer.host(s.url)}, tier {s.tier}" if s else f.source
                print(f'    {f.id} [{where}] "{f.quote[:200]}"')
        print()


async def _show(conn: psycopg.AsyncConnection, settings: Settings, post_id: int) -> None:
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    cur = await conn.execute(
        "SELECT r.stage, r.started_at, r.finished_at, count(s.key) FROM stage_runs r"
        " LEFT JOIN steps s USING (post_id, stage) WHERE r.post_id = %s"
        " GROUP BY r.stage, r.started_at, r.finished_at",
        (post_id,),
    )
    runs = sorted(await cur.fetchall(), key=lambda r: jobs.STAGES.index(r[0]))
    cur = await conn.execute(
        "SELECT role, count(*), count(error), sum(input_tokens), sum(output_tokens), sum(ms),"
        " sum(cost_usd) FROM model_calls WHERE post_id = %s GROUP BY role ORDER BY role",
        (post_id,),
    )
    calls = await cur.fetchall()

    print(f"post {post.post_id} · {post.brand} · {post.language} · {post.target_words} words")
    print(f"topic:   {post.topic}")
    attempt = f", attempt {post.attempts}" if post.attempts else ""
    print(f"status:  {jobs.status(post)} ({post.state}{attempt})")
    if post.error:
        print(f"error:   {post.error}")
    if post.stage == "publish" and post.state == "done":
        print(f"preview: {(await pipeline.published(conn, post_id)).preview}")
    t = await trace.of(conn, post_id)
    print(_cost_line(await costs.spent(conn, post_id, settings), t, settings))
    print(_time_line(t))
    if edits := await review.revisions(conn, post_id):
        checked = await pipeline.drafted(conn, post_id, last=True)
        effort = await review.effort_of(conn, post_id, checked.draft)
        print(f"edits:   {len(edits)} by the person ({', '.join(edits[-1].changed)} last);"
              f" {effort.share:.1%} of the writer's words changed")  # fmt: skip
    if runs:
        print(f"\n{'stage':<16} {'started':<9} {'took':>10} {'steps':>6}")
    for stage, started, finished, steps in runs:
        took = _took(started, finished) if finished else "waiting" if stage in jobs.GATES else ""
        print(f"{stage:<16} {started.astimezone():%H:%M:%S} {took:>10} {steps:>6}")
    if calls:
        print(
            f"\n{'model calls':<12} {'calls':>6} {'failed':>7} {'tokens in':>10} {'out':>8}"
            f" {'seconds':>8} {'cost $':>8}"
        )
    for role, n, failed, tokens_in, tokens_out, ms, cost in calls:
        print(
            f"{role:<12} {n:>6} {failed:>7} {tokens_in or 0:>10} {tokens_out or 0:>8}"
            f" {ms / 1000:>8.1f} {'?' if cost is None else f'{cost:.4f}':>8}"
        )


def _cost_line(spend: costs.Spend, t: trace.Trace, settings: Settings) -> str:
    unknown = f"; {t.unpriced} calls of unknown cost" if t.unpriced else ""
    images = f" ({t.images} images ${t.images_usd:.4f})" if t.images_usd else ""
    return (
        f"cost:    ${spend.post_usd:.4f}{images} of its ${spend.post_cap:.2f} cap"
        f" ({costs.rupees(spend.post_usd, settings)} of {costs.rupees(spend.post_cap, settings)})"
        + unknown
    )


def _time_line(t: trace.Trace) -> str:
    """Machine time against the spec's 10 minutes, and the wait for a person."""
    if not t.attempts:
        return "time:    not recorded (the post ran before attempts were)"
    crashes = f"; {t.crashes} attempts lost (a crash, a stall, a cancel)" if t.crashes else ""
    unknown = (
        f" ({', '.join(t.unrecorded)} ran before attempts were recorded: not counted)"
        if t.unrecorded else ""
    )  # fmt: skip
    return (
        f"time:    {trace.took(t.machine_s)} of machine time{unknown} (the spec: under 10 min),"
        f" {trace.took(t.waited_s)} waiting for a person{crashes}"
    )


async def _trace(
    conn: psycopg.AsyncConnection, settings: Settings, post_id: int, *, every: bool
) -> int:
    post = await jobs.get(conn, post_id)
    if post is None:
        raise ValueError(f"no post {post_id}")
    t = await trace.of(conn, post_id)
    print(f"post {post_id} · {jobs.status(post)} ({post.state})")
    print(_cost_line(await costs.spent(conn, post_id, settings), t, settings))
    print(_time_line(t))
    print(
        f"\n{'stage':<16} {'attempts':>8} {'time':>13} {'calls':>6} {'failed':>6} {'hits':>5}"
        f" {'tokens in':>10} {'out':>8} {'cost $':>9}"
    )
    for s in t.stages:
        took = trace.took(s.seconds) + (" wait" if s.stage in jobs.GATES else "")
        cost = f"{s.cost_usd:.4f}" + ("?" if s.unpriced else "")
        print(
            f"{s.stage:<16} {s.attempts:>8} {took:>13} {s.calls:>6} {s.failed:>6}"
            f" {s.cache_hits:>5} {s.tokens_in:>10,} {s.tokens_out:>8,} {cost:>9}"
        )
    if t.attempts:
        print("\nattempts")
    for a in t.attempts:
        ended = a.outcome or "running"
        resumed = f", {a.steps_before} steps saved before it" if a.steps_before else ""
        cost = sum(c.cost_usd or 0 for c in a.calls)
        print(
            f"  {a.stage} #{a.n} by {a.worker} at {a.started_at.astimezone():%d %b %H:%M:%S}:"
            f" {ended} after {trace.took(a.seconds)}; {a.steps_made} steps{resumed};"
            f" {len(a.calls)} calls, ${cost:.5f}"
        )
        if a.error:
            print(f"      {a.error[:160]}")
        if every:
            for c in a.calls:
                print("      " + _call_line(c))
    loose = [c for c in t.calls if not any(c in a.calls for a in t.attempts)]
    if every and loose:
        print("\ncalls in no recorded attempt (made before attempts were recorded)")
        for c in loose:
            print("  " + _call_line(c))
    return 0


def _call_line(c: trace.Call) -> str:
    cost = "?" if c.cost_usd is None else f"${c.cost_usd:.5f}"
    what = f"{c.stage}/{c.step or '-'}"
    tokens = f"{c.tokens_in or 0:,} in {c.tokens_out or 0:,} out"
    end = f"  ERROR {c.error[:80]}" if c.error else ""
    return (
        f"{what:<34} {c.role:<8} {c.prompt}@{c.version:<4} {c.model or '-':<10}"
        f" {c.cache or '-':<9} {tokens:<20} {cost:>9} {c.ms / 1000:>6.1f} s{end}"
    )


async def _demo(settings: Settings, args: argparse.Namespace) -> int:
    from blogwriter import app  # for its port: the page's modules load only for it

    if (args.post is None) == (args.topic is None) or (args.topic and not args.brand):
        raise ValueError("give --post N, or --brand and --topic for a new post")
    async with await db.connect(settings.database_url) as conn:
        post_id = args.post
        if post_id is None:
            post_id = await jobs.create(
                conn, brand=args.brand, topic=args.topic, language=args.lang,
                target_words=args.words,
            )  # fmt: skip
        page = f"http://127.0.0.1:{app.PORT}"
        post = await demo.drive(conn, settings, post_id, page=page, out=args.out)
    return 0 if post.state == "done" else 1


async def _costs(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        m = await trace.month(conn, settings)
    share = m.usd / m.cap if m.cap else 0
    print(
        f"{m.start.astimezone():%B %Y} ({settings.budget_timezone}): ${m.usd:.4f}"
        f" ({costs.rupees(m.usd, settings)}) of the ${m.cap:.2f} cap, {share:.1%};"
        f" images ${m.images_usd:.4f}"
    )
    if m.by_post:
        print(f"\n{'post':>5} {'cost $':>9}  topic")
    for post_id, topic, usd in m.by_post:
        label = "-" if post_id is None else str(post_id)
        print(f"{label:>5} {usd:>9.4f}  {topic or '(brand setup, eval sets)'}")
    if m.by_role:
        print(f"\n{'agent':<10} {'calls':>6} {'cost $':>9}")
    for role, n, usd in m.by_role:
        print(f"{role:<10} {n:>6} {usd:>9.4f}")
    return 0


def _took(started: datetime, finished: datetime) -> str:
    seconds = (finished - started).total_seconds()
    return f"{seconds:.1f} s" if seconds < 60 else f"{seconds // 60:.0f} min {seconds % 60:02.0f} s"


async def _approve(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        if args.outline is not None:
            edited = outline.from_yaml(args.outline.read_text(encoding="utf-8"))
            made, changed = await outline.approve(conn, args.post_id, edited)
            how = "as edited" if changed else "unchanged from the model's"
            print(f"post {args.post_id}: outline approved, {how}; the writer goes next")
            for note in made.notes if changed else []:
                print(f"note  {note}")
            return 0
        post = await jobs.get(conn, args.post_id)
        if post is not None and post.stage == "approve_outline":
            await outline.approve(conn, args.post_id)
            print(f"post {args.post_id}: outline approved; the writer goes next")
            return 0
        if post is not None and post.stage == "approve_final":
            try:
                record = await review.approve_final(conn, args.post_id, anyway=args.anyway)
            except review.MustFix as e:
                print(f"post {args.post_id}: its scorecard lists {len(e.fixes)} fixes before"
                      " publishing:", file=sys.stderr)  # fmt: skip
                for f in e.fixes:
                    print(f"  {f.where}: {f.what}", file=sys.stderr)
                print("fix them, or approve it as it is with --anyway (recorded)", file=sys.stderr)
                return 1
            effort = review.Effort.model_validate(record["effort"])
            print(f"post {args.post_id}: approved; you changed {effort.share:.1%} of the writer's"
                  " words; the worker saves it as a draft on WordPress")  # fmt: skip
            return 0
        gate = await jobs.approve(conn, args.post_id)
    print(f"post {args.post_id}: {gate} approved")
    return 0


async def _replan(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        n = await outline.replan(conn, args.post_id, args.note)
    print(f"post {args.post_id}: sent back to the planner with note {n}; the worker plans it again")
    return 0


async def _serve(settings: Settings, args: argparse.Namespace) -> int:
    import uvicorn  # the web page's modules load only for it

    from blogwriter import app

    async with await db.connect(settings.database_url) as conn:
        if await db.pending(conn):
            raise ValueError("the database schema is behind: run `blogwriter migrate`")
    port = args.port or app.PORT
    hosts = app.local_hosts(port) | {f"{args.host}:{port}"}
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: {args.host} isn't this computer only, and the page has no login: anyone"
              " who reaches it can approve posts", file=sys.stderr)  # fmt: skip
    print(f"the review page: http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{port}"
          " (Ctrl-C stops it)")  # fmt: skip
    config = uvicorn.Config(
        app.create_app(settings, hosts=hosts), host=args.host, port=port, log_level="warning"
    )
    await uvicorn.Server(config).serve()
    return 0


async def _retry(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        stage = await jobs.retry(conn, args.post_id)
    print(f"post {args.post_id}: queued again at {stage}")
    return 0


async def _cancel(settings: Settings, args: argparse.Namespace) -> int:
    async with await db.connect(settings.database_url) as conn:
        await jobs.cancel(conn, args.post_id)
    print(f"post {args.post_id}: cancelled")
    return 0


async def _worker(settings: Settings, args: argparse.Namespace) -> int:
    runners = {s: pipeline.RUNNERS[s] for s in args.stages or pipeline.RUNNERS}
    print(f"running {', '.join(runners)}; Ctrl-C or SIGTERM hands running posts back")
    # SIGTERM is how Docker, systemd and `kill` stop a process: hand the posts back as Ctrl-C
    # does, so another worker takes them at once instead of after their leases run out. (A
    # background job of a script ignores Ctrl-C altogether.)
    me = asyncio.current_task()
    assert me is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, me.cancel)
    try:
        await worker.run(settings, runners, concurrency=args.concurrency, drain=args.drain)
    except asyncio.CancelledError:
        print("stopped; running posts handed back", file=sys.stderr)
        raise
    return 0


async def _eval(settings: Settings, args: argparse.Namespace) -> int:
    if args.action == "check":
        return _eval_check()
    if args.action == "claims" and args.checker == "model":
        return await _eval_claimcheck(settings, args.name, again=args.again)
    if args.action == "claims":
        return await _eval_claims(args.name, args.checker)
    if args.action == "spotcheck":
        return _eval_spotcheck(args.files)
    if args.action == "factcheck":
        return await _eval_factcheck(settings, args.name, again=args.again)
    if args.action == "voice":
        return await _eval_voice(settings, args.name, again=args.again)
    if args.action == "gate":
        return _eval_gate()
    async with await db.connect(settings.database_url) as conn:
        if args.action == "edits":
            return await _eval_edits(conn)
        if args.action == "topics":
            topics = evals.load_topics()
            for q in await evals.queue(
                conn, args.name, topics, settings, only=args.only, base=args.base
            ):
                post = f"post {q.post_id}" if q.post_id is not None else "-"
                print(f"{q.item:<16} {post:<10} {q.note}")
            print("the worker runs them: `blogwriter worker --drain`; then `blogwriter eval score`")
        elif args.action == "score":
            run = await evals.score_topics(conn, args.name, evals.load_topics())
            _print_topics_run(run, settings)
            print(f"saved {evals.save(run)}")
        else:
            for name, base, states in await evals.runs(conn):
                counts = ", ".join(f"{n} {state}" for state, n in sorted(states.items()))
                print(f"{name:<28} {'from ' + base if base else '':<24} {counts or 'no posts'}")
    return 0


async def _eval_edits(conn: psycopg.AsyncConnection) -> int:
    found = await review.efforts(conn)
    if not found:
        print("no post approved yet")
        return 0
    for post_id, topic, e in found:
        words = f"{e.changed:>5} of {e.words:>5} words"
        print(f"post {post_id:>4} {e.share:>6.1%} {words}  {topic[:60]}")
    mean = sum(e.share for _, _, e in found) / len(found)
    target = review.EFFORT_TARGET
    verdict = "ok" if mean < target else "over"
    print(f"\n{len(found)} posts: on average {mean:.1%} of the writer's words changed before"
          f" approving (the spec's target: under {target:.0%}): {verdict}")  # fmt: skip
    return 0


def _eval_check() -> int:
    topics = evals.load_topics()
    problems = evals.topic_problems(topics)
    langs = Counter(t.language for t in topics.topics)
    tags = Counter(tag for t in topics.topics for tag in t.tags)
    pairs = sum(t.pair is not None for t in topics.topics)
    _report(
        str(evals.TOPICS),
        not problems,
        f"{len(topics.topics)} topics ({langs['en']} en, {langs['hinglish']} hinglish),"
        f" {pairs} pairs; tags: " + ", ".join(f"{t} {n}" for t, n in tags.most_common()),
    )
    risky = evals.load_risky()
    problems += risky.problems
    labels = [label for d in risky.drafts for label in d.labels.values()]
    kinds = Counter(label.kind for label in labels)
    units = sum(len(d.units) for d in risky.drafts)
    langs = Counter(d.language for d in risky.drafts)
    rules = Counter(label.rules[0] for label in labels if label.kind == "risky")
    _report(
        str(evals.RISKY),
        not risky.problems,
        f"{len(risky.drafts)} drafts ({langs['en']} en, {langs['hinglish']} hinglish), {units}"
        f" units: {kinds['risky']} risky, {kinds['maybe']} maybe,"
        f" {units - kinds['risky'] - kinds['maybe']} safe;"
        f" {sum(d.reviewed for d in risky.drafts)} reviewed by a person",
    )
    print("     risky by rule: " + ", ".join(f"{r} {n}" for r, n in rules.most_common()))
    facts = evals.load_factcheck()
    labels = Counter(s.label for i in facts.items for s in i.sentences)
    langs = Counter(i.language for i in facts.items)
    _report(
        str(evals.FACTCHECK),
        True,
        f"{len(facts.items)} parts ({langs['en']} en, {langs['hinglish']} hinglish),"
        f" {sum(labels.values())} sentences: " + ", ".join(
            f"{n} {label}" for label, n in labels.most_common()
        ) + f"; {sum(i.reviewed for i in facts.items)} reviewed by a person",
    )  # fmt: skip
    voices = evals.load_voice()
    kinds = Counter(i.kind for i in voices.items)
    langs = Counter(i.language for i in voices.items)
    _report(
        str(evals.VOICE),
        True,
        f"{len(voices.items)} texts ({langs['en']} en, {langs['hinglish']} hinglish): "
        + ", ".join(f"{n} {kind}" for kind, n in kinds.items())
        + f"; {len(voices.pairs())} pairs; {sum(i.human is not None for i in voices.items)}"
        " rated by a person",
    )
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    return 1 if problems else 0


async def _eval_voice(settings: Settings, name: str, *, again: bool) -> int:
    voices = evals.load_voice()
    if again:
        saved = json.loads((evals.RUNS / f"{name}.json").read_text())
        run = evals.rescore_voice(saved, voices)
        minutes = saved["summary"].get("minutes", 0.0)
    else:
        client = gateway.make_client(settings)
        model = settings.model_for("judge")
        async with await db.connect(settings.database_url) as conn:
            started = time.perf_counter()
            run = await evals.run_voice(conn, client, model, name, voices, settings)
        minutes = (time.perf_counter() - started) / 60
    run["summary"]["minutes"] = round(minutes, 1)
    s = run["summary"]
    print(f"voice-match judge v{voicematch.JUDGE_VERSION} ({', '.join(run['models']['judge'])})"
          f" on {s['items']} texts, {minutes:.1f} min:")  # fmt: skip
    print(
        f"  pairs ranked as made (sample > near > far): {s['ordered']} of {s['pairs']};"
        f" {s['ties']} ties, {s['reversed']} reversed, {s['unscored_pairs']} unscored"
    )
    print("  mean score: " + ", ".join(f"{k} {v}" for k, v in s["mean_by_kind"].items()))
    if s["rated"]:
        print(
            f"  against the person's ratings ({s['rated']}): within a point {s['within_1']}"
            f" (the spec's target 0.85), exact {s['exact']}, bias {s['bias']}"
        )
    else:
        print("  no item rated by a person yet: set `human` in evals/voice.yaml (1-5)")
    print(f"  quotes not in the text, dropped: {s['dropped_quotes']}")
    for item in run["items"]:
        human = f", person {item['human']}" if item["human"] is not None else ""
        print(f"  {item['id']:<26} {item['kind']:<6} judge {item['judge'] or '-'}{human}")
    print(f"saved {evals.save(run)}")
    return 0


async def _eval_claims(name: str, checker: str) -> int:
    risky = evals.load_risky()
    run = await evals.run_claims(name, checker, risky)
    s = run["summary"]
    versions = ", ".join(f"{k} v{v[0]}" for k, v in run["versions"].items())
    print(f"checker {checker} ({versions}) on {s['drafts']} drafts:")
    print(
        f"  caught {s['caught']} of {s['risky']} seeded claims (recall {s['recall']}),"
        f" missed {s['missed']} (the spec's target: 0)"
    )
    print(
        f"  false flags: {s['false_flags']} of {s['safe']} safe units"
        f" ({s['false_flag_rate']}); precision {s['precision']}; right rule {s['right_rule']}"
    )
    print(f"  maybe: {s['maybe_flagged']} of {s['maybe']} flagged (not scored)")
    print("  by rule: " + ", ".join(
        f"{r} {c['caught']}/{c['risky']}" for r, c in s["by_rule"].items()
    ))  # fmt: skip
    for lang, c in s["by_language"].items():
        print(
            f"  {lang}: caught {c['caught']}/{c['risky']}, false flags"
            f" {c['false_flags']}/{c['safe']}"
        )
    for item in run["items"]:
        for m in item["missed"]:
            print(f"miss  {item['id'][:3]} u{m['unit']:<2} [{','.join(m['rules'])}] {m['text']}")
    for item in run["items"]:
        for f in item["false_flagged"]:
            print(f"false {item['id'][:3]} u{f['unit']:<2} [{'; '.join(f['reasons'])}] {f['text']}")
    print(f"saved {evals.save(run)}")
    return 0


async def _eval_claimcheck(settings: Settings, name: str, *, again: bool) -> int:
    risky = evals.load_risky()
    if again:
        saved = json.loads((evals.RUNS / f"{name}.json").read_text())
        run = evals.rescore_claimcheck(saved, risky)
        minutes = saved["summary"].get("minutes", 0.0)
    else:
        client = gateway.make_client(settings)
        model = settings.model_for("checker")
        async with await db.connect(settings.database_url) as conn:
            started = time.perf_counter()
            run = await evals.run_claimcheck(conn, client, model, name, risky)
        minutes = (time.perf_counter() - started) / 60
    run["summary"]["minutes"] = round(minutes, 1)
    s, m = run["summary"], run["summary"]["model_only"]
    print(
        f"claim-checker v{claimcheck.CLAIMCHECK_VERSION} (rules v{claims.RULES_VERSION} and"
        f" {', '.join(run['models']['checker'])}) on {s['drafts']} drafts, {minutes:.1f} min:"
    )
    print(
        f"  caught {s['caught']} of {s['risky']} seeded claims (recall {s['recall']}), missed"
        f" {s['missed']} (the spec's target: 0); false flags {s['false_flags']} of {s['safe']}"
        f" safe units; precision {s['precision']}"
    )
    print(
        f"  the model alone: caught {m['caught']}, missed {m['missed']}, false flags"
        f" {m['false_flags']}; unchecked units {s['unchecked']}"
    )
    print(f"  maybe: {s['maybe_flagged']} of {s['maybe']} flagged (not scored)")
    r = s["rewrites"]
    print(
        f"  the model's rewrites: {r['kept']} kept, {r['dropped']} dropped by code, {r['none']}"
        " not given"
    )
    print("  by rule: " + ", ".join(
        f"{rule} {c['caught']}/{c['risky']}" for rule, c in s["by_rule"].items()
    ))  # fmt: skip
    for lang, c in s["by_language"].items():
        print(
            f"  {lang}: caught {c['caught']}/{c['risky']}, false flags"
            f" {c['false_flags']}/{c['safe']}"
        )
    for item in run["items"]:
        for miss in item["missed"]:
            print(f"miss  {item['id'][:3]} u{miss['unit']:<2} [{','.join(miss['rules'])}]"
                  f" {miss['text']}")  # fmt: skip
    for item in run["items"]:
        for f in item["false_flagged"]:
            print(f"false {item['id'][:3]} u{f['unit']:<2} {f['text']}")
            for reason in dict.fromkeys(f["reasons"]):
                print(f"      {reason[:150]}")
    print(f"saved {evals.save(run)}")
    return 0


async def _eval_factcheck(settings: Settings, name: str, *, again: bool) -> int:
    facts = evals.load_factcheck()
    if again:
        saved = json.loads((evals.RUNS / f"{name}.json").read_text())
        run = evals.rescore_factcheck(saved, facts)
        minutes = saved["summary"].get("minutes", 0.0)
    else:
        client = gateway.make_client(settings)
        model = settings.model_for("checker")
        async with await db.connect(settings.database_url) as conn:
            started = time.perf_counter()
            run = await evals.run_factcheck(conn, client, model, name, facts)
        minutes = (time.perf_counter() - started) / 60
    run["summary"]["minutes"] = round(minutes, 1)
    s = run["summary"]
    print(f"fact-checker v{factcheck.FACTCHECK_VERSION} ({', '.join(run['models']['checker'])})"
          f" on {s['sentences']} sentences in {s['items']} parts, {minutes:.1f} min:")  # fmt: skip
    _print_agreement(s)
    m = s["model_only"]
    print(
        f"  before code's audit: false supported {m['false_supported']}, false failures"
        f" {m['false_failures']}, pass/fail accuracy {m['pass_fail_accuracy']}; the audit put"
        f" {s['audit_fixed']} right and {s['audit_broke']} wrong"
    )
    for lang, a in s["by_language"].items():
        print(
            f"  {lang}: accuracy {a['accuracy']}, pass/fail {a['pass_fail_accuracy']}, false"
            f" supported {a['false_supported']}, false failures {a['false_failures']}"
        )
    for item in run["items"]:
        for w in item["wrong"]:
            said = f" (said {w['said']})" if w["said"] else ""
            print(f"wrong {item['id']:<15} {w['n']}. {w['label']:<11} -> {w['got']}{said}:"
                  f" {w['text'][:80]}")  # fmt: skip
    print(f"saved {evals.save(run)}")
    return 0


def _print_agreement(a: dict) -> None:
    print(f"  accuracy {a['accuracy']} (4 verdicts); pass/fail accuracy {a['pass_fail_accuracy']}")
    print(
        f"  false supported {a['false_supported']} (failing sentences passed), false failures"
        f" {a['false_failures']}; supported precision {a['supported_precision']}"
    )
    print(
        f"  facts called not a fact {a['facts_called_not_a_fact']}, not facts called facts"
        f" {a['not_a_fact_called_fact']}, unchecked {a['unchecked']}"
    )
    print(
        f"  support share: {a['support_by_label']} by the labels,"
        f" {a['support_by_checker']} by the checker"
    )
    print("  labels -> verdicts: " + "; ".join(
        f"{label}: " + ", ".join(f"{got} {n}" for got, n in row.items())
        for label, row in a["confusion"].items()
    ))  # fmt: skip


def _eval_spotcheck(files: list[Path]) -> int:
    loaded = [yaml.safe_load(f.read_text()) for f in files]
    pairs, problems = factcheck.spotcheck_pairs(loaded)
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if not pairs:
        print("no sentences labelled yet: set `human` on each sentence")
        return 1
    posts = ", ".join(str(f.get("post")) for f in loaded)
    print(f"a person's labels on {len(pairs)} sentences of posts {posts}, against the checker's:")
    _print_agreement(factcheck.agreement(pairs))
    return 1 if problems else 0


def _mins(stage: dict) -> float:
    """A stage's machine minutes (its attempts); a run saved before Topic 14, first start to end."""
    return stage.get("machine_minutes", stage["minutes"])


def _print_topics_run(run: dict, settings: Settings) -> None:
    s = run["summary"]
    states = ", ".join(f"{n} {state}" for state, n in s["states"].items())
    print(f"run {run['name']}: {s['items']} posts ({states})" + (
        f", research from {run['base']}" if run["base"] else ""
    ))  # fmt: skip
    print("models: " + ", ".join(f"{r} {'/'.join(m)}" for r, m in run["models"].items()))
    if (p := s.get("production", {"posts": 0}))["posts"]:
        median, top = p["cost_usd_median"], p["cost_usd_max"]
        cap = settings.post_budget_usd
        print(
            f"production: {p['posts']} posts to the final approval; cost ${median:.4f} a post"
            f" ({costs.rupees(median, settings)}), at most ${top:.4f}, against a ${cap:.2f} cap"
            f" ({costs.rupees(cap, settings)}); machine time {p['machine_minutes_median']} min a"
            f" post, at most {p['machine_minutes_max']}, {p['under_10_minutes']} under 10 min;"
            f" {p['attempts_lost']} attempts lost"
            + (f"; {p['unpriced_calls']} calls of unknown cost" if p["unpriced_calls"] else "")
        )
    r = s["research"]
    if not r["briefs"]:
        print("research: no finished briefs yet")
        return
    print(
        f"research: {r['briefs']} briefs; F2 checklist {r['checklist']}; {r['sources']} sources"
        f" ({r['tier1_share']} tier 1), {r['facts']} facts, {r['questions_answered_share']} of"
        f" questions answered, {r['quote_problems']} quote problems"
    )
    print("  checks: " + ", ".join(f"{c} {v}" for c, v in r["checks"].items()))
    print(
        f"  time: {r['machine_minutes_median']} min of machine time a brief (median; first start"
        f" to end {r['minutes_median']}), {r['model_minutes_median']} min of model time;"
        f" {r['calls']} calls, {r['failed_calls']} failed,"
        f" {r['cache_hits']} cache hits; {r['tokens_in']:,} tokens in, {r['tokens_out']:,} out"
    )
    for lang in ("en", "hinglish"):
        by = r["by_language"][lang]
        if by["briefs"]:
            print(
                f"  {lang}: {by['briefs']} briefs, checklist {by['checklist']},"
                f" {by['sources']} sources, {by['facts']} facts"
            )
    o = s["outline"]
    if o["outlines"]:
        print(
            f"outline: {o['outlines']} outlines; F3 checklist {o['checklist']};"
            f" {o['facts_cited_share']} of facts cited; {o['fallbacks']} built by code,"
            f" {o['with_repairs']} repaired, {o['errors']} errors"
        )
        print("  checks: " + ", ".join(f"{c} {v}" for c, v in o["checks"].items()))
        print(
            f"  time: {o['machine_minutes_median']} min of machine time an outline (median; first"
            f" start to end {o['minutes_median']}), {o['model_minutes_median']} min of model"
            f" time; {o['calls']} calls, {o['failed_calls']} failed;"
            f" {o['tokens_in']:,} tokens in, {o['tokens_out']:,} out"
        )
    d = s["draft"]
    if d["drafts"]:
        print(
            f"draft: {d['drafts']} drafts; F4 checklist {d['checklist']}; length"
            f" {d['length_ratio_median']} of target (median); {d['facts_cited_share']} of"
            f" planned facts cited; {d['gaps']} gaps"
        )
        print("  checks: " + ", ".join(f"{c} {v}" for c, v in d["checks"].items()))
        print("  issues: " + (", ".join(f"{k} {n}" for k, n in d["issues"].items()) or "none"))
        fc = d["fact_check"]
        print(
            f"  fact check: {fc['support']} of {fc['facts']} factual sentences supported (target"
            f" 0.95); {fc['failing']} failing, {fc['miscited']} miscited, {fc['uncited']}"
            f" uncited; {fc['independent']} of {d['drafts']} checked by another model"
        )
        cc = d["claim_check"]
        print(
            f"  claim check: {cc['risky']} risky sentences ({cc['by_model']} by the checker,"
            f" {cc['by_rules']} by the rules), {cc['unchecked']} unchecked; rewrites:"
            f" {cc['parts_rewritten']} parts, {cc['rewrites_kept_back']} kept back;"
            f" problems {cc['first_draft_problems']} in first drafts, {cc['problems_left']} left;"
            f" {cc['passed']} of {d['drafts']} drafts pass"
        )
        print(
            f"  time: {d['machine_minutes_median']} min of machine time a draft (median; first"
            f" start to end {d['minutes_median']}), {d['model_minutes_median']} min of model"
            f" time; {d['calls']} calls, {d['failed_calls']} failed;"
            f" {d['tokens_in']:,} tokens in, {d['tokens_out']:,} out"
        )
    c = s["score"]
    if c["posts"]:
        print(
            f"score: {c['posts']} posts; SEO checklist {c['seo']} (target 0.9); voice"
            f" {c['voice_mean']} on average (target 4) of {c['voice_scored']} scored,"
            f" {c['voice_independent']} by another model than the writer's; claim safety passed"
            f" {c['claim_safety_passed']}; {c['must_fixes']} fixes before publishing"
        )
        print("  checks: " + ", ".join(f"{k} {v}" for k, v in c["checks"].items()))
    for item in run["items"]:
        b = item["research"]
        if b is None:
            print(f"  {item['id']:<16} {item['state']} at {item['stage']}" + (
                f": {item['error'][:80]}" if item["error"] else ""
            ))  # fmt: skip
        else:
            failed = [c for c, ok in b["checks"].items() if not ok]
            print(
                f"  {item['id']:<16} {b['passed']}/{len(b['checks'])}"
                f" {b['sources']} sources, {b['facts']} facts, {_mins(b)} min"
                + (f"; fails {', '.join(failed)}" if failed else "")
            )
            if (o := item.get("outline")) is not None:
                failed = [c for c, ok in o["checks"].items() if not ok]
                print(
                    f"  {'':<16} outline {o['passed']}/{len(o['checks'])}, {_mins(o)} min"
                    + (f"; fails {', '.join(failed)}" if failed else "")
                )
            if (d := item.get("draft")) is not None:
                failed = [c for c, ok in d["checks"].items() if not ok]
                print(
                    f"  {'':<16} draft {d['passed']}/{len(d['checks'])}, {d['words']} of"
                    f" {d['target']} words, {d['gaps']} gaps, {_mins(d)} min;"
                    f" {d['fact_check']['support']} supported"
                    + (f"; fails {', '.join(failed)}" if failed else "")
                )
            if (c := item.get("score")) is not None:
                failed = [k for k, ok in c["checks"].items() if not ok]
                print(
                    f"  {'':<16} score: SEO {c['seo']}, voice {c['voice'] or '-'}, claim safety"
                    f" {'pass' if c['claim_safety'] else 'FAIL'}, {c['must_fixes']} fixes before"
                    " publishing" + (f"; fails {', '.join(failed)}" if failed else "")
                )


def _eval_gate() -> int:
    blocked = False
    for r in gate.judge(gate.load()):
        c = r.check
        bound = f">= {c.floor}" if c.floor is not None else f"<= {c.ceiling}"
        target = f" (target {c.target})" if c.target is not None else ""
        mark = "ok  " if r.ok else ("FAIL" if c.blocking else "info")
        value = "-" if r.value is None else r.value
        print(f"{mark} {c.run:<26} {c.metric:<28} {value!s:<7} {bound}{target}")
        if not r.ok:
            print(f"     {r.why}")
            blocked = blocked or c.blocking
    return 1 if blocked else 0
