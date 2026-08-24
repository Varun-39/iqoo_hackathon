"""Real repositories are not uniformly UTF-8.

A byte-order mark, a legacy encoding, or a binary file wearing a source extension
must never crash a scan or be mistaken for a deletion, and the answer must not
depend on the console locale of the machine running it.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from collision_radar.git import read_source, run_git, show_file
from collision_radar.radar import findings, scan

UTF8 = 'def verify(token):\n    """Vérifie le jeton — üñïçødé ✓"""\n    return token\n'
BOM = "﻿"


class ReadSourceTests(unittest.TestCase):
    def test_reads_utf8_and_strips_a_byte_order_mark(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            marked = Path(temporary) / "marked.py"
            marked.write_bytes(BOM.encode("utf-8") + b"def f(a):\n    return a\n")
            plain = Path(temporary) / "plain.py"
            plain.write_bytes(UTF8.encode("utf-8"))

            self.assertEqual("def f(a):\n    return a\n", read_source(marked))
            self.assertIn("Vérifie", read_source(plain))

    def test_returns_none_for_bytes_it_cannot_decode(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            legacy = Path(temporary) / "legacy.py"
            legacy.write_bytes("# café\ndef f(a):\n    return a\n".encode("latin-1"))
            binary = Path(temporary) / "binary.py"
            binary.write_bytes(bytes(range(256)))
            missing = Path(temporary) / "absent.py"

            self.assertIsNone(read_source(legacy))
            self.assertIsNone(read_source(binary))
            self.assertIsNone(read_source(missing))


class RepositoryEncodingTests(unittest.TestCase):
    """`git show` must decode exactly as the working copy does, on any platform."""

    def test_a_scan_survives_files_it_cannot_read(self):
        with mixed_encoding_repo() as (root, left, right):
            report = findings(root, scan(root))

        changed = sorted(item.evidence[0] for item in report if item.kind == "signature_caller_risk")
        self.assertEqual(2, len(changed), changed)
        self.assertTrue(any("unicode_src" in item for item in changed))  # plain UTF-8
        self.assertTrue(any("bom_src" in item for item in changed))  # UTF-8 with a mark
        # The undecodable files are skipped, and skipping is not deletion.
        self.assertEqual([], [item for item in report if item.kind == "broken_import"])

    def test_git_output_does_not_depend_on_the_console_locale(self):
        with mixed_encoding_repo() as (root, _left, _right):
            committed = show_file(root, "HEAD", "unicode_src.py")
            listed = run_git(root, "ls-files").stdout
        self.assertIn("Vérifie", committed)
        self.assertFalse(committed.startswith(BOM))
        self.assertIn("unicode_src.py", listed)

    def test_a_marked_file_is_not_reported_as_brand_new_every_scan(self):
        """Both sides strip the mark, so an unchanged marked file has no changes."""
        with mixed_encoding_repo() as (root, _left, right):
            marked = next(item for item in scan(root) if item.label == "right")
        self.assertNotIn("bom_src:bom_fn", marked.changed_symbols)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


class mixed_encoding_repo:
    """A repository holding UTF-8, UTF-8-with-mark, legacy, and binary source files."""

    FILES = {
        "unicode_src.py": UTF8.encode("utf-8"),
        "bom_src.py": BOM.encode("utf-8") + b"def bom_fn(a):\n    return a\n",
        "latin1_src.py": "def latin(a):\n    # café\n    return a\n".encode("latin-1"),
        "binary_src.py": bytes(range(256)),
    }
    CHANGED = {
        "unicode_src.py": UTF8.replace("verify(token)", "verify(token, clock)").encode("utf-8"),
        "bom_src.py": BOM.encode("utf-8") + b"def bom_fn(a, b):\n    return a\n",
        "latin1_src.py": "def latin(a, b):\n    # café\n    return a\n".encode("latin-1"),
    }

    def __enter__(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temporary.name) / "repo"
        root.mkdir()
        git(root, "init", "-b", "main")
        git(root, "config", "user.email", "radar@example.test")
        git(root, "config", "user.name", "Radar Test")
        for name, content in self.FILES.items():
            (root / name).write_bytes(content)
        git(root, "add", "-A")
        git(root, "commit", "-m", "base")
        left = Path(self.temporary.name) / "left"
        right = Path(self.temporary.name) / "right"
        git(root, "worktree", "add", "-b", "left", str(left))
        git(root, "worktree", "add", "-b", "right", str(right))
        for name, content in self.CHANGED.items():
            (left / name).write_bytes(content)
        (right / "caller.py").write_text(
            "from unicode_src import verify\nfrom bom_src import bom_fn\n\n"
            "def go(t):\n    return verify(t) + bom_fn(t)\n",
            encoding="utf-8",
        )
        return root, left, right

    def __exit__(self, *_):
        self.temporary.cleanup()


if __name__ == "__main__":
    unittest.main()
