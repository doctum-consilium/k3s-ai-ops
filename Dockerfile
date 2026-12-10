# Construction : dépendances figées par uv.lock, sans outils de développement.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.14 /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# Exécution : utilisateur non root, rien d'autre que l'environnement Python.
FROM python:3.12-slim
RUN useradd --uid 10001 --no-create-home app
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    HOST=0.0.0.0 \
    PORT=8080 \
    AUDIT_LOG_PATH=/var/log/k3s-ai-ops/audit.jsonl
USER 10001
EXPOSE 8080
ENTRYPOINT ["k3s-ai-ops", "serve", "--transport", "http"]
