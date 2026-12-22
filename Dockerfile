# syntax=docker/dockerfile:1
# python-muckrock 2.x supports Python <= 3.12.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install .

RUN useradd --system --uid 10001 --create-home app \
 && mkdir -p /data && chown app /data
USER app
VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["muckrock-foia-mcp"]
