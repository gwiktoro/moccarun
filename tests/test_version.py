import re
from importlib.metadata import version

import moccarun


class TestVersion:
    """The version is the installed distribution's (setuptools-scm derives it from git)."""

    def test_version_comes_from_the_installed_distribution(self):
        assert moccarun.__VERSION__ == version("moccarun")

    def test_version_is_pep440_like(self):
        # e.g. 0.1.0.dev3+g1a2b3c4 or 0.1.0.dev3+g1a2b3c4.d20261210 (dirty tree)
        assert re.fullmatch(
            r"\d+(\.\d+)*(\.(dev|post)\d+)?(\+[a-zA-Z0-9.]+)?", moccarun.__VERSION__
        )

    def test_cli_prints_version(self, capsys):
        assert moccarun.main(["--version"]) == 0
        assert capsys.readouterr().out.strip() == f"mrun {moccarun.__VERSION__}"
