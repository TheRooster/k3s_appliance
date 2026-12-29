"""The optional install.sh settings reach the play on every run: install.sh passes them, and the join service passes
the same ones when it runs the play again."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_the_join_service_passes_every_optional_setting_of_install_sh():
    install = (ROOT / "installer/install.sh").read_text()
    passthrough = re.search(r'^PASSTHROUGH="([^"]*)"', install, re.M).group(1).split()
    join = yaml.safe_load((ROOT / "installer/ansible/roles/admin_join/vars/main.yml").read_text())
    assert [k.lower() for k in passthrough] == join["admin_join_passthrough"]
