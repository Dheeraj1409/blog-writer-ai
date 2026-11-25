"""Settings, from the environment and .env (see .env.example)."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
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

    # The worker (jobs.py, worker.py).
    lease_s: float = 60.0  # renewed every third of it; past it the worker is presumed dead
    max_attempts: int = 3  # per stage, crashes included; then the post fails
    retry_backoff_s: float = 30.0  # doubles each attempt
    stage_timeout_s: float = 1800.0  # a stage that hangs fails instead of holding its lease
    poll_s: float = 2.0  # how often an idle worker looks for work

    def model_for(self, role: Role) -> str:
        return getattr(self, f"{role}_model")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]  # the key comes from the environment
