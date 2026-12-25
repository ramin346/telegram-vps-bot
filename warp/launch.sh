#!/bin/sh
set -eu
umask 077
dir=/var/lib/pg-node/hermes-warp
real=$(cat "$dir/real")
legacy=$(cat "$dir/legacy")
stamp=/tmp/hermes-warp-tags.json
case "${1-}" in
  version) exec "$real" "$@" ;;
  convert)
    # PasarGuard live updates contain only routing and outbounds.
    [ "$#" -eq 5 ] && [ "$2" = pb ] && [ "$3" = -o ] || exit 70
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    "$dir/jq" -ce --argjson legacy "$legacy" --argjson live true --argjson ports '[]' --argjson existing "$(cat "$stamp")" \
      -f "$dir/route.jq" "$5" > "$tmp/config.json"
    "$real" convert pb -o "$4" "$tmp/config.json"
    exit ;;
  -c) [ "$#" -eq 2 ] && [ "$2" = stdin: ] || exit 70 ;;
  *) exit 70 ;;
esac
rm -f "$stamp"
payload=$("$dir/jq" -ce --argjson legacy "$legacy" --argjson live false --argjson ports "$(cat "$dir/ports")" \
    --argjson existing '[]' -f "$dir/route.jq") || exit 71
printf '%s' "$payload" | "$dir/jq" -ce '.routing.rules[] | select(.ruleTag=="hermes-warp") | .inboundTag' > "$stamp"
exec "$real" -c stdin: <<JSON
$payload
JSON
