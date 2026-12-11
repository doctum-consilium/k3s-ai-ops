"""Ligne de commande : `serve` (serveur MCP), `ask` (une question), `chat`, `demo`."""

import argparse
import asyncio
import json
import os
import sys
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from . import logs
from .config import Settings
from .llm.agent import Agent, Turn
from .llm.client import LLM, OpenAICompatibleLLM
from .llm.mock import MockLLM
from .ops import build_ops
from .server import build_http_app, build_server

DEMO_QUESTIONS = [
    "Pourquoi le namespace demo est-il en panne ?",
    "Quelles ressources recommandes-tu pour le namespace demo ?",
    "Fais un audit de sécurité du namespace demo",
    "Passe api à 3 réplicas dans le namespace demo",
]


def build_llm(settings: Settings) -> LLM:
    if settings.llm_mode == "mock":
        return MockLLM()
    return OpenAICompatibleLLM(settings.llm_base_url, settings.llm_model, settings.llm_api_key)


def show_plan(pending: dict[str, Any]) -> None:
    plan = pending["plan"]
    print("\n--- Plan à confirmer ---")
    print(f"Action  : {pending['tool']} {json.dumps(pending['args'], ensure_ascii=False)}")
    print(f"Avant   : {json.dumps(plan['before'], ensure_ascii=False)}")
    print(f"Après   : {json.dumps(plan['after'], ensure_ascii=False)}")
    for warning in plan["warnings"]:
        print(f"Attention : {warning}")
    print(f"Empreinte : {pending['fingerprint']} (jeton valable {pending['expires_in_seconds']} s)")


async def handle(agent: Agent, question: str, confirm: str) -> Turn:
    """`confirm` : « oui », « non » ou « demander »."""
    print(f"\n> {question}")
    turn = await agent.ask(question)
    for name, args in turn.calls:
        print(f"  [outil] {name} {json.dumps(args, ensure_ascii=False)}")
    print(turn.answer)
    for pending in turn.pending:
        show_plan(pending)
        accepted = confirm == "oui" or (
            confirm == "demander" and input("Confirmer ? [o/N] ").strip().lower() in ("o", "oui")
        )
        if not accepted:
            print("Non confirmé : rien n'a été modifié.")
            continue
        result = await agent.confirm(pending["token"])
        print(f"Résultat : {json.dumps(result, ensure_ascii=False)}")
    return turn


def remote(url: str, token: str = "") -> Any:
    """Cible d'un client MCP distant ; avec un jeton, chaque requête porte l'en-tête Bearer."""
    if not token:
        return url
    http = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=httpx2.Timeout(30, read=300)
    )
    return streamable_http_client(url, http_client=http)


async def run_agent(settings: Settings, url: str | None, questions: list[str] | None, confirm: str):
    target: Any = remote(url, settings.mcp_auth_token) if url else build_server(build_ops(settings))
    async with Client(target) as client:
        agent = Agent(build_llm(settings), client)
        if questions is not None:
            for question in questions:
                await handle(agent, question, confirm)
            return
        print("k3s-ai-ops — posez une question (Ctrl-D pour quitter).")
        while True:
            try:
                question = input("\n? ").strip()
            except EOFError:
                return
            if question:
                await handle(agent, question, "demander")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="k3s-ai-ops", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="lance le serveur MCP")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    for name, text in (("ask", "pose une question à l'agent"), ("chat", "dialogue avec l'agent")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--url", help="serveur MCP distant, ex. http://localhost:8080/mcp")
        if name == "ask":
            p.add_argument("question")
            p.add_argument("--yes", action="store_true", help="confirme les plans sans demander")
    sub.add_parser("demo", help="scénario complet sur un faux cluster, sans GPU ni réseau")
    args = parser.parse_args(argv)

    if args.command == "demo":
        os.environ.update(
            KUBE_MODE="fake", LLM_MODE="mock", WRITE_NAMESPACES="demo", LOG_NAMESPACES="demo"
        )
        asyncio.run(run_agent(Settings(), None, DEMO_QUESTIONS, "oui"))
        return
    settings = Settings()
    if args.command == "serve":
        logs.configure(settings.log_format)
        if args.transport == "stdio":
            # La sortie standard porte le protocole MCP : l'audit va sur la sortie d'erreur.
            build_server(build_ops(settings)).run("stdio")
        else:
            import uvicorn

            ops = build_ops(settings, audit_stream=sys.stdout)
            uvicorn.run(
                build_http_app(ops, settings),
                host=settings.host,
                port=settings.port,
                log_config=None,  # nos journaux JSON, pas le format d'uvicorn
                access_log=False,  # les sondes écriraient une ligne toutes les 10 s
                timeout_graceful_shutdown=10,  # SIGTERM : finir les requêtes en cours
            )
    elif args.command == "ask":
        confirm = "oui" if args.yes else "non"
        asyncio.run(run_agent(settings, args.url, [args.question], confirm))
    else:
        asyncio.run(run_agent(settings, args.url, None, "demander"))


if __name__ == "__main__":
    sys.exit(main())
