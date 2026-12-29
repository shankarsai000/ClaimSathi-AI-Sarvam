FROM node:22-slim AS frontend
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
# libgl1 and libglib2.0-0 are needed by opencv-python
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 APP_ENV=production
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
# CPU-only PyTorch; the default Linux wheels pull several GB of CUDA libraries
RUN pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu \
    && pip install -r backend/requirements.txt
COPY . .
COPY --from=frontend /build/dist frontend/dist
RUN useradd --system app && mkdir -p backend/storage eval/datasets/overrides_staging \
    && chown -R app backend/storage eval/datasets/overrides_staging
USER app
WORKDIR /app/backend
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
