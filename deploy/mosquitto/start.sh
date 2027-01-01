#!/bin/sh
# 用環境變數的密碼產生雜湊後的密碼檔，再啟動 Mosquitto。
set -eu
umask 077
printf 'backend:%s\nsimulator:%s\n' "$MQTT_BACKEND_PASSWORD" "$MQTT_SIMULATOR_PASSWORD" > /tmp/users
mosquitto_passwd -U /tmp/users
# 掛載進來的檔案任何人可讀，新版 Mosquitto 會拒絕，所以複製一份只有自己能讀的。
cat /gridtrace/acl > /tmp/acl
exec mosquitto -c /gridtrace/mosquitto.conf
