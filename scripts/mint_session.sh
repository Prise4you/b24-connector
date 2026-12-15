#!/usr/bin/env bash
set -euo pipefail
test -n "$NLM_MASTER_TOKEN" || { echo 'Missing NotebookLM master token' >&2; exit 1; }
install -d -m 700 "$HOME/.notebooklm/profiles/default"
umask 077
printf '%s' "$NLM_MASTER_TOKEN" > "$HOME/.notebooklm/profiles/default/master_token.json"
unset NLM_MASTER_TOKEN
notebooklm login --master-token-refresh >/dev/null 2>&1 || { echo 'NotebookLM session mint failed' >&2; exit 1; }
notebooklm auth check --test --passive --json 2>/dev/null | python -c 'import json,os,sys; d=json.load(sys.stdin); expected=os.environ["EXPECTED_ACCOUNT_EMAIL"]; sys.exit(0 if expected and d["status"]=="ok" and d["checks"]["token_fetch"] is True and d["account"]["email"]==expected else 1)'
