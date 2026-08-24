"""The sidecars must ship with the package.

They were once kept in a top-level `scripts/` directory, which an editable install
resolved and a real wheel did not: installing Radar normally left it silently able
to analyze only Python. These tests pin the two things that keep that fixed.
"""

import tomllib
import unittest
import unittest.mock
from pathlib import Path

import collision_radar
from collision_radar.go_analysis import SOURCE as GO_SOURCE
from collision_radar.typescript_analysis import SCRIPT as NODE_SCRIPT

PACKAGE = Path(collision_radar.__file__).parent
PYPROJECT = PACKAGE.parents[1] / "pyproject.toml"


class PackagingTests(unittest.TestCase):
    def test_sidecars_live_inside_the_package(self):
        for sidecar in (GO_SOURCE, NODE_SCRIPT):
            with self.subTest(sidecar.name):
                self.assertTrue(sidecar.is_file(), f"{sidecar} is missing")
                self.assertEqual(PACKAGE, sidecar.parent.parent)

    def test_the_go_binary_is_built_outside_the_package(self):
        """An installed package may sit in a read-only directory."""
        from collision_radar.go_analysis import BINARY

        self.assertNotIn(PACKAGE, BINARY.parents)

    @unittest.skipUnless(PYPROJECT.is_file(), "not running from a source checkout")
    def test_the_build_is_configured_to_include_them(self):
        configuration = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        package_data = configuration["tool"]["setuptools"]["package-data"]["collision_radar"]
        self.assertTrue(
            any(pattern.startswith("scripts/") for pattern in package_data),
            f"package-data must ship the sidecars, got {package_data}",
        )

    @unittest.skipUnless(PYPROJECT.is_file(), "not running from a source checkout")
    def test_one_version_is_reported_everywhere(self):
        """Package metadata is the source; nothing restates it."""
        from collision_radar import __version__
        from collision_radar.mcp import SERVER_INFO

        declared = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
        self.assertEqual(declared, __version__)
        self.assertEqual(declared, SERVER_INFO["version"])

    def test_the_go_cache_is_private_to_this_user_and_installation(self):
        """A shared /tmp must not let the first user own everyone else's build."""
        import getpass

        from collision_radar.go_analysis import BINARY, SOURCE, _cache_directory

        self.assertEqual(_cache_directory(), BINARY.parent)
        try:
            user = getpass.getuser()
        except Exception:
            self.skipTest("no user identity available")
        with unittest.mock.patch("getpass.getuser", return_value=f"{user}-someone-else"):
            self.assertNotEqual(_cache_directory(), BINARY.parent)
        with unittest.mock.patch("collision_radar.go_analysis.SOURCE", SOURCE.parent / "other.go"):
            self.assertNotEqual(_cache_directory(), BINARY.parent)

    def test_a_missing_git_is_explained_rather_than_traced(self):
        import subprocess

        from collision_radar.git import GitError, run_git

        real = subprocess.run

        def without_git(command, **keywords):
            if command[0] == "git":
                raise FileNotFoundError(2, "The system cannot find the file specified")
            return real(command, **keywords)

        with unittest.mock.patch("subprocess.run", side_effect=without_git):
            with self.assertRaises(GitError) as raised:
                run_git(Path.cwd(), "status")
        self.assertIn("not found on PATH", str(raised.exception))

    def test_the_cli_reports_its_version(self):
        import contextlib
        import io

        from collision_radar import __version__
        from collision_radar.cli import main

        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), self.assertRaises(SystemExit) as exit:
            main(["--version"])
        self.assertEqual(0, exit.exception.code)
        self.assertEqual(f"collision-radar {__version__}", printed.getvalue().strip())


if __name__ == "__main__":
    unittest.main()
