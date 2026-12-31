FROM python:3.14-slim
# numpy usa un hilo por canción: el análisis de «Más como esta» ya reparte el trabajo
ENV OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src FONOLA_MUSIC=/music FONOLA_DATA=/data
# ffmpeg: recortar y analizar; fpcalc (libchromaprint-tools): reconocer canciones por cómo suenan
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends ffmpeg libchromaprint-tools ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*
LABEL org.opencontainers.image.source=https://github.com/brucergb/fonola-server \
      org.opencontainers.image.description="Servidor de tu biblioteca de música para Fonola" \
      org.opencontainers.image.licenses=AGPL-3.0-or-later
WORKDIR /app
RUN pip install --no-cache-dir fastapi mutagen numpy pillow requests "uvicorn[standard]" \
 && python -m pip uninstall -y pip
COPY LICENSE README.md ./
COPY src ./src
# Cualquier usuario puede escribir en /data: así funciona el `user:` de compose sin preparar la carpeta
RUN mkdir /data && chmod 1777 /data
VOLUME /data
USER 1000:1000
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"FONOLA_PORT\") or 8765}/health')"
CMD ["python", "-m", "fonola_server"]
