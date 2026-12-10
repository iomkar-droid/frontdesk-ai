"""Phone handoff. StubDialer simulates calls. TODO paid tier: TwilioDialer with the same dial() signature."""
import random

from frontdesk.settings import cfg


class StubDialer:
    def __init__(self, p: float | None = None, seed: int | None = None):
        self.p = cfg("handoff")["pickup_probability"] if p is None else p
        self.rng = random.Random(seed)

    def dial(self, number: str, timeout: int) -> bool:
        return self.rng.random() < self.p
