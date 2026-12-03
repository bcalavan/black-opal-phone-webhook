#!/usr/bin/env bash
# Usage: gapi.sh METHOD PATH [curl args...]   e.g. gapi.sh GET '/v1/listings?limit=100'
# Caches one Open API token (24h) in token.json (mode 600); never prints secrets.
set -euo pipefail
D=${GUESTY_TOKEN_DIR:-/tmp/guesty}; mkdir -p "$D"; T=$D/token.json
now=$(date +%s)
if [ ! -s "$T" ] || [ "$(jq -r '.exp // 0' "$T")" -le $((now+300)) ]; then
  resp=$(curl -s -X POST https://open-api.guesty.com/oauth2/token -H 'Content-Type: application/x-www-form-urlencoded' \
    --data-urlencode grant_type=client_credentials --data-urlencode scope=open-api \
    --data-urlencode "client_id=$GUESTY_CLIENT_ID" --data-urlencode "client_secret=$GUESTY_CLIENT_SECRET")
  tok=$(echo "$resp" | jq -r '.access_token // empty'); ttl=$(echo "$resp" | jq -r '.expires_in // 86400')
  [ -z "$tok" ] && { echo "token request failed: $(echo "$resp" | jq -c 'del(.access_token)')" >&2; exit 1; }
  umask 077; jq -n --arg t "$tok" --argjson e $((now+ttl)) '{access_token:$t,exp:$e}' > "$T"
fi
m=$1; p=$2; shift 2
curl -s -X "$m" "https://open-api.guesty.com$p" -H "Authorization: Bearer $(jq -r .access_token "$T")" -H 'Accept: application/json' "$@"
