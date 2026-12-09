# shellcheck shell=sh
# The SCF_* environment variables, with the old FORGE_* names as deprecated
# fallbacks for one release (#595). Source this file, then call scf_env_compat
# before reading any variable. The rules are the Python helper's
# (packages/contracts/scf_contracts/env.py):
#
#   - SCF_X wins. A value set only as FORGE_X is exported as SCF_X too, and
#     "FORGE_X is deprecated, set SCF_X (removed in <release>)" goes to stderr
#     once per name. The value is never printed.
#   - FORGE_X and SCF_X set to different values: scf_env_compat names the
#     variable and returns 1, so a script under `set -e` refuses to start.
#   - The same value under both names is fine.
#   - A value set only as SCF_X is exported as FORGE_X too, for any reader
#     that still uses the old name.
#
# POSIX sh, so Make recipes can use it as well as the bash scripts.

SCF_ENV_REMOVED_IN=0.2.0

scf_env_compat() {
  for _scf_name in $(env | sed -n 's/^\(FORGE_[A-Za-z0-9_]*\)=.*/\1/p; s/^\(SCF_[A-Za-z0-9_]*\)=.*/\1/p' | sort -u); do
    case "$_scf_name" in
      FORGE_*) _scf_suffix=${_scf_name#FORGE_} ;;
      *) _scf_suffix=${_scf_name#SCF_} ;;
    esac
    _scf_new="SCF_${_scf_suffix}"
    _scf_old="FORGE_${_scf_suffix}"
    eval "_scf_new_set=\${${_scf_new}+x} _scf_new_val=\${${_scf_new}-}"
    eval "_scf_old_set=\${${_scf_old}+x} _scf_old_val=\${${_scf_old}-}"
    if [ -n "$_scf_new_set" ] && [ -n "$_scf_old_set" ]; then
      if [ "$_scf_new_val" != "$_scf_old_val" ]; then
        echo "error: ${_scf_new} and ${_scf_old} are both set, to different values; keep only ${_scf_new}" >&2
        return 1
      fi
    elif [ -n "$_scf_old_set" ]; then
      echo "${_scf_old} is deprecated, set ${_scf_new} (removed in ${SCF_ENV_REMOVED_IN})" >&2
      eval "export ${_scf_new}=\"\$${_scf_old}\""
    elif [ -n "$_scf_new_set" ]; then
      eval "export ${_scf_old}=\"\$${_scf_new}\""
    fi
  done
  unset _scf_name _scf_suffix _scf_new _scf_old _scf_new_set _scf_new_val _scf_old_set _scf_old_val
}
