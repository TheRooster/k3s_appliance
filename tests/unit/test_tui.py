"""installer/tui.sh with a stub whiptail: the screens fill the install inputs and the review menu gates the check."""

import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).parents[2]
STUB = """#!/usr/bin/env bash
# Stub whiptail. Each call logs its arguments and pops the next answer line: "RC<TAB>TEXT".
# TEXT goes to stderr, where whiptail writes the operator's answer.
printf '%s\\n' "$*" >> "$FAKE_LOG"
line="$(head -n 1 "$FAKE_ANSWERS")"
[ -n "$line" ] || { echo "no answer left for: $*" >> "$FAKE_LOG"; exit 255; }
sed -i.bak 1d "$FAKE_ANSWERS" && rm -f "$FAKE_ANSWERS.bak"
rc="${line%%$'\\t'*}"
text="${line#*$'\\t'}"
printf '%s' "$text" >&2
exit "$rc"
"""


@pytest.fixture
def run(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "whiptail"
    stub.write_text(STUB)
    stub.chmod(0o755)
    log = tmp_path / "log"
    log.touch()

    def go(answers, body, env_extra=""):
        """Run BODY in bash after sourcing tui.sh. ANSWERS: list of (rc, text)."""
        (tmp_path / "answers").write_text("".join("%d\t%s\n" % a for a in answers))
        script = f"""
set -euo pipefail
die() {{ echo "DIE: $*" >&2; exit 1; }}
say() {{ echo "$*"; }}
HERE={ROOT / "installer"}
STATE_DIR={tmp_path / "state"}
NON_INTERACTIVE=0 MODE="" CIDR="" EXTERNAL_VIP="" LB_POOL="" ADMIN_USER="" ADMIN_PASSWORD="" HA_POSTURE=""
PG_DATA_DIR="" INTERNAL_IFACE="" JOIN_PEER="" JOIN_ADDRESS="" JOIN_PUBKEY="" JOIN_TOKEN=""
default_iface() {{ echo eth0; }}
. {ROOT / "installer" / "tui.sh"}
tui_available() {{ return 0; }}
{env_extra}
{body}
"""
        done = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env={
                "PATH": f"{bindir}:/usr/bin:/bin",
                "FAKE_LOG": str(log),
                "FAKE_ANSWERS": str(tmp_path / "answers"),
            },
        )
        return done, log.read_text(), (tmp_path / "answers").read_text()

    return go


def test_tui_wanted_depends_on_missing_inputs(run, tmp_path):
    body = """
tui_wanted && echo wanted-empty || echo no-empty
CIDR=10.0.0.0/24 EXTERNAL_VIP=192.0.2.9 ADMIN_USER=a ADMIN_PASSWORD=abcdefgh HA_POSTURE=single
tui_wanted && echo wanted-full || echo no-full
MODE=join
tui_wanted && echo wanted-join || echo no-join
JOIN_PEER=1 JOIN_ADDRESS=2 JOIN_PUBKEY=3 JOIN_TOKEN=4
tui_wanted && echo wanted-join-full || echo no-join-full
MODE=bootstrap CIDR=""
JOIN_PEER=1
tui_wanted && echo wanted-join-flags || echo no-join-flags
JOIN_PEER=""
mkdir -p "$STATE_DIR"; touch "$STATE_DIR/inputs"
tui_wanted && echo wanted-state || echo no-state
"""
    done, _, _ = run([], body)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == [
        "wanted-empty",
        "no-full",
        "wanted-join",
        "no-join-full",
        "no-join-flags",
        "no-state",
    ]


def test_tui_not_wanted_without_whiptail_or_with_non_interactive(run):
    body = """
unset -f tui_available
. "$HERE/tui.sh"
NON_INTERACTIVE=1
tui_wanted && echo wanted || echo no
NON_INTERACTIVE=0
tui_wanted </dev/null && echo wanted || echo no-tty
"""
    done, _, _ = run([], body)
    assert done.stdout.split() == ["no", "no-tty"]


