#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p backups

STAMP="$STAMP" python3 - <<'PY'
import os
import sqlite3
from pathlib import Path

stamp = os.environ["STAMP"]
src = Path("data/agent_test.db")
dst = Path("backups") / f"agent_test-{stamp}.db"
if not src.exists():
    print("skip: data/agent_test.db not found")
else:
    with sqlite3.connect(src) as source, sqlite3.connect(dst) as target:
        source.backup(target)
    print(f"db -> {dst}")
PY

if [ -d data/uploads ]; then
  tar -czf "backups/uploads-${STAMP}.tar.gz" -C data uploads
  echo "uploads -> backups/uploads-${STAMP}.tar.gz"
fi

# 只保留最近 14 天
find backups -type f -mtime +14 -delete
echo "done: $(date)"
