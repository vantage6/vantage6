FROM ghcr.io/astral-sh/uv:python3.13-bookworm

LABEL version=${TAG}
LABEL maintainer="F.C. Martin <f.martin@iknl.nl>"

# we need to copy the readme for the setup.py from the vantage6-algorithm-tools
# as it uses the top-level readme.
COPY ./README.md /README.md
COPY ./pyproject.toml ./uv.lock /vantage6/
COPY ./vantage6-common /vantage6/vantage6-common
COPY ./vantage6-algorithm-tools /vantage6/vantage6-algorithm-tools

# Install the exact dependency versions from uv.lock, then the vantage6 packages.
# This stays in the system Python, so algorithm images can add their own packages.
RUN uv export --directory /vantage6 --frozen --no-dev --no-emit-workspace \
      --package vantage6-algorithm-tools --output-file /tmp/requirements.txt \
    && uv pip install --system -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
RUN uv pip install --system --no-deps /vantage6/vantage6-common /vantage6/vantage6-algorithm-tools