# Choose the Python that runs a project script. Sourced by the three launchers, never run alone.
#
# The shipped scripts are stdlib only, so they need an interpreter and not a virtual environment.
# The floor lives here and nowhere else. The launchers target bash 3.2, the bash on stock macOS.

RESEARCH_PYTHON_FLOOR_MAJOR=3
RESEARCH_PYTHON_FLOOR_MINOR=11

# True when "$1" starts and reports a Python at or above the floor. A missing, broken or too old
# interpreter is false.
research_python_qualifies() {
  "$1" -c "import sys; raise SystemExit(sys.version_info < ($RESEARCH_PYTHON_FLOOR_MAJOR, $RESEARCH_PYTHON_FLOOR_MINOR))" \
    >/dev/null 2>&1
}

# Print "$1"'s version as a comparable integer -- major * 1000 + minor -- or nothing when it cannot
# run. Nothing is read from the name: `python3.11` on PATH can be any version, and on a host with no
# versioned name at all `python3` is the only candidate there is.
research_python_version_code() {
  "$1" -c 'import sys; v = sys.version_info; print(v[0] * 1000 + v[1])' 2>/dev/null
}

# Run the script "$1" with the arguments that follow it, on the newest qualifying Python on PATH.
# With none, run it through uv, which fetches a managed Python once. With neither, say so and fail.
# The exec calls replace the shell, so this function returns only when it failed to start anything.
#
# Every candidate is probed and ranked, and the highest version wins. The first-qualifying-name loop
# this replaces ran `python3.11` whenever no 3.12+ name existed, even with a `python3` of 3.15 beside
# it -- the interpreter then could not parse the project it was asked to run (project 2026-12-02-005).
# The ranking stays bash 3.2 and adds no tool: the only commands are the interpreters themselves and
# the shell's own arithmetic.
research_run_python() {
  local script=$1
  shift
  local floor="$RESEARCH_PYTHON_FLOOR_MAJOR.$RESEARCH_PYTHON_FLOOR_MINOR"
  local floor_code=$((RESEARCH_PYTHON_FLOOR_MAJOR * 1000 + RESEARCH_PYTHON_FLOOR_MINOR))
  local candidate code best="" best_code=-1
  for candidate in python3.14 python3.13 python3.12 python3.11 python3; do
    command -v "$candidate" >/dev/null 2>&1 || continue
    code=$(research_python_version_code "$candidate") || continue
    case "$code" in
      ''|*[!0-9]*) continue ;;
    esac
    [ "$code" -ge "$floor_code" ] || continue
    if [ "$code" -gt "$best_code" ]; then
      best="$candidate"
      best_code="$code"
    fi
  done
  if [ -n "$best" ]; then
    exec "$best" "$script" "$@"
  fi
  if command -v uv >/dev/null 2>&1; then
    # --quiet keeps stdout clean for the JSON that agents parse. A failed fetch shows uv's own
    # error and a nonzero exit; it never falls back to a Python below the floor.
    exec uv run --quiet --no-project --python ">=$floor" "$script" "$@"
  fi
  local found="no python3 on PATH"
  if command -v python3 >/dev/null 2>&1; then
    found="python3 is $(python3 -c 'import sys; print(sys.version.split()[0])' 2>/dev/null || echo unknown)"
  fi
  echo "error: ${script##*/} needs Python $floor or later and none was found ($found)." >&2
  echo "Install Python $floor or later (for example 'brew install python'), or install uv" \
    "(https://docs.astral.sh/uv/) so this launcher can fetch one." >&2
  return 1
}
