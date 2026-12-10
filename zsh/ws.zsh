# workstation-suite shell integration (zsh)
# sourced from ~/.zshrc by install.sh
# journaling + pre-risky-command snapshots are written here (fast, no python).

export PATH="$HOME/.local/bin:$PATH"

# EPOCHREALTIME lives in zsh/datetime and is not always preloaded.
zmodload zsh/datetime 2>/dev/null

autoload -Uz add-zsh-hook 2>/dev/null

typeset -g _WS_CMD_TEXT=""
typeset -g _WS_CMD_START=0
typeset -g _WS_CMD_SKIP=0
typeset -g _WS_PREV_CMD=""

typeset -g _WS_JOURNAL="${XDG_STATE_HOME:-$HOME/.local/state}/workstation-suite/journal"
typeset -g _WS_LAST="${XDG_STATE_HOME:-$HOME/.local/state}/workstation-suite/last_command.tsv"

_ws_risky() {
  emulate -L zsh
  local re='(^|[|;&][[:space:]]*)(rm[[:space:]]+-[a-zA-Z]*[rf]|rm[[:space:]].*\*|dd[[:space:]].*of=|mkfs(\.[a-z0-9]+)?([[:space:]]|$)|shred[[:space:]]|truncate[[:space:]]+-s[[:space:]]*0|git[[:space:]]+reset[[:space:]]+--hard|git[[:space:]]+clean[[:space:]]+-[a-zA-Z]*[fd]|git[[:space:]]+push[[:space:]].*(--force|[[:space:]]-f([[:space:]]|$))|DROP[[:space:]]+(TABLE|DATABASE)|chmod[[:space:]]+-R[[:space:]]+777)'
  [[ $1 =~ $re ]]
}

_ws_preexec() {
  emulate -L zsh
  _WS_CMD_TEXT="$1"
  _WS_CMD_START=$EPOCHREALTIME
  _WS_CMD_SKIP=0

  # commands starting with a space are private: no journal, no snapshot
  if [[ $1 == ' '* ]]; then
    _WS_CMD_SKIP=1
    _WS_CMD_TEXT=""
    return
  fi

  if _ws_risky "$1" && [[ $PWD != "$HOME" && $PWD != "/" ]]; then
    case "$PWD" in
      "$HOME"/*|/tmp/*|/var/tmp/*|/mnt/*|/media/*|/run/media/*)
        print -r -- "🔒 time machine: snapshotting ${PWD/#$HOME/~} before risky command…"
        command ws tm snapshot --cwd "$PWD" --command "$1" --reason "risky: ${1:0:80}" >/dev/null 2>&1
        ;;
    esac
  fi
}

_ws_precmd() {
  emulate -L zsh
  local exit_code=$?
  [[ -n $_WS_CMD_TEXT ]] || return
  [[ $_WS_CMD_SKIP -eq 1 ]] && { _WS_CMD_TEXT=""; return; }

  local end=$EPOCHREALTIME
  local dur=0
  (( dur = end - _WS_CMD_START ))
  (( dur < 0 )) && dur=0

  local cmd=${_WS_CMD_TEXT//$'\t'/ }
  cmd=${cmd//$'\n'/ }
  local epoch=${_WS_CMD_START%.*}

  mkdir -p "$_WS_JOURNAL" 2>/dev/null
  command printf '%s\t%s\t%.3f\t%s\t%s\n' \
    "$epoch" "$exit_code" "$dur" "$PWD" "$cmd" \
    >> "$_WS_JOURNAL/$(date +%F).tsv" 2>/dev/null

  # keep the last real command for `fix`; never let the fix/explain helper
  # itself overwrite the failure it is supposed to diagnose.
  local skip_re='^(fix|explain|\?\?|ws (ai|voice)|voice|rewind|oops)([[:space:]]|$)'
  if [[ ! $cmd =~ $skip_re ]]; then
    command printf '%s\t%s\t%.3f\t%s\t%s\n' \
      "$epoch" "$exit_code" "$dur" "$PWD" "$cmd" > "$_WS_LAST" 2>/dev/null
  fi
  _WS_PREV_CMD=$cmd

  _WS_CMD_TEXT=""
  _WS_CMD_START=0
}

if (( $+functions[add-zsh-hook] )); then
  add-zsh-hook preexec _ws_preexec
  add-zsh-hook precmd _ws_precmd
fi

# --- shortcuts -------------------------------------------------------------
alias -- '??'='ws ai ask'
alias fix='ws ai fix'
alias rewind='ws tm list'
alias report='ws journal report'
alias standup='ws journal standup'
alias heal='ws heal'
alias rot='ws rot'
alias voice='ws voice'
alias shot='ws shot'
alias guardian='ws guardian'
alias netrec='ws netlog'
alias workspaces='ws workspace'

explain() {
  if (( $# )); then
    command ws ai explain "$*"
  elif [[ -n $_WS_PREV_CMD ]]; then
    command ws ai explain "$_WS_PREV_CMD"
  else
    print -u2 "usage: explain \"command\""
    return 1
  fi
}

oops() {
  command ws tm oops --cwd "$PWD" "$@"
}

netlog() {
  local -a known=(daemon sample around new top events status)
  if (( $# )) && (( ${known[(Ie)$1]} )); then
    command ws netlog "$@"
  else
    command ws netlog events "$@"
  fi
}

# contextual hint: if a command fails, print the one-liner that helps
_ws_postexec_hint() {
  emulate -L zsh
  # no-op placeholder for future hints; journal already has the failure
}

# --- completions -----------------------------------------------------------
_ws_completion() {
  local -a commands
  commands=(
    'guardian:posture score, changes, panic mode'
    'netlog:network flight recorder'
    'tm:terminal time machine'
    'journal:auto lab journal'
    'ai:local AI helpers'
    'honey:honeytoken tripwire'
    'heal:self-healing devbox'
    'rot:dead code and unused deps'
    'voice:push-to-talk voice mode'
    'khonshu:always-listening local assistant'
    'dashboard:modern GTK4 dashboard'
    'workspace:named desktops + window rules'
    'shot:screenshot to journal'
    'status:dashboard'
    'init:create config and baseline'
    'config:show paths'
  )
  _describe 'workstation-suite command' commands
}

if (( $+functions[compdef] )); then
  compdef _ws_completion ws 2>/dev/null
fi
