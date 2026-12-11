"""Le vrai processus serveur : journaux JSON, audit sur la sortie standard, arrêt propre."""

import json
import os
import signal
import socket
import subprocess
import sys
import time

import httpx


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_server_logs_json_audits_on_stdout_and_stops_cleanly(tmp_path):
    port = free_port()
    env = {
        "PATH": os.environ["PATH"],
        "KUBE_MODE": "fake",
        "PORT": str(port),
        "HOME": str(tmp_path),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "k3s_ai_ops.cli", "serve", "--transport", "http"],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if httpx.get(f"{base}/readyz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_nodes", "arguments": {}},
        }
        headers = {"accept": "application/json, text/event-stream"}
        assert httpx.post(f"{base}/mcp", json=call, headers=headers).status_code == 200
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=15)
    finally:
        process.kill()

    # uvicorn finit les requêtes, ferme l'appli, puis se renvoie le signal reçu.
    assert process.returncode in (0, -signal.SIGTERM)
    audit = [json.loads(line) for line in out.splitlines()]  # rien d'autre sur la sortie standard
    assert [(e["tool"], e["outcome"]) for e in audit] == [("list_nodes", "ok")]
    journal = [json.loads(line) for line in err.splitlines()]  # chaque ligne est du JSON
    messages = [e["message"] for e in journal]
    assert "démarrage" in messages and any("arrêt propre" in m for m in messages)
    assert list(tmp_path.iterdir()) == []  # rien n'est écrit sur le disque
