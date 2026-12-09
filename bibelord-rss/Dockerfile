FROM python:3.12-slim

WORKDIR /app
COPY feed.py /app/
COPY widget /app/widget/
RUN mkdir -p /data && chown 10001:10001 /data

USER 10001:10001
CMD ["python", "-u", "/app/feed.py"]
