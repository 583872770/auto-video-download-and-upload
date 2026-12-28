ARG FRAMEFLOW_RUNTIME_IMAGE=frameflow-runtime:1.0.0

FROM node:22-bookworm-slim AS frontend-build
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
RUN npm ci --no-fund
COPY frontend/tsconfig.json frontend/vite.config.ts ./
COPY frontend/src/ ./src/
RUN npm run build

# 系统工具和 Python 依赖由低频更新的运行时镜像提供。日常发布只产生前端产物、
# 业务源码和启动检查这些小层，避免在低配置实例上重复解包 Chromium 与 FFmpeg。
FROM ${FRAMEFLOW_RUNTIME_IMAGE} AS application
WORKDIR /app

COPY VERSION ./VERSION
COPY app.py web_worker.py ./
COPY Utils/ ./Utils/
COPY webapp/ ./webapp/
COPY templates/ ./templates/
COPY --from=frontend-build /build/static/frontend /app/static/frontend
COPY scripts/login_youtube.py ./scripts/login_youtube.py
COPY scripts/migrate_mysql.py ./scripts/migrate_mysql.py
COPY docker/ ./docker/
RUN python docker/check_startup.py
RUN mkdir -p /data/config /data/videos /app/.cache/web

EXPOSE 5000
ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
CMD ["python", "-u", "/app/app.py", "--host", "0.0.0.0", "--port", "5000", "--config", "/data/config/config.yaml"]
