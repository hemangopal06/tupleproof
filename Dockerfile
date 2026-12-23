FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml README.md uv.lock ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable --extra server --extra mysql --extra mcp

FROM python:3.13-slim
RUN useradd --system --uid 10001 --no-create-home tupleproof
WORKDIR /app
COPY --from=build --chown=root:root /app/.venv ./.venv
COPY --from=web --chown=root:root /web/dist ./web
COPY alembic.ini ./
COPY migrations ./migrations
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    TUPLEPROOF_WEB_DIR=/app/web
USER tupleproof
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s \
  CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"]
CMD ["tupleproof", "serve", "--host", "0.0.0.0", "--port", "8000"]
