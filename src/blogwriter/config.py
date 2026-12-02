"""Settings, from the environment and .env (see .env.example)."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The agents. Each has its own model setting, and its name is the `feature` its gateway calls
# carry, so the gateway's dashboards show cost and latency per agent. The fact-checker and the
# claim-checker share `checker`; the scorecard's voice-match judge is `judge`; brand setup's
# voice draft uses `planner`.
Role = Literal["research", "planner", "writer", "checker", "judge"]
ROLES: tuple[Role, ...] = ("research", "planner", "writer", "checker", "judge")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://blog:blog@127.0.0.1:5435/blog"
    gateway_url: str = "http://127.0.0.1:8000/v1"
    gateway_api_key: SecretStr
    # A long post on a local CPU model takes minutes; a hosted model, seconds.
    gateway_timeout_s: float = 300.0

    # Tiers until a hosted provider is in the gateway: all of them are the local llama3.2 now,
    # which is enough for wiring and not for the spec's quality targets.
    research_model: str = "standard"
    planner_model: str = "standard"
    writer_model: str = "pro"
    checker_model: str = "pro"
    judge_model: str = "pro"

    # Brand setup (brand.py, voice.py). Each sample goes to the voice draft as an excerpt of
    # about this many words, so 3-5 samples fit a small local model's 4,096-token context.
    voice_sample_words: int = 400
    # Keys that encrypt secrets at rest (crypto.py): "id:base64key", the first one encrypts.
    # `blogwriter secret-key` makes one. Unset: no WordPress login can be stored.
    secret_keys: SecretStr | None = None

    # Web research (search.py, web.py, tools.py). searxng: the SearXNG in docker-compose.yml,
    # no key needed. brave or tavily: a hosted API, its key in SEARCH_API_KEY.
    search_provider: Literal["searxng", "brave", "tavily"] = "searxng"
    searxng_url: str = "http://127.0.0.1:8888"
    search_api_key: SecretStr | None = None
    search_results: int = 10  # of a search's results, the most trusted this many reach the agent
    # Per post. Research uses 1 for what ranks, 6 for evidence (3 queries x 2 site groups) and up
    # to 3 for questions no fact answered.
    max_searches: int = 10
    # Pages opened per post: the top 5 articles, 12 for evidence, up to 6 for unanswered
    # questions. The brief keeps 8-15 of them.
    max_pages: int = 25
    # Fact picks at once. 1 for the local Ollama: it answers one at a time on a CPU (40-60 s
    # each), so calls sent together queue there past the gateway's 60 s provider timeout. A
    # hosted model takes 4 or more.
    research_calls_at_once: int = 1
    # The writer's calls at once: one per part of the post (writer.py). 1 for the local Ollama,
    # for the same reason; a hosted model writes the parts together.
    writer_calls_at_once: int = 1
    # The writer's model's context window, prompt and reply together: a rewrite sends as many of
    # the checkers' notes as fit (writer.fitting). 4,096: llama3.2 as the gateway's Ollama
    # serves it; a hosted model takes far more.
    writer_context_tokens: int = 4096
    # The fact-checker's calls at once: one per part (factcheck.py). 1 here, for the same reason.
    checker_calls_at_once: int = 1
    page_timeout_s: float = 30.0  # for a whole page, however slowly it arrives
    max_page_mb: float = 30.0  # ICMR-NIN's Dietary Guidelines for Indians (2024) PDF is 24 MB
    max_pdf_pages: int = 150  # those guidelines are 148 pages, ~20 s to extract on this CPU
    max_page_chars: int = 300_000  # of text kept per page (~75k tokens)
    min_page_words: int = 100  # fewer: a page built by JavaScript, a paywall, a list of links

    # Images (images.py). placeholder: plain cards in warm colours, drawn here: no key, no cost,
    # so the pipeline runs end to end before a provider is chosen; only a local WordPress takes
    # them (publisher.py).
    # openai: an OpenAI-compatible images API (OpenAI's gpt-image models, or another provider's
    # at IMAGE_URL). Images don't go through the gateway: it takes text only.
    image_provider: Literal["placeholder", "openai"] = "placeholder"
    image_url: str | None = None  # None: OpenAI's
    image_api_key: SecretStr | None = None
    image_model: str = "gpt-image-1-mini"
    image_quality: str | None = "medium"  # sent as it is; None: the provider's default
    image_size: str = "1536x1024"  # asked for; code crops and sizes each image for the blog
    # What one image costs, from the provider's price page (OpenAI's model page, 2026-12-02:
    # gpt-image-1-mini at 1536x1024 is $0.006 low, $0.015 medium; it's marked deprecated).
    # Required for a paid provider: no price, no cap.
    image_price_usd: float | None = None
    image_options: int = 3  # per picture, for the person to pick from (the spec)
    # Per post. The spec caps a post at ₹60 (about $0.70) for models and images together; this
    # gives the images about half. Fewer options are made when it can't pay for all of them.
    image_budget_usd: float = 0.35
    image_calls_at_once: int = 2  # one call per picture, its options together
    image_timeout_s: float = 120.0

    # The voice-match judge (voicematch.py): the brand's samples it compares a draft with, words
    # of each, and words of the draft it reads (whole sections, the opening and closing first).
    # Sized for llama3.2's 4,096 tokens: about 2,200 in. A hosted judge takes the whole post.
    judge_samples: int = 2
    judge_sample_words: int = 250
    judge_draft_words: int = 700

    # Publishing (wordpress.py, publisher.py): a call to the brand's WordPress, at most. An image
    # upload is the slow one: WordPress makes its thumbnails before it answers.
    wordpress_timeout_s: float = 60.0

    # Costs and their caps (costs.py). Each model call's cost comes from PRICES_FILE (the
    # gateway's catalog, copied): what the model that answered charges per million tokens.
    prices_file: Path = Path("prices.yaml")
    # The spec caps a post at ₹60 for models and images together: $0.70 at ₹86 a dollar. A
    # post can have its own (`blogwriter post budget`).
    post_budget_usd: float = 0.70
    # A month's model calls and images, every post's, eval runs' too: 4 posts is about $3 at
    # the cap, an eval run of 20 posts up to $14. The gateway's monthly budget on the app is
    # the hard stop for model calls; this one counts images too.
    month_budget_usd: float = 20.0
    budget_timezone: str = "Asia/Kolkata"  # where a month starts
    inr_per_usd: float = 86.0  # for showing costs in rupees, as the spec states its cap

    # The worker (jobs.py, worker.py).
    lease_s: float = 60.0  # renewed every third of it; past it the worker is presumed dead
    max_attempts: int = 3  # per stage, crashes included; then the post fails
    retry_backoff_s: float = 30.0  # doubles each attempt
    stage_timeout_s: float = 1800.0  # a stage that hangs fails instead of holding its lease
    poll_s: float = 2.0  # how often an idle worker looks for work

    def model_for(self, role: Role) -> str:
        return getattr(self, f"{role}_model")

    @model_validator(mode="after")
    def _image_provider(self) -> "Settings":
        if self.image_provider != "placeholder":
            missing = [
                name
                for name, value in (
                    ("IMAGE_API_KEY", self.image_api_key),
                    ("IMAGE_PRICE_USD", self.image_price_usd),
                )
                if value is None
            ]
            if missing:
                raise ValueError(f"IMAGE_PROVIDER={self.image_provider} needs {', '.join(missing)}")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]  # the key comes from the environment
