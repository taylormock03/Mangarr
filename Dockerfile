# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Compilers stay in this stage; they are only needed when a dependency has no wheel for the target platform.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt


# Runs the test suite on the image's Python. Built only on request (scripts/docker-test.sh), because the
# tests come from a separate build context and stay out of the runtime image.
FROM python:3.12-slim-bookworm AS test
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/opt/venv/bin:$PATH"
COPY --from=builder /opt/venv /opt/venv
COPY requirements.txt requirements-dev.txt /tmp/
RUN pip install -r /tmp/requirements-dev.txt
# The release notes tests build throwaway git repositories.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
# Not root, so the tests that check permission errors see them.
RUN groupadd --system --gid 1000 mangarr \
    && useradd --system --uid 1000 --gid mangarr --create-home --home-dir /home/mangarr mangarr \
    && install -d -o mangarr -g mangarr /app
WORKDIR /app
# Writable because the suite keeps its temporary files, cache and coverage data in the checkout.
COPY --chown=mangarr:mangarr . /app
COPY --from=tests --chown=mangarr:mangarr . /app/tests
USER mangarr
CMD ["python", "-m", "pytest"]

FROM python:3.12-slim-bookworm AS runtime

# Calibre's conversion tools load Qt, which needs a platform plugin even without a display.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    MANGARR_DATA_DIR=/data \
    MANGARR_PORT=8000 \
    QT_QPA_PLATFORM=offscreen

RUN apt-get update \
    && apt-get install -y --no-install-recommends calibre tini \
    && rm -rf /var/lib/apt/lists/*

# Calibre and the downloader keep their own config under HOME, so the user needs a writable one.
RUN groupadd --system --gid 1000 mangarr \
    && useradd --system --uid 1000 --gid mangarr --create-home --home-dir /home/mangarr mangarr \
    && mkdir -p /data/library \
    && chown -R mangarr:mangarr /data

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
# Owned by root so the running user cannot modify the application code.
COPY . /app

# The default Library_Root is the library folder inside the Data_Directory; both are volumes so either can be mounted.
VOLUME ["/data", "/data/library"]

EXPOSE 8000

USER mangarr

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import os, sys, urllib.request; port = os.environ.get('MANGARR_PORT') or '8000'; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=4).status == 200 else 1)"]

# tini as PID 1 reaps orphaned downloader and Calibre grandchildren and forwards the stop signal.
ENTRYPOINT ["tini", "--", "python", "main.py", "supervise"]
