#!/bin/sh
# Cloud command #5: migrate the tablet's remote console to the durable GitHub channel.
B="https://unixnu-ota-install.app.workbuddy.host"
S="?sharecode=JCOZJWI4PA"
D="$HOME/Library/Application Support/UniXNU-OTA"
P="https://raw.githubusercontent.com/zwkqqq/UniXNU-sheng/main/ota-channel/remote/agent.sh"
{
  echo "===== CHANNEL UPGRADE ====="
  date
  mkdir -p "$D"
  ok=0
  for u in "$B/files/agent.sh$S" "https://ghproxy.net/$P" "https://gh-proxy.com/$P" "https://ghfast.top/$P"; do
    if curl -kfsS --max-time 12 -o "$D/remote-agent.new" "$u" >/dev/null 2>&1 \
       && head -c 200 "$D/remote-agent.new" | grep -q '^#!'; then
      echo "agent source: $u"
      ok=1
      break
    fi
  done
  if [ "$ok" = 1 ]; then
    mv "$D/remote-agent.new" "$D/remote-agent.sh"
    chmod 700 "$D/remote-agent.sh"
    echo "agent installed bytes: $(wc -c < "$D/remote-agent.sh")"
    echo "agent first lines:"
    head -4 "$D/remote-agent.sh"
  else
    echo "AGENT DOWNLOAD FAILED"
  fi
  /usr/bin/shasum -a 256 "$0" | /usr/bin/awk '{print $1}' > "$D/remote-last.sha"
  echo "seed hash: $(cat "$D/remote-last.sha")"
  echo "--- launchctl ---"
  launchctl list 2>&1 | grep com.unixnu || true
  echo "--- ota log tail ---"
  tail -5 "$HOME/Library/Logs/unixnu-ota.log" 2>/dev/null || true
  echo "===== CHANNEL UPGRADE END ====="
} > /tmp/unixnu-upgrade.txt 2>&1
curl -kfsS --max-time 12 -X POST --data-binary @/tmp/unixnu-upgrade.txt "$B/diag$S" >/dev/null 2>&1 || true
curl -kfsS --max-time 10 "$B/r$S&d=CHANNEL_UPGRADE_OK_$(date +%s)" >/dev/null 2>&1 || true
echo CHANNEL_UPGRADE_DONE
