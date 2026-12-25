"""The critical flows of a new FlexMeasures host. See stack.py for what runs, and for the settings needed."""

import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.e2e.stack import OUTSIDER, OWNER, Stack


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    s = Stack(tmp_path_factory.mktemp("fm-host"))
    s.install()
    s.empty_redis()
    s.create_database()
    try:
        s.cli("db", "upgrade")
        s.add_toy_account()
        s.serve()
        yield s
    finally:
        s.stop()
        s.drop_database()


def test_new_host_migrates_and_serves(stack):
    """A new host installs the package, migrates an empty database, and gets a server that is ready."""
    status, body = stack.wait_for(
        "the server is ready",
        lambda: (lambda r: (r[0] == 200, r))(
            stack.request("GET", "/api/v3_0/health/ready")
        ),
    )
    assert body["database_sql"] and body["database_redis"], body
    heads = stack.cli("db", "heads").split()[0]
    assert heads in stack.cli("db", "current")
    assert stack.token(OWNER)


def test_battery_is_scheduled_on_posted_prices(stack):
    """An operator posts tomorrow's prices, asks for a schedule, and reads back one that buys in the cheapest hour and sells in the dearest."""
    token = stack.token(OWNER)
    battery = stack.ids["FM_TOY_BATTERY_SENSOR_ID"]
    status, body = stack.request(
        "POST",
        "/api/v3_0/sensors",
        token,
        {
            "name": "day-ahead prices of our supplier",
            "unit": "EUR/MWh",
            "event_resolution": "PT1H",
            "generic_asset_id": stack.ids["FM_TOY_BUILDING_ASSET_ID"],
        },
    )
    assert status == 201, body
    price = body["id"]
    start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)
    window = {"start": start.isoformat(), "duration": "PT12H"}
    prices = [72.1, 65.4, 21.3, 48.9, 60.2, 71.5, 88.0, 97.6, 184.7, 120.3, 90.4, 77.7]
    status, body = stack.request(
        "POST",
        f"/api/v3_0/sensors/{price}/data",
        token,
        {**window, "values": prices, "unit": "EUR/MWh"},
    )
    assert status in (200, 202), body
    query = (
        f"start={start:%Y-%m-%dT%H:%M:%SZ}&duration=PT12H&unit=EUR/MWh&resolution=PT1H"
    )

    def stored():
        status, body = stack.request(
            "GET", f"/api/v3_0/sensors/{price}/data?{query}", token
        )
        return status == 200 and body["values"] == prices, (status, body)

    stack.wait_for("the posted prices can be read back", stored)

    status, body = stack.request(
        "POST",
        f"/api/v3_0/sensors/{battery}/schedules/trigger",
        token,
        {
            **window,
            "flex-model": {
                "soc-at-start": "100 kWh",
                "soc-min": "100 kWh",
                "soc-max": "400 kWh",
                "power-capacity": "300 kW",
                "roundtrip-efficiency": "90%",
            },
            "flex-context": {
                "consumption-price": {"sensor": price},
                "production-price": {"sensor": price},
                "site-power-capacity": "500 kW",
            },
        },
    )
    assert status in (200, 202), body
    job = body["schedule"]

    def scheduled():
        status, body = stack.request(
            "GET",
            f"/api/v3_0/sensors/{battery}/schedules/{job}?duration=PT12H",
            token,
        )
        return status == 200 and "values" in body, (status, body)

    _, schedule = stack.wait_for("the worker computes the schedule", scheduled)

    # Losses make the optimum unique: without them, cycling within an hour of one price is free.
    # Filling 300 kWh of room takes 300 / sqrt(0.9) = 316.2 kWh, of which 300 kW fits in the cheapest hour (02:00) and the rest goes in the next cheapest (03:00).
    # Emptying it delivers 300 * sqrt(0.9) = 284.6 kWh, all in the dearest hour (08:00).
    assert schedule["unit"] == "kW", schedule
    values = schedule["values"]
    quarters = len(values) // 12
    energy = [
        sum(values[hour * quarters : (hour + 1) * quarters]) / quarters
        for hour in range(12)
    ]
    expected = [0.0] * 12
    expected[2], expected[3], expected[8] = 300.0, 16.23, -284.6
    assert energy == pytest.approx(expected, abs=0.1)


def test_other_organisation_can_neither_read_nor_change(stack):
    """A user of another organisation, and a visitor without a token, get nothing from a battery and change nothing."""
    stack.cli("add", "account", "--name", "Rival Aggregator")
    account_id = next(
        line.split()[0]
        for line in stack.cli("show", "accounts").splitlines()
        if "Rival Aggregator" in line
    )
    stack.cli(
        *f"add user --username rival --email {OUTSIDER[0]} --account {account_id} --roles account-admin".split(),
        input=f"{OUTSIDER[1]}\n{OUTSIDER[1]}\n",
    )
    owner, outsider = stack.token(OWNER), stack.token(OUTSIDER)
    battery = stack.ids["FM_TOY_BATTERY_SENSOR_ID"]
    data = f"/api/v3_0/sensors/{battery}/data"
    query = "?start=2026-01-05T00:00:00Z&duration=PT1H&unit=MW&resolution=PT15M"
    reading = {
        "start": "2026-01-05T00:00:00+00:00",
        "duration": "PT1H",
        "unit": "MW",
    }
    measured = [0.11, 0.12, 0.13, 0.14]
    status, body = stack.request("POST", data, owner, {**reading, "values": measured})
    assert status in (200, 202), body

    def stored():
        status, body = stack.request("GET", data + query, owner)
        return status == 200 and body["values"] == measured, (status, body)

    stack.wait_for("the owner's readings can be read back", stored)

    for token, refusal in ((outsider, 403), (None, 401)):
        assert stack.request("GET", data + query, token)[0] == refusal
        forged = {**reading, "values": [0.4, 0.4, 0.4, 0.4]}
        assert stack.request("POST", data, token, forged)[0] == refusal
        assert (
            stack.request("DELETE", f"/api/v3_0/sensors/{battery}", token)[0] == refusal
        )
    time.sleep(2)  # long enough for the idle worker to have stored a forged reading
    done, last = stored()
    assert done, last
