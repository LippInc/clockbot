# One image for every Python service in the stack; compose picks the module to run.
# Two targets. `product` is Clockbot alone (clockbot/, runbooks/): the Compose install (deploy/docker/compose.yml)
# and the sandbox's agent run it. `sandbox`, the last stage and so what a plain `build: .` builds, adds the demo
# world and the grader (sandbox/, harness/) for the sandbox's other services; they are never in the product image.
FROM python:3.12-slim AS product

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Mount points are created here, owned by the service user, so named volumes start with the right owner.
RUN useradd --uid 10001 --create-home app \
 && mkdir -p /data/runs \
 && chown -R app:app /data

COPY clockbot ./clockbot
COPY runbooks ./runbooks

USER app

FROM product AS sandbox

USER root
RUN mkdir -p /var/log/shop /faults /truth /data/eval \
 && chown -R app:app /var/log/shop /faults /truth /data

COPY sandbox ./sandbox
COPY harness ./harness

USER app
