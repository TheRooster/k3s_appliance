"""Drive installer/install.sh under a pseudo terminal with the real whiptail (testenv/tests/tuitest.sh).

Usage: tui_driver.py SCENARIO. Runs on the test VM as root. Prints the screen text after the last
whiptail screen and a line EXIT=<code>. Steps are (text to wait for, keys to send). The text is a window
title, which whiptail draws as one run of characters.
"""

import os
import pty
import re
import select
import sys
import time

ENTER, ESC, DOWN, UP, BACKSPACE = b"\r", b"\x1b", b"\x1b[B", b"\x1b[A", b"\x7f"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\x1b[=>]|\x0f|\x0e")

CIDR, VIP, USER, PASSWORD = b"10.10.0.0/24", b"192.168.105.200", b"tester", b"testpass123"

SCENARIOS = {
    # Every screen, with defaults on the menus. The check passes and nothing changes.
    "bootstrap": [
        ("Mode", ENTER),
        ("Internal network", CIDR + ENTER),
        ("Internal interface", ENTER),
        ("External VIP", VIP + ENTER),
        ("Admin user", USER + ENTER),
        ("Admin password", PASSWORD + ENTER),
        ("Admin password", PASSWORD + ENTER),
        ("HA posture", ENTER),
        ("Review", ENTER),
    ],
    # A VIP outside the external subnet is refused with the message of the check, then fixed from the review menu.
    # The review menu opens on Continue (line 9), then on the line that was chosen last.
    "refused": [
        ("Mode", ENTER),
        ("Internal network", CIDR + ENTER),
        ("Internal interface", ENTER),
        ("External VIP", b"10.10.0.77" + ENTER),
        ("Admin user", USER + ENTER),
        ("Admin password", PASSWORD + ENTER),
        ("Admin password", PASSWORD + ENTER),
        ("HA posture", ENTER),
        ("Review", ENTER),
        ("These values are refused", ENTER),
        ("Review", UP * 6 + ENTER),  # from Continue up to the external VIP line (line 3)
        ("External VIP", BACKSPACE * 20 + VIP + ENTER),
        ("Review", DOWN * 6 + ENTER),  # from the VIP line down to Continue
    ],
    # A short token is refused before anything changes on this node.
    "join": [
        ("Mode", DOWN + ENTER),
        ("Peer admin node", b"10.10.0.2" + ENTER),
        ("Address of this node", b"10.10.0.30/24" + ENTER),
        ("Appliance SSH key", b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDummyKeyForTheScreenTest" + ENTER),
        ("Join token", b"short" + ENTER),
        ("Internal interface", ENTER),
        ("Review", ENTER),
        ("These values are refused", ENTER),
        ("Review", ESC),
    ],
    "cancel": [("Mode", ESC)],
    # whiptail is not installed: the plain prompts of install.sh ask for the same inputs.
    "plain": [
        ("Internal network CIDR", CIDR + ENTER),
        ("External VIP for the admin UI", VIP + ENTER),
        ("Admin UI user name", USER + ENTER),
        ("Admin UI password", PASSWORD + ENTER),
        ("Repeat", PASSWORD + ENTER),
        ("HA posture", b"single" + ENTER),
        ("Postgres data directory", ENTER),
    ],
}


def main():
    steps = SCENARIOS[sys.argv[1]]
    env = dict(os.environ, TERM="xterm", LINES="40", COLUMNS="100")
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe("bash", ["bash", os.path.join(os.environ["REPO"], "installer", "install.sh"), "--check"], env)
    import fcntl
    import struct
    import termios

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    fresh = b""
    log = b""
    refused = ""

    def pump(wait):
        nonlocal fresh, log
        ready, _, _ = select.select([fd], [], [], wait)
        if not ready:
            return True
        try:
            data = os.read(fd, 65536)
        except OSError:
            return False
        if not data:
            return False
        fresh += data
        log += data
        return True

    for title, keys in steps:
        deadline = time.time() + 90
        while title.encode() not in ANSI.sub(b"", fresh):
            if time.time() > deadline:
                print("TIMEOUT waiting for", title)
                print(ANSI.sub(b"", fresh)[-600:].decode(errors="replace"))
                os.kill(pid, 9)
                print("EXIT=timeout")
                return
            if not pump(0.5):
                break
        time.sleep(0.4)
        pump(0.2)
        if title.startswith("These values"):
            refused += ANSI.sub(b"", fresh).decode(errors="replace")
        fresh = b""
        os.write(fd, keys)
    # Let the run end.
    while pump(1):
        pass
    _, status = os.waitpid(pid, 0)
    text = ANSI.sub(b"", log).decode(errors="replace")
    text = re.sub(r"[ │─┌┐└┘├┤]{2,}", " ", text)
    text = "\n".join(line.strip() for line in text.replace("\r", "").splitlines() if line.strip())
    print(text[-2500:].replace("<Ok>", "\n<Ok>").replace("Kubernetes appliance installer", "\n##"))
    if refused:
        print("REFUSED: " + refused.replace("\r", " ").replace("\n", " "))
    print("EXIT=%d" % os.waitstatus_to_exitcode(status))


main()
