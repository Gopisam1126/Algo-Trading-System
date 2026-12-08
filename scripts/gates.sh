#!/usr/bin/env bash
# Gatekeeper: G1-G7 plus the milestone verdict. Deterministic only.
# Usage: scripts/gates.sh        env: SUT_DIR (the Verifier sandbox; required for G5/G7)
# Every gate runs even after a failure. A gate that cannot run is a FAIL.
# Changing this file, scripts/verification/gatekeeper.py or verification/allowlist.txt
# needs human approval and a gate_change row in verification/ledger.jsonl.
#
# Installed 7 Dec 2026 from the 19 Nov 2026 dry run (tickround) and adapted to this
# stack (G-0002): G1-G4 are CI's own commands (ci.yml, /sdlc Phase 8), run from Code/
# in the constrained venv CI builds, with Docker REQUIRED (0 skipped).
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CODE="$ROOT/Code"
cd "$CODE" || exit 2
SUT_DIR="${SUT_DIR:?set SUT_DIR to the Verifier sandbox}"
G="$ROOT/.gates"
# G-0006: a path handed to Windows Python inside an option value (json:<path>) is not
# converted by MSYS, so /c/Users/... landed in C:\c\Users\...; use the mixed form.
if command -v cygpath >/dev/null 2>&1; then G="$(cygpath -m "$G")"; fi
mkdir -p "$G/logs"
PY="$CODE/.venv/Scripts/python.exe"
[ -x "$PY" ] || PY="$CODE/.venv/bin/python"
GK="$ROOT/scripts/verification/gatekeeper.py"

declare -A R
gate() {  # gate <id> <description> <function>
  local id="$1" desc="$2" fn="$3"
  if "$fn" >"$G/logs/$id.log" 2>&1; then R[$id]=PASS; else R[$id]=FAIL; fi
  printf '%-3s %-4s %s   (log: .gates/logs/%s.log)\n' "$id" "${R[$id]}" "$desc" "$id"
}

g1() {  # CI's install into the constrained venv; every distribution once; registry + import
  "$PY" -m pip install -q --disable-pip-version-check -c constraints.txt -e ".[dev]" || return 1
  "$PY" -m pip install -q --disable-pip-version-check --no-deps --upgrade "autobahn==26.10.2" || return 1
  # G-0005: kiteconnect declares autobahn==19.11.2; CI installs 26.10.2 on purpose
  # (B7: the pin is declarative). That ONE line is tolerated; any other conflict fails.
  local chk; chk=$("$PY" -m pip check 2>&1); echo "$chk"
  if printf '%s\n' "$chk" | grep -v '^No broken requirements found\.$' \
      | grep -v '^kiteconnect [0-9.]* has requirement autobahn\[twisted\]==19\.11\.2, but you have autobahn 26\.10\.2\.$' \
      | grep -q .; then return 1; fi
  "$PY" - <<'EOF' || return 1
import importlib.metadata as md, pathlib, re, sys
names = [re.sub(r"[-_.]+", "-", d.metadata["Name"]).lower() for d in md.distributions() if d.metadata["Name"]]
dupes = sorted({n for n in names if names.count(n) > 1})
site = pathlib.Path(sys.prefix) / "Lib" / "site-packages"
stash = sorted(p.name for p in site.glob("~*")) if site.is_dir() else []
print("duplicate distributions:", dupes, "| pip stash debris:", stash)
sys.exit(1 if dupes or stash else 0)
EOF
  "$PY" "$GK" g1 --root "$ROOT"
}
g2() { "$PY" -m mypy src && "$PY" -W error -m compileall -q src; }
g3() {
  "$PY" -m ruff check . && "$PY" -m ruff format --check . &&
    "$PY" -m bandit -r src/ -q --severity-level medium --confidence-level medium
}
g4() {
  REQUIRE_DOCKER=1 "$PY" -m pytest tests/ -q -p no:cacheprovider --junitxml="$G/junit.xml" \
    --cov=src/algotrader --cov-report=term --cov-report="json:$G/coverage.json"; local rc=$?
  echo "pytest exit $rc"
  "$PY" scripts/coverage_gate.py "$G/coverage.json"; local cov=$?
  echo "coverage gate exit $cov"
  "$PY" "$GK" g4 --root "$ROOT" --junit "$G/junit.xml" && [ "$rc" -eq 0 ] && [ "$cov" -eq 0 ]
}
g5() { "$PY" "$GK" g5 --root "$ROOT" --sut "$SUT_DIR"; }
g6() { "$PY" "$GK" g6 --root "$ROOT"; }
g7() { "$PY" "$GK" g7 --root "$ROOT" --sut "$SUT_DIR"; }

rm -f "$G/g5.json" "$G/junit.xml"
gate G1 "constrained install; dists once; PyPI confirms + imports each" g1
gate G2 "mypy src (strict); compileall -W error" g2
gate G3 "ruff check; ruff format --check; bandit (medium)" g3
gate G4 "pytest REQUIRE_DOCKER=1, 0 skipped w/o ledger; coverage gate" g4
gate G5 "re-run exec evidence; output matches the recorded excerpt" g5
gate G6 "the artifacts' referenced paths exist; internal links resolve" g6
gate G7 "ledger schema + status rules; file/web evidence reproduces" g7

summary="G1=${R[G1]},G2=${R[G2]},G3=${R[G3]},G4=${R[G4]},G5=${R[G5]},G6=${R[G6]},G7=${R[G7]}"
"$PY" "$GK" verdict --root "$ROOT" --gates "$summary"
