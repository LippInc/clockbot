# One image for every Python service in the stack; compose picks the module to run.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Mount points are created here, owned by the service user, so named volumes start with the right owner.
RUN useradd --uid 10001 --create-home app \
 && mkdir -p /var/log/shop /faults /truth /data/runs /data/eval \
 && chown -R app:app /var/log/shop /faults /truth /data

COPY clockbot ./clockbot
COPY sandbox ./sandbox
COPY runbooks ./runbooks
COPY harness ./harness

USER app
