# Generic, network-free Codex Relay runtime.
# It contains no Codex binary and no host files.  A verified official package is
# mounted read-only at /opt/codex and the relay bridge at /opt/relay/bridge.py;
# both are recorded by the host release manifest before a run starts.
ARG PYTHON_BASE=python:3.11-slim
FROM ${PYTHON_BASE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp/home \
    CODEX_HOME=/tmp/home/.codex
WORKDIR /work
USER 65532:65532
ENTRYPOINT ["python3", "-I", "/opt/relay/bridge.py"]
