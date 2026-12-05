#!/bin/sh
# DSH front desk binding: the ticket's prepare command (ADR-016, Requirement #5 W4).
#
# DSH runs its configured prepare command once before a ticket's first
# assignment. Point that command at this script. It asks groundwork whether the
# ticket may start (`frontdesk.py admit`); only an ADMITTED ticket gets its
# directory, created as a worktree of the front desk's own clone on exactly the
# branch and base that groundwork admitted. Any refusal makes the prepare
# command fail, so DSH fails the ticket and shows the reason printed here.
#
# This script only wires DSH to groundwork's generic interface. It holds no
# rules, risk levels, authorization or thresholds: admission decides, and the
# release gate re-verifies whatever the agent delivers.
#
# Usage (as DSH's prepare command, one line):
#   sh <groundwork>/.agents/frontdesk/dsh/prepare.sh \
#      --controller <controller clone> --work-clone <DSH's clone> \
#      --gh-repo OWNER/NAME [--state-dir DIR] [--trusted-ref origin/main] \
#      [--no-refresh]
#
#   --controller   clean clone of the target that only groundwork uses; admit
#                  reads intake and the trusted ref from it, gate verifies in it
#   --work-clone   the clone DSH's agents work in; must not be the controller
#   --gh-repo      OWNER/NAME of the target; must equal the ticket's repository
#   --state-dir    groundwork control state (default $GROUNDWORK_STATE_DIR or
#                  ~/.local/state/groundwork); gate and settle must use the same
#   --trusted-ref  reviewed branch admissions start from (default origin/main)
#   --no-refresh   do not fetch the controller's origin before admitting
#
# Environment (set by DSH): DSH_SUPERAGENT_GITHUB_REPOSITORY,
# DSH_SUPERAGENT_GITHUB_NUMBER, DSH_SUPERAGENT_GITHUB_PR_HEAD,
# DSH_SUPERAGENT_TICKET, DSH_SUPERAGENT_NAME, DSH_SUPERAGENT_DIR.
#
# Exit codes follow `admit`: 0 admitted and prepared, 1 not admitted,
# 2 unavailable (including bad configuration and git failures), 3 needs a human.
set -eu

PYTHON=${GROUNDWORK_PYTHON:-python3}
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
cli="$here/../../skills/deliver-change/scripts/frontdesk.py"

fail() {
    # fail <exit code> <message>
    printf 'groundwork prepare: %s\n' "$2" >&2
    exit "$1"
}

controller=""
work_clone=""
gh_repo=""
state_dir=""
trusted_ref="origin/main"
refresh=1
while [ "$#" -gt 0 ]; do
    case "$1" in
        --controller) [ "$#" -ge 2 ] || fail 2 "--controller needs a value"; controller=$2; shift 2 ;;
        --work-clone) [ "$#" -ge 2 ] || fail 2 "--work-clone needs a value"; work_clone=$2; shift 2 ;;
        --gh-repo) [ "$#" -ge 2 ] || fail 2 "--gh-repo needs a value"; gh_repo=$2; shift 2 ;;
        --state-dir) [ "$#" -ge 2 ] || fail 2 "--state-dir needs a value"; state_dir=$2; shift 2 ;;
        --trusted-ref) [ "$#" -ge 2 ] || fail 2 "--trusted-ref needs a value"; trusted_ref=$2; shift 2 ;;
        --no-refresh) refresh=0; shift ;;
        *) fail 2 "unknown argument: $1" ;;
    esac
done
[ -n "$controller" ] || fail 2 "--controller is required"
[ -n "$work_clone" ] || fail 2 "--work-clone is required"
[ -n "$gh_repo" ] || fail 2 "--gh-repo is required"
[ -f "$cli" ] || fail 2 "frontdesk.py not found next to this binding: $cli"

# --- The ticket, as DSH describes it ---------------------------------------
repository=${DSH_SUPERAGENT_GITHUB_REPOSITORY:-}
number=${DSH_SUPERAGENT_GITHUB_NUMBER:-}
pr_head=${DSH_SUPERAGENT_GITHUB_PR_HEAD:-}
ticket=${DSH_SUPERAGENT_TICKET:-}
name=${DSH_SUPERAGENT_NAME:-}
dir=${DSH_SUPERAGENT_DIR:-}
[ -n "$ticket" ] || fail 2 "DSH_SUPERAGENT_TICKET is not set; run this as DSH's prepare command"
[ -n "$name" ] || fail 2 "DSH_SUPERAGENT_NAME is not set"
[ -n "$dir" ] || fail 2 "DSH_SUPERAGENT_DIR is not set"
[ "$repository" = "$gh_repo" ] \
    || fail 2 "ticket repository '$repository' is not the bound repository '$gh_repo'"
case "$number" in
    ''|0*|*[!0-9]*) fail 2 "DSH_SUPERAGENT_GITHUB_NUMBER is not an issue number: '$number'" ;;
