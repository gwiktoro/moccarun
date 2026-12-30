from importlib.metadata import version

import moccarun


class TestVersion:
    """The version is the installed distribution's (setuptools-scm derives it from git)."""

    def test_version_comes_from_the_installed_distribution(self):
        assert moccarun.__VERSION__ == version("moccarun")

    def test_cli_prints_version(self, capsys):
        assert moccarun.main(["--version"]) == 0
        assert capsys.readouterr().out.strip() == f"mrun {moccarun.__VERSION__}"
