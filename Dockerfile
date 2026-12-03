FROM node:20-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip3 install --no-cache-dir --break-system-packages -r requirements.txt

COPY bot.py ./
COPY engine ./engine

RUN chmod +x engine/bin/luau engine/bin/luau-ast 2>/dev/null || true

ENV PYTHONUNBUFFERED=1
ENV NODE_BIN=node
ENV DEOB_TIMEOUT=50
ENV MAX_INPUT_BYTES=3145728

# Discord bot — no HTTP port required, but Railway may still set PORT
CMD ["python3", "bot.py"]
