"""Petit agent : un LLM qui appelle les outils du serveur MCP.

Garde-fou propre à l'agent : le modèle ne reçoit ni l'outil `confirm_action`
ni les jetons. Seul l'humain confirme, par un autre canal (la ligne de commande).
"""

import json
from dataclasses import dataclass, field
from typing import Any

from mcp import Client

from .client import LLM

CONFIRM_TOOL = "confirm_action"
MAX_STEPS = 6
SYSTEM_PROMPT = (
    "Tu es un assistant d'exploitation Kubernetes (k3s). Réponds en français, brièvement, "
    "en t'appuyant uniquement sur les résultats des outils. Une écriture rend un plan : "
    "présente-le, l'utilisateur confirmera lui-même."
)


@dataclass
class Turn:
    answer: str
    pending: list[dict[str, Any]] = field(default_factory=list)  # plans à confirmer
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def tool_result(result: Any) -> dict[str, Any]:
    """Contenu d'un résultat MCP, erreurs comprises."""
    if result.is_error:
        return {"error": " ".join(getattr(c, "text", "") for c in result.content)}
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


class Agent:
    def __init__(self, llm: LLM, client: Client):
        self.llm = llm
        self.client = client

    async def ask(self, question: str) -> Turn:
        listed = await self.client.list_tools()
        tools = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.input_schema,
                },
            }
            for t in listed.tools
            if t.name != CONFIRM_TOOL
        ]
        allowed = {t["function"]["name"] for t in tools}
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ]
        turn = Turn(answer="")
        for _ in range(MAX_STEPS):
            message = self.llm.chat(messages, tools)
            messages.append(message)
            calls = message.get("tool_calls") or []
            if not calls:
                turn.answer = message.get("content") or ""
                return turn
            for call in calls:
                name = call["function"]["name"]
                args = json.loads(call["function"]["arguments"] or "{}")
                if name not in allowed:
                    result = {"error": f"Outil « {name} » non disponible pour l'agent."}
                else:
                    result = tool_result(await self.client.call_tool(name, args))
                    turn.calls.append((name, args))
                if result.get("status") == "confirmation_requise":
                    turn.pending.append(result)
                    result = result | {"token": "<remis à l'utilisateur>"}
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": name,
                        "content": json.dumps(result, ensure_ascii=False, default=str),
                    }
                )
        turn.answer = "Arrêt : trop d'étapes sans réponse finale."
        return turn

    async def confirm(self, token: str) -> dict[str, Any]:
        """Appelé par l'humain, jamais par le modèle."""
        return tool_result(await self.client.call_tool(CONFIRM_TOOL, {"token": token}))
