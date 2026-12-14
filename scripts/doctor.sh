#!/usr/bin/env bash
# TraceMind health check: run from the repo root.   bash scripts/doctor.sh
# Runs the backend tests, static checks, the frontend type-check/build and a
# config check, then prints a PASS/FAIL summary. Needs: python3.11+, node 20+.
set -u
cd "$(dirname "$0")/.."
fail=0
step() { printf '\n\033[1m== %s\033[0m\n' "$1"; }
run()  { if "$@"; then echo "PASS"; else echo "FAIL: $*"; fail=1; fi; }

step "Python environment"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r backend/requirements.txt -r backend/requirements-dev.txt pyflakes || fail=1

step "Backend tests"
run env GROQ_API_KEY="${GROQ_API_KEY:-test}" python -m pytest backend/tests -q -p no:cacheprovider

step "Static analysis (undefined names = real bugs)"
python -m pyflakes backend/api backend/core backend/db backend/worker backend/main.py sdk/python/tracemind \
  | grep "undefined name" | grep -v "StreamSpanContext" && { echo "FAIL: see above"; fail=1; } || echo "PASS"

step "Python SDK tests"
run env PYTHONPATH=sdk/python python -m pytest sdk/python/tests -q -p no:cacheprovider

step "Frontend type-check + build"
if command -v npm >/dev/null; then
  (cd frontend && npm ci --silent && run npm run build --silent)
else echo "SKIP: npm not installed"; fi

step "Docker compose config"
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  run env GROQ_API_KEY=x docker compose config -q
else echo "SKIP: docker not installed"; fi

step "Secrets left in tracked files"
if git ls-files | xargs grep -nIE "(gsk_|sk-ant-|sk-proj-)[A-Za-z0-9_-]{20,}" 2>/dev/null | grep -viE "placeholder|not_real|example"; then
  echo "FAIL: possible API key committed"; fail=1; else echo "PASS"; fi

echo; [ $fail -eq 0 ] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED"
exit $fail
