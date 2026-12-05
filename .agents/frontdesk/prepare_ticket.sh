#!/bin/sh
# Prepare one front desk ticket: admit it, then create its working directory
# (ADR-016; shared by the bindings under .agents/frontdesk/).
#
# Asks groundwork whether the ticket may start (`frontdesk.py admit`); only an
# ADMITTED ticket gets its directory, created as a worktree of the front desk's
# own clone on exactly the branch and base that groundwork admitted, with the
# delivery notes in the worktree's private git directory. Local preconditions
# are checked before anything is admitted. A failure after admission says
# "the admission stands": running this again for the same ticket replays the
# admission and tries the directory again.
#
# This script only wires a front desk to groundwork's generic interface. It
# holds no rules, risk levels, authorization or thresholds: admission decides,
# and the release gate re-verifies whatever the agent delivers. A binding maps
# its front desk's ticket description onto these arguments.
#
# Usage:
#   sh prepare_ticket.sh --controller DIR --work-clone DIR --gh-repo OWNER/NAME \
#      --issue N --frontdesk NAME --ticket ID --dir ABSOLUTE_DIR \
#      [--agent-id ID] [--branch-leaf LEAF] [--requested-by LOGIN] \
#      [--state-dir DIR] [--trusted-ref origin/main] [--no-refresh]
#
#   --controller    clean clone of the target that only groundwork uses; admit
#                   reads intake and the trusted ref from it, gate verifies in it
#   --work-clone    the clone the front desk's agents work in; not the controller
#   --gh-repo       OWNER/NAME of the target
#   --issue         the Change Issue number
#   --frontdesk     front desk name, as in `admit --frontdesk`
#   --ticket        the front desk's ticket id (`admit --external-ref`); running
#                   again with the same ticket replays the admission
#   --dir           absolute path of the ticket directory to create
#   --agent-id      branch prefix (default: the front desk name)
#   --branch-leaf   last branch segment, for front desks that bind pull requests
#                   by it; the branch becomes <agent>/<issue>/<leaf>
#   --requested-by  GitHub login that asked for the work
#   --state-dir     groundwork control state (default $GROUNDWORK_STATE_DIR or
#                   ~/.local/state/groundwork); gate and settle must use the same
#   --trusted-ref   reviewed branch admissions start from (default origin/main)
#   --no-refresh    do not fetch the controller's and the work clone's origin
#                   before admitting
#
# Exit codes follow `admit`: 0 admitted and prepared, 1 not admitted,
# 2 unavailable (including bad configuration and git failures), 3 needs a human.
set -eu

PYTHON=${GROUNDWORK_PYTHON:-python3}
GIT_TERMINAL_PROMPT=0
GIT_NO_REPLACE_OBJECTS=1
export GIT_TERMINAL_PROMPT GIT_NO_REPLACE_OBJECTS

fail() {
    # fail <exit code> <message>
    printf 'groundwork prepare: %s\n' "$2" >&2
    exit "$1"
}

# Git in the work clone and the ticket directory runs with hooks, the
# filesystem monitor, automatic maintenance and the ext transport off. This
# narrows, but does not close, what agents can make run here through the work
# clone's shared git directory: its configuration can still run commands
# during fetch and checkout (see the bindings' residual risk notes).
g() {
    git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c gc.auto=0 \
        -c maintenance.auto=false -c protocol.ext.allow=never "$@"
}

# real <directory>: its physical absolute path.
real() {
    (CDPATH= cd -- "$1" 2>/dev/null && pwd -P)
}

here=$(real "$(dirname -- "$0")") || fail 2 "cannot locate the front desk directory"
cli="$here/../skills/deliver-change/scripts/frontdesk.py"

