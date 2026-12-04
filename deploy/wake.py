"""The explorer's link: an AWS Lambda function URL in front of the EC2 instance, which stops itself when idle
(deploy/boot.sh). A visit goes straight to the explorer when it answers; otherwise it starts the instance and
shows a page that waits for it (polling ?status) and then opens it. slurm/ec2.sh creates it, with HOST set.

With a domain (`slurm/ec2.sh domain`: CloudFront in front of the instance, failing over to this function when the
instance does not answer), FRONT is the domain's address: the function URL sends visits there, and what comes
through CloudFront (its header X-Swot-Front) gets the waiting page, which polls /api/info at the same address and
reloads when the instance answers, so the address people see never changes.

Only people start the instance (#132): a visit gets the waiting page and nothing else, and its script asks for the
start (?wake=1) once it has been on screen for a few seconds, from a browser that does not say it is a bot. Crawlers,
link previews, uptime checks and scanners (which do not run scripts, or leave at once) get the page or a 503 and the
instance stays stopped. Every call is printed (path, whether it started the instance, the browser's name; never the
address) to the function's CloudWatch log, to see how often that happens."""
import json
import os
import re
import urllib.request

import boto3

ec2 = boto3.client("ec2")
HOST = os.environ["HOST"]  # <elastic ip>.sslip.io
NAME = os.environ.get("INSTANCE", "swot-explorer")
FRONT = os.environ.get("FRONT")  # https://<domain>/, once CloudFront is there

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>SWOT's Up</title>
<style>
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #0b1220; color: #dbe4f0;
         font: 16px/1.5 system-ui, sans-serif; }
  main { max-width: 30rem; padding: 2rem 1.5rem; text-align: center; }
  h1 { font-size: 1.25rem; margin: 0 0 .75rem; } p { margin: .5rem 0; color: #9fb0c6; }
  .spinner { width: 2.25rem; height: 2.25rem; margin: 0 auto 1.25rem; border-radius: 50%;
             border: 3px solid #23324a; border-top-color: #f28c28; animation: spin 1s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  #state { font-size: .85rem; color: #6f819b; }
</style></head><body><main>
  <div class="spinner"></div>
  <h1>SWOT's Up is waking up</h1>
  <p>The server sleeps when nobody is using it, to save costs. Starting it takes about a minute;
     this page opens the explorer by itself when it is ready.</p>
  <p id="state">Starting the server&hellip;</p>
</main><script>
  const t0 = Date.now(), front = FRONT_PAGE;
  async function poll() {
    // asks for the start only while on screen and not driven by a script (a tab opened in the background waits)
    const wake = document.visibilityState === "visible" && !navigator.webdriver ? "wake=1" : "";
    try {
      let s;
      if (front) {  // the same address: the instance answers it once up, this function (503) until then
        const r = await fetch("/api/info?" + wake, { cache: "no-store" });
        if (r.ok) return location.reload();
        s = await r.json();
      } else {
        s = await (await fetch("?status=1&" + wake, { cache: "no-store" })).json();
        if (s.ready) return location.replace(s.url + location.hash);  // a shared link's view comes along
      }
      const sec = Math.round((Date.now() - t0) / 1000);
      document.getElementById("state").textContent =
        (s.state === "running" ? "Server on, loading the data" : "Starting the server") + ` (${sec} s)`;
    } catch (e) {}
    setTimeout(poll, 4000);
  }
  setTimeout(poll, 3000);
</script></body></html>"""


def ready():
    try:
        with urllib.request.urlopen(f"https://{HOST}/api/info", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


# what says it is not a person (Googlebot and other crawlers run scripts), or a program rather than a browser
BOTS = re.compile(r"bot|crawl|spider|slurp|preview|headless|lighthouse|monitor|uptime|pingdom|check|scan|"
                  r"curl|wget|python|java|go-http|okhttp|axios|node", re.I)


def person(event):
    """Whether the waiting page's script asks for the start (?wake=1), from a browser that does not say it is a bot."""
    agent = (event.get("headers") or {}).get("user-agent", "")
    return "wake" in (event.get("queryStringParameters") or {}) and agent.startswith("Mozilla/") and not BOTS.search(agent)


def wake(event):
    """The instance's state, starting it first if it is stopped and a person asks (one stopping is started by a later
    poll). Every call goes to the log: path, whether it asked, whether it started the instance, the browser's name."""
    found = ec2.describe_instances(Filters=[
        {"Name": "tag:Name", "Values": [NAME]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])
    instance = found["Reservations"][0]["Instances"][0]
    state, started = instance["State"]["Name"], False
    if state == "stopped" and person(event):
        ec2.start_instances(InstanceIds=[instance["InstanceId"]])
        state, started = "pending", True
    print(json.dumps(dict(path=event.get("rawPath", "/"), asked="wake" in (event.get("queryStringParameters") or {}),
                          started=started, agent=(event.get("headers") or {}).get("user-agent", "")[:200])))
    return state


def handler(event, context):
    if FRONT and "x-swot-front" in (event.get("headers") or {}):  # through CloudFront: the instance did not answer
        path = event.get("rawPath", "/")
        state = wake(event)
        if path != "/":  # the API (the waiting page's polls among them), and anything else bots ask for
            return {"statusCode": 503, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
                    "body": json.dumps(dict(ready=False, state=state))}
        return {"statusCode": 200, "headers": {"Content-Type": "text/html", "Cache-Control": "no-store"},
                "body": PAGE.replace("FRONT_PAGE", "true")}
    if FRONT:  # the function's own URL (links shared before the domain): to the domain, with what follows the #
        return {"statusCode": 302, "headers": {"Location": FRONT, "Cache-Control": "no-store"}}
    url = f"https://{HOST}/"
    up = ready()
    if "status" in (event.get("queryStringParameters") or {}):
        body = dict(ready=up, url=url, state="running" if up else wake(event))
        return {"statusCode": 200, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
                "body": json.dumps(body)}
    if up:
        return {"statusCode": 302, "headers": {"Location": url, "Cache-Control": "no-store"}}
    return {"statusCode": 200, "headers": {"Content-Type": "text/html", "Cache-Control": "no-store"},
            "body": PAGE.replace("FRONT_PAGE", "false")}
