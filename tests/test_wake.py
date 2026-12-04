"""The link that wakes the production server (deploy/wake.py) and the rule that lets it sleep (deploy/boot.sh with
deploy/in_use.txt): bots must neither start it nor keep it up (#132)."""
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).parents[1] / "deploy"
CHROME = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
GOOGLE = ("Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
          " Chrome/131.0 Safari/537.36")


class EC2:
    """A stopped instance; what was started."""

    def __init__(self):
        self.started = []

    def describe_instances(self, Filters):
        return {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "stopped"}}]}]}

    def start_instances(self, InstanceIds):
        self.started += InstanceIds


@pytest.fixture
def wake(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("HOST", "1-2-3-4.sslip.io")
    monkeypatch.setenv("FRONT", "https://swotsup.example/")
    spec = importlib.util.spec_from_file_location("wake", DEPLOY / "wake.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ec2 = EC2()
    return module


def visit(wake, path, agent, query=None):  # through CloudFront, the instance stopped
    return wake.handler({"rawPath": path, "queryStringParameters": query,
                         "headers": {"x-swot-front": "1", "user-agent": agent}}, None)


def test_only_a_person_on_the_waiting_page_starts_the_server(wake):
    page = visit(wake, "/", CHROME)  # the visit itself: the waiting page, nothing started
    assert page["statusCode"] == 200 and "wake=1" in page["body"]
    for path, agent, query in [("/api/info", CHROME, None),  # the waiting page's polls before it asks
                               ("/api/info", GOOGLE, {"wake": "1"}),  # crawlers that run the page's script
                               ("/api/info", "curl/8.5.0", {"wake": "1"}),
                               ("/wp-login.php", "Mozilla/5.0 zgrab/0.x", None), ("/api/.env", CHROME, None)]:
        r = visit(wake, path, agent, query)
        assert r["statusCode"] == 503 and json.loads(r["body"])["ready"] is False, path
    assert wake.ec2.started == []
    r = visit(wake, "/api/info", CHROME, {"wake": "1"})  # the page's script, after a few seconds on screen
    assert json.loads(r["body"])["state"] == "pending" and wake.ec2.started == ["i-1"]


LOG = """INFO:     172.17.0.1:0 - "GET / HTTP/1.1" 200 OK
INFO:     172.17.0.1:0 - "GET /api/info HTTP/1.1" 200 OK
INFO:     172.17.0.1:0 - "GET /api/.env HTTP/1.1" 404 Not Found
INFO:     172.17.0.1:0 - "GET /api/tile/../../etc/passwd HTTP/1.1" 404 Not Found
INFO:     172.17.0.1:0 - "GET /api/tilesets HTTP/1.1" 404 Not Found
INFO:     172.17.0.1:0 - "GET /api/load?west=-80 HTTP/1.1" 422 Unprocessable Entity
"""
USE = ['INFO:     172.17.0.1:0 - "GET /api/tile/3/2/1.png?west=-80&variable=ssha HTTP/1.1" 200 OK',
       'INFO:     172.17.0.1:0 - "POST /api/event HTTP/1.1" 204 No Content',
       'INFO:     172.17.0.1:0 - "GET /api/value?lon=1&lat=2 HTTP/1.1" 200 OK',
       'INFO:     172.17.0.1:0 - "POST /api/alive HTTP/1.1" 204 No Content']  # someone reading a chart (#141)


def in_use(log):
    """Whether the idle rule sees someone in this access log: boot.sh's own command on it."""
    rule = re.search(r"grep -q -E -f /opt/app/in_use.txt", (DEPLOY / "boot.sh").read_text())
    assert rule, "boot.sh no longer reads in_use.txt"
    return subprocess.run(["grep", "-q", "-E", "-f", DEPLOY / "in_use.txt"], input=log, text=True).returncode == 0


def test_the_server_sleeps_unless_someone_uses_the_map():
    assert not in_use(LOG)  # the page alone, /api/info (pollers), scans and errors
    for line in USE:
        assert in_use(LOG + line + "\n"), line


def idle_rule(tmp_path, started_minutes_ago, log):
    """boot.sh's idle loop, as systemd runs it, for one turn with fake docker, sleep and shutdown: whether it stopped
    the machine. The machine itself has been up for hours (the container's age is what counts)."""
    text = (DEPLOY / "boot.sh").read_text()
    block = re.search(r'systemd-run --unit swot-idle bash -c "(.*?\ndone)"', text, re.S).group(1)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (tmp_path / "log").write_text(log)
    fakes = {"docker": f'[ "$1" = inspect ] && date -u -d "-{started_minutes_ago} min" +%Y-%m-%dT%H:%M:%S.123456789Z'
                       f' || cat {tmp_path}/log',
             "sleep": f'[ -e {tmp_path}/slept ] && exit 1; touch {tmp_path}/slept',  # one turn
             "shutdown": f"touch {tmp_path}/down"}
    for name, body in fakes.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    loop = subprocess.run(["bash", "-c", 'IDLE=5 sync=:; eval "body=\\"$BLOCK\\""; echo "$body"'],
                          env={"BLOCK": block, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=True).stdout
    loop = loop.replace("/opt/app/in_use.txt", str(DEPLOY / "in_use.txt"))
    subprocess.run(["bash", "-c", loop], env={"PATH": f"{bin_}:/usr/bin:/bin"}, timeout=30)
    return (tmp_path / "down").exists()


@pytest.mark.parametrize("minutes, log, stops", [(3, LOG, False),  # a new container (the boot's) is given its time
                                                  (8, LOG, True), (8, LOG + USE[0] + "\n", False)])
def test_the_idle_rule_counts_from_the_container_start(tmp_path, minutes, log, stops):
    assert idle_rule(tmp_path, minutes, log) is stops
