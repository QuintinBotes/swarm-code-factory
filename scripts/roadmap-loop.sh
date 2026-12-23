#!/usr/bin/env bash
# Implements open `roadmap` issues one at a time: one issue, one run, one PR.
# A person starts this (in tmux). It stops on the first run that does not succeed.
#
#   scripts/roadmap-loop.sh             run the queue with Orbit
#   scripts/roadmap-loop.sh --scf       run the queue with SCF (docs/dogfood/README.md)
#   add --dry-run to either             print the issue it would take next, then exit
#
# AUTO_MERGE=1 turns on GitHub auto-merge for each Orbit PR; by default a person merges.
# With --scf a person always merges, and COMMENT_AUTHOR names the GitHub account SCF
# comments as: anyone can comment on a public issue, so no other account counts.
set -euo pipefail

ORBIT=${ORBIT:-orbit}
SKIP_LABELS='owner-decision needs-credentials blocked'
POLL_SECONDS=${POLL_SECONDS:-120}
MAX_WAIT_SECONDS=${MAX_WAIT_SECONDS:-86400}  # --scf: for one issue, a person's review included
RUN_LABEL=scf:run  # RUN_LABEL in packages/contracts/scf_contracts/legacy_names.py
# Milestones in execution order (roadmap section 4); within one, lowest issue number first.
MILESTONE_ORDER='["M0","M1","M6","M3","M2","M4","M5","M7","M9","M8","M10"]'

# First open roadmap issue, in milestone order, with no skip label and no open dependency.
# Dependencies are the #N references on the issue's "Depends on:" line.
next_issue() {
  local n labels body deps d
  while read -r n labels; do
    for l in $SKIP_LABELS; do [[ ",$labels," == *",$l,"* ]] && continue 2; done
    body=$(gh issue view "$n" --json body --jq '.body') || return 1  # unread is not "no dependency"
    deps=$(grep -i '^- Depends on:' <<<"$body" | grep -o '#[0-9]\+' | tr -d '#' || true)
    for d in $deps; do
      [[ $(gh issue view "$d" --json state --jq '.state') == CLOSED ]] || continue 2
    done
    echo "$n"; return 0
  done < <(gh issue list --label roadmap --state open --limit 200 --json number,labels,milestone \
            --jq "$MILESTONE_ORDER as \$o | sort_by([((.milestone.title // \"\" | split(\" \")[0]) as \$m | \$o | index(\$m)) // 99, .number])[] | \"\(.number) \([.labels[].name] | join(\",\"))\"")
  return 1
}

stop_blocked() {
  echo "#$1: $2; labelling it blocked and stopping" >&2
  gh issue edit "$1" --add-label blocked >/dev/null
  exit 1
}

