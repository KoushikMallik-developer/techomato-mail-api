# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN groupadd --system --gid 10001 tmail && useradd --system --uid 10001 --gid tmail --no-create-home tmail

FROM base AS deps
COPY requirements.txt .
RUN pip install -r requirements.txt

# --- dev / test image: adds test tooling, code is bind-mounted by compose ---
FROM deps AS dev
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY . .
USER tmail
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]

# --- production image ---
FROM deps AS prod
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
USER tmail
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/live', timeout=3).status == 200 else 1)"
# --proxy-headers: X-Forwarded-For is trusted only from FORWARDED_ALLOW_IPS (Traefik's fixed address in
# docker-compose.prod.yml); anyone else's header is ignored.
ENV FORWARDED_ALLOW_IPS=127.0.0.1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--no-server-header"]
