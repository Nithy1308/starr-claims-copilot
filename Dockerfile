FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# OCR engine for scanned documents (tesseract binary). The application degrades
# gracefully to a local vision LLM or returns an explicit "unreadable" warning.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY policies ./policies
COPY evals ./evals
COPY scripts ./scripts

RUN useradd --create-home --uid 10001 starr \
    && mkdir -p /app/data \
    && chown -R starr:starr /app
USER starr

ENV DATA_DIR=/app/data \
    WORKER_ENABLED=true \
    PORT=8000

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8000}/healthz" || exit 1

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
