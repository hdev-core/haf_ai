# HAF AI: one Python service, run by haf_api_node's haf_ai.yaml module. Its only state is the
# citation resolver's click counts, in /data (a volume in the module; owned by the service user
# here, so a new named volume starts with that owner).
#
# Built like haf_fyp's python image (python:3.14-slim: the mcp SDK's dependencies need a normal
# Python, not a chiseled one), with haf_stats' numeric non-root user. No HEALTHCHECK here,
# deliberately, as in the other HAF apps: the module attaches it.

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONNOUSERSITE=1

WORKDIR /app
# Dependencies first (as haf_fyp's Dockerfile.python): a code change does not reinstall them.
COPY constraints.txt ./
RUN pip install --no-cache-dir -r constraints.txt \
 && groupadd --system --gid 10001 haf_ai \
 && useradd --system --uid 10001 --gid 10001 --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin haf_ai
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# setuptools pinned (no build isolation, which would fetch the newest one), removed once built.
RUN pip install --no-cache-dir setuptools==84.2.1 \
 && pip install --no-cache-dir --no-deps --no-build-isolation . \
 && pip uninstall --yes setuptools \
 && chmod -R u=rwX,go=rX /app \
 && install -d -o 10001 -g 10001 -m 700 /data

# Per-build values come last, so a new commit rebuilds only the layers below.
ARG BUILD_TIME=""
ARG GIT_COMMIT_SHA=""
ARG GIT_CURRENT_BRANCH=""
ARG GIT_LAST_LOG_MESSAGE=""
ARG GIT_LAST_COMMITTER=""
ARG GIT_LAST_COMMIT_DATE=""
# The release tag (e.g. 1.28.11) or the short commit; haf_api_node's status page reads it.
ARG API_VERSION=""
# Served by GET /version, as the other HAF apps serve their git hash.
ARG GIT_HASH="unspecified"

LABEL org.opencontainers.image.created="$BUILD_TIME" \
      org.opencontainers.image.url="https://github.com/hdev-core/haf_ai" \
      org.opencontainers.image.documentation="https://github.com/hdev-core/haf_ai#readme" \
      org.opencontainers.image.source="https://github.com/hdev-core/haf_ai" \
      org.opencontainers.image.revision="$GIT_COMMIT_SHA" \
      org.opencontainers.image.version="$API_VERSION" \
      org.opencontainers.image.ref.name="$GIT_CURRENT_BRANCH" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.title="HAF AI" \
      org.opencontainers.image.description="Read-only MCP server giving AI agents citable access to Hive content on a HAF API node"
LABEL io.hive.image.branch="$GIT_CURRENT_BRANCH" \
      io.hive.image.commit.log_message="$GIT_LAST_LOG_MESSAGE" \
      io.hive.image.commit.author="$GIT_LAST_COMMITTER" \
      io.hive.image.commit.date="$GIT_LAST_COMMIT_DATE"

ENV HAF_AI_GIT_HASH=$GIT_HASH

# NUMERIC, as in haf_stats, so a runtime that enforces non-root can verify it. /app stays
# root-owned and read-only to the service.
USER 10001:10001

EXPOSE 8000
CMD ["haf-ai", "--http", "--host", "0.0.0.0", "--port", "8000"]
