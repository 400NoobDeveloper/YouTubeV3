# Node 22 LTS binary, copied from the official image. Debian's apt "nodejs" is too old
# (yt-dlp needs Node >= 22 or Deno >= 2.3 to solve YouTube's signature/"n" challenge).
FROM node:22-slim AS node

FROM python:3.11-slim

# ffmpeg: audio/video muxing and re-encoding.
# ca-certificates: needed for yt-dlp to fetch the remote solver script over TLS.
# (nodejs is NOT installed from apt any more - see the COPY below.)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# JS runtime for yt-dlp (Node 22). /usr/local/bin comes first on PATH.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN node --version

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p downloads thumbnails

CMD ["python", "bot.py"]