def test_bootstrap_screens_fill_every_input(run):
    answers = [
        (0, "bootstrap"),  # mode
        (0, "10.10.0.0/24"),
        (0, "eth1"),
        (0, "192.0.2.10"),
        (0, "admin"),
        (0, "longenough1"),  # password
        (0, "longenough1"),  # repeat
        (0, "ha3"),
        (0, "install"),  # review: continue
    ]
    body = """
tui_check_bootstrap() { return 0; }
ip() { return 0; }
tui_main
echo "MODE=$MODE CIDR=$CIDR IFACE=$INTERNAL_IFACE VIP=$EXTERNAL_VIP USER=$ADMIN_USER"
echo "PW=${#ADMIN_PASSWORD} HA=$HA_POSTURE DONE=$TUI_DONE"
"""
    # The interface menu needs a candidate NIC: fake the lookup of /sys/class/net with a stub function.
    done, log, left = run(answers, body, env_extra="tui_f_iface() { tui_menu INTERNAL_IFACE x y '' eth1 'a b'; }")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "MODE=bootstrap CIDR=10.10.0.0/24 IFACE=eth1 VIP=192.0.2.10 USER=admin" in done.stdout
    assert "PW=11 HA=ha3 DONE=1" in done.stdout
    assert left == ""
    assert "--passwordbox" in log


def test_only_missing_inputs_get_screens(run):
    answers = [(0, "single"), (0, "install")]
    body = """
MODE=bootstrap CIDR=10.10.0.0/24 INTERNAL_IFACE=eth1 EXTERNAL_VIP=192.0.2.10 ADMIN_USER=root ADMIN_PASSWORD=abcdefgh
tui_check_bootstrap() { return 0; }
tui_main
echo "HA=$HA_POSTURE"
"""
    done, log, left = run(answers, body)
    assert done.returncode == 0, done.stderr
    assert "HA=single" in done.stdout
    assert left == ""
    assert log.count("--menu") == 2  # posture and review, no mode menu


def test_password_screen_refuses_short_and_different_entries(run):
    answers = [
        (0, "short"),
        (0, "short"),
        (0, ""),
        (0, "longenough1"),
        (0, "other-entry"),
        (0, ""),
        (0, "longenough1"),
        (0, "longenough1"),
    ]
    body = "tui_f_password; echo PW=$ADMIN_PASSWORD"
    done, log, left = run(answers, body)
    assert done.returncode == 0, done.stderr
    assert "PW=longenough1" in done.stdout
    assert log.count("--msgbox") == 2
    assert left == ""


def test_refused_check_returns_to_the_review_menu(run):
    answers = [
        (0, "install"),  # first Continue: refused
        (0, ""),  # the msgbox
        (0, "cidr"),
        (0, "10.20.0.0/24"),
        (0, "install"),  # second Continue: passes
    ]
    body = """
MODE=bootstrap CIDR=10.10.0.0/24 INTERNAL_IFACE=eth1 EXTERNAL_VIP=192.0.2.10 ADMIN_USER=root
ADMIN_PASSWORD=abcdefgh HA_POSTURE=single
n=0
tui_check_bootstrap() {
  n=$((n + 1))
  if [ "$n" -eq 1 ]; then TUI_ERROR="install.sh: cidr is bad"; return 1; fi
  TUI_ERROR=""
  return 0
}
tui_bootstrap
echo "CIDR=$CIDR CHECKS=$n"
"""
    done, log, left = run(answers, body)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "CIDR=10.20.0.0/24 CHECKS=2" in done.stdout
    assert "cidr is bad" in log
    assert "install.sh: cidr is bad" not in log  # the prefix is cut
    assert left == ""


