#!/bin/sh
# Cloud command #7: replace desktop updater shortcut with a friendly wrapper.
# Uses `check --json` to decide, so no fragile Chinese text matching.
B="https://unixnu-ota-install.app.workbuddy.host"
S="?sharecode=JCOZJWI4PA"
D="$HOME/Library/Application Support/UniXNU-OTA"
F="$HOME/Desktop/检查并安装系统更新.command"
{
  echo "===== FRIENDLY SHORTCUT ====="
  date
  cp -f "$F" "$D/shortcut-original.bak" 2>/dev/null || true
  cat > "$F" <<'SHORTCUT_EOF'
#!/bin/bash
# UniXNU OTA friendly updater shortcut (installed from cloud)
D="$HOME/Library/Application Support/UniXNU-OTA"
PY="$(command -v python3 2>/dev/null || true)"
[ -n "$PY" ] || PY=/usr/bin/python3
CLI="$D/unixnu-ota.py"
CFG="$D/config.json"
echo "===== UniXNU 系统更新 ====="
J="$("$PY" "$CLI" --config "$CFG" check --json 2>/tmp/unixnu-check.err)"
RC=$?
if [ -z "$J" ]; then
  echo "[错误] 检查未能完成："
  cat /tmp/unixnu-check.err 2>/dev/null
  echo "可双击「导出诊断日志」查看细节。"
else
  LATEST=$(printf '%s' "$J" | grep -o '"latest": *"[^"]*"' | awk -F'"' '{print $4}' | head -1)
  ESP=$(printf '%s' "$J" | grep -o '"esp_detected": *[a-z]*' | awk '{print $2}' | head -1)
  AVAIL=$(printf '%s' "$J" | grep -o '"update_available": *[a-z]*' | awk '{print $2}' | head -1)
  echo "云端最新版本: ${LATEST:-未知}（manifest 已验签）"
  if [ "$ESP" != "true" ]; then
    echo "[i] 本机 ESP 在 macOS 侧暂不可挂载（FAT 驱动未签名 / SIP 开启），因此这里不执行写入。"
    echo "    这不是故障：检查、验签、每 6 小时自动提醒都正常。"
    echo "    真有新版本时由电脑端远程写入 ESP，无需在此操作。"
    RC=0
  elif [ "$AVAIL" = "true" ]; then
    echo "[*] 发现新版本，开始安装…"
    "$PY" "$CLI" --config "$CFG" update --yes
    RC=$?
    if [ "$RC" -ne 0 ]; then
      echo "[i] 安装未完成（防砖保护已中止），请用「导出诊断日志」并联系电脑端处理。"
    fi
  else
    echo "[OK] 已是最新版本，无需更新。"
    RC=0
  fi
fi
echo
read -r -p "按回车键关闭窗口..." _ || true
exit ${RC:-0}
SHORTCUT_EOF
  chmod 755 "$F"
  echo "shortcut bytes: $(wc -c < "$F")"
  echo "--- check --json probe ---"
  PY="$(command -v python3 2>/dev/null || true)"
  [ -n "$PY" ] || PY=/usr/bin/python3
  "$PY" "$D/unixnu-ota.py" --config "$D/config.json" check --json 2>&1 | head -5
  echo "--- launchctl ---"
  launchctl list 2>&1 | grep com.unixnu || true
  echo "===== FRIENDLY SHORTCUT END ====="
} > /tmp/unixnu-shortcut.txt 2>&1
curl -kfsS --max-time 12 -X POST --data-binary @/tmp/unixnu-shortcut.txt "$B/diag$S" >/dev/null 2>&1 || true
curl -kfsS --max-time 10 "$B/r$S&d=FRIENDLY_SHORTCUT_OK_$(date +%s)" >/dev/null 2>&1 || true
echo FRIENDLY_SHORTCUT_DONE
