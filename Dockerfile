FROM python:3.13-alpine

LABEL org.opencontainers.image.title="FunFile Seedbox IP" \
      org.opencontainers.image.description="Keeps your FunFile seedbox IP list in step with your public IP" \
      org.opencontainers.image.source="https://github.com/diytechtrek/funfile-docker" \
      org.opencontainers.image.licenses="GPL-3.0-only"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN apk add --no-cache tzdata \
 && pip install --no-cache-dir --root-user-action=ignore . \
 && rm -rf /app/src \
 && adduser -D -H -u 1000 funfile \
 && mkdir -p /data \
 && chown funfile:funfile /data

USER funfile
VOLUME /data

HEALTHCHECK --interval=5m --timeout=10s --start-period=2m --retries=2 \
  CMD ["funfile-ip", "healthcheck"]

ENTRYPOINT ["funfile-ip"]
CMD ["run"]
