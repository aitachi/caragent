#!/bin/bash
# DuoAgent WSL 验证栈：PostgreSQL + Redis + FastAPI + 派发器 + Celery Worker。
# 用途：loadtest/duo_checks.py 的故障注入与恢复实测（无 systemd 环境直跑进程）。
# 用法：在 WSL Ubuntu-22.04 内，于仓库根目录执行：
#   MINIAGENT_LOADTEST_LATENCY_MS=3000 bash loadtest/duo_stack.sh start|stop|status
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN="${CARAGENT_DUO_RUN:-$HOME/caragent-duo-run}"
PY="$ROOT/venv/bin/python"
export CARAGENT_WORKDIR="${CARAGENT_WORKDIR:-$RUN/work}"
export CARAGENT_USERS="${CARAGENT_USERS:-$RUN/users.txt}"
export CARAGENT_DSN="${CARAGENT_DSN:-dbname=caragent_sessions}"
export CARAGENT_REDIS="${CARAGENT_REDIS:-redis://127.0.0.1:6379/13}"
export MINIAGENT_LOADTEST="${MINIAGENT_LOADTEST:-1}"
export MINIAGENT_LOADTEST_LATENCY_MS="${MINIAGENT_LOADTEST_LATENCY_MS:-3000}"
export MINIAGENT_DUO_RULES="${MINIAGENT_DUO_RULES:-1}"

start() {
  mkdir -p "$CARAGENT_WORKDIR" "$RUN/logs"
  cat > "$CARAGENT_USERS" <<'EOF'
alice:t1alice:admin;bob:t2bob:operator;carol:t3carol:viewer
EOF
  chmod 600 "$CARAGENT_USERS"
  cat > "$RUN/env.sh" <<EOF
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
      --port 19121 --workers 2 --no-access-log \
      > "$RUN/logs/api.log" 2>&1 < /dev/null &
  echo $! > "$RUN/api.pid"
  setsid nohup "$PY" -m production.worker \
      > "$RUN/logs/dispatch.log" 2>&1 < /dev/null &
  echo $! > "$RUN/dispatch.pid"
  setsid nohup "$PY" -m celery -A production.worker:app worker \
      --hostname=duo-w1 --concurrency=4 --loglevel=INFO \
      --without-gossip --without-mingle \
      > "$RUN/logs/worker.log" 2>&1 < /dev/null &
  echo $! > "$RUN/worker.pid"
  sleep 3
  for i in $(seq 20); do
    curl -s -o /dev/null http://127.0.0.1:19121/health && break
    sleep 0.5
  done
  curl -s http://127.0.0.1:19121/health && echo " <- stack up"
}

stop() {
  for p in api dispatch worker; do
    [ -f "$RUN/$p.pid" ] && kill "$(cat "$RUN/$p.pid")" 2>/dev/null
  done
  pkill -f 'celery.*production.worker' 2>/dev/null
  pkill -f 'production.worker' 2>/dev/null
  pkill -f 'uvicorn production.api' 2>/dev/null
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