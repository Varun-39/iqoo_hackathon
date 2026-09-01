"""The dashboard serves the same scan the CLI prints, to the local network only.

Everything here runs against a real bound server on loopback and a real temporary
repository, because the parts worth testing are the ones between the detector and the
socket: what a phone receives, how often a scan is actually run, and who is allowed to
ask for one.
"""

import io
import json
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from ipaddress import ip_address
from pathlib import Path

from collision_radar.cli import main
from collision_radar.models import SEVERITY_ORDER, Finding
from collision_radar.report import collect, dashboard_payload, finding_id
from collision_radar.serve import Dashboard, build_server, is_local_client, lan_address, page
from test_cli import serialize_repo
from test_python_analysis import temporary_repo


class PayloadTests(unittest.TestCase):
    def test_the_strongest_finding_is_first(self):
        """A phone shows a handful of rows; the one that decides the merge cannot be scrolled to."""
        with serialize_repo() as root:
            payload = dashboard_payload(collect(root))
        self.assertTrue(payload["findings"])
        ranks = [item["severity"] for item in payload["findings"]]
        self.assertEqual(sorted(ranks, key=_rank, reverse=True), ranks)

    def test_the_summary_counts_every_severity_and_names_the_worst(self):
        with serialize_repo() as root:
            summary = dashboard_payload(collect(root))["summary"]
        self.assertEqual("SERIALIZE", summary["highest"])
        self.assertEqual(1, summary["bySeverity"]["SERIALIZE"])
        self.assertEqual(summary["findings"], sum(summary["bySeverity"].values()))
        self.assertEqual(3, summary["worktrees"])

    def test_a_clean_repository_reports_no_findings_and_no_worst(self):
        with temporary_repo() as (root, _, _unused):
            summary = dashboard_payload(collect(root))["summary"]
        self.assertEqual(0, summary["findings"])
        self.assertIsNone(summary["highest"])

    def test_uncommitted_worktrees_are_named(self):
        """Radar reads dirty work, so the report can differ from what the branches hold."""
        with serialize_repo() as root:
            payload = dashboard_payload(collect(root))
        dirty = {item["label"] for item in payload["worktrees"] if item["dirty"]}
        self.assertEqual({"left", "right"}, dirty)
        self.assertEqual(sorted(dirty), sorted(payload["summary"]["dirty"]))
        self.assertIn("auth.py", next(item for item in payload["worktrees"] if item["label"] == "left")["dirtyFiles"])

    def test_a_finding_keeps_its_identity_across_scans(self):
        """Explanations are cached by id, so a stable finding must not look new each poll."""
        with serialize_repo() as root:
            first, second = dashboard_payload(collect(root)), dashboard_payload(collect(root))
        self.assertEqual(
            [item["id"] for item in first["findings"]],
            [item["id"] for item in second["findings"]],
        )

    def test_two_findings_of_one_kind_on_one_pair_stay_distinguishable(self):
        base = {"kind": "signature_caller_risk", "severity": "SERIALIZE", "left": "a", "right": "b", "plan": [], "evidence": []}
        self.assertNotEqual(
            finding_id(Finding(**base, message="verify_token changed")),
            finding_id(Finding(**base, message="refresh_token changed")),
        )


class DashboardTests(unittest.TestCase):
    def test_one_scan_is_shared_until_the_interval_passes(self):
        """Two phones and a reload must not cost three scans of the same repository."""
        with temporary_repo() as (root, _, _unused):
            dashboard = Dashboard(root, interval=5.0)
            now = [1000.0]
            with unittest.mock.patch("collision_radar.serve.collect", wraps=collect) as counted:
                dashboard.payload(lambda: now[0])
                dashboard.payload(lambda: now[0] + 4.9)
                self.assertEqual(1, counted.call_count)
                now[0] += 5.0
                dashboard.payload(lambda: now[0])
                self.assertEqual(2, counted.call_count)

    def test_a_git_failure_becomes_part_of_the_report(self):
        """A worktree can vanish mid-session; the phone should say so and keep polling."""
        with temporary_repo() as (root, _, _unused):
            payload = Dashboard(root / "not-a-repository").payload()
        self.assertIn("error", payload)
        self.assertEqual([], payload["findings"])
        self.assertEqual(0, payload["summary"]["worktrees"])

    def test_explanations_are_attached_when_an_explainer_is_given(self):
        with serialize_repo() as root:
            payload = Dashboard(root, explainer=_WrittenExplanations()).payload()
        self.assertTrue(all("explanation" in item for item in payload["findings"]))


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.repo = serialize_repo()
        root = self.repo.__enter__()
        self.addCleanup(self.repo.__exit__)
        self.server = build_server(Dashboard(root, interval=30.0), "127.0.0.1", 0)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_the_page_is_one_self_contained_document(self):
        """A phone that reaches the dashboard has no internet, so nothing may be fetched."""
        body = self._get("/").decode("utf-8")
        self.assertIn("<title>Collision Radar</title>", body)
        for remote in ("://", "src=", "@import", "<link"):
            self.assertNotIn(remote, body)

    def test_the_report_route_is_the_same_payload_the_page_expects(self):
        report = json.loads(self._get("/api/report"))
        self.assertEqual({"generatedAt", "repo", "base", "worktrees", "findings", "mergeOrder", "summary", "refreshSeconds"}, set(report))
        self.assertEqual("SERIALIZE", report["summary"]["highest"])

    def test_the_report_carries_the_merge_order(self):
        order = json.loads(self._get("/api/report"))["mergeOrder"]
        self.assertEqual(["left", "right"], [step["label"] for step in order["steps"]])

    def test_a_liveness_check_answers_without_scanning(self):
        self.assertEqual(b"ok", self._get("/healthz"))

    def test_an_unknown_route_points_back_at_the_dashboard(self):
        with self.assertRaises(urllib.error.HTTPError) as raised:
            self._get("/admin")
        self.assertEqual(404, raised.exception.code)

    def test_a_client_off_the_local_network_is_refused(self):
        with unittest.mock.patch("collision_radar.serve.is_local_client", return_value=False):
            with self.assertRaises(urllib.error.HTTPError) as raised:
                self._get("/api/report")
        self.assertEqual(403, raised.exception.code)

    def test_reports_are_never_cached(self):
        with urllib.request.urlopen(f"{self.base}/api/report") as response:
            self.assertEqual("no-store", response.headers["Cache-Control"])

    def _get(self, route: str) -> bytes:
        with urllib.request.urlopen(f"{self.base}{route}", timeout=30) as response:
            return response.read()


