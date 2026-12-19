"""Request pacing for the sequential YouTube digest."""

import time


def pace_youtube(_request: object) -> None:
    # One video can require several HTTP calls. Pause at the transport boundary
    # so redirects, fast failures and the transition from feeds to captions count.
    time.sleep(5)
