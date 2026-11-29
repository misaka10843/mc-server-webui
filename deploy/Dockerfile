FROM node:24-alpine AS frontend
ARG NPM_CONFIG_REGISTRY=https://registry.npmjs.org
RUN npm install -g pnpm@12.14.0
WORKDIR /src
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY frontend/package.json frontend/package.json
COPY packages/ui/package.json packages/ui/package.json
RUN pnpm install --frozen-lockfile
COPY frontend frontend
COPY packages/ui packages/ui
RUN pnpm --filter web build

FROM python:3.13-slim AS python-build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY requirements.lock .
RUN pip install --no-cache-dir --no-compile --prefix=/install -r requirements.lock
RUN find /install -type f -name '*.so' -exec strip --strip-debug {} +

FROM python:3.13-slim
COPY --from=python-build /install /usr/local
WORKDIR /app
COPY --chmod=755 backend/app /app/app
COPY --chmod=755 agent/mc_agent/idle.py /app/mc_agent/idle.py
COPY --chmod=755 --from=frontend /src/frontend/dist /app/static
COPY --chmod=644 deploy/entrypoint.py /app/entrypoint.py
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MCWEB_DB=/data/mcweb.sqlite3 MCWEB_STATIC_DIR=/app/static
RUN groupadd --gid 1000 mcweb && useradd --uid 1000 --gid mcweb --no-create-home mcweb
ENTRYPOINT ["python", "/app/entrypoint.py"]
CMD ["python", "-m", "app.server"]
