#!/usr/bin/env bash
# Validates deploy/haf_api_node against a haf_api_node checkout, as haf_fyp's compose-validate
# lane does: the module and its log_rotation file are added the way deploy/haf_api_node/README.md
# describes, then the stack must render (with and without the `servers` profile) and
# haf_api_node's own log-rotation check must pass.
# Usage: ci/compose_validate.sh <haf_ai checkout> <haf_api_node checkout, modified in place>
set -euo pipefail
app="$1"; node="$2"
cp "$app/deploy/haf_api_node/haf_ai.yaml" "$node/haf_ai.yaml"
cp "$app/deploy/haf_api_node/log_rotation/haf_ai.log_rotation.yaml" "$node/log_rotation/"
grep -q '^  - haf_ai.yaml$' "$node/compose.yml" || sed -i 's|^  - haf_fyp.yaml$|&\n  - haf_ai.yaml|' "$node/compose.yml"
grep -q 'haf_ai.log_rotation' "$node/log_rotation/compose.log_rotation.yml" || \
  sed -i 's|^  - log_rotation/haf_base.log_rotation.yaml$|  - log_rotation/haf_ai.log_rotation.yaml\n&|' "$node/log_rotation/compose.log_rotation.yml"
grep -q '^  - haf_ai.yaml$' "$node/compose.yml"
grep -q 'haf_ai.log_rotation' "$node/log_rotation/compose.log_rotation.yml"
cd "$node"
[ -f .env ] || cp .env.example .env
docker compose --profile core --profile servers --profile haf-ai config --quiet
COMPOSE_PROFILES=core,haf-ai docker compose config --quiet   # without servers: haproxy is optional
"${PYTHON:-python3}" log_rotation/sync_log_rotation.py --check
echo "compose-validate OK"
