FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY patchmon_sync_manager ./patchmon_sync_manager
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN pip install --no-cache-dir . && useradd -r -u 1000 app && mkdir /app/state && chown app /app/state

# Starts as root only to fix ownership of the state volume, then drops to "app".
EXPOSE 8080
VOLUME ["/app/state"]
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"
ENTRYPOINT ["docker-entrypoint.sh", "patchmon-sync-manager", "-c", "/app/config.yaml"]
