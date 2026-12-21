FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Fixed non-root UID/GID 1000 so bind-mounted vault/data are writable by the typical desktop user.
RUN groupadd --system --gid 1000 radar \
    && useradd --system --uid 1000 --gid radar --home-dir /app --shell /usr/sbin/nologin radar

COPY pyproject.toml constraints.txt README.md ./
COPY src ./src
COPY migrations ./migrations
COPY config ./config

RUN python -m pip install --no-cache-dir --constraint constraints.txt . \
    && mkdir -p /data /vault \
    && chown -R radar:radar /data /vault /app

USER radar

VOLUME ["/data", "/vault"]

CMD ["sh", "-c", "radar db upgrade && exec radar serve"]
