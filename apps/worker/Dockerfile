# Imagen del worker y del Engine API (mismo código, distinto comando).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/models

# ffmpeg con libass para subtítulos y fuentes para el texto.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fonts-liberation \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY shorts_worker ./shorts_worker
RUN pip install .

# Descarga el modelo de Whisper en el build para no esperarlo en el primer video.
ARG WHISPER_MODEL=small
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('${WHISPER_MODEL}', device='cpu', compute_type='int8')"

RUN useradd --create-home app && mkdir -p /data && chown -R app /data /models
USER app

ENV LOCAL_STORAGE_DIR=/data/storage \
    WORK_DIR=/data/work

EXPOSE 8000
# Por defecto arranca el worker; el Engine API usa:
#   uvicorn shorts_worker.api:app --host 0.0.0.0 --port 8000
CMD ["sh", "-c", "rq worker ${QUEUE_NAME:-shorts} --url ${REDIS_URL}"]
