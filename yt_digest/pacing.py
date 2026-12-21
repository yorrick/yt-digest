"""Request pacing for the sequential YouTube digest."""

import time
from asyncio import sleep
from time import monotonic

VIDEO_INTERVAL_SECONDS = 60


async def pace_video(previous_start: float | None) -> float:
    """Space consecutive attempts in this run, counting time already spent on the last video."""
    if previous_start is not None:
        remaining = previous_start + VIDEO_INTERVAL_SECONDS - monotonic()
        if remaining > 0:
            await sleep(remaining)
    return monotonic()


def pace_youtube(_request: object) -> None:
    # One video can require several HTTP calls. Pause at the transport boundary
    # so redirects, fast failures and the transition from feeds to captions count.
    time.sleep(5)
