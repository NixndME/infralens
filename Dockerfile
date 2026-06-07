# ── Build stage ───────────────────────────────────────────────────────────────
FROM python:3.11-slim AS builder
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends gcc && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Runtime stage ─────────────────────────────────────────────────────────────
FROM python:3.11-slim
LABEL maintainer="HPE Morpheus Presales"
LABEL description="InfraLens v5.0"
LABEL version="5.0.0"

RUN useradd -m -u 1000 morpheus
WORKDIR /app
COPY --from=builder /install /usr/local
COPY app/ ./app/
RUN mkdir -p app/static && chown -R morpheus:morpheus /app

USER morpheus
EXPOSE 8743

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8743/api/health')" || exit 1

CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8743", \
     "--workers", "2", \
     "--timeout-keep-alive", "1800", \
     "--timeout-graceful-shutdown", "30", \
     "--h11-max-incomplete-event-size", "16384"]