class AddressTests(unittest.TestCase):
    def test_this_machine_and_the_network_it_is_on_are_allowed(self):
        for address in ("127.0.0.1", "::1", "192.168.1.42", "10.0.0.7", "172.16.5.1", "169.254.1.1"):
            with self.subTest(address=address):
                self.assertTrue(is_local_client(address))

    def test_anything_routable_is_refused(self):
        for address in ("8.8.8.8", "93.184.216.34", "2001:4860:4860::8888", "not-an-address"):
            with self.subTest(address=address):
                self.assertFalse(is_local_client(address))

    def test_the_advertised_address_is_a_real_one(self):
        """The QR code must name an interface a phone can open, not the wildcard bind."""
        address = ip_address(lan_address())
        self.assertEqual(4, address.version)
        self.assertTrue(address.is_loopback or address.is_private or address.is_global)

    def test_the_page_carries_the_configured_refresh(self):
        self.assertIn("const REFRESH = 4000;", page(4.0))
        self.assertNotIn("__REFRESH_MS__", page(4.0))


class CommandLineTests(unittest.TestCase):
    def test_serve_prints_the_url_and_a_scannable_code(self):
        output = self._serve(["serve", "--repo", ".", "--port", "9999"])
        self.assertIn("http://192.168.1.42:9999", output)
        self.assertIn("Ctrl+C to stop", output)
        self.assertIn("█", output)

    def test_the_code_can_be_turned_off(self):
        self.assertNotIn("█", self._serve(["serve", "--repo", ".", "--no-qr"]))

    def test_a_console_that_cannot_draw_the_code_is_told_to_use_the_url(self):
        """A half-drawn QR code looks scannable and is not, which is worse than none."""
        output = self._serve(["serve", "--repo", "."], encoding="cp1252")
        self.assertIn("cannot draw the pairing code", output)
        self.assertNotIn("█", output)

    def test_a_port_already_in_use_is_reported_rather_than_traced(self):
        with unittest.mock.patch("collision_radar.cli.build_server", side_effect=OSError("address in use")):
            printed = io.StringIO()
            self.assertEqual(1, main(["serve", "--repo", "."], printed))
        self.assertIn("cannot listen on", printed.getvalue())

    def test_a_remote_model_endpoint_is_refused_before_anything_is_served(self):
        printed = io.StringIO()
        self.assertEqual(1, main(["serve", "--repo", ".", "--explain", "--model-endpoint", "http://198.51.100.7"], printed))
        self.assertIn("only talks to a local model", printed.getvalue())

    def test_serve_options_are_rejected_on_the_other_commands(self):
        for argv in (["status", "--port", "9000"], ["check", "--explain"], ["watch", "--no-qr"], ["status", "--interval", "5"]):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit), unittest.mock.patch("sys.stderr", io.StringIO()):
                    main(argv, io.StringIO())

    def test_serve_accepts_an_interval_and_refuses_json(self):
        with unittest.mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            main(["serve", "--repo", ".", "--json"], io.StringIO())
        self.assertIn("every 5s", self._serve(["serve", "--repo", ".", "--interval", "5"]))

    def _serve(self, argv, encoding="utf-8") -> str:
        """Run `serve` far enough to print its banner, then interrupt it as Ctrl+C would."""
        printed = _Console(encoding)
        with unittest.mock.patch("collision_radar.cli.build_server", return_value=_StoppedServer()), \
                unittest.mock.patch("collision_radar.cli.lan_address", return_value="192.168.1.42"):
            self.assertEqual(0, main(argv, printed))
        return printed.getvalue()


class _Console:
    """A capturing stream that reports a console encoding, the way a real terminal does."""

    def __init__(self, encoding: str):
        self.encoding = encoding
        self._written = io.StringIO()

    def write(self, text: str) -> int:
        return self._written.write(text)

    def getvalue(self) -> str:
        return self._written.getvalue()


class _StoppedServer:
    """A bound server that stops the moment it is asked to serve, standing in for Ctrl+C."""

    server_address = ("0.0.0.0", 9999)

    def serve_forever(self):
        raise KeyboardInterrupt

    def server_close(self):
        pass


class _WrittenExplanations:
    def annotate(self, payload):
        for finding in payload["findings"]:
            finding["explanation"] = {"text": "written", "source": "radar"}
        return payload


def _rank(severity: str) -> int:
    return SEVERITY_ORDER.index(severity)


if __name__ == "__main__":
    unittest.main()
