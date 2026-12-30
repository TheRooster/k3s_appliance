import io
import subprocess
import tarfile
from datetime import datetime, timedelta, timezone

import pytest
from app import tls
from app.validate import Invalid

from appliance_common import tls_check
from reconciler import acme_renew, tls_sync


def make_pair(tmp_path, name, days=30, san="DNS:ui.example.test,DNS:alt.example.test"):
    key, crt = tmp_path / (name + ".key"), tmp_path / (name + ".crt")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", str(days), "-subj", "/CN=ui.example.test", "-addext", "subjectAltName=" + san,
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
    return crt.read_text(), key.read_text()


@pytest.fixture(scope="module")
def pairs(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("pairs")
    return {"one": make_pair(tmp, "one"), "two": make_pair(tmp, "two")}


def test_a_certificate_and_its_key_pass_with_their_names_and_end(pairs):
    cert, key = pairs["one"]
    info = tls_check.inspect(cert, key)
    assert info["domains"] == ["ui.example.test", "alt.example.test"]
    assert "ui.example.test" in info["subject"]
    assert timedelta(days=29) < info["not_after"] - datetime.now(timezone.utc) <= timedelta(days=30)


def test_an_empty_subject_leaves_the_issuer_in_place(tmp_path):
    # ACME CAs such as Pebble issue certificates with no subject, only names in the SAN.
    key, crt = tmp_path / "k", tmp_path / "c"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "3", "-subj", "/", "-addext", "subjectAltName=DNS:ui.example.test", "-keyout", str(key),
                    "-out", str(crt)], check=True, capture_output=True)
    info = tls_check.inspect(crt.read_text(), key.read_text())
    assert info["subject"] == "" and info["issuer"] == "" and info["domains"] == ["ui.example.test"]


def test_a_chain_is_checked_by_its_first_certificate(pairs):
    cert, key = pairs["one"]
    assert tls_check.inspect(cert + pairs["two"][0], key)["domains"][0] == "ui.example.test"


def test_a_key_of_another_certificate_is_refused(pairs):
    with pytest.raises(tls_check.BadCertificate, match="does not belong"):
        tls_check.inspect(pairs["one"][0], pairs["two"][1])


@pytest.mark.parametrize("cert,key,message", [
    ("not pem", None, "certificate must be PEM"),
    ("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", None, None),
])
def test_text_that_is_no_certificate_is_refused(cert, key, message):
    with pytest.raises(tls_check.BadCertificate, match=message):
        tls_check.inspect(cert, key)


def test_an_ended_certificate_is_refused(pairs):
    with pytest.raises(tls_check.BadCertificate, match="ended"):
        tls_check.inspect(pairs["one"][0], now=datetime.now(timezone.utc) + timedelta(days=31))


ACME = {"domains": ["ui.example.test"], "provider": "cloudflare", "env": {"CF_DNS_API_TOKEN": "t"}}


def test_acme_settings_get_the_lets_encrypt_default():
    s = tls.parse_acme(dict(ACME), False)
    assert s["acme_server"] == tls.LETS_ENCRYPT and s["env"] == {"CF_DNS_API_TOKEN": "t"}
    assert s["acme_propagation_wait"] == 0 and s["acme_dns_resolvers"] == []


def test_left_out_credentials_keep_the_stored_ones():
    body = {k: v for k, v in ACME.items() if k != "env"}
    assert tls.parse_acme(body, True)["env"] is None
    assert tls.parse_acme(body, False)["env"] == {}


@pytest.mark.parametrize("change,message", [
    ({"domains": []}, "domains"),
    ({"domains": ["UI.example.test"]}, "lower case"),
    ({"domains": ["ui example"]}, "lower case"),
    ({"provider": "Cloud Flare"}, "provider"),
    ({"server": "http://ca.example.test/dir"}, "https"),
    ({"env": {"LD_PRELOAD": "/tmp/x.so"}}, "refused"),
    ({"env": {"LEGO_CA_CERTIFICATES": "/x"}}, "refused"),
    ({"env": {"PATH": "/tmp"}}, "refused"),
    ({"env": {"HTTPREQ_USERNAME_FILE": "/etc/k8s-appliance/acme.env"}}, "from a file"),
    ({"provider": "exec"}, "runs a program"),
    ({"provider": "manual"}, "runs a program"),
    ({"env": {"lower": "x"}}, "upper case"),
    ({"env": {"CF_TOKEN": "a\nb"}}, "one line"),
    ({"resolvers": ["1.1.1.1"]}, "host:port"),
    ({"propagation_wait": 601}, "propagation_wait"),
    ({"propagation_wait": True}, "propagation_wait"),
    ({"ca_pem": "nope"}, "ca_pem"),
])
def test_bad_acme_settings_are_refused(change, message):
    with pytest.raises(Invalid, match=message):
        tls.parse_acme(dict(ACME, **change), False)


