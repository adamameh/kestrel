# One image for the four forecast jobs (infra/forecast.tf). Built only by Cloud Build as
# kst-build from a git archive of one commit, so no local file can slip in.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml uv.lock .python-version ./
COPY packages packages
COPY services services
RUN uv sync --locked --all-packages --no-dev --no-cache
COPY config config
COPY scripts scripts
# Only data/ is writable: each run rebuilds the forward lane there from the snapshot.
RUN mkdir data && chown 10001:10001 data
USER 10001:10001
ENTRYPOINT ["/app/.venv/bin/python", "-m"]
