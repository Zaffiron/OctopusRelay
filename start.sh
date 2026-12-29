#!/bin/sh
# Starts Octopus Relay and opens it in the browser. The files to double-click run this.
cd "$(dirname "$0")" || exit 1

stop() {
  printf '\n%s\n\nPress Enter to close this window. ' "$1"
  read -r _
  exit 1
}

find_python() {
  for python in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null && return
  done
  return 1
}

missing=
find_python || missing="$missing python3"
command -v git >/dev/null || missing="$missing git"
# Keeps code written by AI away from the rest of the computer. It exists for Linux only.
[ "$(uname)" = Linux ] && ! command -v bwrap >/dev/null && missing="$missing bubblewrap"

if [ -n "$missing" ] && command -v apt-get >/dev/null; then
  printf 'Octopus Relay needs these programs:%s\nInstall them now? This asks for your Linux password. [y/n] ' "$missing"
  read -r answer
  case $answer in
    # The names are separate words on purpose.
    # shellcheck disable=SC2086
    [yY]*) sudo apt-get update && sudo apt-get install -y $missing ;;
  esac
fi

find_python || stop "Octopus Relay needs Python 3.10 or newer. Get it from https://www.python.org/downloads/ and try again."
command -v git >/dev/null || stop "Octopus Relay needs Git. Get it from https://git-scm.com/downloads and try again."
"$python" -m relaymind app || stop "Octopus Relay stopped because of the problem above."
