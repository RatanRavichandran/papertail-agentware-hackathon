FROM node:22-slim AS dashboard
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim AS python-base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 EVIDENCEPULSE_IN_CONTAINER=1

FROM python-base AS test
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY . .
RUN pip install --no-cache-dir -c constraints.txt -e '.[dev]'
CMD ["python", "-m", "pytest"]

FROM python-base AS runtime
COPY pyproject.toml constraints.txt README.md LICENSE ./
COPY src/ src/
COPY config/ config/
COPY sandbox/ sandbox/
COPY traces/ traces/
COPY --from=dashboard /build/dist web/dist/
# Docker initializes named volumes from the image; keep recorded examples
# outside the fresh output directories.
RUN pip install --no-cache-dir -c constraints.txt -e . \
    && groupadd --gid 10001 evidencepulse \
    && useradd --uid 10001 --gid 10001 --no-create-home evidencepulse \
    && mv traces/sandbox traces/sandbox-example \
    && mv traces/live traces/live-example \
    && mv traces/live-final traces/live-final-example \
    && mkdir -p data inbox/live traces/sandbox traces/live traces/live-final \
    && chown -R evidencepulse:evidencepulse data inbox traces
USER evidencepulse
ENTRYPOINT ["evidencepulse"]