def test_cancel_and_quit_stop_without_changes(run):
    done, _, _ = run([(1, "")], "tui_main")
    assert done.returncode == 1
    assert "cancelled. Nothing was changed." in done.stderr
    body = "MODE=bootstrap CIDR=a INTERNAL_IFACE=e EXTERNAL_VIP=b ADMIN_USER=c\n"
    body += "ADMIN_PASSWORD=dddddddd HA_POSTURE=single\ntui_main"
    done, _, _ = run([(0, "quit")], body)
    assert done.returncode == 1
    assert "cancelled" in done.stderr


def test_cancel_inside_a_field_keeps_the_value(run):
    body = """
CIDR=10.10.0.0/24
tui_f_cidr || echo cancelled
echo "CIDR=$CIDR"
"""
    done, _, _ = run([(1, "")], body)
    assert done.stdout.split() == ["cancelled", "CIDR=10.10.0.0/24"]


def test_join_screens_fill_the_join_inputs(run):
    answers = [
        (0, "join"),
        (0, "10.10.0.2"),
        (0, "10.10.0.3/24"),
        (0, "ssh-ed25519 AAAAC3Nza key"),
        (0, "T" * 40),  # token
        (0, "eth1"),
        (0, "install"),
    ]
    body = """
tui_f_iface() { tui_menu INTERNAL_IFACE x y '' eth1 'a b'; }
tui_check_join() { return 0; }
tui_main
echo "MODE=$MODE PEER=$JOIN_PEER ADDR=$JOIN_ADDRESS KEY=${JOIN_PUBKEY:0:11} TOKEN=${#JOIN_TOKEN} IFACE=$INTERNAL_IFACE"
"""
    done, log, left = run(answers, body)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "MODE=join PEER=10.10.0.2 ADDR=10.10.0.3/24 KEY=ssh-ed25519 TOKEN=40 IFACE=eth1" in done.stdout
    assert left == ""


def test_check_commands_pass_the_values_to_install_sh(run, tmp_path):
    fake = tmp_path / "fake-install"
    fake.mkdir()
    (fake / "install.sh").write_text(
        '#!/usr/bin/env bash\necho "ARGS: $*"\n[ -z "${CONFIG_SHOW:-}" ] || true\n'
        'while [ $# -gt 0 ]; do [ "$1" = --config ] && cat "$2"; shift; done\n'
        'if [ -t 0 ]; then :; else IFS= read -r tok || true; echo "TOKEN=$tok"; fi\nexit 3\n'
    )
    (fake / "install.sh").chmod(0o755)
    body = f"""
HERE={fake}
CIDR=10.10.0.0/24 EXTERNAL_VIP=192.0.2.10 LB_POOL=192.0.2.64/28 ADMIN_USER=root HA_POSTURE=single
ADMIN_PASSWORD='p w1234567'
PG_DATA_DIR=/data INTERNAL_IFACE=eth1
tui_check_bootstrap || echo "rc=$?"
printf '%s\\n' "$TUI_ERROR"
JOIN_PEER=10.10.0.2 JOIN_ADDRESS=10.10.0.3/24 JOIN_PUBKEY='ssh-ed25519 AAAA k' JOIN_TOKEN=TOKENTOKEN
tui_check_join || echo "rc=$?"
printf '%s\\n' "$TUI_ERROR"
"""
    done, _, _ = run([], body)
    out = done.stdout
    assert "ARGS: --check --non-interactive --mode bootstrap --config " in out
    assert "ADMIN_PASSWORD=p w1234567" in out
    assert "LB_POOL=192.0.2.64/28" in out
    assert "PG_DATA_DIR=/data" in out
    assert "rc=3" in out
    assert (
        "--mode join --peer 10.10.0.2 --address 10.10.0.3/24 --pubkey ssh-ed25519 AAAA k --token -"
        " --internal-iface eth1" in out
    )
    assert "TOKEN=TOKENTOKEN" in out
    assert "TOKENTOKEN" not in out.split("--token -")[0]  # the token is never in an argument
