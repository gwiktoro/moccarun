"""Standalone tool modes: --gitlog, --jupyterlab, --nodetunnel, --nvr, --sql."""

import json
import shutil
import subprocess

import pytest

import moccarun
from moccarun import parse_args

from .conftest import has


def ok(cmd):
    return subprocess.CompletedProcess(cmd, 0, b"", b"")


def stub_run(monkeypatch, rc=0):
    """record every command; return `rc`"""
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, rc, b"", b"")

    monkeypatch.setattr(moccarun, "run", run)
    return calls


class TestParseArgs:
    def test_gitlog_default(self):
        assert parse_args(["--gitlog"]).gitlog == 20

    def test_gitlog_n(self):
        assert parse_args(["--gitlog", "5"]).gitlog == 5

    def test_jupyterlab(self):
        assert parse_args(["--jupyterlab"]).jupyterlab is True

    def test_nodetunnel_remainder(self):
        assert parse_args(["--nodetunnel", "chuck:22", "-v"]).nodetunnel == ["chuck:22", "-v"]

    def test_nvr(self):
        assert parse_args(["--nvr", "me@chuck:6667"]).nvr == "me@chuck:6667"

    def test_sql(self):
        assert parse_args(["--sql", "SELECT 1"]).sql == "SELECT 1"


class TestStandaloneDispatch:
    def test_modes_do_not_stack(self, monkeypatch, log):
        stub_run(monkeypatch)
        assert moccarun.main(["--gitlog", "--jupyterlab"]) == 1
        assert has(log, "ERROR", "cannot be combined")

    def test_path_is_rejected(self, tmp_path, monkeypatch, log):
        stub_run(monkeypatch)
        assert moccarun.main([str(tmp_path), "--gitlog"]) == 1
        assert has(log, "ERROR", "takes no paths")

    def test_squeue_is_allowed_and_runs_last(self, monkeypatch):
        calls = stub_run(monkeypatch)
        monkeypatch.setattr(moccarun, "squeue", lambda: calls.append(["squeue"]))
        assert moccarun.main(["--gitlog", "--squeue"]) == 0
        assert calls[0] == ["git", "fetch", "--all", "--prune"]
        assert calls[-1] == ["squeue"]


class TestGitlog:
    def test_commands(self, monkeypatch):
        calls = stub_run(monkeypatch)
        assert moccarun.main(["--gitlog", "3"]) == 0
        assert calls[0] == ["git", "fetch", "--all", "--prune"]
        assert calls[1][:2] == ["git", "log"]
        assert {"--graph", "--remotes", "--author-date-order", "-n3"} <= set(calls[1])

    def test_fetch_failure_stops(self, monkeypatch, log):
        calls = stub_run(monkeypatch, rc=1)
        assert moccarun.main(["--gitlog"]) == 1
        assert calls == [["git", "fetch", "--all", "--prune"]]
        assert has(log, "ERROR", "git fetch failed")

    def test_zero_is_rejected(self, monkeypatch):
        stub_run(monkeypatch)
        assert moccarun.main(["--gitlog", "0"]) == 1


class TestJupyterlab:
    def test_starts_when_installed(self, monkeypatch):
        calls = stub_run(monkeypatch)
        assert moccarun.main(["--jupyterlab"]) == 0
        assert calls == [
            ["uv", "run", "jupyter", "lab", "--version"],
            ["uv", "run", "jupyter", "lab", "--ResourceUseDisplay.track_cpu_percent=True"],
        ]

    def test_installs_when_missing(self, monkeypatch, log):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            missing = cmd[:4] == ["uv", "run", "jupyter", "lab"] and cmd[-1] == "--version"
            return subprocess.CompletedProcess(cmd, 1 if missing else 0, b"", b"")

        monkeypatch.setattr(moccarun, "run", run)
        assert moccarun.main(["--jupyterlab"]) == 0
        assert calls[1][:2] == ["uv", "add"]
        assert set(moccarun.JUPYTER_PACKAGES) <= set(calls[1])
        assert ["uv", "run", "nbdime", "config-git", "--enable"] in calls
        assert calls[-1][:4] == ["uv", "run", "jupyter", "lab"]
        assert has(log, "INFO", "running: uv add")
        assert has(log, "INFO", "running: uv run nbdime")
        assert has(log, "INFO", "running: uv run jupyter lab")


