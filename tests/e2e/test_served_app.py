"""The critical flows of FlexMeasures, through the doors its users come in by.

Nothing is replaced here: the package is built and installed as in the Dockerfile,
its migrations create the database, gunicorn serves it, a worker process computes the jobs over a real Redis,
and the tests only use HTTP and the installed ``flexmeasures`` command.

Settings, all required (the tests fail without them, rather than skip themselves):

- FM_E2E_ADMIN_DB_URI: a PostgreSQL server on which a database named ``fm_e2e_<pid>`` may be created and dropped.
- FM_E2E_REDIS: host:port:password:db of a local Redis, whose database with that number is emptied before the tests.
- FM_E2E_VENV: a directory to install the built package into.
"""

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import pytest
import redis

REPO = Path(__file__).resolve().parents[2]
OWNER = ("toy-user@flexmeasures.io", "toy-password")
OUTSIDER = ("operator@rival-aggregator.example.com", "rival-Pass-8841")


def run(cmd, **kwargs):
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kwargs)
    assert (
        done.returncode == 0
    ), f"{cmd} failed:\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}"
    return done.stdout


class Stack:
    """A FlexMeasures host: the installed package, its database, its server and its worker."""

    def __init__(self, home: Path):
        self.home = home
        self.venv = Path(os.environ["FM_E2E_VENV"])
        self.admin_uri = os.environ["FM_E2E_ADMIN_DB_URI"]
        self.db_name = f"fm_e2e_{os.getpid()}"
        redis_host, redis_port, redis_password, redis_db = os.environ[
            "FM_E2E_REDIS"
        ].split(":")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.processes = []
        self.env = {
            "PATH": f"{self.venv}/bin:/usr/bin:/bin",
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "OMP_NUM_THREADS": "2",
            "FLEXMEASURES_ENV": "production",
            "SECRET_KEY": "e2e-secret-key-of-this-run-only",
            "SECURITY_TOTP_SECRETS": '{"1": "e2e-totp-secret-of-this-run-only"}',
            "SQLALCHEMY_DATABASE_URI": f"{self.admin_uri.rsplit('/', 1)[0]}/{self.db_name}",
            "FLEXMEASURES_REDIS_URL": redis_host,
            "FLEXMEASURES_REDIS_PORT": redis_port,
            "FLEXMEASURES_REDIS_PASSWORD": redis_password,
            "FLEXMEASURES_REDIS_DB_NR": redis_db,
        }

    def install(self):
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(self.venv)}
        env.pop("VIRTUAL_ENV", None)
        sync = ["uv", "sync", "--frozen", "--no-dev", "--no-editable", "--inexact"]
        run([*sync, "--reinstall-package", "flexmeasures"], cwd=REPO, env=env)
        run(
            ["uv", "pip", "install", "-q", "gunicorn==25.0.3"],
            cwd=self.home,
            env={**env, "VIRTUAL_ENV": str(self.venv)},
        )
        for name in ("wsgi.py", "gunicorn.conf.py"):
            shutil.copy(REPO / name, self.home / name)

    def empty_redis(self):
        """Start without the jobs of an earlier run.

        FlexMeasures answers a repeated schedule request with the job it already has in Redis,
        and each run's new database hands out the same sensor IDs.
        """
        host = self.env["FLEXMEASURES_REDIS_URL"]
        assert host in ("127.0.0.1", "localhost"), f"refusing to empty Redis on {host}"
        redis.Redis(
            host,
            int(self.env["FLEXMEASURES_REDIS_PORT"]),
            int(self.env["FLEXMEASURES_REDIS_DB_NR"]),
            self.env["FLEXMEASURES_REDIS_PASSWORD"],
        ).flushdb()

    def sql(self, uri, statement):
        connection = psycopg2.connect(uri)
        connection.autocommit = True
        try:
            connection.cursor().execute(statement)
        finally:
            connection.close()

    def cli(self, *args, **kwargs):
        return run(
            [f"{self.venv}/bin/flexmeasures", *args],
            cwd=self.home,
            env=self.env,
            **kwargs,
        )

    def start(self, name, *cmd):
        log = open(self.home / f"{name}.log", "w")
        self.processes.append(
            subprocess.Popen(
                cmd, cwd=self.home, env=self.env, stdout=log, stderr=subprocess.STDOUT
            )
        )

    def logs(self):
        return "\n".join(
            f"--- {f.name}\n{f.read_text()[-3000:]}" for f in self.home.glob("*.log")
        )

    def request(self, method, path, token=None, body=None):
        """Return the status code and the parsed JSON of the response."""
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        if token:
            request.add_header("Authorization", token)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read() or "null")
        except urllib.error.HTTPError as error:
            text = error.read().decode()
            try:
                return error.code, json.loads(text)
            except ValueError:
                return error.code, text

    def wait_for(self, what, check, timeout=60):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                done, last = check()
            except OSError as error:
                done, last = False, error
            if done:
                return last
            time.sleep(0.3)
        raise AssertionError(
            f"{what}: not within {timeout} s. Last: {last}\n{self.logs()}"
        )

    def token(self, credentials):
        email, password = credentials
        status, body = self.request(
            "POST", "/api/requestAuthToken", body={"email": email, "password": password}
        )
        assert status == 200, body
        return body["auth_token"]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    s = Stack(tmp_path_factory.mktemp("fm-host"))
    s.install()
    s.empty_redis()
    s.sql(s.admin_uri, f"CREATE DATABASE {s.db_name}")
    try:
        s.sql(
            s.env["SQLALCHEMY_DATABASE_URI"],
            (REPO / "ci/load-psql-extensions.sql").read_text(),
        )
        s.cli("db", "upgrade")
        toy = s.cli("add", "toy-account", "--kind", "battery", "--shell-vars")
        s.ids = {
            key: int(value)
            for key, value in (
                line.split("=")
                for line in toy.splitlines()
                if line.startswith("FM_TOY_")
            )
        }
        gunicorn = f"--bind 127.0.0.1:{s.port} --workers 2 --threads 4 --preload --config gunicorn.conf.py"
        s.start(
            "server", f"{s.venv}/bin/gunicorn", *gunicorn.split(), "wsgi:application"
        )
        s.start(
            "worker",
            f"{s.venv}/bin/flexmeasures",
            *"jobs run-worker --name e2e --queue scheduling|ingestion".split(),
        )
        s.wait_for(
            "the server answers",
            lambda: (lambda r: (r[0] == 200, r))(s.request("GET", "/api/ops/ping")),
        )
        yield s
    finally:
        for process in s.processes:
            process.terminate()
        for process in s.processes:
            try:
                process.wait(20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        s.sql(s.admin_uri, f"DROP DATABASE IF EXISTS {s.db_name} WITH (FORCE)")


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
