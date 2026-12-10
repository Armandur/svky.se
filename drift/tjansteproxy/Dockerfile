FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0 AS caddy
# En vanlig kopia lämnar filens bind-capability kvar i källimagen.
RUN cp /usr/bin/caddy /tmp/caddy
FROM python:3.12-slim
WORKDIR /app
COPY --from=caddy /tmp/caddy /usr/local/bin/caddy
COPY app/ ./app/
COPY drift/tjansteproxy/*.py ./drift/tjansteproxy/
CMD ["python", "-m", "drift.tjansteproxy.publicerare"]
