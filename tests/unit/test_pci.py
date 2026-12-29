import pytest
from app import inventory, pci, pools

IDS = """# comment
10de  NVIDIA Corporation
\t1b80  GP104 [GeForce GTX 1080]
\t1eb8  TU104GL [Tesla T4]
\t\t10de 12a2  subsystem line
8086  Intel Corporation
\t3e92  UHD Graphics 630
"""


@pytest.fixture
def ids(tmp_path, monkeypatch):
    f = tmp_path / "pci.ids"
    f.write_text(IDS)
    monkeypatch.setattr(pci, "IDS_FILES", (str(f),))
    pci._ids.cache_clear()
    yield
    pci._ids.cache_clear()


def test_lookup_names_the_make_and_the_marketing_model(ids):
    assert pci.lookup("10de", "1eb8") == ("NVIDIA Corporation", "Tesla T4")
    assert pci.lookup("8086", "3e92") == ("Intel Corporation", "UHD Graphics 630")


def test_lookup_keeps_the_make_for_an_unknown_device_and_nothing_for_an_unknown_vendor(ids):
    assert pci.lookup("10de", "ffff") == ("NVIDIA Corporation", None)
    assert pci.lookup("abcd", "0001") == (None, None)


def test_lookup_without_an_id_database_returns_nothing(monkeypatch):
    monkeypatch.setattr(pci, "IDS_FILES", ("/nonexistent",))
    pci._ids.cache_clear()
    assert pci.lookup("10de", "1eb8") == (None, None)
    pci._ids.cache_clear()


@pytest.mark.parametrize("slot,vendor,discrete", [
    ("0000:01:00.0", "10de", True), ("0000:00:02.0", "8086", False),
    ("0000:03:00.0", "1a03", False), ("0000:05:00.0", "15ad", False), ("0000:0a:00.0", "1002", True)])
def test_discrete_is_a_bus_and_vendor_guess(slot, vendor, discrete):
    assert pci.is_discrete(slot, vendor) is discrete


def test_parse_gpu_adds_the_names_and_the_flag(ids):
    gpu = inventory.parse_gpu({"slot": "0000:01:00.0", "vendor_id": "10de", "device_id": "1eb8", "x": "dropped"})
    assert gpu == {"slot": "0000:01:00.0", "vendor_id": "10de", "device_id": "1eb8", "discrete": True,
                   "make": "NVIDIA Corporation", "model": "Tesla T4"}


@pytest.mark.parametrize("gpu", [
    {}, {"slot": "01:00.0", "vendor_id": "10de", "device_id": "1eb8"},
    {"slot": "0000:01:00.0", "vendor_id": "10DE", "device_id": "1eb8"},
    {"slot": "0000:01:00.0", "vendor_id": "10de"}, "gpu"])
def test_parse_gpu_refuses_bad_input(gpu):
    with pytest.raises(inventory.Invalid):
        inventory.parse_gpu(gpu)


def test_discovery_keeps_gpus_and_limits_them_to_8(ids):
    gpu = {"slot": "0000:01:00.0", "vendor_id": "10de", "device_id": "1eb8"}
    _, facts = inventory.parse_discovery({"mac": "52:54:00:00:03:01", "gpus": [gpu]})
    assert facts["gpus"][0]["model"] == "Tesla T4"
    with pytest.raises(inventory.Invalid):
        inventory.parse_discovery({"mac": "52:54:00:00:03:01", "gpus": [gpu] * 9})


T4 = {"gpus": [{"discrete": True, "make": "NVIDIA Corporation", "model": "Tesla T4", "vendor_id": "10de",
                 "device_id": "1eb8"}]}
IGPU = {"gpus": [{"discrete": False, "make": "Intel Corporation", "model": "UHD Graphics 630", "vendor_id": "8086",
                   "device_id": "3e92"}]}
MAC = "00:22:72:aa:bb:01"


def test_discrete_gpu_rule_true_needs_one_and_false_needs_none():
    assert pools.pool_matches({"discrete_gpu": True}, MAC, "", T4)
    assert not pools.pool_matches({"discrete_gpu": True}, MAC, "", IGPU)
    assert not pools.pool_matches({"discrete_gpu": True}, MAC, "", {})
    assert pools.pool_matches({"discrete_gpu": False}, MAC, "", IGPU)
    assert pools.pool_matches({"discrete_gpu": False}, MAC, "", {})
    assert not pools.pool_matches({"discrete_gpu": False}, MAC, "", T4)


@pytest.mark.parametrize("text,hit", [("nvidia", True), ("TESLA T4", True), ("10de", True), ("1eb8", True),
                                      ("radeon", False)])
def test_gpu_contains_checks_make_model_and_ids(text, hit):
    assert pools.pool_matches({"gpu_contains": text}, MAC, "", T4) is hit


def test_gpu_rules_parse():
    rules = {"discrete_gpu": True, "gpu_contains": "nvidia"}
    assert pools.parse_rules(rules) == rules
    for bad in ({"discrete_gpu": "yes"}, {"discrete_gpu": 1}, {"gpu_contains": ""}):
        with pytest.raises(pools.Invalid):
            pools.parse_rules(bad)
