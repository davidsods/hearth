#!/usr/bin/env bash
# Hearth real-machine E2E: launch -> Welcome -> onboarding -> Install & start -> daemon -> Telegram.
# Fails at the FIRST broken step with a clear message. Never prints the Telegram token.
# Usage:
#   e2e-dev.sh                    full run (clicks Install & start)
#   e2e-dev.sh --no-install       stop at "Ready to install"
#   e2e-dev.sh --assert-installed only post-install checks (config, daemon, menu, Telegram)
# Env: HEARTH_APP=/Applications/Hearth.app  E2E_TELEGRAM_WAIT=120  E2E_INSTALL_TIMEOUT=900
# Needs: Accessibility for the terminal/agent running it (Privacy & Security > Accessibility)
#        and Automation of "System Events" for the UI steps; Command Line Tools (swiftc).
set -uo pipefail
APP="${HEARTH_APP:-/Applications/Hearth.app}"
SUP="$HOME/Library/Application Support/Hearth"
TOKEN_FILE="$HOME/.hearth/telegram-bot-token"
PY="$SUP/venv/bin/python"
MODE="${1:-full}"
WORK="$(mktemp -d /tmp/hearth-e2e.XXXX)"
STEP=0
redact() { sed -E 's/[0-9]{6,}:[A-Za-z0-9_-]{25,}/<REDACTED_TOKEN>/g'; }
step() { STEP=$((STEP+1)); printf '\n[%02d] %s\n' "$STEP" "$*"; }
ok()   { printf '     PASS %s\n' "$*"; }
fail() { printf '     FAIL step %02d: %s\n' "$STEP" "$*" | redact; exit 1; }

# ---------- helpers ----------
cat > "$WORK/cg.swift" <<'EOF'
import CoreGraphics
// front-to-back onscreen windows: index owner layer width height
let l = CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements], kCGNullWindowID) as! [[String:Any]]
var i = 0
for w in l { let b = w["kCGWindowBounds"] as! [String:Any]
  print(i, (w["kCGWindowOwnerName"] as? String ?? "?").replacingOccurrences(of:" ", with:"_"), w["kCGWindowLayer"]!, b["Width"]!, b["Height"]!); i += 1 }
EOF
swiftc -O "$WORK/cg.swift" -o "$WORK/cg" 2>/dev/null || fail "cannot compile CG helper (need Command Line Tools)"

# JXA walkers. $1 = window name ('*' = all Hearth windows)
jx() { osascript -l JavaScript - "$@" 2>&1; }
ax_buttons() { jx "$1" <<'EOF'
function run(a){var p=Application('System Events').processes.byName('Hearth'),o=[];
function w(e,d){if(d>12)return;var r='';try{r=e.role()}catch(x){}
 if(r=='AXButton'){var s='';try{s=e.subrole()}catch(x){}; if(!/Close|Zoom|Minimi|FullScreen/.test(s||'')){var t='';try{t=e.title()||e.name()||''}catch(x){};var en='';try{en=e.enabled()}catch(x){};o.push((t||'<EMPTY>')+'|'+en)}}
 var k=[];try{k=e.uiElements()}catch(x){};for(var i=0;i<k.length;i++)w(k[i],d+1)}
p.windows().forEach(function(x){if(a[0]=='*'||x.name()==a[0])w(x,0)});return o.join('\n')}
EOF
}
ax_click() { jx "$1" "$2" <<'EOF'
function run(a){var p=Application('System Events').processes.byName('Hearth'),done=false;
function w(e,d){if(done||d>12)return;var r='';try{r=e.role()}catch(x){}
 if(r=='AXButton'){var t='';try{t=e.title()||e.name()}catch(x){};if(t==a[1]){e.click();done=true;return}}
 var k=[];try{k=e.uiElements()}catch(x){};for(var i=0;i<k.length;i++)w(k[i],d+1)}
p.windows().forEach(function(x){if(x.name()==a[0])w(x,0)});return String(done)}
EOF
}
ax_texts() { jx "$1" <<'EOF'
function run(a){var p=Application('System Events').processes.byName('Hearth'),o=[];
function w(e,d){if(d>12)return;var r='';try{r=e.role()}catch(x){}
 if(r=='AXStaticText'){try{o.push(e.value())}catch(x){}}
 var k=[];try{k=e.uiElements()}catch(x){};for(var i=0;i<k.length;i++)w(k[i],d+1)}
p.windows().forEach(function(x){if(a[0]=='*'||x.name()==a[0])w(x,0)});return o.join('\n')}
EOF
}
tg() { # tg METHOD [json]; token read from file inside python, never echoed
  "$PY" - "$1" "${2:-{\}}" "$TOKEN_FILE" <<'EOF'
import json,sys,urllib.request,pathlib
m,params,tf=sys.argv[1],json.loads(sys.argv[2]),sys.argv[3]
tok=pathlib.Path(tf).read_text().strip()
req=urllib.request.Request(f"https://api.telegram.org/bot{tok}/{m}",data=json.dumps(params).encode(),headers={"Content-Type":"application/json"})
try: print(urllib.request.urlopen(req,timeout=30).read().decode().replace(tok,"<TOKEN>"))
except Exception as e: print(json.dumps({"ok":False,"err":str(e).replace(tok,"<TOKEN>")}))
EOF
}

