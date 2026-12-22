FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates gosu tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /home/app/.ssh /app/config /var/lib/lane-equipment-control /data
WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN python -m pip install -c constraints.txt -r requirements.txt && python -m pip check
COPY BUILD_VERSION ./
COPY app ./app
COPY scripts ./scripts
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh

FROM base AS verify
RUN apt-get update && apt-get install -y --no-install-recommends bash gzip grep findutils gawk openssh-client
COPY tests ./tests
COPY config/config.example.yml ./config/config.example.yml
COPY docker-compose.yml deploy-update.sh docker-entrypoint.sh ./
RUN python scripts/check_quality.py \
    && python -m unittest discover -s tests -v \
    && touch /tests-passed

FROM base AS runtime
COPY --from=verify /tests-passed /app/.tests-passed
EXPOSE 8989
HEALTHCHECK --interval=15s --timeout=4s --start-period=15s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8989/livez', timeout=2)" || exit 1
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:8989", "--workers", "2", "--threads", "4", "--timeout", "180", "--graceful-timeout", "30", "--keep-alive", "5", "--capture-output", "--error-logfile", "-", "app.wsgi:app"]