esac
if [ -n "$pr_head" ]; then
    # A ticket started from a pull request would work on that pull request's
    # head, which groundwork never admitted. The pilot admits Issues only.
    fail 1 "ticket was started from pull request #$number; only Change Issues are admitted"
fi

# --- The two clones must be distinct ---------------------------------------
controller_dir=$(git -C "$controller" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) \
    || fail 2 "controller is not a git checkout: $controller"
work_dir=$(git -C "$work_clone" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) \
    || fail 2 "work clone is not a git checkout: $work_clone"
controller_dir=$(CDPATH= cd -- "$controller_dir" && pwd -P)
work_dir=$(CDPATH= cd -- "$work_dir" && pwd -P)
[ "$controller_dir" != "$work_dir" ] \
    || fail 2 "the controller and the work clone are the same repository; give groundwork its own clone"

# --- Admission ---------------------------------------------------------------
if [ "$refresh" -eq 1 ]; then
    git -C "$controller" -c core.hooksPath=/dev/null fetch --quiet --no-tags origin \
        || fail 2 "could not fetch the controller's origin (use --no-refresh to admit from the local trusted ref)"
fi
set -- admit --repo-root "$controller" --issue "$number" --frontdesk dsh \
    --external-ref "$ticket" --agent-id dsh --branch-leaf "$name" \
    --trusted-ref "$trusted_ref" --gh-repo "$gh_repo"
[ -z "$state_dir" ] || set -- "$@" --state-dir "$state_dir"
status=0
admitted=$("$PYTHON" -B "$cli" "$@") || status=$?

field() {
    printf '%s' "$admitted" | "$PYTHON" -c '
import json, sys
value = json.load(sys.stdin).get(sys.argv[1])
sys.stdout.write("" if value is None else str(value))
' "$1"
}
if [ "$status" -ne 0 ]; then
    decision=$(field decision 2>/dev/null) || decision=""
    reason=$(field reason 2>/dev/null) || reason=""
    [ -n "$decision" ] || { decision=UNAVAILABLE; reason="admit did not answer: $admitted"; }
    fail "$status" "ticket not admitted ($decision): $reason"
fi
branch=$(field branch) || fail 2 "admit answered without a branch"
base=$(field base_sha) || fail 2 "admit answered without a base"
[ "$branch" = "dsh/$number/$name" ] || fail 2 "admit answered an unexpected branch: $branch"
case "$base" in
    *[!0-9a-f]*|'') fail 2 "admit answered a malformed base: $base" ;;
esac

# --- The ticket directory ---------------------------------------------------
if ! git -C "$work_clone" cat-file -e "$base^{commit}" 2>/dev/null; then
    git -C "$work_clone" fetch --quiet --no-tags origin \
        || fail 2 "could not fetch the work clone's origin for base $base"
    git -C "$work_clone" cat-file -e "$base^{commit}" 2>/dev/null \
        || fail 2 "base $base is not in the work clone's origin"
fi

if [ -d "$dir" ] && [ -n "$(ls -A "$dir")" ]; then
    # A retried ticket: reuse the directory only if it is already this
    # ticket's worktree, on the admitted branch, descending from the base.
    top=$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null) || top=""
    current=$(git -C "$dir" symbolic-ref --quiet --short HEAD 2>/dev/null) || current=""
    common=$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common=""
    [ -z "$common" ] || common=$(CDPATH= cd -- "$common" && pwd -P)
    [ -n "$top" ] && [ "$(CDPATH= cd -- "$top" && pwd -P)" = "$(CDPATH= cd -- "$dir" && pwd -P)" ] \
        && [ "$common" = "$work_dir" ] && [ "$current" = "$branch" ] \
        || fail 2 "ticket directory exists and is not this ticket's worktree: $dir"
    git -C "$dir" merge-base --is-ancestor "$base" HEAD \
        || fail 2 "ticket directory's branch does not descend from the admitted base $base"
elif git -C "$work_clone" show-ref --verify --quiet "refs/heads/$branch"; then
    git -C "$work_clone" merge-base --is-ancestor "$base" "refs/heads/$branch" \
        || fail 2 "branch $branch exists and does not descend from the admitted base $base"
    git -C "$work_clone" worktree add --quiet "$dir" "$branch" \
        || fail 2 "could not create the ticket worktree at $dir"
else
    git -C "$work_clone" worktree add --quiet -b "$branch" "$dir" "$base" \
        || fail 2 "could not create the ticket worktree at $dir"
fi

# --- Delivery notes for the agent -------------------------------------------
# Kept in the worktree's private git directory, so the working tree stays clean
# and the notes can never be committed.
notes="$(git -C "$dir" rev-parse --absolute-git-dir)/groundwork-delivery.md"
field delivery_fragment > "$notes" || fail 2 "could not write the delivery notes to $notes"
printf 'groundwork: ticket %s admitted for Issue #%s on branch %s from %s\n' \
    "$ticket" "$number" "$branch" "$base"
printf 'groundwork: delivery notes at %s\n\n' "$notes"
cat "$notes"
