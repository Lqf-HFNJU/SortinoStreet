# SandboxManager configures networking when it starts the run_bash container.
FROM python:3.11-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Analysis and plotting libraries for commands in the sandbox.
RUN pip install --no-cache-dir \
    numpy pandas matplotlib scipy pyarrow

WORKDIR /workspace

# Keep the container running between calls to docker exec.
CMD ["sleep", "infinity"]