class TestNodetunnel:
    def test_spec_with_local_port_and_ssh_args(self, monkeypatch):
        calls = []
        monkeypatch.delenv("NODETUNNEL_JUMP", raising=False)
        monkeypatch.setattr(moccarun, "free_port", lambda port: True)
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: calls.append(cmd) or ok(cmd))
        assert moccarun.main(["--nodetunnel", "7000:node1:22", "-v"]) == 0
        assert calls[-1] == [
            "ssh",
            "-N",
            "-J",
            "chuck",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            "7000:localhost:22",
            "-v",
            "node1",
        ]

    def test_port_is_bumped(self, monkeypatch):
        ports = iter([False, False, True])
        calls = []
        monkeypatch.setattr(moccarun, "free_port", lambda port: next(ports))
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: calls.append(cmd) or ok(cmd))
        assert moccarun.main(["--nodetunnel", "node1:22"]) == 0
        assert calls[-1][calls[-1].index("-L") + 1] == "24:localhost:22"

    def test_jump_host_from_env(self, monkeypatch):
        calls = []
        monkeypatch.setenv("NODETUNNEL_JUMP", "jump.example")
        monkeypatch.setattr(moccarun, "free_port", lambda port: True)
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: calls.append(cmd) or ok(cmd))
        assert moccarun.main(["--nodetunnel", "node1:22"]) == 0
        assert "jump.example" in calls[-1]

    def test_bad_spec(self, monkeypatch):
        stub_run(monkeypatch)
        assert moccarun.main(["--nodetunnel", "node1"]) == 1

    def test_no_args(self, monkeypatch):
        stub_run(monkeypatch)
        assert moccarun.main(["--nodetunnel"]) == 1


class TestNvr:
    def test_tunnel_and_cleanup(self, monkeypatch):
        calls = []
        state = {"listen": 0}

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "neovide":
                return ok(cmd)
            if "bash" in cmd:  # remote listening probe
                state["listen"] += 1
                rc = 0 if state["listen"] <= 2 else 1
                return subprocess.CompletedProcess(cmd, rc, b"", b"")
            return ok(cmd)

        monkeypatch.setattr(moccarun, "port_in_use", lambda port: port == 6666)
        monkeypatch.setattr(moccarun, "run", run)
        assert moccarun.main(["--nvr", "chuck:6666"]) == 0
        master = next(c for c in calls if c[:2] == ["ssh", "-f"])
        assert master[master.index("-L") + 1] == "6667:localhost:6666"
        assert ["neovide", "--server=localhost:6667", "--no-tabs"] in calls
        assert calls[-1][-3:] == ["-O", "exit", "chuck"] and calls[-1][1] == "-S"

    def _quiet_run(self, calls):
        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1 if "bash" in cmd else 0, b"", b"")

        return run

    def test_bare_value_is_a_port_and_host_defaults_to_localhost(self, monkeypatch):
        calls = []
        monkeypatch.setattr(moccarun, "port_in_use", lambda port: False)
        monkeypatch.setattr(moccarun, "run", self._quiet_run(calls))
        assert moccarun.main(["--nvr", "7777"]) == 1  # nothing listening
        master = next(c for c in calls if c[:2] == ["ssh", "-f"])
        assert master[master.index("-L") + 1] == "7777:localhost:7777"
        assert master[-1] == "localhost"

    def test_no_value_defaults_to_localhost_6666(self, monkeypatch):
        calls = []
        monkeypatch.setattr(moccarun, "port_in_use", lambda port: False)
        monkeypatch.setattr(moccarun, "run", self._quiet_run(calls))
        assert moccarun.main(["--nvr"]) == 1
        master = next(c for c in calls if c[:2] == ["ssh", "-f"])
        assert master[master.index("-L") + 1] == "6666:localhost:6666"
        assert master[-1] == "localhost"

    def test_bad_port(self, monkeypatch, log):
        stub_run(monkeypatch)
        assert moccarun.main(["--nvr", "chuck"]) == 1
        assert has(log, "ERROR", "port must be a number")

    def test_no_nvim_listening(self, monkeypatch, log):
        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1 if "bash" in cmd else 0, b"", b"")

        monkeypatch.setattr(moccarun, "port_in_use", lambda port: False)
        monkeypatch.setattr(moccarun, "run", run)
        assert moccarun.main(["--nvr", "chuck:6666"]) == 1
        assert has(log, "ERROR", "no nvim listening")


META = [
    {"index": "1", "name": "im", "type": "INTEGER", "description": ["id"]},
    {"index": "2", "name": "r", "type": "DOUBLE", "description": ["radius"]},
    {"index": "3", "name": "vr", "type": "DOUBLE", "description": ["v"]},
    {"index": "4", "name": "vt", "type": "DOUBLE", "description": ["t"]},
]