# The newest run-state comment SCF wrote on issue $1 since $2, as
# "<state> <pull request number, or -> <verified|unverified>"; nothing when there is none.
# The text is what apps/worker/scf_worker/tasks/pm_dispatch.py writes.
# shellcheck disable=SC2016  # $pulls, $lines and $urls are jq's
run_state() {
  AUTHOR=$COMMENT_AUTHOR SINCE=$2 gh api "repos/{owner}/{repo}/issues/$1/comments?per_page=100" --paginate --jq '
    .[] | select((.user.login | ascii_downcase) == (env.AUTHOR | ascii_downcase)
                 and .created_at >= env.SINCE)
    | (.html_url | sub("/issues/.*"; "/pull/")) as $pulls
    | (.body | gsub("\r"; "") | split("\n\n")) as $lines
    | select($lines[-1] | test("^<!-- scf:run:[0-9a-f-]{36} -->\\s*$"))
    | [$lines[] | select(startswith("Pull request: ")) | ltrimstr("Pull request: ")] as $urls
    | [ (($lines[0] | capture("state \\*\\*(?<s>[a-z_]+)\\*\\*") | .s) // "unknown"),
        (if ($urls | length) == 1 and ($urls[0] | startswith($pulls))
         then $urls[0] | ltrimstr($pulls) else "-" end),
        (if any($lines[]; . == "Attestation: **verified**. Recorded checks: **passed**.")
         then "verified" else "unverified" end) ]
    | join(" ")' | tail -n 1
}

# Labels issue $1, waits for SCF's comment and then for a person to merge the pull request.
# An issue that already carries the label is waited for again, so a stopped queue can go on.
run_with_scf() {
  local n=$1 waited=0 since line state pr proof
  gh issue edit "$n" --add-label "$RUN_LABEL" >/dev/null
  sleep "$POLL_SECONDS"
  since=$(LABEL=$RUN_LABEL gh api "repos/{owner}/{repo}/issues/$n/events?per_page=100" --paginate \
            --jq '.[] | select(.event == "labeled" and .label.name == env.LABEL) | .created_at' \
            | tail -n 1) || since=
  [[ -n $since ]] || stop_blocked "$n" "could not read when it was labelled"
  while (( waited < MAX_WAIT_SECONDS )); do
    sleep "$POLL_SECONDS"; waited=$((waited + POLL_SECONDS))
    line=$(run_state "$n" "$since") || continue  # a failed call is tried again
    [[ -n $line ]] || continue
    read -r state pr proof <<<"$line"
    case "$state $proof" in
      "awaiting_review verified" | "closed verified") ;;
      *) stop_blocked "$n" "SCF reports state $state, attestation and checks $proof" ;;
    esac
    [[ $pr =~ ^[0-9]+$ ]] || stop_blocked "$n" "SCF reports state $state without one pull request here"
    sleep "$POLL_SECONDS"; waited=$((waited + POLL_SECONDS))
    case $(gh pr view "$pr" --json state --jq '.state') in
      MERGED) gh issue close "$n" >/dev/null; echo "PR #$pr delivered #$n"; return 0 ;;
      CLOSED) stop_blocked "$n" "PR #$pr was closed unmerged" ;;
      *) echo "PR #$pr is verified; waiting for a person to merge it" ;;
    esac
  done
  stop_blocked "$n" "no merged pull request after $waited seconds"
}

SCF='' DRY_RUN=''
for arg; do
  case $arg in
    --scf) SCF=1 ;;
    --dry-run) DRY_RUN=1 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if [[ -n $DRY_RUN ]]; then
  next_issue || echo "no runnable roadmap issue"
  exit 0
fi

if [[ -n $SCF ]]; then
  [[ ${COMMENT_AUTHOR:-} =~ ^[A-Za-z0-9-]+(\[bot\])?$ ]] \
    || { echo "set COMMENT_AUTHOR to the GitHub account SCF comments as" >&2; exit 2; }
  (( POLL_SECONDS >= 60 )) || { echo "POLL_SECONDS must be 60 or more" >&2; exit 2; }
fi

while n=$(next_issue); do
  echo "== roadmap issue #$n"
  if [[ -n $SCF ]]; then run_with_scf "$n"; continue; fi
  git switch -q main && git pull -q --ff-only
  [[ -z $(git status --porcelain) ]] || { echo "working tree is not clean"; exit 1; }

  before=$(gh pr list --state all --limit 1 --json number --jq '.[0].number // 0')
  if ! gh issue view "$n" --json title,body --jq '"# \(.title)\n\n\(.body)"' \
       | "$ORBIT" run --foreground --goal -; then
    gh issue edit "$n" --add-label blocked >/dev/null
    gh issue comment "$n" --body "The roadmap loop stopped here: the Orbit run did not succeed. See \`orbit status\` and \`orbit report\` on the machine that ran it." >/dev/null
    echo "run for #$n did not succeed; labelled blocked and stopping"; exit 1
  fi

  # Orbit's PR body carries no issue link, so add it here.
  pr=$(gh pr list --state open --limit 20 --json number,headRefName \
        --jq "[.[] | select(.headRefName | startswith(\"orbit/\")) | select(.number > $before)] | max_by(.number) | .number // empty")
  [[ -n $pr ]] || { echo "run for #$n succeeded but no new orbit/ PR was found; stopping"; exit 1; }
  gh pr edit "$pr" --body "$(gh pr view "$pr" --json body --jq '.body')

Closes #$n" >/dev/null
  [[ ${AUTO_MERGE:-0} == 1 ]] && gh pr merge "$pr" --auto --squash

  echo "PR #$pr delivers #$n; waiting for it to be merged"
  until [[ $(gh pr view "$pr" --json state --jq '.state') != OPEN ]]; do sleep "$POLL_SECONDS"; done
  [[ $(gh pr view "$pr" --json state --jq '.state') == MERGED ]] || { echo "PR #$pr was closed unmerged; stopping"; exit 1; }
done
echo "no runnable roadmap issue left"
