#!/bin/sh
set -eu
cd /vol1/homeprint
docker run -d --name homeprint-wechat --user 1000:1000 --restart unless-stopped \
  --health-cmd='xdotool getdisplaygeometry >/dev/null && pgrep -x wechat >/dev/null' --health-interval=30s \
  --init --shm-size 256m --pids-limit 600 --memory 1700m \
  --cap-drop ALL --security-opt no-new-privileges --log-opt max-size=3m --log-opt max-file=2 \
  -e TZ=Asia/Shanghai -e DISPLAY=:91 -e HOME=/home/wechat \
  -v "$PWD/app:/app:ro" -v "$PWD/account:/home/wechat" -v "$PWD/bridge:/bridge" \
  --entrypoint /usr/bin/dbus-run-session "$(cat image-id)" -- /bin/sh /app/wechat-start.sh
