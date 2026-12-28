from appliance_common import reservations


class Cur:
    def __init__(self, rows=()):
        self.rows, self.calls = list(rows), []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


def test_reserve_one_mac_returns_the_written_rows_with_a_colon_mac():
    cur = Cur([("525400000301", "10.10.0.52")])
    assert reservations.reserve(cur, "52:54:00:00:03:01") == [("52:54:00:00:03:01", "10.10.0.52")]
    sql, params = cur.calls[0]
    assert params == {"mac": "52:54:00:00:03:01"}
    assert "w.pre_config IS NOT NULL" in sql and "ON CONFLICT" in sql


def test_reserve_without_a_mac_covers_every_configured_worker():
    cur = Cur()
    assert reservations.reserve(cur) == []
    assert cur.calls[0][1] == {"mac": None}


def test_unreserve_deletes_the_mac_address_rows_only():
    cur = Cur()
    reservations.unreserve(cur, "52:54:00:00:03:01")
    sql, params = cur.calls[0]
    assert sql.startswith("DELETE FROM hosts") and params == ("52:54:00:00:03:01", reservations.HW_ADDRESS)
