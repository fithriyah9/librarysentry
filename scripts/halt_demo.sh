#!/bin/bash
# H14-H20 halt demo: a slow run in one process, `halt` from a second,
# then `resume`. Run from the repo root.
set -u
cd "$(dirname "$0")/.."
export PYTHONPATH=src

python3 -m librarysentry resume >/dev/null 2>&1 || true

python3 -m librarysentry run --demo-slow 30 > /tmp/halt-demo-run.out 2>&1 &
RUN_PID=$!
sleep 2
python3 -m librarysentry halt --reason "H14-H20 demo halt"
wait $RUN_PID
echo "run exit code: $?"
cat /tmp/halt-demo-run.out
echo "--- monitor while HALTED ---"
python3 -m librarysentry monitor --lines 5
python3 -m librarysentry resume
