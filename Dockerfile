FROM python:3.14-slim

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY openclaw ./openclaw
RUN pip install --no-cache-dir . && rm -rf /src

# Config and state live in a volume, owned by an unprivileged user.
RUN useradd --create-home --uid 10001 openclaw && install -d -o openclaw -g openclaw /data
USER openclaw
WORKDIR /data
VOLUME /data

# Stop like Ctrl+C, so the watcher exits cleanly.
STOPSIGNAL SIGINT
ENTRYPOINT ["openclaw"]
CMD ["--config", "/data/config.json"]
