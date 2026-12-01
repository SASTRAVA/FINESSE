FROM node:24-alpine AS frontend-build
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FINESSE_ENV=production
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY engine/ ./engine/
COPY run.py ./
COPY scripts/ ./scripts/
COPY migrations/ ./migrations/
COPY --from=frontend-build /src/engine/web/react-ui/ ./engine/web/react-ui/
# Use a fixed UID/GID that matches deploy/compose.yaml and the virtual-server profile.
RUN groupadd --system --gid 10001 finesse \
    && useradd --system --uid 10001 --gid finesse --home-dir /nonexistent finesse \
    && mkdir -p /app/data /app/vault \
    && chown -R finesse:finesse /app
USER 10001:10001
EXPOSE 8600
CMD ["python", "run.py"]
