FROM python:3.15.0-alpine@sha256:2699b90f4d562a22e2dd076c82f964032f64814204bff36d271a54ba4cc2c7e2 AS python-builder

COPY --from=ghcr.io/astral-sh/uv:0.13.4@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b /uv /uvx /bin/

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/venv \
    UV_PYTHON_PREFERENCE=only-system \
    VIRTUAL_ENV=/venv

WORKDIR /app

# Install dependencies first so lockfile changes alone invalidate this layer.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock,ro \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml,ro \
    uv sync --frozen --no-dev --no-install-project

COPY ./src ./LICENSE ./README.md ./pyproject.toml /app/

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock,ro \
    uv sync --frozen --no-dev && \
    find /venv -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null

FROM --platform=$BUILDPLATFORM node:26.12.1-alpine@sha256:9bd229b644e391df00fb989efa732335aefc6170a05d8c163c5c8ca9870da401 AS node-builder

WORKDIR /app

ENV CI=1 \
    PNPM_HOME=/pnpm \
    PNPM_STORE_DIR=/pnpm/store
ENV PATH="$PNPM_HOME:$PATH"

RUN npm install -g pnpm@12.14.0

RUN --mount=type=bind,source=frontend/pnpm-lock.yaml,target=/app/pnpm-lock.yaml,ro \
    --mount=type=bind,source=frontend/package.json,target=/app/package.json,ro \
    --mount=type=cache,id=pnpm-store,target=/pnpm/store \
    pnpm install --frozen-lockfile

COPY ./frontend /app

RUN pnpm build

FROM python:3.15.0-alpine@sha256:2699b90f4d562a22e2dd076c82f964032f64814204bff36d271a54ba4cc2c7e2

RUN apk add --no-cache shadow su-exec tzdata

LABEL maintainer="Elias Benbourenane <eliasbenbourenane@gmail.com>" \
    org.opencontainers.image.title="AniBridge" \
    org.opencontainers.image.description="The smart way to keep your anime lists perfectly synchronized." \
    org.opencontainers.image.authors="Elias Benbourenane <eliasbenbourenane@gmail.com>" \
    org.opencontainers.image.url="https://anibridge.eliasbenb.dev" \
    org.opencontainers.image.documentation="https://anibridge.eliasbenb.dev" \
    org.opencontainers.image.source="https://github.com/anibridge/anibridge" \
    org.opencontainers.image.licenses="MIT"

ENV PATH=/venv/bin:$PATH \
    PYTHONMALLOC=malloc \
    PYTHONUNBUFFERED=1 \
    PYTHON_JIT=1 \
    PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    AB_DATA_PATH=/config

WORKDIR /app

# Runtime payload only — avoid shipping frontend sources / tooling via COPY .
COPY ./main.py ./pyproject.toml ./alembic.ini /app/
COPY ./src /app/src
COPY ./alembic /app/alembic
COPY ./.git /app/.git
COPY ./scripts/docker_init.sh /init

COPY --from=python-builder /venv /venv
COPY --from=node-builder /app/build /app/frontend/build

RUN mkdir -p /config

VOLUME ["/config"]

EXPOSE 4848

ENTRYPOINT ["/init"]
CMD ["python", "/app/main.py"]
