# syntax=docker/dockerfile:1.7
# ---------------------------------------------------------------------------
# APEX TRADING — trader container.
#
# Multi-stage build:
#   1. "builder" compiles wheels for every dependency (some ML libs have
#      C extensions and need compilers that we don't want in runtime).
#   2. "runtime" installs those wheels into a slim image and runs the
#      trader as a non-root user.
#
# Built for linux/arm64 (Oracle Ampere A1) AND linux/amd64 so the image
# also runs on devs' laptops.
# ---------------------------------------------------------------------------

ARG PYTHON_VERSION=3.12

# --- builder ---------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        build-essential gcc g++ gfortran \
        libffi-dev libssl-dev git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY pyproject.toml ./
RUN pip wheel --wheel-dir=/wheels \
      alpaca-py ccxt \
      "redis[hiredis]" asyncpg \
      aiohttp httpx \
      fastapi "uvicorn[standard]" websockets \
      prometheus-client structlog \
      pydantic pydantic-settings pyyaml \
      tenacity orjson python-dateutil \
      scikit-learn numpy pandas hmmlearn \
      feedparser nltk vaderSentiment \
      python-telegram-bot

# TradingAgents multi-agent layer (optional — bot runs fine without it)
RUN pip wheel --wheel-dir=/wheels \
      yfinance \
      "langchain-anthropic>=0.3.0" \
      "langgraph>=0.2.0" \
      "tradingagents @ git+https://github.com/TauricResearch/TradingAgents.git" \
 || echo "[INFO] TradingAgents wheels skipped — package is optional"


# --- runtime ---------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        libgomp1 ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --create-home --shell /bin/bash apex

COPY --from=builder /wheels /wheels
# Install core packages by name so pip resolves version conflicts instead of
# choking on duplicate wheels (e.g. websockets 15.x vs 16.x built by separate
# pip wheel runs for core deps vs TradingAgents).
RUN pip install --no-index --find-links=/wheels \
      alpaca-py ccxt \
      "redis[hiredis]" asyncpg \
      aiohttp httpx \
      fastapi "uvicorn[standard]" \
      prometheus-client structlog \
      pydantic pydantic-settings pyyaml \
      tenacity orjson python-dateutil \
      scikit-learn numpy pandas hmmlearn \
      feedparser nltk vaderSentiment \
      python-telegram-bot
# TradingAgents layer is optional — install it after core so any websockets
# version conflict only fails this step, not the whole build.
RUN pip install --no-index --find-links=/wheels \
      yfinance langchain-anthropic langgraph tradingagents \
 || echo "[INFO] TradingAgents runtime install skipped — optional"
RUN rm -rf /wheels

WORKDIR /app
COPY --chown=apex:apex . /app

# VADER lexicon (no-op if NLTK absent — our code degrades gracefully)
RUN python -c "import nltk; nltk.download('vader_lexicon', download_dir='/home/apex/nltk_data')" || true \
 && chown -R apex:apex /home/apex/nltk_data 2>/dev/null || true

USER apex
ENV NLTK_DATA=/home/apex/nltk_data

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); sys.exit(0)" \
  || exit 1

EXPOSE 8000 9091
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-u", "main.py", "--mode", "paper"]
