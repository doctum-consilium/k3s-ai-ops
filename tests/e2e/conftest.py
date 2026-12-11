"""Commun aux tests de bout en bout : accès au cluster k3d, et garde contre tout autre.

Les tests n'utilisent que le fichier .kube/demo.yaml du dépôt (ou celui que KUBECONFIG
désigne), et refusent de tourner si le contexte n'est pas un cluster k3d. Ils ne
retombent jamais sur le kubeconfig de la personne qui les lance.
"""

import os
import subprocess
from pathlib import Path

import pytest
from mcp import Client

from k3s_ai_ops.llm.agent import tool_result

ROOT = Path(__file__).parents[2]
MCP_URL = os.environ.get("MCP_URL", "http://localhost:8080/mcp")
BASE_URL = MCP_URL.removesuffix("/mcp")
SERVICE_ACCOUNT = "system:serviceaccount:k3s-ai-ops:k3s-ai-ops"
KUBECONFIG = os.environ.get("KUBECONFIG") or str(ROOT / ".kube" / "demo.yaml")


def kubectl(*args: str) -> str:
    result = subprocess.run(
        ["kubectl", "--kubeconfig", KUBECONFIG, *args], capture_output=True, text=True, check=False
    )
    return (result.stdout + result.stderr).strip()


@pytest.fixture(scope="session", autouse=True)
def only_a_k3d_cluster():
    context = kubectl("config", "current-context")
    if not context.startswith("k3d-"):
        pytest.exit(
            f"refus : le contexte est « {context} », un cluster k3d est attendu", returncode=1
        )


def can_i(verb: str, resource: str, namespace: str | None = None) -> str:
    """`pods/log` désigne la sous-ressource : écrit tel quel, kubectl y lirait un pod
    nommé « log »."""
    resource, _, subresource = resource.partition("/")
    extra = [f"--subresource={subresource}"] if subresource else []
    scope = ["-n", namespace] if namespace else ["--all-namespaces"]
    return kubectl("auth", "can-i", verb, resource, *extra, f"--as={SERVICE_ACCOUNT}", *scope)


def jsonpath(kind: str, name: str, path: str, namespace: str = "demo") -> str:
    return kubectl("-n", namespace, "get", kind, name, "-o", f"jsonpath={path}")


async def call(client: Client, tool: str, **args):
    return tool_result(await client.call_tool(tool, args))