controller=""
work_clone=""
gh_repo=""
number=""
frontdesk=""
ticket=""
dir=""
agent_id=""
leaf=""
requested_by=""
state_dir=""
trusted_ref="origin/main"
refresh=1
while [ "$#" -gt 0 ]; do
    case "$1" in
        --controller|--work-clone|--gh-repo|--issue|--frontdesk|--ticket|--dir|--agent-id|\
        --branch-leaf|--requested-by|--state-dir|--trusted-ref)
            [ "$#" -ge 2 ] || fail 2 "$1 needs a value"
            case "$1" in
                --controller) controller=$2 ;;
                --work-clone) work_clone=$2 ;;
                --gh-repo) gh_repo=$2 ;;
                --issue) number=$2 ;;
                --frontdesk) frontdesk=$2 ;;
                --ticket) ticket=$2 ;;
                --dir) dir=$2 ;;
                --agent-id) agent_id=$2 ;;
                --branch-leaf) leaf=$2 ;;
                --requested-by) requested_by=$2 ;;
                --state-dir) state_dir=$2 ;;
                --trusted-ref) trusted_ref=$2 ;;
            esac
            shift 2 ;;
        --no-refresh) refresh=0; shift ;;
        *) fail 2 "unknown argument: $1" ;;
    esac
done
for required in controller work_clone gh_repo number frontdesk ticket; do
    eval "value=\${$required}"
    [ -n "$value" ] || fail 2 "--$(printf '%s' "$required" | tr _ -) is required"
done
case "$dir" in
    /*) ;;
    '') fail 2 "--dir is required" ;;
    *) fail 2 "ticket directory is not an absolute path: $dir" ;;
esac
case "$number" in
    0*|*[!0-9]*) fail 2 "not an issue number: '$number'" ;;
esac
[ -n "$agent_id" ] || agent_id=$frontdesk
[ -f "$cli" ] || fail 2 "frontdesk.py not found: $cli"

# branch_matches <branch>: whether it is a branch admit gives this ticket.
if [ -n "$leaf" ]; then
    expected="$agent_id/$number/$leaf"
else
    expected="$agent_id/$number-<slug>"
fi
branch_matches() {
    if [ -n "$leaf" ]; then
        [ "$1" = "$agent_id/$number/$leaf" ]
    else
        case "$1" in
            "$agent_id/$number-"?*) case "${1#"$agent_id/$number-"}" in */*) return 1 ;; esac ;;
            *) return 1 ;;
        esac
    fi
}

# --- The two clones must be distinct ---------------------------------------
controller_dir=$(g -C "$controller" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) \
    || fail 2 "controller is not a git checkout: $controller"
work_dir=$(g -C "$work_clone" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) \
    || fail 2 "work clone is not a git checkout: $work_clone"
controller_dir=$(real "$controller_dir") || fail 2 "cannot resolve $controller_dir"
work_dir=$(real "$work_dir") || fail 2 "cannot resolve $work_dir"
[ "$controller_dir" != "$work_dir" ] \
    || fail 2 "the controller and the work clone are the same repository; give groundwork its own clone"

# --- Local preconditions, checked before anything is admitted --------------
# Forget worktrees whose directories are gone, so a ticket directory that was
# deleted can be created again on a retry.
g -C "$work_clone" worktree prune || fail 2 "could not prune the work clone's worktrees"
reuse=0
if [ -e "$dir" ] || [ -L "$dir" ]; then
    [ -d "$dir" ] && [ ! -L "$dir" ] || fail 2 "ticket directory is not a directory: $dir"
    if [ -n "$(ls -A "$dir")" ]; then
        # A retried ticket: reuse the directory only if it is already a
        # worktree of the work clone (its branch is checked after admission).
        top=$(g -C "$dir" rev-parse --show-toplevel 2>/dev/null) || top=""
        common=$(g -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common=""
        [ -n "$top" ] && [ -n "$common" ] \
            || fail 2 "ticket directory exists and is not this ticket's worktree: $dir"
        top=$(real "$top") || fail 2 "cannot resolve $top"
        common=$(real "$common") || fail 2 "cannot resolve $common"
        [ "$top" = "$(real "$dir")" ] && [ "$common" = "$work_dir" ] \
            || fail 2 "ticket directory exists and is not this ticket's worktree: $dir"
        current=$(g -C "$dir" symbolic-ref --quiet --short HEAD 2>/dev/null) || current=""
        branch_matches "$current" \
            || fail 2 "ticket directory is on '$current', not this ticket's branch $expected"
        reuse=1
    fi
fi
if [ "$refresh" -eq 1 ]; then
    g -C "$work_clone" fetch --quiet --no-tags origin \
        || fail 2 "could not fetch the work clone's origin (use --no-refresh to skip)"
fi

# --- Admission ---------------------------------------------------------------
set -- admit --repo-root "$controller" --issue "$number" --frontdesk "$frontdesk" \
    --external-ref "$ticket" --agent-id "$agent_id" \
    --trusted-ref "$trusted_ref" --gh-repo "$gh_repo"
[ -z "$leaf" ] || set -- "$@" --branch-leaf "$leaf"
[ "$refresh" -eq 0 ] || set -- "$@" --refresh
[ -z "$state_dir" ] || set -- "$@" --state-dir "$state_dir"
[ -z "$requested_by" ] || set -- "$@" --requested-by "$requested_by"
status=0
admitted=$("$PYTHON" -B "$cli" "$@") || status=$?

field() {
    # -I: the current directory may be writable by agents; import nothing from it.
    printf '%s' "$admitted" | "$PYTHON" -I -c '
import json, sys
value = json.load(sys.stdin).get(sys.argv[1])
sys.stdout.write("" if value is None else str(value))
' "$1"
}
if [ "$status" -ne 0 ]; then
    decision=$(field decision 2>/dev/null) || decision=""
    reason=$(field reason 2>/dev/null) || reason=""
    [ -n "$decision" ] || { decision=UNAVAILABLE; reason="admit did not answer: $admitted"; }
    case "$status" in 1|2|3) ;; *) status=2 ;; esac
    fail "$status" "ticket not admitted ($decision): $reason"
