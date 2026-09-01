"""Plain-language explanations of findings, from a model on this machine or from Radar.

A finding already carries evidence and a plan. What it does not carry is the sentence a
tired human wants at 2 a.m. on a phone screen: *what actually breaks, and what do I do*.
An open-weights model running locally writes that well, and nothing here needs a
hosted one.

Two rules shape this module:

- **The model is optional.** Every path degrades to a written-out explanation derived
  from the finding itself. A machine with no model installed loses phrasing, not
  information, so `--explain` never fails a scan.
- **The endpoint must be loopback.** Radar's premise is that it never sends a
  repository anywhere. Findings name branches, files and symbols, so an endpoint that
  is not on this machine is rejected rather than quietly dialled.

The wire format is Ollama's `/api/generate`, which llama.cpp's server and several
others also speak, so any GGUF-quantized open model - Qwen, Phi, Llama, Mistral - can
answer without Radar knowing which.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from ipaddress import ip_address
from urllib.parse import urlparse

DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5-coder:1.5b"
DEFAULT_TIMEOUT = 30.0

_SYSTEM = (
    "You explain Git merge risks to a developer reading a phone screen. "
    "Answer in at most three short sentences of plain English. "
    "Say what breaks and what to do about it. "
    "No markdown, no lists, no preamble, no restating the question."
)


class NotLocal(ValueError):
    """Raised when an endpoint would send repository detail off this machine."""


class Explainer:
    """Explanations for findings, cached by finding id.

    A dashboard re-scans every couple of seconds and mostly finds the same collisions,
    so the same explanation would otherwise be generated over and over. The cache is
    keyed by the finding's id, which is derived from its content: a finding that
    changes gets a new id and a fresh explanation.

    One failed model call disables the model for the rest of the run. A model that is
    not installed fails identically on every finding, and waiting for each timeout in
    turn would make the dashboard useless exactly when it has nothing to gain.
    """

    def __init__(
        self,
        endpoint: str | None = None,
        model: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        use_model: bool = True,
    ) -> None:
        self.endpoint = (endpoint or os.environ.get("RADAR_MODEL_ENDPOINT") or DEFAULT_ENDPOINT).rstrip("/")
        self.model = model or os.environ.get("RADAR_MODEL") or DEFAULT_MODEL
        self.timeout = timeout
        self._use_model = use_model
        if use_model:
            require_local(self.endpoint)
        self._cache: dict[str, dict[str, str]] = {}

    @property
    def uses_model(self) -> bool:
        return self._use_model

    def available(self) -> bool:
        """Whether a model server answers at the endpoint, asked once and quickly."""
        if not self._use_model:
            return False
        try:
            with urllib.request.urlopen(f"{self.endpoint}/api/tags", timeout=min(self.timeout, 2.0)) as response:
                return response.status == 200
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def annotate(self, payload: dict[str, object]) -> dict[str, object]:
        """Attach an explanation to every finding in a dashboard payload, in place."""
        findings = payload.get("findings")
        if isinstance(findings, list):
            for finding in findings:
                finding["explanation"] = self.explain(finding)
        return payload

    def explain(self, finding: dict[str, object]) -> dict[str, str]:
        identifier = str(finding.get("id", ""))
        if identifier in self._cache:
            return self._cache[identifier]
        answer = self._from_model(finding) if self._use_model else None
        explanation = {"text": answer, "source": self.model} if answer else {"text": heuristic(finding), "source": "radar"}
        if identifier:
            self._cache[identifier] = explanation
        return explanation

    def _from_model(self, finding: dict[str, object]) -> str | None:
        """One completion, or None for any reason at all.

        Every failure mode here - no server, no such model, a timeout, a reply that is
        not the JSON documented - means the same thing to the caller: use the written
        explanation instead. There is nothing a traceback would add.
        """
        request = urllib.request.Request(
            f"{self.endpoint}/api/generate",
            data=json.dumps({
                "model": self.model,
                "system": _SYSTEM,
                "prompt": prompt(finding),
                "stream": False,
                "options": {"temperature": 0},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                answer = json.loads(response.read().decode("utf-8")).get("response")
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
            self._use_model = False
            return None
        return " ".join(answer.split()) if isinstance(answer, str) and answer.strip() else None


def require_local(endpoint: str) -> str:
    """Accept only a loopback endpoint, so no finding can leave this machine."""
    host = urlparse(endpoint).hostname
    if host is None:
        raise NotLocal(f"{endpoint!r} is not a usable http URL")
    if host == "localhost":
        return endpoint
    try:
        if ip_address(host).is_loopback:
            return endpoint
    except ValueError:
        pass
    raise NotLocal(f"{endpoint!r} is not on this machine; Collision Radar only talks to a local model")


def prompt(finding: dict[str, object]) -> str:
    """The finding, as the facts a model should explain and nothing more.

    Deliberately not a template with the answer already in it: the message, evidence
    and plan are what Radar proved, and the model's whole job is to say them plainly.
    """
    evidence = "\n".join(f"- {item}" for item in finding.get("evidence", []) or ["none recorded"])
    plan = "\n".join(f"- {item}" for item in finding.get("plan", []) or ["none recorded"])
    return (
        f"Severity: {finding.get('severity')}\n"
        f"Kind: {finding.get('kind')}\n"
        f"Branches: {finding.get('left')} and {finding.get('right')}\n"
        f"Detector's finding: {finding.get('message')}\n"
        f"Evidence:\n{evidence}\n"
        f"Suggested plan:\n{plan}\n\n"
        "Explain this to the developer."
    )


def heuristic(finding: dict[str, object]) -> str:
    """The fallback explanation, written from the finding with no model involved.

    This is not a degraded mode to apologize for. It is what the dashboard shows on
    every machine that has not installed a model, so it has to be a real answer.
    """
    left, right = finding.get("left"), finding.get("right")
    plan = finding.get("plan") or []
    first = plan[0] if plan else "Coordinate the two changes before merging."
    kind = finding.get("kind")
    if kind == "textual_conflict":
        opening = (
            f"{left} and {right} edit the same lines, counting work neither has committed yet, "
            "so Git will stop the merge and ask a human to resolve it."
        )
    elif kind == "symbol_overlap":
        opening = (
            f"{left} and {right} both changed the same symbols. Git can merge that silently when the "
            "edits sit on different lines, which is exactly when two half-changes get joined."
        )
    elif kind == "signature_caller_risk":
        opening = (
            f"{left} changed how a function is called while {right} added code that calls it the old way. "
            "Both branches are self-consistent, so the merge is clean and the failure only appears at runtime."
        )
    elif kind == "broken_import":
        opening = (
            f"{left} removed or moved something that {right} newly imports. After the merge the import names "
            "nothing that exists, so the module fails to load however you order the merges."
        )
    else:
        opening = str(finding.get("message", "Collision Radar reported a risk between these worktrees."))
    return f"{opening} {first}"
