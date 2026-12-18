FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    DATABASE_PATH=/data/finance.sqlite3 \
    LOG_FORMAT=json

WORKDIR /app
COPY app.py finance.py orchestrator.py README.md ./
COPY web ./web

RUN useradd --create-home --uid 10001 finance \
    && mkdir -p /data \
    && chown -R finance:finance /app /data
USER finance
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health/ready', timeout=2)"
CMD ["python", "app.py"]
