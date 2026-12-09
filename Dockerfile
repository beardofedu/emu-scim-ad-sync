FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    EMU_SCIM_CONFIG=/config/config.yaml

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --no-create-home scim

USER 10001
VOLUME ["/config"]

# One-shot by default (suitable for Kubernetes CronJobs / scheduled containers).
# Use `serve` for the long-running service mode.
ENTRYPOINT ["emu-scim-ad-sync"]
CMD ["sync"]
