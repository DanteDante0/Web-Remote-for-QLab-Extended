#!/bin/bash
pids="$(pgrep -f "WebRemoteForQLab\.py")"
if [ -z "$pids" ]; then
  echo "Web Remote for QLab is not running."
  sleep 1.5
  exit 0
fi

pkill -TERM -f "WebRemoteForQLab\.py"
for _ in 1 2 3 4 5; do
  if ! pgrep -f "WebRemoteForQLab\.py" >/dev/null 2>&1; then
    echo "Web Remote for QLab stopped."
    sleep 1
    exit 0
  fi
  sleep 0.2
done

pkill -KILL -f "WebRemoteForQLab\.py" >/dev/null 2>&1
echo "Web Remote for QLab stopped."
sleep 1
