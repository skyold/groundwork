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
#   --no-refresh   do not fetch the controller's and the work clone's origin
#                  before admitting
#
# Environment (set by DSH): DSH_SUPERAGENT_GITHUB_REPOSITORY,
# DSH_SUPERAGENT_GITHUB_NUMBER, DSH_SUPERAGENT_GITHUB_PR_HEAD,
# DSH_SUPERAGENT_TICKET, DSH_SUPERAGENT_NAME, DSH_SUPERAGENT_DIR.
#
# The work itself is `../prepare_ticket.sh`, shared by all bindings; this
# script only maps DSH's ticket description onto its arguments.
#
# Exit codes follow `admit`: 0 admitted and prepared, 1 not admitted,
# 2 unavailable (including bad configuration and git failures), 3 needs a human.
set -eu

fail() {
    # fail <exit code> <message>
    printf 'groundwork prepare: %s\n' "$2" >&2
    exit "$1"
}

here=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P) \
    || fail 2 "cannot locate this binding's directory"
prepare="$here/../prepare_ticket.sh"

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
[ -f "$prepare" ] || fail 2 "prepare_ticket.sh not found next to this binding: $prepare"

# --- The ticket, as DSH describes it ---------------------------------------
repository=${DSH_SUPERAGENT_GITHUB_REPOSITORY:-}
number=${DSH_SUPERAGENT_GITHUB_NUMBER:-}
pr_head=${DSH_SUPERAGENT_GITHUB_PR_HEAD:-}
ticket=${DSH_SUPERAGENT_TICKET:-}
name=${DSH_SUPERAGENT_NAME:-}
dir=${DSH_SUPERAGENT_DIR:-}
[ -n "$ticket" ] || fail 2 "DSH_SUPERAGENT_TICKET is not set; run this as DSH's prepare command"
[ -n "$name" ] || fail 2 "DSH_SUPERAGENT_NAME is not set"
case "$dir" in
    /*) ;;
    '') fail 2 "DSH_SUPERAGENT_DIR is not set" ;;
    *) fail 2 "DSH_SUPERAGENT_DIR is not an absolute path: $dir" ;;
esac
# GitHub owner and repository names are case-insensitive.
lower() {
    printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}
[ "$(lower "$repository")" = "$(lower "$gh_repo")" ] \
    || fail 2 "ticket repository '$repository' is not the bound repository '$gh_repo'"
case "$number" in
    ''|0*|*[!0-9]*) fail 2 "DSH_SUPERAGENT_GITHUB_NUMBER is not an issue number: '$number'" ;;
esac
if [ -n "$pr_head" ]; then
    # A ticket started from a pull request would work on that pull request's
    # head, which groundwork never admitted. The pilot admits Issues only.
    fail 1 "ticket was started from pull request #$number; only Change Issues are admitted"
fi

# --- Hand over to the shared preparation ------------------------------------
set -- --controller "$controller" --work-clone "$work_clone" --gh-repo "$gh_repo" \
    --issue "$number" --frontdesk dsh --agent-id dsh --ticket "$ticket" \
    --branch-leaf "$name" --dir "$dir" --trusted-ref "$trusted_ref"
[ "$refresh" -eq 1 ] || set -- "$@" --no-refresh
[ -z "$state_dir" ] || set -- "$@" --state-dir "$state_dir"
exec "${GROUNDWORK_SH:-sh}" "$prepare" "$@"
