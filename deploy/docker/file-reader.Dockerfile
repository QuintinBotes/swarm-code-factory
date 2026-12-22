# syntax=docker/dockerfile:1
# The file reader with what reads scans (#785): the worker's image and Tesseract
# (Apache-2.0, as is its language data). Optional: deploy/docker-compose.scans.yml.
ARG WORKER_IMAGE=swarm-code-factory/worker:local
FROM ${WORKER_IMAGE}

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*
USER scf

CMD ["python", "-m", "scf_reader.server"]
