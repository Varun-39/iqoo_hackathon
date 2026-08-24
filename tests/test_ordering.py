import io
import unittest
from pathlib import Path

from collision_radar.cli import main
from collision_radar.models import Finding, WorktreeSnapshot
from collision_radar.ordering import merge_plan
from test_python_analysis import git, temporary_repo


class MergeOrderTests(unittest.TestCase):
    def test_orders_a_chain_of_serialize_findings(self):
        plan = merge_plan(
            snapshots("admin", "auth", "audit"),
            [serialize("auth", "admin"), serialize("admin", "audit")],
        )
        self.assertEqual(["auth", "admin", "audit"], [step.label for step in plan.steps])
        self.assertEqual([[], ["auth"], ["admin"]], [step.after for step in plan.steps])
        self.assertEqual(([], []), (plan.cycles, plan.blocked))

    def test_unconstrained_worktrees_are_left_out_of_the_order(self):
        plan = merge_plan(
            snapshots("admin", "auth", "docs"),
            [serialize("auth", "admin"), Finding("symbol_overlap", "WARN", "docs", "auth", "", [], [])],
        )
        self.assertEqual(["auth", "admin"], [step.label for step in plan.steps])
        self.assertEqual(1, len(plan.constraints))

    def test_warn_findings_alone_constrain_nothing(self):
        plan = merge_plan(
            snapshots("auth", "admin"),
            [Finding("signature_caller_risk", "WARN", "auth", "admin", "", [], [])],
        )
        self.assertEqual([], plan.constraints)

    def test_a_broken_import_constrains_nothing_because_no_order_repairs_it(self):
        plan = merge_plan(
            snapshots("auth", "admin"),
            [Finding("broken_import", "BREAK", "auth", "admin", "", [], [])],
        )
        self.assertEqual([], plan.constraints)
        self.assertEqual([], plan.steps)

    def test_reports_a_cycle_instead_of_breaking_it(self):
        plan = merge_plan(
            snapshots("auth", "admin", "audit"),
            [serialize("auth", "admin"), serialize("admin", "auth"), serialize("admin", "audit")],
        )
        self.assertEqual([], plan.steps)
        self.assertEqual([["auth", "admin"]], plan.cycles)
        self.assertEqual(["audit"], plan.blocked)

    def test_cli_prints_the_order_for_a_real_signature_and_caller_pair(self):
        with temporary_repo(**{"auth.py": "def verify_token(token):\n    return token\n"}) as (root, left, right):
            (left / "auth.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            git(left, "commit", "-am", "require clock")
            (right / "admin.py").write_text("from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8")
            output = io.StringIO()
            main(["status", "--repo", str(root)], output)
        rendered = output.getvalue()
        self.assertIn("Merge order", rendered)
        self.assertIn("1. left", rendered)
        self.assertIn("2. right (after left)", rendered)

    def test_cli_omits_the_section_when_nothing_constrains_the_order(self):
        with temporary_repo() as (root, _, _unused):
            output = io.StringIO()
            main(["status", "--repo", str(root)], output)
        self.assertNotIn("Merge order", output.getvalue())


def snapshots(*labels: str) -> list[WorktreeSnapshot]:
    return [WorktreeSnapshot(Path(label), label, label, [], set(), [], []) for label in labels]


def serialize(before: str, after: str) -> Finding:
    return Finding("signature_caller_risk", "SERIALIZE", before, after, f"{before} before {after}", [], [])


if __name__ == "__main__":
    unittest.main()
