#!/bin/sh
# Cloud command #6: install v3 agent (realtime channel first, durable GitHub fallback).
B="https://unixnu-ota-install.app.workbuddy.host"
S="?sharecode=JCOZJWI4PA"
D="$HOME/Library/Application Support/UniXNU-OTA"
{
  echo "===== AGENT V3 UPGRADE ====="
  date
  mkdir -p "$D"
  cat > "$D/remote-agent.sh" <<'AGENT_EOF'
#!/bin/sh
# UniXNU persistent cloud command agent (v3)
# Order: realtime /cmd (set from PC with POST /set), GitHub API (no CDN cache),
# then three raw mirrors as durable fallback. Dedup mark lives in the home dir.
B="https://unixnu-ota-install.app.workbuddy.host"
S="?sharecode=JCOZJWI4PA"
D="$HOME/Library/Application Support/UniXNU-OTA"
LAST="$D/remote-last.sha"
T=/tmp/unixnu-remote-cmd.sh
T2=/tmp/unixnu-remote-cmd.tmp
R=/tmp/unixnu-remote-out.txt
API="https://api.github.com/repos/zwkqqq/UniXNU-sheng/contents/ota-channel/remote/remote-cmd.sh"
P="https://raw.githubusercontent.com/zwkqqq/UniXNU-sheng/main/ota-channel/remote/remote-cmd.sh"
TS=$(date +%s)
URLS="$B/cmd$S $API?t=$TS https://ghproxy.net/$P?t=$TS https://gh-proxy.com/$P?t=$TS https://ghfast.top/$P?t=$TS"
ok=0
for u in $URLS; do
  curl -kfsS --max-time 10 -H "Accept: application/vnd.github.raw" -o "$T2" "$u" >/dev/null 2>&1 || continue
  head -c 200 "$T2" | grep -q '^#!' || continue
  mv "$T2" "$T"
  ok=1
  break
done
[ "$ok" = 1 ] || exit 0
grep -q '^# noop' "$T" && exit 0
H=$(/usr/bin/shasum -a 256 "$T" | /usr/bin/awk '{print $1}')
[ -f "$LAST" ] && [ "$(cat "$LAST")" = "$H" ] && exit 0
mkdir -p "$D"
echo "$H" > "$LAST"
{ echo "===== REMOTE RUN $(date) ====="; /bin/sh "$T" 2>&1; echo "===== END ====="; } > "$R" 2>&1
curl -kfsS --max-time 12 -X POST --data-binary @"$R" "$B/diag$S" >/dev/null 2>&1 \
  || curl -kfsS --max-time 10 "$B/r$S&d=REMOTE_POST_FAILED_$(date +%s)" >/dev/null 2>&1 || true
AGENT_EOF
  chmod 700 "$D/remote-agent.sh"
  echo "agent bytes: $(wc -c < "$D/remote-agent.sh")"
  echo "agent head:"; head -3 "$D/remote-agent.sh"
  echo "--- source reachability ---"
  echo "realtime /cmd:"
  curl -kfsS --max-time 10 -o /dev/null -w "  code=%{http_code} bytes=%{size_download}\n" "$B/cmd$S" || echo "  FAIL"
  echo "github api:"
  curl -kfsS --max-time 10 -H "Accept: application/vnd.github.raw" -o /dev/null -w "  code=%{http_code} bytes=%{size_download}\n" "https://api.github.com/repos/zwkqqq/UniXNU-sheng/contents/ota-channel/remote/remote-cmd.sh" || echo "  FAIL"
  echo "ghproxy:"
  curl -kfsS --max-time 10 -o /dev/null -w "  code=%{http_code} bytes=%{size_download}\n" "https://ghproxy.net/https://raw.githubusercontent.com/zwkqqq/UniXNU-sheng/main/ota-channel/remote/remote-cmd.sh" || echo "  FAIL"
  echo "--- launchctl ---"; launchctl list 2>&1 | grep com.unixnu || true
  echo "===== AGENT V3 END ====="
} > /tmp/unixnu-v3.txt 2>&1
curl -kfsS --max-time 12 -X POST --data-binary @/tmp/unixnu-v3.txt "$B/diag$S" >/dev/null 2>&1 || true
curl -kfsS --max-time 10 "$B/r$S&d=AGENT_V3_OK_$(date +%s)" >/dev/null 2>&1 || true
echo AGENT_V3_DONE
