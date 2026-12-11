"""Faux LLM déterministe : mêmes entrées, mêmes sorties, sans GPU ni réseau.

Il choisit un outil par mots-clés, puis résume le résultat par un gabarit.
Il sert aux tests et à la démo ; il ne prétend pas raisonner.
"""

import json
import re
from typing import Any

_NAMESPACE = re.compile(r"namespace\s+([a-z0-9-]+)")
_SCALE = re.compile(r"(?:passe[rz]?|mets?|mettre)\s+([a-z0-9-]+)\s+à\s+(\d+)")
_RESTART = re.compile(r"redémarre[rz]?\s+([a-z0-9-]+)")
_ROLLBACK = re.compile(r"annule[rz]?\s+(?:l'action\s+)?([0-9a-f]{12})")


def choose_tool(question: str) -> tuple[str, dict[str, Any]]:
    q = question.lower()
    found = _NAMESPACE.search(q)
    namespace = found.group(1) if found else "demo"
    if m := _ROLLBACK.search(q):
        return "rollback_action", {"audit_id": m.group(1)}
    if m := _SCALE.search(q):
        return "scale_workload", {
            "namespace": namespace,
            "name": m.group(1),
            "replicas": int(m.group(2)),
        }
    if m := _RESTART.search(q):
        return "restart_workload", {"namespace": namespace, "name": m.group(1)}
    if "isole" in q or "networkpolicy" in q:
        return "apply_network_policy", {"namespace": namespace}
    if any(word in q for word in ("sécurité", "securite", "posture")):
        return "audit_security", {"namespace": namespace}
    if any(word in q for word in ("ressource", "requests", "limits", "optimis", "recommand")):
        return "recommend_resources", {"namespace": namespace}
    return "diagnose_namespace", {"namespace": namespace}


def summarize(tool: str, result: dict[str, Any]) -> str:
    if result.get("error"):
        return f"L'outil {tool} a refusé : {result['error']}"
    if result.get("status") == "confirmation_requise":
        plan = result["plan"]
        lines = [f"Plan prêt, rien n'est modifié : {plan['summary']}"]
        lines += [f"  Attention : {w}" for w in plan["warnings"]]
        lines.append("Il attend votre confirmation.")
        return "\n".join(lines)
    if tool == "diagnose_namespace":
        if result["healthy"]:
            return f"Namespace {result['namespace']} : {result['pods']} pods, aucun problème."
        lines = [f"Namespace {result['namespace']} : {len(result['findings'])} problème(s)."]
        for f in result["findings"]:
            lines.append(f"- [{f['code']}] {f['target']} : {f['message']}")
            lines.append(f"  Piste : {f['suggestion']}")
        for pod, logs in result["logs"].items():
            if logs.strip():
                lines.append(f"- Dernière ligne de logs de {pod} : {logs.strip().splitlines()[-1]}")
        if result.get("logs_note"):
            lines.append(f"- Logs non lus : {result['logs_note']}")
        return "\n".join(lines)
    if tool == "audit_security":
        lines = [f"Audit de sécurité : {len(result['issues'])} constat(s)."]
        lines += [f"- [{i['severity']}] {i['target']} : {i['message']}" for i in result["issues"]]
        return "\n".join(lines)
    if tool == "recommend_resources":
        lines = ["Recommandations de ressources :"]
        for r in result["recommendations"]:
            if r.get("proposed"):
                lines.append(
                    f"- {r['name']}/{r['container']} : {json.dumps(r['proposed'])} "
                    f"(confiance {r['confidence']}). {r['reason']}"
                )
        return "\n".join(lines)
    return json.dumps(result, ensure_ascii=False)


class MockLLM:
    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        last = messages[-1]
        if last["role"] == "tool":
            return {
                "role": "assistant",
                "content": summarize(last["name"], json.loads(last["content"])),
            }
        name, args = choose_tool(last["content"])
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }
        return {"role": "assistant", "content": None, "tool_calls": [call]}
