"""The dashboard: the same scan, on the phone already in your hand.

Parallel agents are watched, not driven. The terminal running them is busy, and the
person supervising is often not sitting at it - which makes a laptop a poor place for a
report whose whole value is being glanced at. So Radar serves it over the local network
and prints a QR code to pair with, and the phone becomes the watch view.

Three properties hold it to the rest of the project:

- **It never leaves the network you are on.** The server binds a LAN address and
  answers only clients on a private, loopback or link-local address. There is no
  outbound call anywhere in this file, and a request from a routable address is
  refused rather than served.
- **It is the same report.** Every number on the page comes from `report.collect`, the
  call `status` makes. The dashboard cannot drift from the CLI because there is nothing
  here to drift.
- **It is read-only, like everything else.** The page has no controls, no POST route,
  and no way to act on a repository.

One scan is shared by every viewer and reused for `interval` seconds, so a phone left
open on a desk costs the same as one poll of `watch`, whoever else is looking.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from datetime import datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path

from .explain import Explainer
from .git import GitError
from .report import collect, dashboard_payload

DEFAULT_PORT = 8765


class Dashboard:
    """One shared, time-limited view of the repository.

    Scanning is seconds of Git work; a page open on two phones must not double it, and a
    reload must not start a third. Everyone waits on the same scan and reads the same
    answer, which is also why the report they see is consistent between them.
    """

    def __init__(self, repo: Path, base: str | None = None, interval: float = 3.0, explainer: Explainer | None = None) -> None:
        self.repo = repo
        self.base = base
        self.interval = interval
        self.explainer = explainer
        self._guard = threading.Lock()
        self._payload: dict[str, object] | None = None
        self._taken_at = 0.0

    def payload(self, clock=time.monotonic) -> dict[str, object]:
        with self._guard:
            if self._payload is None or clock() - self._taken_at >= self.interval:
                self._payload = self._scan()
                self._taken_at = clock()
            return self._payload

    def _scan(self) -> dict[str, object]:
        """A Git failure becomes part of the report rather than a dead page.

        A worktree removed mid-session, or a repository that was never one, is a normal
        thing to hit while agents work. The phone should say so and keep polling.
        """
        try:
            payload = dashboard_payload(collect(self.repo, self.base), self.base)
        except GitError as error:
            return {
                "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
                "repo": str(self.repo),
                "error": str(error),
                "worktrees": [],
                "findings": [],
                "mergeOrder": {"steps": [], "constraints": [], "cycles": [], "blocked": []},
                "summary": {"worktrees": 0, "findings": 0, "bySeverity": {}, "highest": None, "dirty": []},
            }
        payload["refreshSeconds"] = self.interval
        return self.explainer.annotate(payload) if self.explainer else payload


class RadarHandler(BaseHTTPRequestHandler):
    """Three read-only routes: the page, its data, and a liveness check."""

    protocol_version = "HTTP/1.1"
    server_version = "CollisionRadar"

    def __init__(self, dashboard: Dashboard, *args, **keywords) -> None:
        self.dashboard = dashboard
        super().__init__(*args, **keywords)

    def do_GET(self) -> None:  # noqa: N802 - the name http.server dispatches on
        if not is_local_client(self.client_address[0]):
            self._send(403, "text/plain; charset=utf-8", b"Collision Radar serves the local network only.")
            return
        route = self.path.partition("?")[0].rstrip("/") or "/"
        if route == "/":
            self._send(200, "text/html; charset=utf-8", page(self.dashboard.interval).encode("utf-8"))
        elif route == "/api/report":
            body = json.dumps(self.dashboard.payload(), indent=2).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        elif route == "/healthz":
            self._send(200, "text/plain; charset=utf-8", b"ok")
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not found. The dashboard is at /.")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # A report is a snapshot of a repository that changes while you look at it.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        """Silent by default: the terminal is showing a QR code, not a request log."""


def is_local_client(address: str) -> bool:
    """Whether an address belongs to this machine or the network it is on.

    The server binds every interface so a phone can reach it, and on a laptop that is
    sometimes a public one. A repository's branch names, file paths and symbols are the
    whole content of this page, so anything routable is refused.
    """
    try:
        client = ip_address(address)
    except ValueError:
        return False
    return client.is_loopback or client.is_private or client.is_link_local


def lan_address() -> str:
    """This machine's address on the network a phone would reach it from.

    Asking the routing table which interface would carry a packet is the only reliable
    answer on a machine with several: a hostname lookup returns whichever the resolver
    prefers, often the loopback one. The socket is never written to and never
    connected in the TCP sense - a UDP `connect` only selects a route - and the address
    it names is reserved for documentation, so nothing is contacted.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1: reserved, never routed
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def build_server(dashboard: Dashboard, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """A bound, not yet serving, dashboard server. Port 0 asks the system for a free one."""
    server = ThreadingHTTPServer((host, port), partial(RadarHandler, dashboard))
    server.daemon_threads = True
    return server


def page(interval: float) -> str:
    return _PAGE.replace("__REFRESH_MS__", str(int(max(interval, 1) * 1000)))


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<title>Collision Radar</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --line: #262d38; --text: #e6edf3; --muted: #8b949e;
    --conflict: #f85149; --break: #ff9f43; --serialize: #a371f7; --warn: #d8a020; --safe: #3fb950;
  }
  @media (prefers-color-scheme: light) {
    :root { --bg: #f6f8fa; --panel: #ffffff; --line: #d8dee4; --text: #1f2328; --muted: #59636e; }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, system-ui, sans-serif;
    padding: 0 14px calc(28px + env(safe-area-inset-bottom));
    -webkit-text-size-adjust: 100%;
  }
  header {
    position: sticky; top: 0; z-index: 2; background: var(--bg);
    padding: 14px 0 10px; border-bottom: 1px solid var(--line);
  }
  h1 { font-size: 17px; margin: 0; letter-spacing: .2px; }
  h1 span { color: var(--muted); font-weight: 400; }
  .verdict { display: flex; align-items: baseline; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
  .verdict b { font-size: 26px; letter-spacing: -.4px; }
  .sub { color: var(--muted); font-size: 13px; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
  .chip {
    border: 1px solid var(--line); border-radius: 999px; padding: 3px 10px;
    font-size: 12px; color: var(--muted); white-space: nowrap;
  }
  .chip b { color: var(--text); font-weight: 600; }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .09em; color: var(--muted); margin: 22px 0 8px; }
  .card { background: var(--panel); border: 1px solid var(--line); border-left-width: 3px; border-radius: 10px; padding: 12px 13px; margin-bottom: 9px; }
  .badge { font-size: 11px; font-weight: 700; letter-spacing: .07em; }
  .pair { color: var(--muted); font-size: 12px; margin-left: 6px; }
  .msg { margin: 6px 0 0; }
  .why { margin: 9px 0 0; color: var(--text); opacity: .92; border-left: 2px solid var(--line); padding-left: 9px; }
  .why em { color: var(--muted); font-style: normal; font-size: 11px; display: block; margin-top: 4px; }
  details { margin-top: 9px; }
  summary { color: var(--muted); font-size: 12px; cursor: pointer; list-style: none; }
  summary::-webkit-details-marker { display: none; }
  summary::before { content: "+ "; }
  details[open] summary::before { content: "- "; }
  ul { margin: 7px 0 0; padding-left: 17px; }
  li { margin: 3px 0; }
  code, .mono { font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace; font-size: 12px; word-break: break-word; }
  ol.order { margin: 0; padding-left: 20px; }
  ol.order li { margin: 4px 0; }
  .dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
  footer { color: var(--muted); font-size: 12px; margin-top: 26px; text-align: center; line-height: 1.7; }
  .stale { opacity: .45; transition: opacity .2s; }
</style>
</head>
<body>
<header>
  <h1>Collision Radar <span id="repo"></span></h1>
  <div class="verdict"><b id="verdict">Scanning</b><span class="sub" id="tally"></span></div>
  <div class="chips" id="chips"></div>
</header>
<main id="main"></main>
<footer>
  <div id="stamp"></div>
  <div>offline &middot; local network only &middot; read-only</div>
</footer>
<script>
const REFRESH = __REFRESH_MS__;
const COLOR = { CONFLICT: "var(--conflict)", BREAK: "var(--break)", SERIALIZE: "var(--serialize)", WARN: "var(--warn)" };
const main = document.getElementById("main");

const text = (tag, value, className) => {
  const node = document.createElement(tag);
  node.textContent = value;
  if (className) node.className = className;
  return node;
};

function section(title) {
  main.appendChild(text("h2", title));
}

function findingCard(finding) {
  const color = COLOR[finding.severity] || "var(--muted)";
  const card = document.createElement("div");
  card.className = "card";
  card.style.borderLeftColor = color;

  const head = document.createElement("div");
  const badge = text("span", finding.severity, "badge");
  badge.style.color = color;
  head.appendChild(badge);
  head.appendChild(text("span", finding.left + " \\u2194 " + finding.right, "pair"));
  card.appendChild(head);
  card.appendChild(text("p", finding.message, "msg"));

  if (finding.explanation && finding.explanation.text) {
    const why = text("div", finding.explanation.text, "why");
    why.appendChild(text("em", "explained by " + finding.explanation.source));
    card.appendChild(why);
  }

  const details = document.createElement("details");
  details.appendChild(text("summary", "evidence and plan"));
  const evidence = document.createElement("ul");
  finding.evidence.forEach((item) => evidence.appendChild(text("li", item, "mono")));
  details.appendChild(evidence);
  const plan = document.createElement("ul");
  finding.plan.forEach((item) => plan.appendChild(text("li", item)));
  details.appendChild(plan);
  card.appendChild(details);
  return card;
}

function render(report) {
  document.getElementById("repo").textContent = (report.repo || "").split(/[\\\\/]/).pop();
  const summary = report.summary || {};
  const verdict = document.getElementById("verdict");
  const tally = document.getElementById("tally");

  if (report.error) {
    verdict.textContent = "Git error";
    verdict.style.color = "var(--conflict)";
    tally.textContent = report.error;
  } else if (!summary.findings) {
    verdict.textContent = "Safe to merge";
    verdict.style.color = "var(--safe)";
    tally.textContent = summary.worktrees + " worktree(s), no collision signal";
  } else {
    verdict.textContent = summary.highest;
    verdict.style.color = COLOR[summary.highest] || "var(--text)";
    tally.textContent = summary.findings + " finding(s) across " + summary.worktrees + " worktree(s)";
  }

  const chips = document.getElementById("chips");
  chips.textContent = "";
  ["CONFLICT", "BREAK", "SERIALIZE", "WARN"].forEach((severity) => {
    const count = (summary.bySeverity || {})[severity] || 0;
    if (!count) return;
    const chip = document.createElement("span");
    chip.className = "chip";
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.background = COLOR[severity];
    chip.appendChild(dot);
    chip.appendChild(text("b", String(count)));
    chip.appendChild(document.createTextNode(" " + severity.toLowerCase()));
    chips.appendChild(chip);
  });
  (summary.dirty || []).forEach((label) => {
    const chip = text("span", "", "chip");
    chip.appendChild(text("b", label));
    chip.appendChild(document.createTextNode(" uncommitted"));
    chips.appendChild(chip);
  });

  main.textContent = "";

  const order = report.mergeOrder || {};
  if ((order.steps || []).length || (order.cycles || []).length) {
    section("Merge order");
    const card = document.createElement("div");
    card.className = "card";
    const list = document.createElement("ol");
    list.className = "order";
    (order.steps || []).forEach((step) => {
      list.appendChild(text("li", step.label + (step.after.length ? "  (after " + step.after.join(", ") + ")" : "")));
    });
    card.appendChild(list);
    (order.cycles || []).forEach((cycle) => {
      const line = text("p", "Unorderable cycle: " + cycle.concat(cycle[0]).join(" \\u2192 "), "msg");
      line.style.color = "var(--conflict)";
      card.appendChild(line);
    });
    if ((order.blocked || []).length) {
      card.appendChild(text("p", "Blocked by that cycle: " + order.blocked.join(", "), "sub"));
    }
    main.appendChild(card);
  }

  if ((report.findings || []).length) {
    section("Findings");
    report.findings.forEach((finding) => main.appendChild(findingCard(finding)));
  }

  section("Worktrees");
  (report.worktrees || []).forEach((worktree) => {
    const card = document.createElement("div");
    card.className = "card";
    const head = document.createElement("div");
    head.appendChild(text("b", worktree.label));
    if (worktree.head) head.appendChild(text("span", worktree.head, "pair"));
    if (worktree.dirty) {
      const flag = text("span", "uncommitted", "pair");
      flag.style.color = "var(--warn)";
      head.appendChild(flag);
    }
    card.appendChild(head);
    card.appendChild(text("p", worktree.changedFiles.length + " changed file(s)"
      + (worktree.changedSymbols.length ? ", " + worktree.changedSymbols.length + " changed symbol(s)" : ""), "sub"));
    if (worktree.changedFiles.length) {
      const details = document.createElement("details");
      details.appendChild(text("summary", "files"));
      const files = document.createElement("ul");
      worktree.changedFiles.forEach((file) => files.appendChild(text("li", file, "mono")));
      details.appendChild(files);
      card.appendChild(details);
    }
    main.appendChild(card);
  });

  document.getElementById("stamp").textContent = "scanned " + (report.generatedAt || "").replace("T", " ");
}

async function poll() {
  try {
    const response = await fetch("/api/report", { cache: "no-store" });
    render(await response.json());
    document.body.classList.remove("stale");
  } catch (error) {
    document.body.classList.add("stale");
  }
}

poll();
setInterval(poll, REFRESH);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
</script>
</body>
</html>
"""