def write_dat(path, meta, lines):
    path.write_text("#" + json.dumps(meta) + "\n" + "\n".join(lines) + "\n")


class TestMoccaHeader:
    def test_header(self, tmp_path):
        path = tmp_path / "system.dat"
        write_dat(path, META, ["  1 2.0 3.0 4.0"])
        meta, skip = moccarun.read_mocca_header(path)
        assert skip == 1
        assert [m["name"] for m in meta] == ["im", "r", "vr", "vt"]

    def test_trailing_garbage(self, tmp_path):
        path = tmp_path / "system.dat"
        path.write_text("#" + json.dumps(META) + " trailing junk\n  1 2.0 3.0 4.0\n")
        meta, skip = moccarun.read_mocca_header(path)
        assert (skip, len(meta)) == (1, 4)

    def test_no_header(self, tmp_path):
        path = tmp_path / "system.dat"
        path.write_text("1 2 3\n")
        with pytest.raises(moccarun.MoccaError, match="cannot parse"):
            moccarun.read_mocca_header(path)


class TestDuckdbSql:
    def test_system_sql(self):
        sql = moccarun.duckdb_system(META, 5)
        assert sql.startswith("CREATE TABLE system AS SELECT")
        assert '"im"' in sql and "skip=5" in sql
        assert "'ln'" not in sql and "'tsnap'" not in sql

    def test_snapshot_sql(self):
        sql = moccarun.duckdb_snapshot(META, 1)
        assert sql.startswith("CREATE VIEW snapshot AS SELECT tsnap, nsnap, outputIdsnap")
        assert "'tsnap': 'DOUBLE'" in sql
        assert "'nsnap': 'BIGINT'" in sql and "'outputIdsnap': 'BIGINT'" in sql
        assert "skip=1" in sql

    def test_tagger(self):
        lines = "#header\n2 0.5 7 ###\n1 2.0 3.0 4.0\n2 2.1 3.1 4.1\n3 1.5 8 ###\n3 2.2 3.2 4.2\n"
        out = subprocess.run(
            ["awk", "-v", "H=1", moccarun.SNAPSHOT_TAGGER],
            input=lines,
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        assert out.splitlines() == [
            "#header",
            "0.5\t2\t7\t1 2.0 3.0 4.0",
            "0.5\t2\t7\t2 2.1 3.1 4.1",
            "1.5\t3\t8\t3 2.2 3.2 4.2",
        ]


@pytest.mark.skipif(shutil.which("duckdb") is None, reason="DuckDB CLI not installed")
class TestDuckdbQuery:
    def test_system(self, tmp_path, monkeypatch, capfd):
        write_dat(tmp_path / "system.dat", META, ["  1 2.0 3.0 4.0", "  2 2.5 3.5 4.5"])
        monkeypatch.chdir(tmp_path)
        assert moccarun.main(["--sql", "SELECT im, r FROM system ORDER BY im"]) == 0
        out = capfd.readouterr().out
        assert "2.5" in out

    def test_snapshot_markers(self, tmp_path, monkeypatch, capfd):
        write_dat(
            tmp_path / "snapshot.dat",
            META,
            ["  2 0.5 7 ###", "  1 2.0 3.0 4.0", "  2 2.1 3.1 4.1", "  3 1.5 8 ###", "  3 2.2 3.2 4.2"],
        )
        monkeypatch.chdir(tmp_path)
        sql = "SELECT tsnap, nsnap, outputIdsnap, count(*) AS rows FROM snapshot GROUP BY ALL ORDER BY tsnap"
        assert moccarun.main(["--sql", sql]) == 0
        out = capfd.readouterr().out
        assert "0.5" in out and "1.5" in out and "7" in out and "8" in out

    def test_both_files(self, tmp_path, monkeypatch, capfd):
        write_dat(tmp_path / "system.dat", META, ["  1 2.0 3.0 4.0", "  2 2.5 3.5 4.5"])
        write_dat(tmp_path / "snapshot.dat", META, ["  1 0.5 7 ###", "  3 2.0 3.0 4.0"])
        monkeypatch.chdir(tmp_path)
        sql = "SELECT (SELECT count(*) FROM system) AS n_sys, (SELECT count(*) FROM snapshot) AS n_snap"
        assert moccarun.main(["--sql", sql]) == 0
        out = capfd.readouterr().out
        assert "2" in out and "1" in out

    def test_no_data_files(self, tmp_path, monkeypatch, log):
        monkeypatch.chdir(tmp_path)
        assert moccarun.main(["--sql", "SELECT 1"]) == 1
        assert has(log, "ERROR", "no system.dat or snapshot.dat")
