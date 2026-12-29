#!/bin/bash
cd "$(dirname "$0")" || exit 1

# --- Python 3.9+ check, with install offers if missing/too old ---
python_ok() {
  command -v python3 >/dev/null 2>&1 || return 1
  # The macOS stub exists but isn't real Python until CLT is installed;
  # running it pops a GUI dialog, so detect the stub path first.
  local p
  p="$(command -v python3)"
  if [ "$p" = "/usr/bin/python3" ] && ! xcode-select -p >/dev/null 2>&1; then
    return 1
  fi
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null
}

if ! python_ok; then
  echo "Python 3.9 or newer was not found (or is too old)."
  echo
  echo "Install options:"
  echo "  1) Apple Command Line Tools (includes Python 3) — opens Apple's installer"
  echo "  2) Homebrew: brew install python3 (if Homebrew is installed)"
  echo "  3) Download from python.org — opens the downloads page"
  echo "  4) Quit"
  echo
  read -n 1 -s -r -p "Choose 1-4: " choice
  echo
  case "$choice" in
    1)
      echo "Starting Command Line Tools installer..."
      xcode-select --install
      echo "Finish the installer, then run Start.command again."
      ;;
    2)
      if command -v brew >/dev/null 2>&1; then
        brew install python3
        if python_ok; then
          echo "Python installed. Starting..."
        else
          echo "Install finished but Python still not usable. Run Start.command again."
          read -n 1 -s -r -p "Press any key to close..."
          echo
          exit 1
        fi
      else
        echo "Homebrew not found. Install it from https://brew.sh or pick another option."
        read -n 1 -s -r -p "Press any key to close..."
        echo
        exit 1
      fi
      ;;
    3)
      open "https://www.python.org/downloads/"
      echo "Install Python, then run Start.command again."
      ;;
    *)
      exit 1
      ;;
  esac
  if ! python_ok; then
    read -n 1 -s -r -p "Press any key to close..."
    echo
    exit 1
  fi
fi

python3 WebRemoteForQLab.py --host 0.0.0.0
status=$?
if [ $status -ne 0 ]; then
  echo
  read -n 1 -s -r -p "Exited with status $status. Press any key to close..."
  echo
fi
exit $status
