"""Scripted provider for deterministic tests of failover and verification."""

from collections import defaultdict, deque

from .base import ACCEPTED, AttemptResult, BatchResult, Provider


class SimulatedProvider(Provider):
    """Returns the results queued for its name; accepts when the queue is empty."""

    # name -> queue of results (a result name or an AttemptResult)
    plan = defaultdict(deque)
    # name -> queue of verify() answers (True, False or None)
    verify_plan = defaultdict(deque)
    # Every message handed to a simulated provider: (name, outgoing, timeout)
    sent = []
    # name -> queue of batch answers: a result name, a BatchResult, or a list
    # with one result per message.
    batch_plan = defaultdict(deque)
    # Every batch handed to a simulated provider: (name, outgoings, key)
    batches = []

    def __init__(self, name, config=None):
        super().__init__(name, config)
        # Batches are off unless the test asks for them with "batch_size".
        self.batch_limit = int(self.config.get("batch_size", 0))
        self.batch_replay_safe = bool(self.config.get("batch_replay_safe", False))
        self.batch_max_bytes = self.config.get("batch_max_bytes")

    @classmethod
    def reset(cls):
        cls.plan.clear()
        cls.verify_plan.clear()
        cls.sent.clear()
        cls.batch_plan.clear()
        cls.batches.clear()

    @classmethod
    def script_batch(cls, name, *answers):
        cls.batch_plan[name].extend(answers)

    def _item(self, result, index):
        if isinstance(result, AttemptResult):
            return result
        if result == ACCEPTED:
            return AttemptResult(ACCEPTED, message_id=f"{self.name}-b{len(self.batches)}-{index}")
        return AttemptResult(
            result, error_type="Simulated", error_detail=f"simulated {result}", raw="{}"
        )

    def send_batch(self, outgoings, key, timeout):
        type(self).batches.append((self.name, list(outgoings), key))
        queue = type(self).batch_plan[self.name]
        answer = queue.popleft() if queue else ACCEPTED
        if isinstance(answer, BatchResult):
            return answer
        if isinstance(answer, (list, tuple)):
            items = [self._item(r, i) for i, r in enumerate(answer)]
            return BatchResult(ACCEPTED, items=items)
        if answer == ACCEPTED:
            items = [self._item(ACCEPTED, i) for i in range(len(outgoings))]
            return BatchResult(ACCEPTED, items=items)
        return BatchResult(answer, error_type="Simulated", error_detail=f"simulated {answer}")

    @classmethod
    def script(cls, name, *results):
        cls.plan[name].extend(results)

    @classmethod
    def script_verify(cls, name, *answers):
        cls.verify_plan[name].extend(answers)

    def send(self, outgoing, timeout):
        type(self).sent.append((self.name, outgoing, timeout))
        queue = type(self).plan[self.name]
        result = queue.popleft() if queue else ACCEPTED
        if isinstance(result, AttemptResult):
            return result
        if result == ACCEPTED:
            return AttemptResult(ACCEPTED, message_id=f"{self.name}-{len(self.sent)}")
        return AttemptResult(
            result, error_type="Simulated", error_detail=f"simulated {result}", raw="{}"
        )

    def verify(self, delivery, options=None, build_outgoing=None, timeout=None):
        queue = type(self).verify_plan[self.name]
        return queue.popleft() if queue else None
