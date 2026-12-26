# Stage 1: build wheels
FROM python:3.12-slim AS builder

WORKDIR /build

COPY pyproject.toml ./
COPY app ./app
COPY sql ./sql
COPY alembic.ini ./
COPY alembic ./alembic

RUN pip install --no-cache-dir --upgrade pip && \
    pip wheel --no-cache-dir --wheel-dir /wheels .

# Stage 2: minimal non-root runtime
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --system jajaki && useradd --system --gid jajaki --create-home jajaki

WORKDIR /app

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

COPY --chown=jajaki:jajaki app ./app
COPY --chown=jajaki:jajaki sql ./sql
COPY --chown=jajaki:jajaki alembic.ini ./
COPY --chown=jajaki:jajaki alembic ./alembic

USER jajaki

EXPOSE 8000

CMD ["uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8000"]
