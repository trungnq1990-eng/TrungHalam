# Stage 1: Builder
FROM python:3.12-slim AS builder

WORKDIR /build
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# Stage 2: Non-root Runtime
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PORT=8080

# Tạo user non-root UID 10001 chuẩn bảo mật Cloud Run
RUN groupadd --gid 10001 appgroup && \
    useradd --uid 10001 --gid 10001 --shell /bin/false --create-home appuser

COPY --from=builder /install /usr/local
COPY --chown=appuser:appgroup src/ /app/src/
COPY --chown=appuser:appgroup scripts/ /app/scripts/
COPY --chown=appuser:appgroup config/ /app/config/
COPY --chown=appuser:appgroup AGENTS.md /app/AGENTS.md

USER 10001

EXPOSE 8080
CMD ["python", "/app/src/secure_genkit_a2a_server.py"]