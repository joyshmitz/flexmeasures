"""An upgrade of a host that is in use. See stack.py for what runs, and for the settings needed."""

import json
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.e2e.stack import OWNER, Stack

# In EUR/kWh, because the profit-or-loss reporter wants prices per the unit of energy that goes with the battery's kW.
PRICES = [
    0.072,
    0.065,
    0.021,
    0.049,
    0.06,
    0.071,
    0.088,
    0.098,
    0.185,
    0.12,
    0.09,
    0.078,
]
PRICES += [
    0.07,
    0.056,
    0.042,
    0.04,
    0.067,
    0.099,
    0.143,
    0.134,
    0.101,
    0.085,
    0.08,
    0.074,
]


# v1.2.1 is the latest release, and v1.1.5 the last one before the migrations of v1.2.0, several of which rewrite stored data.
@pytest.fixture(params=["1.1.5", "1.2.1"])
def host(request, tmp_path):
    """A host that runs a released version."""
    s = Stack(tmp_path)
    s.install_release(request.param)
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


def test_upgrade_keeps_a_used_host_working(host):
    """A host upgrades from a release with data of its own, still has all of it, and goes on computing with it."""
    battery = host.ids["FM_TOY_BATTERY_SENSOR_ID"]
    building_asset = host.ids["FM_TOY_BUILDING_ASSET_ID"]
    battery_asset = host.ids["FM_TOY_BATTERY_ASSET_ID"]
    # The automation computes the day after the one it runs on, so the test cannot run across midnight (UTC).
    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0) + timedelta(days=1)
    if midnight - now < timedelta(minutes=5):
        time.sleep((midnight - now).total_seconds() + 1)
    start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)
    window = {"start": start.isoformat(), "duration": "P1D"}
    token = host.token(OWNER)

    def call(method, path, body=None):
        status, answer = host.request(method, f"/api/v3_0{path}", token, body)
        assert status in (200, 201, 202), (method, path, status, answer)
        return answer

    def add_sensor(name, unit):
        return call(
            "POST",
            "/sensors",
            {
                "name": name,
                "unit": unit,
                "event_resolution": "PT1H",
                "generic_asset_id": building_asset,
            },
        )["id"]

    def values(sensor, unit):
        return call(
            "GET",
            f"/sensors/{sensor}/data?start={start:%Y-%m-%dT%H:%M:%SZ}&duration=P1D&unit={unit}&resolution=PT1H",
        )["values"]

    def wait_for_values(what, sensor, unit):
        def complete():
            found = values(sensor, unit)
            return None not in found and len(found) == 24, found

        return host.wait_for(what, complete)

    # Use the released version: prices, a schedule, a report on what the schedule costs, and an automation of that report.
    price = add_sensor("day-ahead prices of our supplier", "EUR/kWh")
    costs = add_sensor("battery costs", "EUR")
    automated_costs = add_sensor("battery costs, by automation", "EUR")
    call(
        "POST",
        f"/sensors/{price}/data",
        {**window, "values": PRICES, "unit": "EUR/kWh"},
    )
    wait_for_values("the prices can be read back", price, "EUR/kWh")
    trigger = {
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
    }
    call("POST", f"/sensors/{battery}/schedules/trigger", trigger)
    wait_for_values("the released version computes a schedule", battery, "kW")

    def write(name, content):
        (host.home / name).write_text(json.dumps(content))
        return name

    reporter = [
        "--reporter",
        "ProfitOrLossReporter",
        "--config",
        write(
            "config.json", {"consumption_price_sensor": price, "loss_is_positive": True}
        ),
    ]

    def parameters(output):
        return [
            "--parameters",
            write(
                f"parameters-{output}.json",
                {"input": [{"sensor": battery}], "output": [{"sensor": output}]},
            ),
        ]

    def report(output):
        host.cli(
            *("add", "report", *reporter, *parameters(output)),
            *("--start", start.isoformat()),
            *("--end", (start + timedelta(days=1)).isoformat()),
        )

    def reporter_sources():
        """The IDs of the data sources that the reporter records under."""
        return re.findall(
            r"^ *(\d+) .*ProfitOrLossReporter", host.cli("show", "data-sources"), re.M
        )

    report(costs)
    host.cli(
        *("add", "automation", "--asset", str(building_asset)),
        *("--name", "costs of tomorrow", "--type", "reporting"),
        *("--cron", "15 2 * * *", "--timezone", "UTC"),
        *("--start-offset", "1D,DB", "--duration", "P1D"),
        *reporter,
        *parameters(automated_costs),
    )

    def kept():
        """What the owner can read, and has to find unchanged after the upgrade."""
        automations = call("GET", f"/assets/{building_asset}/automations")[
            "automations"
        ]
        return {
            "prices": values(price, "EUR/kWh"),
            "schedule": values(battery, "kW"),
            "costs": values(costs, "EUR"),
            "graphs": [
                call("GET", f"/assets/{asset}")["sensors_to_show"]
                for asset in (building_asset, battery_asset)
            ],
            "automations": [
                {key: a[key] for key in ("id", "name", "cron", "timezone", "active")}
                for a in automations
            ],
        }

    before = kept()
    assert before["prices"] == PRICES
    assert None not in before["schedule"] and None not in before["costs"]
    assert [a["name"] for a in before["automations"]] == ["costs of tomorrow"]

    source = reporter_sources()
    assert len(source) == 1, source

    # Upgrade, as documented: stop, install the new version, migrate, start.
    host.stop()
    host.install()
    host.cli("db", "upgrade")
    host.assert_migrated()
    host.serve()

    token = host.token(OWNER)
    assert kept() == before

    # The automation made before the upgrade still computes, and so does the same report, recorded under the source it already had.
    automation = before["automations"][0]["id"]
    call("POST", f"/assets/{building_asset}/automations/{automation}/trigger")
    computed = wait_for_values("the automation computes", automated_costs, "EUR")
    assert computed == pytest.approx(before["costs"])
    costs_after_upgrade = add_sensor("battery costs, after the upgrade", "EUR")
    report(costs_after_upgrade)
    assert values(costs_after_upgrade, "EUR") == pytest.approx(before["costs"])
    assert reporter_sources() == source

    # Expensive hours have moved, and the new version schedules the battery around them.
    # The server would answer a repeated request with the job it already did, so ask for a new one.
    call(
        "POST",
        f"/sensors/{price}/data",
        {**window, "values": PRICES[::-1], "unit": "EUR/kWh"},
    )
    host.wait_for(
        "the new prices can be read back",
        lambda: (lambda v: (v == PRICES[::-1], v))(values(price, "EUR/kWh")),
    )
    call(
        "POST",
        f"/sensors/{battery}/schedules/trigger",
        {**trigger, "force-new-job-creation": True},
    )
    host.wait_for(
        "the new version computes a schedule",
        lambda: (lambda v: (v != before["schedule"], v))(values(battery, "kW")),
    )
    # Emptying the 300 kWh above soc-min delivers 300 * sqrt(0.9) = 284.6 kWh, in the dearest hour.
    dearest = PRICES[::-1].index(max(PRICES))
    assert values(battery, "kW")[dearest] == pytest.approx(284.6, abs=0.1)
