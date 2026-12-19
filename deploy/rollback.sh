#!/bin/sh
# Restore the previous input timer without deleting the new client's data.
set -eu
[ "$(id -u)" -eq 0 ] || { echo '请在 NAS 上通过 sudo 执行。'; exit 1; }
cd /vol1/homeprint
test -s original/wx-sync.timer.state
if [ -f data/jobs.db ]; then
  python3 - <<'PY'
import sqlite3
db=sqlite3.connect('file:data/jobs.db?mode=ro',uri=True)
if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','sending','printing')").fetchone():
    raise SystemExit('还有正在处理的任务，请等任务结束。')
PY
fi
test -z "$(find bridge -maxdepth 1 -name 'in-*.json' -print -quit)" || { echo '还有未处理的微信消息。'; exit 1; }
docker stop homeprint-wechat
systemctl disable --now homeprint.service
if grep -qx 'UnitFileState=enabled' original/wx-sync.timer.state; then
  systemctl enable wx-sync.timer
fi
if grep -qx 'ActiveState=active' original/wx-sync.timer.state; then
  systemctl start wx-sync.timer
fi
echo "已按原记录恢复微信同步定时器。请检查旧微信是否需要手机重新登录。"
