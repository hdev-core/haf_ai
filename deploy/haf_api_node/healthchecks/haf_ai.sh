#! /bin/sh

# HAF AI's agent check, for /status-api (it connects to this script's port, 7021, and reads
# "up" or "down #<reason>", as from every other check). HAF AI keeps no state and syncs no
# blocks, so there is no age to test and no HAF gate: it is up while its /health answers.
# An upstream being down does not fail /health (the tools answer source_unavailable then),
# so this reports whether the container can serve, not whether hivemind can.
#
# No shed_up: haproxy's haf-ai backend uses a plain httpchk, not an agent-check, so there is
# no maxconn for the shed level to set.

if wget -q --timeout="${HAF_AI_HEALTH_TIMEOUT:-2}" -O /dev/null \
    "${HAF_AI_HEALTH_URL:-http://haf-ai:8000/health}" 2>/dev/null; then
  echo "up"
  exit 0
fi
echo "down #haf_ai /health unresponsive"
exit 10
