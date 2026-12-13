"""Thresholds apply at generation boundaries, using committed provider usage."""
from threading import RLock


class BudgetReached(RuntimeError):
    pass


class Budget:
    def __init__(self, *, token_limit=0, turn_limit=0, token_threshold=0, turn_threshold=0):
        self._lock = RLock()
        self.limits = dict(token_limit=token_limit, turn_limit=turn_limit,
                           token_threshold=token_threshold, turn_threshold=turn_threshold)
        if any(type(n) is not int or not 0 <= n <= 2147483647 for n in self.limits.values()):
            raise ValueError("Context settings must be nonnegative integers.")
        if (token_limit and token_threshold >= token_limit) or (turn_limit and turn_threshold >= turn_limit):
            raise ValueError("Set the maintenance warning below the corresponding limit.")
        self.reset(0)

    def reset(self, epoch):
        with self._lock:
            self.epoch = epoch
            self.turns = 0
            self.tokens = None
            self._overflow = False

    def overflow(self):
        with self._lock:
            self._overflow = True

    def record(self, epoch, response):
        with self._lock:
            if epoch != self.epoch:
                self.reset(epoch)
            if response is None:
                return
            self.turns += 1
            prompt, completion = response.get("prompt_tokens"), response.get("completion_tokens")
            self.tokens = (prompt + completion if type(prompt) is int and type(completion) is int else None)

    def status(self):
        with self._lock:
            def reached(level):
                return any(self.limits[key] and value is not None and value >= self.limits[key]
                           for key, value in (("token_" + level, self.tokens), ("turn_" + level, self.turns)))
            blocked = self._overflow or reached("limit")
            return dict(turns=self.turns, tokens=self.tokens, blocked=blocked,
                        due=blocked or reached("threshold"), **self.limits)

    def check(self, epoch):
        with self._lock:
            if epoch != self.epoch:
                self.reset(epoch)
            if self.status()["blocked"]:
                raise BudgetReached("Context limit reached. Reset context to continue.")
