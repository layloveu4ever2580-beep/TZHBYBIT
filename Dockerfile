# ---- Stage 1: build the React dashboard --------------------------------------
FROM node:20-alpine AS frontend

WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci || npm install
COPY frontend/ ./
# vite.config.js writes to ../backend/dist
RUN npm run build

# ---- Stage 2: Flask API + built dashboard ------------------------------------
FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=5001 \
    DB_PATH=/data/trades.db

WORKDIR /app

COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ ./
COPY --from=frontend /app/backend/dist ./dist

RUN mkdir -p /data && \
    adduser --disabled-password --gecos "" --uid 10001 bot && \
    chown -R bot:bot /app /data
USER bot

VOLUME ["/data"]
EXPOSE 5001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/health\").read()"

# Single worker: the position monitor thread and the in-process SQLite state
# must not be duplicated across workers.
CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 120 main:app"]
