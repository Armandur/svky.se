FROM caddy:2.11.4-alpine@sha256:6aeddd44c3078b0f9a35206472a11420648a79c184603ef95957d0a20044cb2b AS caddy
# En vanlig kopia lämnar filens bind-capability kvar i källimagen.
RUN cp /usr/bin/caddy /tmp/caddy
FROM python:3.12-slim
WORKDIR /app
COPY --from=caddy /tmp/caddy /usr/local/bin/caddy
COPY app/ ./app/
COPY drift/tjansteproxy/*.py ./drift/tjansteproxy/
CMD ["python", "-m", "drift.tjansteproxy.publicerare"]
