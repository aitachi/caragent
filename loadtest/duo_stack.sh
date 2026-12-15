#!/bin/bash
# DuoAgent WSL 验证栈：PostgreSQL + Redis + FastAPI + 派发器 + Celery Worker。
# 用途：loadtest/duo_checks.py 的故障注入与恢复实测（无 systemd 环境直跑进程）。
# 用法：在 WSL Ubuntu-22.04 内，于仓库根目录执行：
#   MINIAGENT_LOADTEST_LATENCY_MS=400 bash loadtest/duo_stack.sh start|stop|status
set -eu
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN="${CARAGENT_DUO_RUN:-$HOME/caragent-duo-run}"
PY="$ROOT/venv/bin/python"
export CARAGENT_WORKDIR="${CARAGENT_WORKDIR:-$RUN/work}"
export CARAGENT_USERS="$RUN/isolated-users.txt"
export CARAGENT_DSN="${CARAGENT_DSN:-dbname=caragent_duo_test}"
export CARAGENT_REDIS="${CARAGENT_REDIS:-redis://127.0.0.1:6379/14}"
export MINIAGENT_LOADTEST="${MINIAGENT_LOADTEST:-1}"
export MINIAGENT_LOADTEST_LATENCY_MS="${MINIAGENT_LOADTEST_LATENCY_MS:-400}"
export MINIAGENT_DUO_RULES="${MINIAGENT_DUO_RULES:-0}"

start() {
  if curl --max-time 2 -fsS http://127.0.0.1:19122/health >/dev/null 2>&1; then
    echo "Port 19122 is in use" >&2
    exit 1
  fi
  mkdir -p "$CARAGENT_WORKDIR" "$RUN/logs"
  cat > "$CARAGENT_USERS" <<EOF
alice:$(openssl rand -hex 16):admin;bob:$(openssl rand -hex 16):operator;carol:$(openssl rand -hex 16):viewer
EOF
  chmod 600 "$CARAGENT_USERS"
  cat > "$RUN/env.sh" <<EOF
export DUO_ISOLATED=1 DUO_TEST_POOL=2 CARAGENT_DUO_BASE=http://127.0.0.1:19122
export CARAGENT_WORKDIR="$CARAGENT_WORKDIR"
export CARAGENT_USERS="$CARAGENT_USERS"
export CARAGENT_DSN="$CARAGENT_DSN"
export CARAGENT_REDIS="$CARAGENT_REDIS"
export MINIAGENT_LOADTEST="$MINIAGENT_LOADTEST"
export MINIAGENT_LOADTEST_LATENCY_MS="$MINIAGENT_LOADTEST_LATENCY_MS"
export MINIAGENT_DUO_RULES="$MINIAGENT_DUO_RULES"
EOF
  # 数据库与协作表（幂等）
  "$PY" -m production.state
  cd "$ROOT"
  setsid nohup "$PY" -m uvicorn production.api:app --host 127.0.0.1 \
      --port 19122 --workers 1 --no-access-log \
      > "$RUN/logs/api.log" 2>&1 < /dev/null &
  echo $! > "$RUN/api.pid"
  setsid nohup "$PY" -m production.worker \
      > "$RUN/logs/dispatch.log" 2>&1 < /dev/null &
  echo $! > "$RUN/dispatch.pid"
  setsid nohup "$PY" -m celery -A production.worker:app worker \
      --hostname=duo-w1 --concurrency=2 --loglevel=INFO \
      --without-gossip --without-mingle \
      > "$RUN/logs/worker.log" 2>&1 < /dev/null &
  echo $! > "$RUN/worker.pid"
  sleep 3
  for i in $(seq 20); do
    curl -s -o /dev/null http://127.0.0.1:19122/health && break
    sleep 0.5
  done
  curl -s http://127.0.0.1:19122/health && echo " <- stack up"
}

stop() {
  for p in api dispatch worker; do
    if [ -f "$RUN/$p.pid" ]; then
      pid=$(cat "$RUN/$p.pid")
      if [[ "$pid" =~ ^[1-9][0-9]+$ ]] && [[ "$(readlink "/proc/$pid/fd/1")" == "$RUN/logs/$p.log" ]]; then
        kill "$pid" || true
      fi
    fi
  done
  echo "stack stopped"
}

status() {
  for p in api dispatch worker; do
    if [ -f "$RUN/$p.pid" ] && kill -0 "$(cat "$RUN/$p.pid")" 2>/dev/null; then
      echo "$p up"
    else
      echo "$p down"
    fi
  done
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  status) status ;;
  *) echo "usage: $0 start|stop|status"; exit 2 ;;
esac