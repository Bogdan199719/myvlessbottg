ARG PYTHON_BASE=python:3.12-slim-trixie@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

# SQLite in Debian trixie does not include the upstream WAL-reset fix.
FROM ${PYTHON_BASE} AS sqlite-build
ADD https://sqlite.org/2026/sqlite-autoconf-3540100.tar.gz /tmp/sqlite.tar.gz
RUN python -c 'import hashlib; assert hashlib.file_digest(open("/tmp/sqlite.tar.gz", "rb"), "sha3_256").hexdigest() == "b6ced585c750916b1052667239a12c25a7ff34e7f06e1e6e01ecb0427657d9c4"' \
    && apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && tar -xzf /tmp/sqlite.tar.gz -C /tmp \
    && gcc -O2 -fPIC -shared -Wl,-soname,libsqlite3.so.0 \
        -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_FTS3 -DSQLITE_ENABLE_FTS3_PARENTHESIS \
        -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_RTREE \
        -DSQLITE_ENABLE_MATH_FUNCTIONS -DSQLITE_ENABLE_DBSTAT_VTAB -DSQLITE_ENABLE_DBPAGE_VTAB \
        -DSQLITE_ENABLE_PREUPDATE_HOOK -DSQLITE_ENABLE_SESSION -DSQLITE_ENABLE_UNLOCK_NOTIFY \
        -DSQLITE_DEFAULT_AUTOVACUUM=1 -DSQLITE_DEFAULT_RECURSIVE_TRIGGERS=1 \
        -DSQLITE_SECURE_DELETE -DSQLITE_MAX_VARIABLE_NUMBER=250000 \
        -DSQLITE_MAX_DEFAULT_PAGE_SIZE=32768 -DSQLITE_MAX_FUNCTION_ARG=127 -DSQLITE_USE_URI=1 \
        -DSQLITE_LIKE_DOESNT_MATCH_BLOBS \
        /tmp/sqlite-autoconf-3540100/sqlite3.c -o /tmp/libsqlite3.so.0 -lm -ldl -pthread

FROM ${PYTHON_BASE}
COPY --from=sqlite-build /tmp/libsqlite3.so.0 /usr/local/lib/libsqlite3.so.0
RUN ldconfig && python -c 'import sqlite3; assert sqlite3.sqlite_version == "3.54.1", sqlite3.sqlite_version'

LABEL maintainer="Bogdan199719"

WORKDIR /app/project

ARG APP_UID=10001
ARG APP_GID=10001

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc git \
    && rm -rf /var/lib/apt/lists/*

# Prefer IPv4 when a hostname has both A and AAAA records.
RUN printf 'precedence ::ffff:0:0/96  100\n' >> /etc/gai.conf

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Copy pyproject.toml first for dependency installation
COPY pyproject.toml constraints.txt README.md ./
COPY src ./src

# Install in editable mode so volume-mounted changes take effect
RUN python -m pip install --no-cache-dir --upgrade pip==26.2.2 \
    && python -m pip install --no-cache-dir -c constraints.txt -e . \
    && python -m pip check \
    && groupadd --system --gid "${APP_GID}" appuser \
    && useradd --system --uid "${APP_UID}" --gid "${APP_GID}" --home-dir /app/project appuser \
    && chown -R appuser:appuser /app/project

COPY --chown=appuser:appuser scripts ./scripts

USER appuser

ARG RELEASE_REVISION
LABEL org.opencontainers.image.revision=${RELEASE_REVISION}

CMD ["python3", "-m", "shop_bot"]
