# syntax=docker/dockerfile:1

FROM node:20-alpine AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md ./
COPY src ./src
COPY --from=frontend /frontend/dist ./frontend/dist

RUN useradd --uid 10001 --create-home bodhan \
    && mkdir -p /work/tmp \
    && chown -R bodhan:bodhan /app /work

USER bodhan
WORKDIR /app
EXPOSE 8000
ENTRYPOINT ["python", "-m", "bodhan_dub.service.small"]
