"""A worker for test_crash.py to kill or stop: `blogwriter worker --stages draft`, the real draft
stage against the fake gateway, whose replies take long enough for the test to kill the
process halfway through the stage. Not a test module: the test runs it as `python
crashing_worker.py DATABASE_URL`."""

import argparse
import asyncio
import sys
import time

import fakes
from test_writer import model

from blogwriter import cli, gateway
from blogwriter.config import Settings


def slow(body: dict) -> str:
    time.sleep(0.05)
    return model(body)


def main(url: str) -> None:
    gateway.make_client = lambda *_, **__: fakes.fake_gateway([], reply=slow)  # type: ignore[assignment]
    settings = Settings(
        gateway_api_key="unused",  # pyright: ignore[reportArgumentType]
        database_url=url,
        lease_s=1.0,
        retry_backoff_s=0,
        poll_s=0.01,
    )
    args = argparse.Namespace(stages=["draft"], concurrency=1, drain=False)
    try:
        asyncio.run(cli._worker(settings, args))
    except asyncio.CancelledError:
        sys.exit(143)


if __name__ == "__main__":
    main(sys.argv[1])
