from app.agent.graph import Generation
from app.handoff.policy import LLMOutput
from app.handoff.queue import EnqueueResult

PERSISTENT = "I don't want a bot, get me a person"  # refuses the bot => honoured immediately, no triage
PAY = "You can be paid via UPI, PayPal, Wise or AirTM once your balance reaches $10."


def gen(answer=PAY, decision="RESOLVE", confidence=0.9, grounded=True) -> Generation:
    return Generation(output=LLMOutput(answer=answer, decision=decision, reason_code="x", confidence=confidence),
                      grounded=grounded, best_distance=0.2 if grounded else 0.9, sources=["https://www.mytronlabs.com/faq"],
                      tokens_in=100, tokens_out=20)


class FakeRag:
    """Stands in for app.agent.graph.generate."""
    def __init__(self):
        self.result = gen()
        self.calls: list[tuple[list, str]] = []
        self.hook = None  # optional async callback run mid-generation

    async def __call__(self, history, text):
        self.calls.append((history, text))
        if self.hook:
            await self.hook()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeQueue:
    def __init__(self, ok=True, online=True, raises=False):
        self.ok, self.online, self.raises, self.calls = ok, online, raises, []

    async def enqueue(self, conv_ref, channel, priority, reason):
        self.calls.append((channel, priority, reason))
        if self.raises:
            raise RuntimeError("queue down")
        return EnqueueResult(ok=self.ok, staff_online=self.online)
