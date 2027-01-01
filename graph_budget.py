import threading
import time

from rerank import REQUEST_INTERVAL_SECONDS


class BudgetStopped(ValueError):
    """A request was cancelled before admission to the model API."""


class GraphRequestBudget:
    """Synchronize request admission, pacing and cancellation across workers."""

    def __init__(self, max_requests=5, interval_seconds=REQUEST_INTERVAL_SECONDS, clock=None, max_output_tokens=4096):
        if max_requests < 0 or interval_seconds < 0 or max_output_tokens < 0:
            raise ValueError("Request limits and intervals cannot be negative.")
        self.max_requests = max_requests
        self.max_output_tokens = max_output_tokens
        self.output_tokens_used = 0
        self.interval_seconds = interval_seconds
        self.used = 0
        self.last_request_at = None
        self._clock = clock or time.monotonic
        self._condition = threading.Condition()
        self._stopped = False
        self._stages = {}

    @property
    def stopped(self):
        with self._condition:
            return self._stopped

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def for_stage(self, name, output_token_cap=0):
        with self._condition:
            if name not in self._stages:
                self._stages[name] = StageRequestBudget(self, output_token_cap)
            elif self._stages[name].output_token_cap != output_token_cap:
                raise ValueError("A stage cannot change its configured output allowance.")
            return self._stages[name]

    def _reserve(self, stage):
        with self._condition:
            while True:
                if self._stopped:
                    raise BudgetStopped("Request cancelled before starting because the run stopped.")
                if stage.used >= stage.max_requests:
                    raise ValueError("This graph stage has already used its one request.")
                if self.used >= self.max_requests:
                    raise ValueError(f"Generation request budget exhausted ({self.max_requests}).")
                if self.output_tokens_used + stage.output_token_cap > self.max_output_tokens:
                    raise ValueError("Run output-token allowance exhausted.")
                now = self._clock()
                delay = 0 if self.last_request_at is None else self.interval_seconds - (now - self.last_request_at)
                if delay > 0:
                    # Waiting releases the lock so stop() can wake every waiter.
                    self._condition.wait(timeout=delay)
                    continue
                self.used += 1
                stage.used += 1
                self.output_tokens_used += stage.output_token_cap
                self.last_request_at = now
                self._condition.notify_all()
                return


class StageRequestBudget:
    """Present the existing agents with a counter local to their stage."""

    def __init__(self, parent, output_token_cap=0):
        if output_token_cap < 0:
            raise ValueError("Output allowance cannot be negative.")
        self.parent = parent
        self.max_requests = 1
        self.used = 0
        self.output_token_cap = output_token_cap
        self.input_chars = None
        self.token_usage = {}

    def prepare(self, prompt, output_token_cap):
        if output_token_cap != self.output_token_cap:
            raise ValueError("Request output cap does not match its reserved stage allowance.")
        self.input_chars = len(prompt)

    def record_usage(self, usage):
        self.token_usage = dict(usage)

    def reserve(self):
        self.parent._reserve(self)  # pylint: disable=protected-access  # Coordinated budget internals.


class SequentialRunBudget:
    """Add output allowances and stage counters to the existing paced budget."""

    def __init__(self, request_budget, max_output_tokens=4096):
        if max_output_tokens < 0:
            raise ValueError("Output allowance cannot be negative.")
        self.request_budget = request_budget
        self.max_requests = request_budget.max_requests
        self.interval_seconds = request_budget.interval_seconds
        self.max_output_tokens = max_output_tokens
        self.output_tokens_used = 0
        self.stopped = False

    @property
    def used(self):
        return self.request_budget.used

    def stop(self):
        self.stopped = True

    def for_stage(self, name, output_token_cap=0):  # pylint: disable=unused-argument  # Shared budget interface.
        return StageRequestBudget(self, output_token_cap)

    def _reserve(self, stage):
        if self.stopped:
            raise BudgetStopped("Request cancelled before starting because the run stopped.")
        if stage.used:
            raise ValueError("This stage has already used its one request.")
        if self.output_tokens_used + stage.output_token_cap > self.max_output_tokens:
            raise ValueError("Run output-token allowance exhausted.")
        self.request_budget.reserve()
        stage.used += 1
        self.output_tokens_used += stage.output_token_cap
