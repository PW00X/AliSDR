#!/usr/bin/env bash
set -euo pipefail

if (( EUID == 0 )); then
    echo "Run this installer as the user who should run the worker." >&2
    exit 1
fi
if [[ $# -lt 1 || $# -gt 2 || ! $1 =~ ^https?://[^/@?#[:space:]]+/?$ || ( $# == 2 && $2 != --ask-password ) ]]; then
    echo "Usage: ./install-service.sh http://RECEIVER:2424 [--ask-password]" >&2
    exit 2
fi
bundle=$(cd -- "$(dirname -- "$0")" && pwd)
state="$HOME/.local/share/alisdr-worker-service"
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
umask 077
mkdir -p "$state" "$units"
token=''
if [[ ${2:-} == --ask-password ]]; then
    read -r -s -p 'Receiver password: ' token
    echo
fi
tmp=$(mktemp "$state/connection.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
printf '%s\n' "$1" "$token" > "$tmp"
mv -f -- "$tmp" "$state/connection.txt"
ln -sfnT -- "$bundle" "$state/bundle"
install -m 600 "$bundle/alisdr-worker.service" "$units/alisdr-worker.service"
if [[ $(loginctl show-user "$(id -un)" -p Linger --value) != yes ]]; then
    loginctl enable-linger "$(id -un)"
fi
systemctl --user daemon-reload
systemctl --user enable alisdr-worker.service
systemctl --user restart alisdr-worker.service
systemctl --user is-active alisdr-worker.service