def test_a_wildcard_domain_is_accepted():
    assert tls.parse_acme(dict(ACME, domains=["*.example.test"]), False)["acme_domains"] == ["*.example.test"]


S = {"domains": ["ui.example.test", "alt.example.test"], "email": None, "server": "https://ca/dir",
     "provider": "httpreq", "resolvers": ["10.0.0.53:53"], "wait": 5}


def test_the_lego_command_has_the_settings_and_no_credentials():
    argv = acme_renew.lego_argv("/usr/local/bin/lego", "/tmp/p", S, True)
    assert argv[:2] == ["/usr/local/bin/lego", "run"]
    assert argv.count("--domains") == 2 and "--email" not in argv and "--force-cert-domains" in argv
    assert "--renew-force" in argv and "--no-random-sleep" in argv
    assert argv[argv.index("--dns") + 1] == "httpreq" and argv[argv.index("--dns.propagation.wait") + 1] == "5s"
    assert not {"--renew-force", "--no-random-sleep"} & set(acme_renew.lego_argv("l", "/p", dict(S, wait=0), False))
    assert "--dns.propagation.wait" not in acme_renew.lego_argv("l", "/p", dict(S, wait=0), False)


def test_lego_gets_a_clean_environment_with_the_credentials(monkeypatch):
    monkeypatch.setenv("ACME_DSN", "postgresql://acme:secret@x/kea")
    env = acme_renew.lego_env("/tmp/h", {"HTTPREQ_ENDPOINT": "http://x"}, "/tmp/h/ca.pem")
    assert env == {"HTTPREQ_ENDPOINT": "http://x", "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp/h",
                   "LEGO_CA_CERTIFICATES": "/tmp/h/ca.pem"}
    assert "LEGO_CA_CERTIFICATES" not in acme_renew.lego_env("/h", None, None)


def test_the_lego_state_survives_a_round_trip(tmp_path):
    src = tmp_path / "src" / "certificates"
    src.mkdir(parents=True)
    (src / "admin-ui.crt").write_text("C")
    (src / "admin-ui.key").write_text("K")
    blob = acme_renew.pack(str(tmp_path / "src"))
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        assert all(not n.startswith("/") and ".." not in n for n in tar.getnames())
    dest = tmp_path / "dest"
    dest.mkdir()
    acme_renew.unpack(blob, str(dest))
    assert acme_renew.find_certificate(str(dest)) == ("C", "K")
    assert acme_renew.find_certificate(str(tmp_path / "none")) is None


def test_sync_serves_the_self_signed_pair_unless_another_is_chosen(tmp_path, monkeypatch):
    monkeypatch.setattr(tls_sync, "TLS_DIR", str(tmp_path))
    (tmp_path / "admin-ui.crt").write_text("SC")
    (tmp_path / "admin-ui.key").write_text("SK")
    assert tls_sync.wanted(("self-signed", "C", "K")) == ("SC", "SK", "self-signed")
    assert tls_sync.wanted(("acme", None, None)) == ("SC", "SK", "self-signed")
    assert tls_sync.wanted(("upload", "C", "K")) == ("C", "K", "upload")


def test_a_failed_nginx_test_puts_the_old_pair_back(tmp_path, monkeypatch):
    monkeypatch.setattr(tls_sync, "TLS_DIR", str(tmp_path))
    (tmp_path / "admin-ui-active.crt").write_text("OLD-C")
    (tmp_path / "admin-ui-active.key").write_text("OLD-K")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if "-t" in argv else 0, "", "bad certificate")
    assert "nginx -t failed" in tls_sync.install("NEW-C", "NEW-K", run)
    assert (tmp_path / "admin-ui-active.crt").read_text() == "OLD-C"
    assert not any("reload" in c for c in calls)

    def ok(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert tls_sync.install("NEW-C", "NEW-K", ok) is None
    assert (tmp_path / "admin-ui-active.key").read_text() == "NEW-K"
    assert oct((tmp_path / "admin-ui-active.key").stat().st_mode & 0o777) == "0o600"
    assert ["systemctl", "reload", "nginx"] in calls
