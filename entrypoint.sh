#!/bin/sh
set -e
chmod +x /app/engine/bin/luau /app/engine/bin/luau-ast 2>/dev/null || true
mkdir -p /app/engine/multi/bin
# Prefer main engine binaries for multi (avoid non-exec copies)
if [ -x /app/engine/bin/luau ]; then
  cp -f /app/engine/bin/luau /app/engine/multi/bin/luau
  chmod +x /app/engine/multi/bin/luau
fi
if [ -x /app/engine/bin/luau-ast ]; then
  cp -f /app/engine/bin/luau-ast /app/engine/multi/bin/luau-ast
  chmod +x /app/engine/multi/bin/luau-ast
fi
exec python3 bot.py
