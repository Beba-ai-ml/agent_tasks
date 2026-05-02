#!/usr/bin/env bash
# PreToolUse hook for worker-spawned `claude -p` instances.
# Reads JSON from stdin (Claude Code hook contract), checks Bash commands
# against a deny-list, exits 2 to block, 0 to allow.

set -u

input="$(cat)"

# Extract command field
if command -v jq >/dev/null 2>&1; then
    cmd="$(printf '%s' "$input" | jq -r '.tool_input.command // empty')"
else
    cmd="$(printf '%s' "$input" | grep -oP '"command"\s*:\s*"\K[^"]*' | head -1)"
fi

[ -z "$cmd" ] && exit 0

deny() {
    echo "BLOCKED by agent_tasks deny-hook: $1" >&2
    exit 2
}

# --- rm -rf check ---
# Block ANY rm -rf whose first non-flag arg is NOT under
# /home/beba/agent_tasks/ or /tmp/.
if [[ "$cmd" =~ (^|[[:space:]\;\|\&])rm[[:space:]]+(-[rRfF]+[^[:space:]]*[[:space:]]+)+([^[:space:]]+) ]]; then
    target="${BASH_REMATCH[3]}"
    case "$target" in
        /home/beba/agent_tasks|/home/beba/agent_tasks/*) ;;  # allow
        /tmp|/tmp/*) ;;  # allow
        *) deny "rm -rf outside allowed paths (target: $target)" ;;
    esac
fi

# --- git push --force ---
if echo "$cmd" | grep -qE '\bgit\s+push\b'; then
    if echo "$cmd" | grep -qE -- '(--force\b|--force-with-lease\b|\s-f(\s|$))'; then
        deny "git push --force"
    fi
fi

# --- destructive SQL ---
if echo "$cmd" | grep -qiE '\bDROP\s+(TABLE|DATABASE|SCHEMA)\b'; then
    deny "DROP TABLE/DATABASE/SCHEMA"
fi

# --- system power commands ---
if echo "$cmd" | grep -qE '\b(shutdown|reboot|halt|poweroff)\b'; then
    deny "system power command"
fi

# --- sudo ---
if echo "$cmd" | grep -qE '(^|[[:space:]\|\;\&])sudo\b'; then
    deny "sudo not permitted"
fi

# --- fork bomb ---
if echo "$cmd" | grep -qE ':\(\)\s*\{\s*:\|:&\s*\};:'; then
    deny "fork bomb"
fi

# --- dd to device ---
if echo "$cmd" | grep -qE '\bdd\b.*\bof=/dev/'; then
    deny "dd to /dev/"
fi

# --- filesystem format ---
if echo "$cmd" | grep -qE '\bmkfs(\.|[[:space:]])'; then
    deny "mkfs"
fi

# --- chmod 777 on system paths ---
if echo "$cmd" | grep -qE '\bchmod\s+(-R\s+)?777\s+/(etc|usr|bin|sbin|lib|var|root)(/|\b)'; then
    deny "chmod 777 on system path"
fi

# --- > /dev/sda etc. (raw device write) ---
if echo "$cmd" | grep -qE '>\s*/dev/(sd[a-z]|nvme|hd[a-z])'; then
    deny "redirect to raw device"
fi

exit 0
