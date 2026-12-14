import base64
import hashlib
import shutil
import subprocess

import pytest
from app import sshkeys
from app.validate import Invalid


def wire(*items):
    out = b""
    for item in items:
        out += len(item).to_bytes(4, "big") + item
    return out


def line(key_type, blob, comment="me@host"):
    return "%s %s %s" % (key_type, base64.b64encode(blob).decode(), comment)


ED = wire(b"ssh-ed25519", bytes(range(32)))
def RSA(bits):  # noqa: N802
    return wire(b"ssh-rsa", (65537).to_bytes(3, "big"), ((1 << (bits - 1)) | 1).to_bytes((bits + 7) // 8, "big"))


EC = wire(b"ecdsa-sha2-nistp256", b"nistp256", b"\x04" + bytes(64))


def test_an_ed25519_key_is_accepted_and_loses_its_comment():
    key, fingerprint = sshkeys.parse_key(line("ssh-ed25519", ED) + "\n")
    assert key == "ssh-ed25519 " + base64.b64encode(ED).decode()
    expected = base64.b64encode(hashlib.sha256(ED).digest()).decode().rstrip("=")
    assert fingerprint == "SHA256:" + expected


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="no ssh-keygen")
def test_the_fingerprint_is_the_one_that_ssh_keygen_prints(tmp_path):
    path = tmp_path / "k.pub"
    path.write_text(line("ssh-ed25519", ED, "x") + "\n")
    shown = subprocess.run(["ssh-keygen", "-lf", str(path)], capture_output=True, text=True).stdout.split()[1]
    assert sshkeys.parse_key(path.read_text())[1] == shown


def test_ecdsa_and_security_keys_are_accepted():
    assert sshkeys.parse_key(line("ecdsa-sha2-nistp256", EC))[0].startswith("ecdsa-sha2-nistp256 ")
    sk = wire(b"sk-ssh-ed25519@openssh.com", bytes(32), b"ssh:")
    assert sshkeys.parse_key(line("sk-ssh-ed25519@openssh.com", sk))[1].startswith("SHA256:")


def test_rsa_needs_3072_bits():
    assert sshkeys.parse_key(line("ssh-rsa", RSA(3072)))[0].startswith("ssh-rsa ")
    assert sshkeys.parse_key(line("ssh-rsa", RSA(4096)))[0].startswith("ssh-rsa ")
    with pytest.raises(Invalid, match="at least 3072 bits, this one has 2048"):
        sshkeys.parse_key(line("ssh-rsa", RSA(2048)))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "   ",
        5,
        "ssh-ed25519",
        "ssh-dss AAAA x",
        'command="rm -rf /" ' + line("ssh-ed25519", ED),
        'from="10.0.0.1" ' + line("ssh-ed25519", ED),
        "ssh-ed25519 not*base64 x",
        line("ssh-ed25519", ED) + "\n" + line("ssh-ed25519", ED),
        line("ssh-ed25519", ED[:-1]),
        line("ssh-ed25519", ED + b"x"),
        line("ssh-ed25519", wire(b"ssh-ed25519", bytes(31))),
        line("ssh-ed25519", wire(b"ssh-rsa", bytes(32))),
        line("ssh-ed25519", b"\x00\x00"),
        "ssh-ed25519 " + "A" * 4000,
    ],
)
def test_bad_keys_are_refused(bad):
    with pytest.raises(Invalid):
        sshkeys.parse_key(bad)


def test_authorized_keys_text_uses_the_label_as_comment():
    assert sshkeys.authorized_keys([("alice", "ssh-ed25519 AAAA"), ("bob@laptop", "ssh-ed25519 BBBB")]) == (
        "ssh-ed25519 AAAA alice\nssh-ed25519 BBBB bob@laptop\n"
    )
    assert sshkeys.authorized_keys([]) == ""


@pytest.mark.parametrize(
    "label,ok",
    [
        ("alice", True),
        ("bob@laptop-2.home", True),
        ("a" * 64, True),
        ("a" * 65, False),
        ("", False),
        ("-x", False),
        ("a b", False),
        ("a/b", False),
        ("a\nb", False),
        ("a\n", False),
    ],
)
def test_labels(label, ok):
    assert bool(sshkeys.LABEL.fullmatch(label)) is ok
