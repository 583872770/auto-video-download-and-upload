# syntax=docker/dockerfile:1
FROM node:22-bookworm-slim AS javascript

FROM javascript AS frontend-build
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
RUN npm ci --no-fund
COPY frontend/tsconfig.json frontend/vite.config.ts ./
COPY frontend/src/ ./src/
RUN npm run build

FROM python:3.13-slim-bookworm
ARG WITH_LOGIN_BROWSER=0
ARG WITH_SUBTITLE_POT=0
ARG DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    VIDEO_TASK_STORAGE_ROOT=/data/videos \
    TZ=Asia/Shanghai \
    LOGIN_BROWSER_ENABLED=${WITH_LOGIN_BROWSER}
WORKDIR /app

# The Bookworm base image uses the deb822 sources file.
RUN sed -i \
      -e "s|http://deb.debian.org|${DEBIAN_MIRROR}|g" \
      -e "s|https://deb.debian.org|${DEBIAN_MIRROR}|g" \
      /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ca-certificates ffmpeg tzdata \
    && if [ "$WITH_LOGIN_BROWSER" = "1" ]; then \
         DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
           chromium xvfb x11vnc novnc websockify fonts-noto-cjk; \
       fi \
    && rm -rf /var/lib/apt/lists/*
COPY --from=javascript /usr/local/bin/node /usr/local/bin/node
COPY requirements.lock.txt ./
RUN python -m pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.lock.txt
COPY docker/requirements-subtitles.lock.txt /tmp/requirements-subtitles.lock.txt
RUN if [ "$WITH_SUBTITLE_POT" = "1" ]; then \
      python -m pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r /tmp/requirements-subtitles.lock.txt; \
    fi

COPY docker/install_mihomo.py /tmp/install_mihomo.py
ARG MIHOMO_DOWNLOAD_BASE_URL=""
RUN python /tmp/install_mihomo.py \
    && rm /tmp/install_mihomo.py \
    && node --version && ffmpeg -version && ffprobe -version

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
