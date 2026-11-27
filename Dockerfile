FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY patchmon_netbox ./patchmon_netbox
RUN pip install --no-cache-dir . && useradd -r -u 1000 app && mkdir /app/state && chown app /app/state

USER app
EXPOSE 8080
VOLUME ["/app/state"]
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"
ENTRYPOINT ["patchmon-netbox", "-c", "/app/config.yaml"]
