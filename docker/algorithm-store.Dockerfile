# Dockerfile for the algorithm store
#
# IMAGE
# -----
# * ghcr.io/vantage6/infrastructure/algorithm-store:x.x.x
#
ARG TAG=latest
ARG BASE=5.1
FROM ghcr.io/astral-sh/uv:python3.13-bookworm

ARG TAG=latest
LABEL version=${TAG}
LABEL maintainer="Frank Martin <f.martin@iknl.nl>; Bart van Beusekom <b.vanbeusekom@iknl.nl>"

RUN apt-get update -y \
    && apt-get install --no-install-recommends -y gcc python3-dev libffi-dev \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*

# copy source
COPY . /vantage6

WORKDIR /vantage6

# Install the exact versions from uv.lock into a virtual environment. The vantage6
# packages are installed in editable mode, so `v6 dev` can sync source changes into
# the container.
ENV UV_PROJECT_ENVIRONMENT=/vantage6/.venv \
    VIRTUAL_ENV=/vantage6/.venv \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/vantage6/.venv/bin:$PATH"
RUN uv sync --frozen --no-dev --package vantage6-algorithm-store \
    --package vantage6-backend-common

# Overwrite uWSGI installation from the requirements.txt
# Install uWSGI from source (for RabbitMQ)
RUN apt-get update \
  && apt-get install --no-install-recommends --no-install-suggests -y \
  libssl-dev \
  && rm -rf /var/lib/apt/lists/*
RUN CFLAGS="-I/usr/local/opt/openssl/include" \
  LDFLAGS="-L/usr/local/opt/openssl/lib" \
  UWSGI_PROFILE_OVERRIDE=ssl=true \
  uv pip install --no-binary=uwsgi uwsgi

RUN chmod +x /vantage6/vantage6-algorithm-store/server.sh

# Create directories to mount on the host
RUN mkdir -p /mnt/log
RUN mkdir -p /mnt/data