fi
branch=$(field branch) || fail 2 "admit answered without a branch"
base=$(field base_sha) || fail 2 "admit answered without a base"
branch_matches "$branch" || fail 2 "admit answered an unexpected branch: $branch"
case "$base" in
    *[!0-9a-f]*|'') fail 2 "admit answered a malformed base: $base" ;;
esac
# From here on the ticket is admitted. A failure leaves the admission in
# place; retrying the ticket replays it and tries the directory again.
retry="the admission stands; fix this and retry the ticket"

# --- The ticket directory ---------------------------------------------------
if ! g -C "$work_clone" cat-file -e "$base^{commit}" 2>/dev/null; then
    g -C "$work_clone" fetch --quiet --no-tags origin \
        || fail 2 "could not fetch the work clone's origin for base $base; $retry"
    g -C "$work_clone" cat-file -e "$base^{commit}" 2>/dev/null \
        || fail 2 "base $base is not in the work clone's origin; $retry"
fi

if [ "$reuse" -eq 1 ]; then
    # Without a leaf only the branch's prefix was known before admission.
    current=$(g -C "$dir" symbolic-ref --quiet --short HEAD 2>/dev/null) || current=""
    [ "$current" = "$branch" ] \
        || fail 2 "ticket directory is on '$current', not the admitted branch $branch; $retry"
    g -C "$dir" merge-base --is-ancestor "$base" HEAD \
        || fail 2 "ticket directory's branch does not descend from the admitted base $base; $retry"
elif g -C "$work_clone" show-ref --verify --quiet "refs/heads/$branch"; then
    g -C "$work_clone" merge-base --is-ancestor "$base" "refs/heads/$branch" \
        || fail 2 "branch $branch exists and does not descend from the admitted base $base; $retry"
    g -C "$work_clone" worktree add --quiet "$dir" "$branch" \
        || fail 2 "could not create the ticket worktree at $dir; $retry"
else
    g -C "$work_clone" worktree add --quiet -b "$branch" "$dir" "$base" \
        || fail 2 "could not create the ticket worktree at $dir; $retry"
fi

# --- Delivery notes for the agent -------------------------------------------
# Kept in the worktree's private git directory, so the working tree stays clean
# and the notes can never be committed.
git_dir=$(g -C "$dir" rev-parse --absolute-git-dir) \
    || fail 2 "cannot find the ticket worktree's git directory; $retry"
notes="$git_dir/groundwork-delivery.md"
field delivery_fragment > "$notes" || fail 2 "could not write the delivery notes to $notes; $retry"
printf 'groundwork: ticket %s admitted for Issue #%s on branch %s from %s\n' \
    "$ticket" "$number" "$branch" "$base"
printf 'groundwork: delivery notes at %s\n\n' "$notes"
cat "$notes"
