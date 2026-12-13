#!/bin/bash
# Double-click this file to start optjournal. Keep the window open while you
# use it; close it to stop optjournal.
#
# The first start installs uv (the tool that runs optjournal) and Python, which
# takes a minute. Everything else happens in the page, including updates.

cd "$(dirname "$0")" || exit 1

UV="$(command -v uv 2>/dev/null)"
# Where uv's installers put it, which a double-clicked file's PATH need not hold.
for dir in .local/bin .cargo/bin; do
  if [ -z "$UV" ] && [ -x "$HOME/$dir/uv" ]; then
    UV="$HOME/$dir/uv"
  fi
done
if [ -z "$UV" ]; then
  echo "First start: installing uv, the tool that runs optjournal..."
  if ! curl -LsSf https://astral.sh/uv/install.sh | sh; then
    echo
    echo "Could not install uv. Check your internet connection and try again."
    read -r -p "Press Enter to close this window."
    exit 1
  fi
  UV="$HOME/.local/bin/uv"
fi
export UV

# The launcher runs on the interpreter the app does, so a first start fetches one.
"$UV" run --no-project --python "$(cat .python-version)" launcher/app.py
status=$?
if [ "$status" -ne 0 ]; then
  echo
  read -r -p "optjournal stopped (code $status). Press Enter to close this window."
fi
exit "$status"
