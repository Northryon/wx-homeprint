#!/bin/sh
# Fresh install for this specific NAS. Refuse to overwrite any prior installation.
set -eu
[ "$(id -u)" -eq 0 ] || { echo '需要 NAS 管理权限。'; exit 1; }
test "$(id -u ${NAS_USER:?Please set NAS_USER})" = ${NAS_UID:-1000}
test "$(id -g ${NAS_USER:?Please set NAS_USER})" = ${NAS_GID:-1000}
test ! -e /vol1/homeprint
test ! -e /etc/systemd/system/homeprint.service
! docker container inspect homeprint-wechat >/dev/null 2>&1 || exit 1
src=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
image=${WECHAT_IMAGE:?Please set WECHAT_IMAGE}
docker image inspect "$image" >/dev/null
test -x /usr/sbin/cupsfilter
command -v libreoffice >/dev/null
command -v pdfinfo >/dev/null
python3 -c 'import PIL'
cd "$src"
python3 -B -m unittest discover -s tests -q
install -d -m 751 -o root -g root /vol1/homeprint
cd /vol1/homeprint
install -d -m 755 app app/tests
install -d -m 700 -o ${NAS_UID:-1000} -g ${NAS_GID:-1000} data data/work
install -d -m 700 -o ${NAS_UID:-1000} -g ${NAS_UID:-1000} account bridge
install -d -m 700 original
for unit in wx-sync.timer wx-sync.service print-worker.path print-worker.service printer-status.service; do
  systemctl show "$unit" -p FragmentPath -p ActiveState -p UnitFileState > "original/$unit.state"
  systemctl cat "$unit" > "original/$unit.unit"
done
date -Is > original/time
docker inspect wechat --format '{{.State.Status}} {{.Config.Image}} {{.HostConfig.RestartPolicy.Name}}' > original/wechat.state
printf '%s\n' "$image" > image-id
install -m 644 "$src"/*.py "$src"/*.sh "$src"/homeprint.service app/
install -m 644 "$src"/tests/test_*.py app/tests/
install -m 644 app/homeprint.service /etc/systemd/system/
systemctl daemon-reload
sh app/run-wechat.sh
systemctl enable --now homeprint.service
systemctl disable --now wx-sync.timer
install -m 600 -o ${NAS_UID:-1000} -g ${NAS_UID:-1000} /dev/null bridge/enabled
echo '请打开电脑端的家庭打印管理器，用打印小号登录。'
