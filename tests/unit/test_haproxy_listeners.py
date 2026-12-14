import subprocess

from reconciler import apps

CONFIG = """global
    maxconn 4096
frontend ingress
    bind 192.168.105.250:8080
    http-request return status 503
frontend lb_shop_web_9000
    mode tcp
    bind 192.168.105.241:9000
    default_backend lb_shop_web_9000
frontend lb_shop_web_80
    bind 192.168.105.241:80
"""

SS = """LISTEN 0 4096 192.168.105.250:8080 0.0.0.0:* users:(("haproxy",pid=811,fd=7))
LISTEN 0 4096 192.168.105.241:9000 0.0.0.0:* users:(("python3",pid=900,fd=3))
LISTEN 0 511 10.10.0.2:80 0.0.0.0:* users:(("nginx",pid=700,fd=6))
LISTEN 0 4096 192.168.105.241:80 0.0.0.0:* users:(("haproxy",pid=811,fd=9),("haproxy",pid=812,fd=9))
LISTEN 0 128 [::]:22 [::]:* users:(("sshd",pid=391,fd=4))
LISTEN 0 4096 0.0.0.0:7000 0.0.0.0:*
"""


def test_the_binds_of_a_config_are_read():
    assert apps.wanted_binds(CONFIG) == [("192.168.105.241", 80), ("192.168.105.241", 9000), ("192.168.105.250", 8080)]
    assert apps.wanted_binds("global\n    maxconn 1\n") == []


def test_only_the_sockets_of_the_named_process_count():
    assert apps.bound_by("haproxy", SS) == {("192.168.105.250", 8080), ("192.168.105.241", 80)}
    assert apps.bound_by("python3", SS) == {("192.168.105.241", 9000)}
    assert apps.bound_by("sshd", SS) == {("::", 22)}
    assert apps.bound_by("haproxy", "") == set()


def fake_privileged(monkeypatch, outputs, returncode=0):
    seen = []

    def run(argv):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, returncode, outputs[min(len(seen), len(outputs)) - 1], "")

    monkeypatch.setattr(apps, "privileged", run)
    monkeypatch.setattr(apps, "find_bin", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(apps.time, "sleep", lambda s: None)
    return seen


def test_a_port_that_another_process_holds_is_reported(monkeypatch):
    seen = fake_privileged(monkeypatch, [SS])
    ticks = iter(range(0, 100, 2))
    monkeypatch.setattr(apps.time, "monotonic", lambda: next(ticks))
    ok, out = apps.Haproxy().listeners(apps.wanted_binds(CONFIG))
    assert (ok, out) == (False, "haproxy does not listen on 192.168.105.241:9000")
    assert seen[0] == ["/usr/bin/ss", "-Hltnp"]


def test_a_listener_that_appears_late_is_accepted(monkeypatch):
    late = SS.replace('("python3",pid=900,fd=3)', '("haproxy",pid=812,fd=11)')
    fake_privileged(monkeypatch, [SS, late])
    ok, out = apps.Haproxy().listeners(apps.wanted_binds(CONFIG))
    assert (ok, out) == (True, "")


def test_no_check_without_ss_or_when_sudo_refuses(monkeypatch):
    fake_privileged(monkeypatch, [""], returncode=1)
    assert apps.Haproxy().listeners([("192.168.105.241", 9000)]) == (True, "")
    monkeypatch.setattr(apps, "find_bin", lambda name: None)
    assert apps.Haproxy().listeners([("192.168.105.241", 9000)]) == (True, "")
    assert apps.Haproxy().listeners([]) == (True, "")
