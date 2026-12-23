# syntax=docker/dockerfile:1

ARG PYTHON_VERSION=3.12

# ---------- 1. build ----------
FROM python:${PYTHON_VERSION}-slim-trixie AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /bin/uv

# Copy instead of linking: the uv cache does not reach the final image.
# No Python downloads: the runtime stage only has the image's interpreter.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Dependencies go first so this layer is reused while uv.lock does not change.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-default-groups --no-install-project

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-default-groups

# ---------- 2. runtime ----------
FROM python:${PYTHON_VERSION}-slim-trixie AS runtime

# Upgrade: Debian publishes security fixes before the base image is rebuilt.
# No pip: the service does not need it, and it would help an intruder.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip \
    && groupadd --system app \
    && useradd --system --gid app --no-create-home app

WORKDIR /app
# Owned by root, so the user that runs the service cannot change the code.
COPY --from=build /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app
EXPOSE 8000

# The slim image has no curl.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT:-8000}/api/v1/health', timeout=4)"

# The platform may choose the port. `exec` lets uvicorn receive the stop signal.
# No proxy headers: only CLIENT_IP_HEADER decides which header gives the client IP.
CMD ["sh", "-c", "exec uvicorn docustruct.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log --no-proxy-headers"]
