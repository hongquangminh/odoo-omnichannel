#!/usr/bin/env bash
set -euo pipefail

if [ $# -lt 3 ]; then
  echo "Usage: $0 <logfile> <module> <expected_min_tests>" >&2
  exit 1
fi

logfile="$1"
module="$2"
expected_min_tests="$3"

if [ ! -f "$logfile" ]; then
  echo "Error: logfile '$logfile' not found" >&2
  exit 1
fi

# Check for ERROR or CRITICAL level log lines at the start of log entries:
# Odoo log format: YYYY-MM-DD HH:MM:SS,mmm PID LEVEL db ...
if grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,]+ [0-9]+ (ERROR|CRITICAL) ' "$logfile"; then
  echo "Check failed: found ERROR or CRITICAL log lines in $logfile" >&2
  exit 1
fi

# Find test stats line for the specified module
# Format: ... INFO db odoo.tests.stats: <module>: <N> tests ...
stats_line=$(grep -E "odoo\.tests\.stats: ${module}: [0-9]+ tests?" "$logfile" || true)

if [ -z "$stats_line" ]; then
  echo "Check failed: no test stats line found for module '$module' in $logfile" >&2
  exit 1
fi

# Extract test count (first match)
tests_run=$(echo "$stats_line" | sed -n -E "s/.*odoo\.tests\.stats: ${module}: ([0-9]+) tests?.*/\1/p" | head -n 1)

if [ -z "$tests_run" ]; then
  echo "Check failed: unable to parse test count from line: $stats_line" >&2
  exit 1
fi

if [ "$tests_run" -lt "$expected_min_tests" ]; then
  echo "Check failed: module '$module' ran $tests_run tests, expected at least $expected_min_tests" >&2
  exit 1
fi

echo "Log check passed: module '$module' ran $tests_run tests (min $expected_min_tests), no ERROR/CRITICAL"
exit 0
