# Dockerfile for the node an HQ images
#
# IMAGES
# ------
# * ghcr.io/vantage6/infrastructure/node:x.x.x
# * ghcr.io/vantage6/infrastructure/hq:x.x.x
#
ARG TAG=latest
ARG BASE=5.1
FROM ghcr.io/astral-sh/uv:python3.13-bookworm

LABEL version=${TAG}
LABEL maintainer="Frank Martin <f.martin@iknl.nl>"

# slim bookworm does not have gcc installed
# libdev is needed for arm compilation
RUN apt-get update \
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
RUN uv sync --frozen --no-dev --package vantage6-hq --package vantage6-node \
    --package vantage6-backend-common

# Overwrite uWSGI installation from the requirements.txt
# Install uWSGI from source (for RabbitMQ)
RUN apt-get update \
    && apt-get install --no-install-recommends --no-install-suggests -y libssl-dev \
    && rm -rf /var/lib/apt/lists/*
RUN CFLAGS="-I/usr/local/opt/openssl/include" \
  LDFLAGS="-L/usr/local/opt/openssl/lib" \
  UWSGI_PROFILE_OVERRIDE=ssl=true \
  uv pip install --no-binary=uwsgi uwsgi

RUN chmod +x /vantage6/vantage6-hq/server.sh

# Create directories to mount on the host
RUN mkdir -p /mnt/log
RUN mkdir -p /mnt/data

# expose the proxy server port
ARG port=80
EXPOSE ${port}
ENV V6_PROXY_PORT=${port}
