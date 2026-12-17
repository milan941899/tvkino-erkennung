FROM python:3.12-slim
LABEL org.opencontainers.image.source=https://github.com/milan941899/tvkino-erkennung
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "numpy<3"
COPY app /app
ENV PYTHONUNBUFFERED=1 TZ=Europe/Rome
EXPOSE 8098
CMD ["python", "/app/start.py"]
