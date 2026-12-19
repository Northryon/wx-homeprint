#!/bin/sh
set -eu
umask 077
export HOME=/home/wechat DISPLAY=:91 LANG=C.UTF-8 LC_ALL=C.UTF-8
export XDG_RUNTIME_DIR=/tmp/wx-runtime XDG_CURRENT_DESKTOP=GNOME GDK_BACKEND=x11
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 QT_ACCESSIBILITY=1
unset NO_AT_BRIDGE
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"
Xvfb :91 -screen 0 1360x900x24 -nolisten tcp -noreset >/tmp/x.log 2>&1 &
for i in $(seq 1 60); do
  if xdotool getdisplaygeometry >/dev/null 2>&1; then break; fi
  sleep .2
done
printf '%s' "$DBUS_SESSION_BUS_ADDRESS" > "$XDG_RUNTIME_DIR/bus"
python3 -c 'import dbus; b=dbus.SessionBus(); o=b.get_object("org.a11y.Bus", "/org/a11y/bus"); o.GetAddress(dbus_interface="org.a11y.Bus"); o.Set("org.a11y.Status","IsEnabled",dbus.Boolean(True),dbus_interface="org.freedesktop.DBus.Properties")'
/opt/wechat/wechat >/tmp/client.log 2>&1 &
client=$!
while kill -0 "$client" 2>/dev/null; do
  if [ -s /app/chat.py ]; then
    python3 -B /app/chat.py run &
    agent=$!
    while kill -0 "$agent" 2>/dev/null && kill -0 "$client" 2>/dev/null; do sleep 4; done
  fi
  sleep 3
done
wait "$client"
