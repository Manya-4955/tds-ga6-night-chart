"""TDS GA6 "The chart without a CSV" agent.

Polls the GA6 chart status every minute (POLL_SECONDS). When a chart opens it:
  1. opens the chart in headless Chromium (Playwright),
  2. probes the page (chart libraries, SVG/canvas, scripts, network data) and lets an LLM
     (AI Pipe, OpenAI-compatible) explore it with browser tools until it has every date's value,
  3. writes report.json + README.md + extract.txt, commits and pushes them to this public repo,
  4. submits the commit permalink and retries with the grader's feedback while the window is open.

Secrets come from environment variables only and are never written to files or logs:
  EXAM_EMAIL, EXAM_QUIZSIGN  - your GA6 sign-in (from the exam page's localStorage "user")
  AIPIPE_TOKEN               - AI Pipe token
Usage:
  python night_chart.py --watch 60     # poll for 60 minutes (run_local.ps1 repeats this)
  python night_chart.py --mock FILE    # solve a local test chart; no publishing, no submission
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = "https://exam.sanand.workers.dev"
QID = "q-night-chart-server"
EMAIL = os.environ.get("EXAM_EMAIL", "")
QUIZSIGN = os.environ.get("EXAM_QUIZSIGN", "")
MODEL = os.environ.get("LLM_MODEL", "gpt-5.4-mini")
LLM_URL = os.environ.get("LLM_BASE_URL", "https://aipipe.org/openai/v1")
MAX_STEPS = 25
MAX_SUBMITS = 4
POLL = int(os.environ.get("POLL_SECONDS", "60"))  # how often to check the exam status


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def scrub(text: str) -> str:
    """Remove the email, token and any sign-in URL before text reaches the LLM or the logs."""
    for s in (EMAIL, QUIZSIGN, urllib.parse.quote(EMAIL), urllib.parse.quote(QUIZSIGN)):
        if s:
            text = text.replace(s, "[redacted]")
    return re.sub(r"quizSign=[^&\s\"']+", "quizSign=[redacted]", text)


def auth_query() -> str:
    return urllib.parse.urlencode({"email": EMAIL, "quizSign": QUIZSIGN, "questionId": QID})


def http(path: str, body: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Cache-Control": "no-store",
                                          "User-Agent": "tds-ga6-agent"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:  # noqa: BLE001
            return e.code, {}


def status() -> dict:
    code, js = http("/night-chart-status?" + auth_query())
    if code != 200:
        raise RuntimeError(f"status HTTP {code} (sign-in token may have expired)")
    return js


# ------------------------------------------------------------------ browser + probe
PROBE_JS = r"""
() => {
  const out = {title: document.title, url_path: location.pathname};
  out.text = document.body ? document.body.innerText.slice(0, 4000) : "";
  const g = {};
  for (const k of ["Chart","echarts","Plotly","Highcharts","d3","vega","vegaEmbed","ApexCharts","google","Recharts","uPlot","Bokeh"]) if (window[k]) g[k] = true;
  out.globals = g;
  out.counts = {svg: document.querySelectorAll("svg").length, canvas: document.querySelectorAll("canvas").length,
    circle: document.querySelectorAll("circle").length, rect: document.querySelectorAll("rect").length,
    path: document.querySelectorAll("path").length, iframe: document.querySelectorAll("iframe").length,
    dataAttr: document.querySelectorAll("[data-value],[data-date],[data-revenue],[data-v]").length};
  out.scripts = [...document.scripts].map(s => s.src ? {src: s.src} : {inline: s.textContent.length, head: s.textContent.slice(0, 2500)});
  out.customGlobals = Object.keys(window).filter(k => !(k in Object.getPrototypeOf(window)) && !/^(on|webkit|__)/.test(k)).slice(0, 80);
  return out;
}
"""

SYSTEM = """You extract exact data from an interactive revenue chart in a live browser page.
Goal: the revenue for EVERY date code on the chart (codes like D01, D02, ...), as whole-dollar integers,
plus the assignment ID shown on the chart.
Tools: js(code) runs JavaScript in the page (an async function body; `return` a JSON-serialisable value);
hover(x, y) moves the mouse to page coordinates and returns visible text afterwards (for tooltips);
done(assignment, values, method) ends the task.
Method: first look for the underlying data (chart library objects such as Chart.instances, echarts.getInstanceByDom,
Plotly gd.data, Highcharts.charts, d3 __data__ on SVG elements, data-* attributes, JSON in scripts or network
responses). Prefer exact data over reading pixels. If data is only shown in tooltips, hover each point.
Values may be obfuscated/encoded in scripts: decode them. Check that the number of values matches the number of
date codes and that none are missing. Never invent or estimate a value: every value must come from tool output.
Keep tool outputs small (return only what you need)."""

TOOLS = [
    {"type": "function", "function": {"name": "js", "description": "Run JavaScript in the page (async function body). Return a JSON-serialisable value.",
     "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}},
    {"type": "function", "function": {"name": "hover", "description": "Move the mouse to page coordinates (x, y) and return the visible text afterwards.",
     "parameters": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}}, "required": ["x", "y"]}}},
    {"type": "function", "function": {"name": "done", "description": "Finish with the assignment ID and all values.",
     "parameters": {"type": "object", "properties": {
         "assignment": {"type": "string"},
         "values": {"type": "object", "description": "date code -> whole-dollar integer, e.g. {\"D01\": 12345}"},
         "method": {"type": "string", "description": "Short reproducible description of how the values were extracted, including the key JavaScript."}},
         "required": ["assignment", "values", "method"]}}},
]


async def solve(page, network: list, feedback: str = "", history: list | None = None):
    """LLM tool loop over the open page. Returns (assignment, values, method, messages)."""
    from openai import AsyncOpenAI
    llm = AsyncOpenAI(api_key=os.environ["AIPIPE_TOKEN"], base_url=LLM_URL)
    if history:
        messages = history + [{"role": "user", "content": f"The grader says: {feedback}. Find and fix the wrong or missing values, then call done again."}]
    else:
        probe = await page.evaluate(PROBE_JS)
        probe["network"] = network[:15]
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": "Page probe:\n" + scrub(json.dumps(probe))[:14000]}]
    nudges = 0
    for step in range(MAX_STEPS):
        resp = await llm.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS)
        msg = resp.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))
        if not msg.tool_calls:
            nudges += 1
            if nudges > 2:
                break
            messages.append({"role": "user", "content": "Continue with a tool call (js, hover or done)."})
            continue
        for call in msg.tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            name = call.function.name
            if name == "js":
                try:
                    res = await page.evaluate("async () => {" + args.get("code", "") + "\n}")
                    out = json.dumps(res, default=str)
                except Exception as e:  # noqa: BLE001
                    out = f"JS error: {e}"
                log(f"step {step}: js -> {len(out)} chars")
            elif name == "hover":
                try:
                    await page.mouse.move(float(args.get("x", 0)), float(args.get("y", 0)))
                    await page.wait_for_timeout(300)
                    out = (await page.evaluate("() => document.body.innerText"))[-3000:]
                except Exception as e:  # noqa: BLE001
                    out = f"hover error: {e}"
                log(f"step {step}: hover")
            elif name == "done":
                vals = args.get("values") or {}
                problems = [k for k, v in vals.items() if not isinstance(v, (int, float)) or v != int(v)]
                if not vals or problems:
                    out = f"Rejected: values must be whole numbers for every date code (bad: {problems[:10]})."
                else:
                    log(f"step {step}: done with {len(vals)} values")
                    return args.get("assignment", ""), {k: int(v) for k, v in vals.items()}, args.get("method", ""), messages
            else:
                out = f"Unknown tool {name}"
            messages.append({"role": "tool", "tool_call_id": call.id, "content": scrub(out)[:8000]})
    raise RuntimeError("LLM did not finish")


# ------------------------------------------------------------------ publish + submit
def publish(assignment: str, values: dict, method: str) -> str:
    """Write report.json, README.md, extract.txt; commit and push; return the commit permalink."""
    (HERE / "report.json").write_text(json.dumps({"assignment": assignment, "values": values}, indent=2) + "\n", encoding="utf-8")
    (HERE / "README.md").write_text(
        "# TDS GA6: the chart without a CSV\n\n"
        f"Revenue for assignment `{assignment}` ({len(values)} dates), extracted automatically by an AI agent "
        "running on the student's laptop while the chart window was open.\n\n"
        "- `report.json`: assignment ID and exact whole-dollar revenue per date code.\n"
        "- `extract.txt`: how the values were extracted (agent instructions, the extraction method it used, "
        "and the full agent script).\n", encoding="utf-8")
    script = (HERE / "night_chart.py").read_text(encoding="utf-8")
    (HERE / "extract.txt").write_text(scrub(
        "Reproducible agent instructions\n===============================\n"
        "1. Open the chart page in headless Chromium (Playwright) and probe it (chart libraries, SVG/canvas, scripts, network data).\n"
        "2. An LLM explores the page with two browser tools, js(code) and hover(x, y), using the instructions below,\n"
        "   and reports the assignment ID and an exact whole-dollar value for every date code.\n"
        "3. The values are written to report.json, committed, and the commit permalink is submitted.\n\n"
        "LLM instructions:\n" + SYSTEM + "\n\n"
        "Method used for this report (as reported by the agent):\n" + method + "\n\n"
        "Full agent script (night_chart.py):\n" + "-" * 40 + "\n" + script), encoding="utf-8")
    git = lambda *a: subprocess.run(["git", *a], cwd=HERE, check=True, capture_output=True, text=True).stdout.strip()
    git("add", "report.json", "README.md", "extract.txt")
    if git("status", "--porcelain", "report.json", "README.md", "extract.txt"):
        git("commit", "-m", f"GA6 chart report {assignment}")
        for attempt in range(3):
            try:
                git("push")
                break
            except subprocess.CalledProcessError:
                git("pull", "--rebase")
    sha = git("rev-parse", "HEAD")
    if git("rev-list", "--count", "@{u}..HEAD") != "0":
        raise RuntimeError("push failed: commit is not on GitHub, so the link would not work")
    repo = os.environ.get("GITHUB_REPOSITORY") or re.sub(r".*github\.com[:/](.+?)(\.git)?$", r"\1", git("remote", "get-url", "origin"))
    return f"https://github.com/{repo}/blob/{sha}/report.json"


def submit(url: str) -> dict:
    code, js = http("/night-chart-submit", {"email": EMAIL, "quizSign": QUIZSIGN, "url": url})
    if code != 200:
        return {"error": js.get("error", f"HTTP {code}")}
    return js


async def run_window(mock: Path | None = None, deadline: float | None = None):
    from playwright.async_api import async_playwright
    network = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1400, "height": 900})

        async def on_response(r):
            ct = r.headers.get("content-type", "")
            if any(t in ct for t in ("json", "csv", "text/plain", "javascript")) and len(network) < 40:
                try:
                    body = await r.text()
                    network.append({"path": urllib.parse.urlparse(r.url).path, "type": ct, "head": scrub(body[:600])})
                except Exception:  # noqa: BLE001
                    pass
        page.on("response", on_response)
        url = mock.resolve().as_uri() if mock else f"{BASE}/questionData?{auth_query()}"
        await page.goto(url, wait_until="networkidle", timeout=60000)
        await page.wait_for_timeout(1500)
        history, feedback = None, ""
        for n in range(MAX_SUBMITS):
            if deadline and time.time() > deadline - 20:
                log("window closing - stop")
                break
            assignment, values, method, history = await solve(page, network, feedback, history)
            log(f"extracted {len(values)} values for assignment {assignment}")
            if mock:
                print(json.dumps({"assignment": assignment, "values": values}, indent=1))
                break
            link = publish(assignment, values, method)
            log("published", link)
            res = submit(link)
            log("graded:", {k: res.get(k) for k in ("correct", "total", "score", "error")})
            if res.get("score", 0) >= 1 or "error" in res and "closed" in str(res["error"]).lower():
                break
            feedback = f"{res.get('correct')}/{res.get('total')} exact values" if "correct" in res else str(res.get("error"))
        await browser.close()


def watch(minutes: float):
    end = time.time() + minutes * 60
    done_for = None
    while time.time() < end:
        try:
            st = status()
        except Exception as e:  # noqa: BLE001
            log("status check failed:", scrub(str(e)))
            time.sleep(POLL)
            continue
        if st.get("active") and float(st.get("score") or 0) < 1 and done_for != st.get("deadline"):
            log("CHART OPEN, deadline", st.get("deadline"), "best score", st.get("score"))
            dl = None
            try:
                from datetime import datetime
                dl = datetime.fromisoformat(str(st["deadline"]).replace("Z", "+00:00")).timestamp()
            except Exception:  # noqa: BLE001
                pass
            try:
                asyncio.run(run_window(deadline=dl))
            except Exception as e:  # noqa: BLE001
                log("attempt failed:", scrub(str(e))[:500])
            st2 = status()
            log("best score now", st2.get("score"))
            if float(st2.get("score") or 0) >= 1:
                done_for = st.get("deadline")
        time.sleep(POLL)
    log("watch period over")


if __name__ == "__main__":
    if "--mock" in sys.argv:
        asyncio.run(run_window(mock=Path(sys.argv[sys.argv.index("--mock") + 1])))
    elif "--status" in sys.argv:
        st = status()
        print(json.dumps({k: st.get(k) for k in ("active", "deadline", "score")}))
        for h in st.get("history") or []:
            print("closed chart:", json.dumps(h))
    else:
        mins = float(sys.argv[sys.argv.index("--watch") + 1]) if "--watch" in sys.argv else 50
        if not (EMAIL and QUIZSIGN):
            sys.exit("EXAM_EMAIL and EXAM_QUIZSIGN are not set: run setup_local.py")
        watch(mins)
