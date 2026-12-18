FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends libarchive13t64 && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 SLOVNICA_HOME=/data SLOVNICA_OBJECTS=/objects SLOVNICA_SOURCES=/app/sources.json
WORKDIR /app
COPY requirements.lock /app/
RUN python -m pip install --no-cache-dir --requirement requirements.lock
COPY slovnica/ /app/slovnica/
COPY sources.json /app/
RUN mkdir -p /data /objects /export && chown -R 1000:1000 /data /objects /export
USER 1000:1000
ENTRYPOINT ["python", "-m", "slovnica"]
CMD ["worker"]
