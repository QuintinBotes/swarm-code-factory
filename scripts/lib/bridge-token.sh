# shellcheck shell=sh
# The local CLI bridge's shared token, kept in one file both sides read (#603):
# `make cli-bridge` on the host and `scripts/dev.sh` for the dev stack. Source this
# file from the repository root, then call scf_bridge_token.
#
#   - SCF_CLI_BRIDGE_TOKEN set in the environment wins, as an override.
#   - Otherwise the token is read from deploy/secrets/bridge-token (gitignored),
#     created on first use with mode 600, and exported as SCF_CLI_BRIDGE_TOKEN.
#
# The token is never printed. POSIX sh, so Make recipes can use it as well.

scf_bridge_token_file=deploy/secrets/bridge-token

scf_bridge_token() {
  [ -n "${SCF_CLI_BRIDGE_TOKEN:-}" ] && return 0
  if [ ! -s "$scf_bridge_token_file" ]; then
    mkdir -p "$(dirname "$scf_bridge_token_file")"
    (umask 077 && openssl rand -hex 16 >"$scf_bridge_token_file") || return 1
  fi
  SCF_CLI_BRIDGE_TOKEN=$(cat "$scf_bridge_token_file")
  export SCF_CLI_BRIDGE_TOKEN
}
