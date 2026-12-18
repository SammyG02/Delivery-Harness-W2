# Delivery harness image (Sim Hours sandbox: linux/amd64, front door on $PORT).
# Also used locally to run builder tests and gate checks in isolation (only the workdir is mounted).
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/harness
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY harness/ harness/
COPY routing.yaml .
# /opt/harness too (not its code): without a work folder set, the harness writes var/ and its records there
RUN useradd --uid 10001 --create-home harness && mkdir -p /work && chown harness /work /opt/harness
USER harness
ENV PORT=8080 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/harness
EXPOSE 8080
ENTRYPOINT ["python", "-m", "harness.frontdoor"]
