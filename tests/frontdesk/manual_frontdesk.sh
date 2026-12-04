#!/bin/sh
# Reference "manual front desk" (ADR-016, Requirement #5 W3b).
#
# The smallest dispatcher that drives the generic interface end to end, in
# plain POSIX shell: admit -> the agent works on the admitted branch -> open a
# Draft PR -> gate -> (a human reviews and merges) -> settle. It proves that
# the generic layer needs nothing from DSH or any other front desk: a front
# desk binding only decides when to call these commands and how to hand the
# delivery fragment to its agent.
#
# Inputs (environment):
#   FRONTDESK_CLI   path to frontdesk.py
#   TARGET_REPO     controller checkout that groundwork manages
#   WORK_REPO       the agent's own working repository (the front desk's)
#   ISSUE, TICKET   the Change Issue number and this front desk's ticket id
#   PR              the pull request number the hosting side assigns
#   GH_REPO         OWNER/NAME of the target (binding configuration)
#   OPEN_DRAFT_PR   command run as: $OPEN_DRAFT_PR <branch> <head-sha>
#   HUMAN_MERGE     command run as: $HUMAN_MERGE (stands in for the human)
# Output: one line per step, "<step> <exit code> <decision>".
set -eu

python=python3
decision() {
    "$python" -c 'import json, sys; print(json.load(sys.stdin)["decision"])'
}
field() {
    "$python" -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

# 1. Admission: groundwork decides whether the ticket may start.
admitted=$("$python" -B "$FRONTDESK_CLI" admit --repo-root "$TARGET_REPO" \
    --issue "$ISSUE" --frontdesk manual --external-ref "$TICKET")
echo "admit 0 $(printf '%s' "$admitted" | decision)"
branch=$(printf '%s' "$admitted" | field branch)
base=$(printf '%s' "$admitted" | field base_sha)

# 2. The agent works on exactly the admitted branch from the admitted base,
#    following the delivery fragment the admission returned.
git -C "$WORK_REPO" switch -q -c "$branch" "$base"
printf 'manual front desk change\n' >> "$WORK_REPO/src/feature.txt"
git -C "$WORK_REPO" -c user.name=manual -c user.email=manual@frontdesk.invalid \
    commit -q -am "Manual front desk change (Refs #$ISSUE)"
head=$(git -C "$WORK_REPO" rev-parse HEAD)
git -C "$WORK_REPO" switch -q -
$OPEN_DRAFT_PR "$branch" "$head"

# 3. Release gate: groundwork verifies the fixed head itself.
gate_status=0
gated=$("$python" -B "$FRONTDESK_CLI" gate --repo-root "$TARGET_REPO" \
    --gh-repo "$GH_REPO" --pr "$PR") \
    || gate_status=$?
echo "gate $gate_status $(printf '%s' "$gated" | decision)"
[ "$gate_status" -eq 0 ] || exit "$gate_status"

# 4. Acceptance stays human; then the front desk retires the admission.
$HUMAN_MERGE
settle_status=0
settled=$("$python" -B "$FRONTDESK_CLI" settle --repo-root "$TARGET_REPO" \
    --gh-repo "$GH_REPO" --pr "$PR") \
    || settle_status=$?
echo "settle $settle_status $(printf '%s' "$settled" | decision)"
exit "$settle_status"
