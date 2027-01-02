#!/bin/sh
# Durable channel selftest: proves the cloud auto-push path reaches the tablet.
B="https://unixnu-ota-install.app.workbuddy.host"
S="?sharecode=JCOZJWI4PA"
{
  echo "===== DURABLE PUSH SELFTEST ====="
  date
  echo "v4.1 agent reached the GitHub durable command channel"
  echo "launchctl:"; launchctl list 2>&1 | grep com.unixnu || true
  echo "===== DURABLE PUSH END ====="
} > /tmp/unixnu-durable.txt 2>&1
curl -kfsS --max-time 12 -X POST --data-binary @/tmp/unixnu-durable.txt "$B/diag$S" >/dev/null 2>&1 || true
curl -kfsS --max-time 10 "$B/r$S&d=DURABLE_PUSH_OK" >/dev/null 2>&1 || true
echo DURABLE_PUSH_DONE
