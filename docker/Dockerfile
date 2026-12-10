# The bot's image: one image for every process (engine, guardian, telegram, api) and
# for the operator's commands. Built and run with compose.yaml at the repository root.
# `docker compose build --pull` also brings the base image's security updates.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH

# Dependencies first (they change rarely): exact versions, every file checked against
# its hash, wheels only (nothing is compiled during the build).
COPY docker/requirements.lock /tmp/requirements.lock
RUN python -m venv /opt/venv \
    && pip install --require-hashes --only-binary=:all: -r /tmp/requirements.lock \
    && rm /tmp/requirements.lock

# The bot itself: the package and the testnet smoke test. Configuration, data and
# secrets are not in the image: compose mounts them.
WORKDIR /app
COPY src/ksb /app/ksb
COPY scripts/testnet_smoke.py /app/scripts/testnet_smoke.py
COPY config/settings.example.yaml /app/config/settings.example.yaml
RUN python -m compileall -q /app/ksb \
    && groupadd --gid 10001 ksb \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /app \
        --shell /usr/sbin/nologin ksb

ENV PYTHONPATH=/app \
    KSB_CONFIG=/app/config/settings.yaml \
    KSB_UNLOCK_DIR=/run/ksb \
    MPLCONFIGDIR=/tmp/matplotlib

USER 10001:10001
ENTRYPOINT ["python", "-m", "ksb.cli"]
CMD ["--help"]
