"""One long-lived analyzer process per language, spoken to in newline-delimited JSON.

Starting a parser toolchain costs far more than parsing, so each language keeps a
single process for the life of the Python process. The protocol is deliberately
minimal — one JSON request per line, one JSON response line back, and `null` for a
request the analyzer cannot answer — so a language only has to speak JSON on stdio
to join, and a failure degrades to "no findings for that language" rather than
hanging the scan.
"""

from __future__ import annotations

import atexit
import json
import subprocess
from collections.abc import Callable

from .models import CallSite, FunctionChange, ImportSite


class Sidecar:
    """A restartable analyzer subprocess. `command` is resolved lazily, on first use."""

    def __init__(self, command: Callable[[], list[str] | None]) -> None:
        self._command = command
        self._process: subprocess.Popen[str] | None = None
        atexit.register(self.shutdown)

    @property
    def process(self) -> subprocess.Popen[str] | None:
        """The running process, started on first use and reused afterwards."""
        if self._process is not None and self._process.poll() is not None:
            self.shutdown()
        if self._process is None:
            command = self._command()
            if command is None:
                return None
            try:
                self._process = subprocess.Popen(
                    command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    # Analyzers emit UTF-8 JSON whatever the console locale happens to be.
                    encoding="utf-8",
                    bufsize=1,
                )
            except OSError:
                self._process = None
        return self._process

    def request(self, payload: dict[str, object]) -> object | None:
        """Send one request and read its response, or None when the analyzer is unavailable."""
        for _ in range(2):  # a sidecar that died between scans is replaced once, then given up on
            process = self.process
            if process is None:
                return None
            try:
                process.stdin.write(json.dumps(payload) + "\n")
                process.stdin.flush()
                line = process.stdout.readline()
            except OSError:
                line = ""
            if line:
                return json.loads(line)
            self.shutdown()
        return None

    def shutdown(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.stdin.close()
            self._process.stdout.close()
            self._process.wait()
            self._process = None


Findings = tuple[set[str], list[FunctionChange], list[CallSite], list[ImportSite]]


def decode(response: object) -> Findings:
    """Turn an analyzer's reply into detector models, or nothing when it had none.

    Every language speaks this one shape, so a new analyzer needs no decoding of
    its own: emit these four lists and the detector treats it like any other.
    """
    symbols: set[str] = set()
    signatures: list[FunctionChange] = []
    calls: list[CallSite] = []
    imports: list[ImportSite] = []
    for change in response or ():
        symbols.update(change["symbols"])
        signatures.extend(FunctionChange(
            item["module"],
            item["qualname"],
            item["kind"],
            item["beforeSignature"],
            item["afterSignature"],
            item["backwardCompatible"],
        ) for item in change["signatures"])
        calls.extend(CallSite(item["module"], item["callee"], item["line"], item["target"]) for item in change["newCalls"])
        imports.extend(ImportSite(item["module"], item["symbol"], item["line"], item["target"]) for item in change["newImports"])
    return symbols, signatures, calls, imports
