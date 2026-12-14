#!/usr/bin/env bash
# TUI installer (feature roadmap 6): install.sh with the real whiptail under a pseudo terminal, on admin1.
# The runs use --check and an empty INSTALL_STATE_DIR, so nothing on the node changes. SKIP_DEPLOY=1 skips the copy.
# Stops at the first failure.
set -u -o pipefail
. "$(dirname "$0")/lib.sh"
D="$(dirname "$0")/tui_driver.py"

if [ -z "${SKIP_DEPLOY:-}" ]; then
  echo "=== deploy"
  copy_repo 1
fi
vm 1 'cat > /tmp/tui_driver.py' < "$D"
run() { vm 1 "sudo rm -rf /tmp/tuistate; sudo env REPO=\$HOME/repo INSTALL_STATE_DIR=/tmp/tuistate python3 /tmp/tui_driver.py $1" | tr -d '\r'; }
check "whiptail is installed" "$(vm 1 'command -v whiptail >/dev/null && echo yes')" yes
REC="$(vm 1 'sudo sha256sum /var/lib/k8s-appliance/install/inputs | cut -c1-16')"
check "admin1 has its install record" "$([ -n "$REC" ] && echo yes)" yes

echo "=== every screen, then a passing check"
out="$(run bootstrap)"
echo "$out" | tail -4
check "the check passed with the typed values" "$(grep -c 'check passed: mode=bootstrap admin-user=tester ha-posture=single' <<<"$out")" 1
check "the run said nothing was changed" "$(grep -c 'Nothing was changed' <<<"$out")" 1
check "the exit code is 0" "$(grep -o 'EXIT=.*' <<<"$out")" EXIT=0

echo "=== a refused value returns to the review menu"
out="$(run refused)"
echo "$out" | tail -4
check "the refusal message names the VIP and the subnet" "$(grep -c 'REFUSED:.*10.10.0.77.*outside' <<<"$out")" 1
check "the fixed value passed the check" "$(grep -c 'check passed: mode=bootstrap admin-user=tester' <<<"$out")" 1
check "the exit code is 0" "$(grep -o 'EXIT=.*' <<<"$out")" EXIT=0

echo "=== join screens refuse a short token"
out="$(run join)"
echo "$out" | tail -4
check "the refusal message is the one of the join check" "$(grep -c 'REFUSED:.*malformed' <<<"$out")" 1
check "the screens ended on Quit with the cancel message" "$(grep -c 'cancelled. Nothing was changed' <<<"$out")" 1
check "the exit code is 1" "$(grep -o 'EXIT=.*' <<<"$out")" EXIT=1

echo "=== cancel at the first screen"
out="$(run cancel)"
check "the cancel message" "$(grep -c 'cancelled. Nothing was changed' <<<"$out")" 1
check "the exit code is 1" "$(grep -o 'EXIT=.*' <<<"$out")" EXIT=1

echo "=== without whiptail the plain prompts remain"
trap 'vm 1 "sudo test -e /usr/bin/whiptail.off && sudo mv /usr/bin/whiptail.off /usr/bin/whiptail"; true' EXIT
vm 1 'sudo mv /usr/bin/whiptail /usr/bin/whiptail.off'
out="$(run plain)"
vm 1 'sudo mv /usr/bin/whiptail.off /usr/bin/whiptail'
echo "$out" | tail -3
check "whiptail is back" "$(vm 1 'command -v whiptail >/dev/null && echo yes')" yes
check "the plain prompts led to a passing check" "$(grep -c 'check passed: mode=bootstrap admin-user=tester' <<<"$out")" 1
check "the exit code is 0" "$(grep -o 'EXIT=.*' <<<"$out")" EXIT=0

echo "=== no change on the node"
check "no state directory content" "$(vm 1 'sudo ls /tmp/tuistate | wc -l')" 0
check "the install record of admin1 is unchanged" "$(vm 1 'sudo sha256sum /var/lib/k8s-appliance/install/inputs | cut -c1-16')" "$REC"
check "the node still serves" "$(curl -sk -o /dev/null -w '%{http_code}' $U/ui/)" 200
echo "=== TUITEST END"
