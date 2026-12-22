#!/usr/bin/env bash
set -uo pipefail
mkdir -p "$HOME/.tailscale/state"
exec "$HOME/.local/bin/tailscaled" \
  --tun=userspace-networking \
  --statedir="$HOME/.tailscale/state" \
  --socket="$HOME/.tailscale/tailscaled.sock" \
  >> "$HOME/.tailscale/tailscaled.log" 2>&1
