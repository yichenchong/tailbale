# --- Stage 1: Build frontend ---
FROM node:26-alpine AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# --- Stage 2: Production image ---
FROM python:3.14-slim AS production
WORKDIR /app

# Install lego (ACME client) for certificate management
ARG LEGO_VERSION=4.21.0
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
        amd64|arm64) lego_arch="$arch" ;; \
        armel) lego_arch="armv6" ;; \
        armhf) lego_arch="armv7" ;; \
        *) echo "Unsupported Debian architecture: $arch" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/go-acme/lego/releases/download/v${LEGO_VERSION}/lego_v${LEGO_VERSION}_linux_${lego_arch}.tar.gz" \
       | tar -xz -C /usr/local/bin lego \
    && lego --version \
    && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy version file and backend code
COPY VERSION ./VERSION
COPY backend/app ./app

# Copy built frontend into static directory
COPY --from=frontend-build /app/frontend/dist ./static

# Bundle edge image build context so orchestrator can build it via Docker API
COPY edge/ ./edge-image/

# Data volume for db, secrets, certs, generated configs, tailscale state
VOLUME /data
ENV DATA_DIR=/data
ENV HOST=0.0.0.0
ENV PORT=8080

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f'http://localhost:{os.environ.get(\"PORT\",8080)}/api/health')"

CMD ["sh", "-c", "uvicorn app.main:app --host ${HOST} --port ${PORT}"]