# ---------- preflight ----------
step "Preflight"
[ -d "$APP" ] || fail "$APP missing"
[ -s "$TOKEN_FILE" ] || fail "token file missing at $TOKEN_FILE"
osascript -e 'tell application "System Events" to get name of every process' >/dev/null 2>&1 || fail "no Automation access to System Events"
osascript -e 'tell application "System Events" to get UI elements of process "Finder"' >/dev/null 2>&1 || fail "Accessibility not granted to this terminal (Privacy & Security > Accessibility)"
curl -sf -m 5 http://127.0.0.1:11434/api/tags >/dev/null || fail "Ollama not reachable on 127.0.0.1:11434"
ok "app, token file, AX, Ollama"

if [ "$MODE" != "--assert-installed" ]; then
  step "Launch Hearth -> Welcome must be onscreen AND frontmost"
  if pgrep -x Hearth >/dev/null; then osascript -e 'quit app "Hearth"' >/dev/null 2>&1; sleep 2; fi
  open "$APP"; for _ in $(seq 20); do pgrep -x Hearth >/dev/null && break; sleep 0.5; done
  pgrep -x Hearth >/dev/null || fail "Hearth process did not start"
  sleep 3; "$WORK/cg" > "$WORK/cg.txt"
  grep -qE ' Hearth 0 520 560$' "$WORK/cg.txt" || fail "no onscreen Welcome window after launch (click-does-nothing bug)"
  FRONT=$(awk '$3==0{print $2; exit}' "$WORK/cg.txt")
  [ "$FRONT" = "Hearth" ] || fail "Welcome exists but is BEHIND '$FRONT' (app does not activate)"
  ok "Welcome onscreen and frontmost"

  step "No stray tiny lifecycle window visible"
  T=$(awk '$2=="Hearth" && $3==0 && ($4<=10 || $5<=10)' "$WORK/cg.txt")
  [ -z "$T" ] || fail "visible tiny Hearth window: $T"
  ok "none"

  step "Welcome buttons have accessible labels"
  ax_buttons "Welcome to Hearth" > "$WORK/btn.txt"
  grep -q '^<EMPTY>|' "$WORK/btn.txt" && fail "EMPTY AX titles on Welcome buttons: $(tr '\n' ' ' < "$WORK/btn.txt")"
  ok "$(tr '\n' ' ' < "$WORK/btn.txt")"

  step "Onboarding (checklist; may auto Install & start)"
  T0=$(date +%s)
  while [ $(( $(date +%s) - T0 )) -lt "${E2E_ONBOARDING_WAIT:-180}" ]; do
    if [ "$(defaults read com.hearth.app hearth.onboarding.completed 2>/dev/null)" = "1" ]; then
      ok "onboarding completed (auto or prior run)"
      break
    fi
    ax_texts "Welcome to Hearth" | grep -q "Ready to install" && break
    sleep 2
  done
  [ "$MODE" = "--no-install" ] && { echo "Stopping before Install (--no-install)"; exit 0; }

  if [ "$(defaults read com.hearth.app hearth.onboarding.completed 2>/dev/null)" != "1" ]; then
    ax_texts "Welcome to Hearth" | grep -q "Ready to install" || fail "never reached Ready to install"
    ok "Ready to install"
    step "Install & start (if not already auto-started)"
    if ax_buttons "Welcome to Hearth" | grep -qE '^Install & start\|true'; then
      [ "$(ax_click 'Welcome to Hearth' 'Install & start')" = "true" ] || fail "Install & start not clickable"
    fi
    T1=$(date +%s)
    sleep 2
    while ax_buttons "Welcome to Hearth" | grep -qE '^Working'; do
      [ $(( $(date +%s) - T1 )) -gt "${E2E_INSTALL_TIMEOUT:-900}" ] && fail "stuck on Working…"
      sleep 3
    done
    ERR=$(ax_texts "Welcome to Hearth" | grep -iE "error|failed|missing|denied" | head -3)
    [ -z "$ERR" ] || fail "lastError shown: $ERR"
    ok "install returned without visible error"
  fi
fi

