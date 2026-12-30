#!/bin/sh
# Starts Octopus Relay and opens it in the browser. The files to double-click run this.
# It is given the number of steps that they have shown already.
cd "$(dirname "$0")" || exit 1

number=${1:-0}
total=$((number + 3))

step() {
  number=$((number + 1))
  printf '[%s of %s] %s %s\n' "$number" "$total" "$(date +%H:%M:%S)" "$1"
}

say() {
  printf '         %s\n' "$1"
}

stop() {
  printf '\nPROBLEM: %s\n\nPress Enter to close this window. ' "$1"
  read -r _
  exit 1
}

find_python() {
  for python in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null && return
  done
  return 1
}

# Say whether a program is there, and remember it if not.
check() {
  if [ "$2" = 0 ]; then say "$1: found"; else say "$1: missing"; missing="$missing $1"; fi
}

look() {
  missing=
  find_python; check python3 $?
  command -v git >/dev/null; check git $?
  # Keeps code written by AI away from the rest of the computer. It exists for Linux only.
  if [ "$(uname)" = Linux ]; then command -v bwrap >/dev/null; check bubblewrap $?; fi
}

step "Looking for the programs it needs"
look

step "Installing what is missing"
if [ -z "$missing" ]; then
  say "Nothing is missing."
elif command -v apt-get >/dev/null; then
  printf '         Install now:%s? [y/n] ' "$missing"
  read -r answer
  case $answer in
    [yY]*)
      say "Linux may ask for the password that you chose for it. You see nothing while you type it. Press Enter after it."
      say "Then the installer lists what it does. That can take a few minutes."
      # The names are separate words on purpose.
      # shellcheck disable=SC2086
      if sudo apt-get update && sudo apt-get install -y $missing; then
        say "Done. Looking again:"
      else
        say "The installation FAILED. The lines above say why. Looking for what is there:"
      fi
      look ;;
    *) say "Not installed." ;;
  esac
else
  say "It cannot install them on this system."
fi

find_python || stop "Octopus Relay needs Python 3.10 or newer. Get it from https://www.python.org/downloads/ and try again."
command -v git >/dev/null || stop "Octopus Relay needs Git. Get it from https://git-scm.com/downloads and try again."
[ -z "$missing" ] || say "It starts without$missing, but AI models cannot change code until that is installed."

step "Starting Octopus Relay"
"$python" -m relaymind app || stop "Octopus Relay stopped. The lines above say why."
