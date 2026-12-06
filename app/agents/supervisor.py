"""Supervisor skeleton.

Phase 0 routes with keywords so the end-to-end path can be tested. Phase 2 replaces `route`
with a LangGraph graph using the Fast model profile; the run() contract stays the same.
"""

from pydantic import BaseModel

from app.agents.base import AgentContext, AgentRequest, AgentResult, BaseAgent
from app.agents.specialists import ALL_AGENTS

_KEYWORDS: dict[str, tuple[str, ...]] = {
    "task": ("task", "todo", "remind", "deadline", "schedule", "agenda"),
    "notification": ("alert", "notify", "notification", "quiet hours", "whatsapp"),
    "weather": ("weather", "rain", "forecast", "temperature", "umbrella"),
    "email": ("email", "inbox", "gmail", "outlook", "reply", "mail"),
    "news": ("news", "headline", "digest", "article"),
    "travel": ("trip", "travel", "itinerary", "flight", "hotel", "holiday", "vacation"),
    "health": ("health", "water", "drank", "sleep", "slept", "workout", "exercise", "medicine",
               "pill", "doctor", "meal"),
}


class SupervisorResponse(BaseModel):
    routed_to: list[str]
    results: list[AgentResult]


class Supervisor:
    def __init__(self, agents: list[BaseAgent] | None = None) -> None:
        instances = agents or [cls() for cls in ALL_AGENTS]
        self.agents: dict[str, BaseAgent] = {a.name: a for a in instances}

    def route(self, text: str) -> list[str]:
        lowered = text.lower()
        return [name for name, words in _KEYWORDS.items()
                if name in self.agents and any(w in lowered for w in words)]

    async def run(self, ctx: AgentContext, text: str) -> SupervisorResponse:
        names = self.route(text)
        request = AgentRequest(user_id=ctx.user_id, intent=text)
        # One AsyncSession can't run queries concurrently, so agents run in turn for now.
        # Phase 2 gives each parallel branch its own session.
        results = [await self.agents[n].execute(request, ctx) for n in names]
        return SupervisorResponse(routed_to=names, results=results)