# ---------- post-install ----------
step "Onboarding flag + .env keys (values never printed)"
[ "$(defaults read com.hearth.app hearth.onboarding.completed 2>/dev/null)" = "1" ] || fail "hearth.onboarding.completed != 1"
[ -f "$SUP/.env" ] || fail ".env missing"
for k in HEARTH_TELEGRAM_BOT_TOKEN HEARTH_OLLAMA_MODEL HEARTH_CHANNEL_TELEGRAM_ENABLED; do
  # Allow empty allowlist (KEY=) — only require non-empty for keys that must have values
  if [ "$k" = "HEARTH_TELEGRAM_ALLOWED_CHAT_IDS" ]; then
    grep -q "^$k=" "$SUP/.env" || fail ".env key $k missing"
  else
    grep -q "^$k=." "$SUP/.env" || fail ".env key $k empty/missing"
  fi
done
grep -q '^HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=' "$SUP/.env" || fail ".env key HEARTH_TELEGRAM_ALLOWED_CHAT_IDS missing"
ok ".env ok"

step "Daemon Settings() parses exactly as launchd runs it (cwd=Application Support)"
OUT=$(cd "$SUP" && env -i HOME="$HOME" PATH=/usr/bin:/bin "$PY" -c 'from hearth_daemon.config import Settings; Settings(); print("parsed")' 2>&1 | tail -1)
[ "$OUT" = "parsed" ] || fail "daemon config fails: $OUT"
ok "parsed"

step "LaunchAgent loaded and process stable for 30s (no KeepAlive crash loop)"
D="gui/$(id -u)/com.hearth.daemon"
launchctl print "$D" >/dev/null 2>&1 || fail "LaunchAgent not loaded"
lp() { launchctl print "$D" | awk -v k="$1" '$1==k && $2=="=" {print $3; exit}'; }
R1=$(lp runs); P1=$(lp pid); LB=$(wc -c < "$SUP/logs/hearth-daemon.stderr.log" 2>/dev/null || echo 0)
sleep 30
R2=$(lp runs); P2=$(lp pid)
NEWTB=$(tail -c +$((LB+1)) "$SUP/logs/hearth-daemon.stderr.log" 2>/dev/null | grep -E "Traceback|Error" | tail -2)
{ [ -n "$P2" ] && [ "$P2" -gt 0 ] 2>/dev/null && [ "$P1" = "$P2" ] && [ "$R1" = "$R2" ] && [ -z "$NEWTB" ]; } \
  || fail "daemon restarting or crashed (runs $R1->$R2, pid '$P1'->'$P2'). stderr: $NEWTB"
ok "pid $P2 stable, runs=$R2"

step "Menu bar status matches reality"
osascript -e 'tell application "System Events" to tell process "Hearth" to click menu bar item 1 of menu bar 2' >/dev/null 2>&1; sleep 1
MENU=$(ax_texts '*'); osascript -e 'tell application "System Events" to key code 53' >/dev/null 2>&1
echo "$MENU" | grep -qiE 'Working|Starting' || fail "menu shows: $(echo "$MENU" | tr '\n' ' ')"
P_NOW=$(lp pid)
{ [ -n "$P_NOW" ] && [ "$P_NOW" -gt 0 ] 2>/dev/null; } || fail "menu says working but launchctl pid='$P_NOW'"
ok "$(echo "$MENU" | grep -Ei 'Working|Starting|attention' | tr '\n' ' ') (pid $P_NOW)"

step "Telegram getMe"
tg getMe | grep -q '"ok": *true' || fail "getMe: $(tg getMe)"
ok "bot reachable"

step "Telegram round trip (human/test account sends Hello; daemon must reply)"
# Do NOT call getUpdates while the daemon polls (409 Conflict and it steals updates).
# A bot cannot read its own outgoing messages, so the reply is verified from daemon logs.
echo "     >>> Send 'Hello' to the bot now; waiting ${E2E_TELEGRAM_WAIT:-120}s"
LB=$(cat "$SUP"/logs/*.log 2>/dev/null | wc -c); T0=$(date +%s); GOT=""
while [ $(( $(date +%s) - T0 )) -lt "${E2E_TELEGRAM_WAIT:-120}" ]; do
  NEW=$(cat "$SUP"/logs/*.log 2>/dev/null | tail -c +$((LB+1)) | redact)
  echo "$NEW" | grep -qE "Traceback|ERROR" && fail "daemon error handling message: $(echo "$NEW" | grep -E 'Error|ERROR' | tail -2)"
  echo "$NEW" | grep -qiE "sent|repl(y|ied)|send_message" && { GOT=1; break; }
  sleep 3
done
[ -n "$GOT" ] || fail "no reply logged in ${E2E_TELEGRAM_WAIT:-120}s"
ok "daemon replied"
echo; echo "ALL E2E STEPS PASSED"