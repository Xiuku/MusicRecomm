FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Install ffmpeg (with libmp3lame) for 15-second chorus preview trimming + TLS CA certificates
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv/app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app

# Run FastAPI container as an unprivileged non-root user
RUN useradd --create-home --shell /bin/bash appuser && chown -R appuser:appuser /srv/app
USER appuser

EXPOSE 8000

# Bind Render's dynamic $PORT and trust reverse-proxy forwarded headers
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
