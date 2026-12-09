FROM caddy:2-alpine AS caddy
RUN cp /usr/bin/caddy /tmp/caddy
FROM python:3.12-slim
WORKDIR /app
COPY --from=caddy /tmp/caddy /usr/local/bin/caddy
COPY app/ ./app/
COPY drift/tjansteproxy/*.py ./drift/tjansteproxy/
COPY Caddyfile.staging /etc/caddy/Caddyfile.staging
CMD ["python", "-m", "drift.tjansteproxy.publicerare"]
