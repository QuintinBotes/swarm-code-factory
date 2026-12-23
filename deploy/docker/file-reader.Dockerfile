# syntax=docker/dockerfile:1
# The file reader with what reads scans and recordings (#785). Optional: build one target.
#   scans       the worker's image and Tesseract (Apache-2.0, as is its language data)
#   recordings  scans, ffmpeg (GPL, run as a program) and sherpa-onnx (Apache-2.0)
# The speech models are not in it: docs/self-hosting/knowledge-sync.md#recordings.
ARG WORKER_IMAGE=swarm-code-factory/worker:local
FROM ${WORKER_IMAGE} AS scans

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*
USER scf

CMD ["python", "-m", "scf_reader.server"]

FROM scans AS recordings

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/docker/file-reader-requirements.txt /tmp/requirements.txt
RUN uv pip install --python /app/.venv --no-cache --no-deps --require-hashes \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
USER scf
