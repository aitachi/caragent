#!/bin/bash
# Install from the repository root on a Debian/Ubuntu host with local PostgreSQL and Redis.
set -euo pipefail
getent passwd caragentsvc >/dev/null || useradd --system --create-home --home-dir /var/lib/caragent-session --shell /usr/sbin/nologin caragentsvc
if ! runuser -u postgres -- psql -Atqc "SELECT 1 FROM pg_roles WHERE rolname='caragentsvc'" | grep -qx 1; then runuser -u postgres -- createuser caragentsvc; fi
if ! runuser -u postgres -- psql -Atqc "SELECT 1 FROM pg_database WHERE datname='caragent_sessions'" | grep -qx 1; then runuser -u postgres -- createdb -O caragentsvc caragent_sessions; fi
install -d /opt/caragent-session
cp -r production miniagent /opt/caragent-session/
cd /opt/caragent-session
python3 -m venv venv
venv/bin/pip install -q -r production/requirements.txt
install -d -o caragentsvc -g caragentsvc -m 700 /var/lib/caragent-session/work
test -s /etc/caragent-session.env
test -s /etc/caragent-session.users
runuser -u caragentsvc -- venv/bin/python -m production.state
unit() {
  name="$1"; shift
  cat > "/etc/systemd/system/caragent-$name.service" <<EOF
[Unit]
After=network.target postgresql.service redis-server.service
[Service]
User=caragentsvc
Group=caragentsvc
WorkingDirectory=/opt/caragent-session
EnvironmentFile=/etc/caragent-session.env
Environment=CARAGENT_WORKDIR=/var/lib/caragent-session/work
Environment=CARAGENT_USERS=/etc/caragent-session.users
ExecStart=/opt/caragent-session/venv/bin/python $*
Restart=always
RestartSec=2
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
LimitNOFILE=16384
[Install]
WantedBy=multi-user.target
EOF
}
unit api -m uvicorn production.api:app --host 127.0.0.1 --port 19121 --workers 2 --no-access-log
unit worker@ -m celery -A production.worker:app worker --hostname=w%i@%H --concurrency=4 --loglevel=WARNING --without-gossip --without-mingle
unit dispatch -m production.worker
systemctl daemon-reload
for name in api worker@1 worker@2 dispatch; do systemctl enable "caragent-$name" && systemctl restart "caragent-$name"; done
