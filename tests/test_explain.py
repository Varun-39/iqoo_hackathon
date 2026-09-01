"""Explanations must be optional, local, and never worse than nothing.

The model half is exercised against a stub server that speaks Ollama's `/api/generate`
on loopback, so the suite needs no model installed and makes no request off the
machine. The fallback half is exercised by pointing the explainer at a port nothing is
listening on, which is what a machine with no model actually looks like.
"""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from collision_radar.explain import DEFAULT_ENDPOINT, Explainer, NotLocal, heuristic, prompt, require_local

SIGNATURE_FINDING = {
    "id": "signature_caller_risk:left:right:0000dead",
    "kind": "signature_caller_risk",
    "severity": "SERIALIZE",
    "left": "agent-auth",
    "right": "agent-admin",
    "message": "agent-auth changed verify_token's signature while agent-admin introduced 1 call site(s).",
    "plan": ["Keep the old call shape compatible until callers migrate."],
    "evidence": ["agent-auth: auth.verify_token (token -> token, clock)", "agent-admin: admin.py:4 calls verify_token(...)"],
}


class EndpointTests(unittest.TestCase):
    """Findings name branches, files and symbols, so the endpoint has to be this machine."""

    def test_loopback_endpoints_are_accepted(self):
        for endpoint in ("http://127.0.0.1:11434", "http://localhost:8080", "http://[::1]:11434"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(endpoint, require_local(endpoint))

    def test_anything_off_this_machine_is_refused(self):
        for endpoint in ("http://192.168.1.20:11434", "https://api.example.com", "http://10.0.0.5"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(NotLocal):
                    require_local(endpoint)

    def test_a_remote_endpoint_fails_construction_rather_than_the_first_finding(self):
        with self.assertRaises(NotLocal):
            Explainer("http://198.51.100.7:11434")

    def test_the_default_endpoint_is_local(self):
        self.assertEqual(DEFAULT_ENDPOINT, require_local(DEFAULT_ENDPOINT))


class FallbackTests(unittest.TestCase):
    def test_no_model_running_still_explains_the_finding(self):
        explainer = Explainer(_dead_endpoint())
        explanation = explainer.explain(SIGNATURE_FINDING)
        self.assertEqual("radar", explanation["source"])
        self.assertIn("agent-auth", explanation["text"])
        self.assertIn("runtime", explanation["text"])

    def test_one_failure_stops_it_trying_again(self):
        """A model that is not installed fails identically every time; waiting twice is waste."""
        explainer = Explainer(_dead_endpoint())
        explainer.explain(SIGNATURE_FINDING)
        self.assertFalse(explainer.uses_model)

    def test_every_finding_kind_has_written_wording(self):
        for kind in ("textual_conflict", "symbol_overlap", "signature_caller_risk", "broken_import"):
            with self.subTest(kind=kind):
                text = heuristic({**SIGNATURE_FINDING, "kind": kind})
                self.assertIn("agent-auth", text)
                self.assertTrue(text.endswith("."))

    def test_an_unknown_kind_falls_back_to_the_detector_s_own_message(self):
        text = heuristic({**SIGNATURE_FINDING, "kind": "something_new"})
        self.assertIn(SIGNATURE_FINDING["message"], text)

    def test_disabling_the_model_skips_the_endpoint_entirely(self):
        explainer = Explainer("http://198.51.100.7:11434", use_model=False)
        self.assertFalse(explainer.available())
        self.assertEqual("radar", explainer.explain(SIGNATURE_FINDING)["source"])


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.model = _StubModel()
        self.addCleanup(self.model.stop)

    def test_a_running_model_supplies_the_wording(self):
        explainer = Explainer(self.model.endpoint, "phi3:mini")
        explanation = explainer.explain(SIGNATURE_FINDING)
        self.assertEqual("phi3:mini", explanation["source"])
        self.assertEqual("The merge compiles and then fails when admin calls verify_token.", explanation["text"])

    def test_the_model_is_asked_about_the_evidence_rather_than_the_conclusion(self):
        Explainer(self.model.endpoint, "phi3:mini").explain(SIGNATURE_FINDING)
        asked = self.model.requests[0]["prompt"]
        self.assertIn("admin.py:4 calls verify_token(...)", asked)
        self.assertIn("SERIALIZE", asked)

    def test_availability_is_reported_from_the_endpoint(self):
        self.assertTrue(Explainer(self.model.endpoint).available())
        self.assertFalse(Explainer(_dead_endpoint()).available())

    def test_the_same_finding_is_only_explained_once(self):
        """A dashboard rescans every few seconds and mostly sees the same collisions."""
        explainer = Explainer(self.model.endpoint, "phi3:mini")
        first = explainer.explain(SIGNATURE_FINDING)
        second = explainer.explain(SIGNATURE_FINDING)
        self.assertEqual(first, second)
        self.assertEqual(1, len(self.model.requests))

    def test_a_changed_finding_is_explained_again(self):
        explainer = Explainer(self.model.endpoint, "phi3:mini")
        explainer.explain(SIGNATURE_FINDING)
        explainer.explain({**SIGNATURE_FINDING, "id": "signature_caller_risk:left:right:0000beef"})
        self.assertEqual(2, len(self.model.requests))

    def test_an_empty_answer_falls_back_instead_of_showing_nothing(self):
        self.model.answer = "   "
        self.assertEqual("radar", Explainer(self.model.endpoint).explain(SIGNATURE_FINDING)["source"])

    def test_a_reply_that_is_not_json_falls_back(self):
        self.model.malformed = True
        self.assertEqual("radar", Explainer(self.model.endpoint).explain(SIGNATURE_FINDING)["source"])

    def test_annotate_explains_every_finding_in_a_payload(self):
        payload = {"findings": [SIGNATURE_FINDING, {**SIGNATURE_FINDING, "id": "other"}]}
        Explainer(self.model.endpoint, "phi3:mini").annotate(payload)
        self.assertEqual(["phi3:mini", "phi3:mini"], [item["explanation"]["source"] for item in payload["findings"]])


class PromptTests(unittest.TestCase):
    def test_a_finding_with_no_plan_or_evidence_still_makes_a_prompt(self):
        asked = prompt({"kind": "symbol_overlap", "severity": "WARN", "left": "a", "right": "b", "message": "m"})
        self.assertIn("none recorded", asked)


class _StubModel:
    """A loopback server speaking the two Ollama routes the explainer uses."""

    def __init__(self):
        self.requests: list[dict] = []
        self.answer = "The merge compiles and then fails when admin calls verify_token."
        self.malformed = False
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self._reply(b'{"models": []}')

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                stub.requests.append(json.loads(self.rfile.read(length)))
                body = b"not json at all" if stub.malformed else json.dumps({"response": stub.answer}).encode()
                self._reply(body)

            def _reply(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _dead_endpoint() -> str:
    """A loopback port nothing is listening on: what a machine with no model looks like."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


if __name__ == "__main__":
    unittest.main()
