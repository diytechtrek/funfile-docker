# Pinned to an exact build so the image can't change under us; Dependabot proposes updates.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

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
