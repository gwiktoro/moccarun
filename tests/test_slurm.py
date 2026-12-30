"""--squeue and --srun: the commands they build and how they combine with simulations."""

import subprocess

import pytest

import moccarun

from .conftest import has

EMAIL = "me@example.org"


def proc(cmd, returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)


class TestSqueueCommand:
    def test_filters_given_user(self):
        assert moccarun.squeue_command("gwiktoro") == [
            "squeue",
            "-u",
            "gwiktoro",
            "-o",
            moccarun.SQUEUE_FORMAT,
        ]

    def test_filters_current_user_by_default(self, monkeypatch):
        monkeypatch.setattr(moccarun.getpass, "getuser", lambda: "someone")
        assert moccarun.squeue_command()[2] == "someone"

    def test_name_column_is_wide(self):
        assert "%.48j" in moccarun.SQUEUE_FORMAT

    def test_extra_args_replace_defaults(self):
        assert moccarun.squeue_command("bob", extra=["-u", "alice", "-o", "wide"]) == [
            "squeue",
            "-u",
            "alice",
            "-o",
            "wide",
        ]

    def test_aliases_replace_defaults(self):
        cmd = moccarun.squeue_command(
            "bob", extra=["--user", "alice", "--format", "wide"]
        )
        assert cmd == ["squeue", "--user", "alice", "--format", "wide"]

    def test_other_extra_args_are_appended(self):
        assert moccarun.squeue_command("bob", extra=["-c", "1"]) == [
            "squeue",
            "-u",
            "bob",
            "-o",
            moccarun.SQUEUE_FORMAT,
            "-c",
            "1",
        ]


class TestSqueue:
    def test_prints_the_queue(self, monkeypatch, capsys):
        monkeypatch.setattr(
            moccarun, "run", lambda cmd, **k: proc(cmd, stdout=b"JOBID NAME\n")
        )
        moccarun.squeue()
        assert "JOBID NAME" in capsys.readouterr().out

    def test_command_is_logged(self, monkeypatch, log):
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: proc(cmd, stdout=b"q"))
        moccarun.squeue()
        assert has(log, "INFO", "squeue -u ") and has(
            log, "INFO", moccarun.SQUEUE_FORMAT
        )

    def test_failure_is_an_error(self, monkeypatch):
        monkeypatch.setattr(
            moccarun, "run", lambda cmd, **k: proc(cmd, 1, stderr=b"no slurmctld")
        )
        with pytest.raises(moccarun.MoccaError, match="no slurmctld"):
            moccarun.squeue()


class TestSrunCommand:
    def test_interactive_shell(self):
        assert moccarun.srun_command("sim") == [
            "srun",
            "-N",
            "1",
            "-J",
            "sim",
            "--mem-per-cpu=8GB",
            "-p",
            "bigmem",
            "--pty",
            "bash",
        ]

    def test_node_added_before_the_shell(self):
        assert moccarun.srun_command("sim", ["-w", "chuck-13"])[-4:] == [
            "-w",
            "chuck-13",
            "--pty",
            "bash",
        ]

    def test_no_node_no_w_option(self):
        assert "-w" not in moccarun.srun_command("sim")

    def test_extra_overrides_default(self):
        argv = moccarun.srun_command("sim", ["--mem-per-cpu=16GB"])
        assert "--mem-per-cpu=16GB" in argv and "8GB" not in argv

    def test_extra_appended(self):
        assert "--gres=gpu:1" in moccarun.srun_command("sim", ["--gres=gpu:1"])

    def test_extra_overrides_separate_value_flag(self):
        assert moccarun.srun_command("sim", ["-J", "other"]) == [
            "srun",
            "-N",
            "1",
            "--mem-per-cpu=8GB",
            "-p",
            "bigmem",
            "-J",
            "other",
            "--pty",
            "bash",
        ]

    def test_bare_value_matching_a_default_value_is_not_deduped(self):
        assert moccarun.srun_command("sim", ["-t", "1"]) == [
            "srun",
            "-N",
            "1",
            "-J",
            "sim",
            "--mem-per-cpu=8GB",
            "-p",
            "bigmem",
            "-t",
            "1",
            "--pty",
            "bash",
        ]


class TestSrunBecomesTheProcess:
    def test_execs_srun(self, monkeypatch, tmp_path):
        calls = []
        monkeypatch.setattr(
            moccarun.os, "execvp", lambda file, cmd: calls.append((file, cmd))
        )
        monkeypatch.chdir(tmp_path)
        moccarun.srun("chuck-13")
        assert calls == [("srun", moccarun.srun_command("chuck-13"))]

    def test_execs_srun_with_extra_args(self, monkeypatch, tmp_path):
        calls = []
        monkeypatch.setattr(
            moccarun.os, "execvp", lambda file, cmd: calls.append((file, cmd))
        )
        monkeypatch.chdir(tmp_path)
        moccarun.srun(extra=["-w", "chuck-13", "--mem-per-cpu=16GB"])
        assert calls == [
            (
                "srun",
                moccarun.srun_command(
                    tmp_path.name, ["-w", "chuck-13", "--mem-per-cpu=16GB"]
                ),
            )
        ]

    def test_job_name_is_the_current_directory(self, monkeypatch, tmp_path):
        calls = []
        monkeypatch.setattr(moccarun.os, "execvp", lambda file, cmd: calls.append(cmd))
        (tmp_path / "sim").mkdir()
        monkeypatch.chdir(tmp_path / "sim")
        moccarun.srun()
        assert calls == [moccarun.srun_command("sim")]

    def test_missing_srun_is_an_error_not_a_traceback(self, monkeypatch, log):
        def missing(file, cmd):
            raise FileNotFoundError(2, "No such file or directory", file)

        monkeypatch.setattr(moccarun.os, "execvp", missing)
        assert moccarun.main(["--srun"]) == 1
        assert has(log, "ERROR", "srun")


class TestSqueueStandalone:
    @staticmethod
    def _stub(monkeypatch, calls):
        monkeypatch.setattr(moccarun, "squeue", lambda *a, **k: calls.append((a, k)))

    def test_alone_runs_only_squeue(self, monkeypatch):
        calls = []
        self._stub(monkeypatch, calls)
        assert moccarun.main(["--squeue"]) == 0
        assert calls == [((), {"extra": []})]

    def test_trailing_args_are_passed_to_squeue(self, monkeypatch):
        calls = []
        self._stub(monkeypatch, calls)
        assert moccarun.main(["--squeue", "-u", "alice", "-o", "wide"]) == 0
        assert calls == [((), {"extra": ["-u", "alice", "-o", "wide"]})]

    def test_unrelated_options_are_rejected(self, monkeypatch, log):
        calls = []
        self._stub(monkeypatch, calls)
        assert moccarun.main(["--user-email", EMAIL, "--squeue"]) == 1
        assert calls == []
        assert has(log, "ERROR", "cannot be combined")

    def test_paths_are_rejected(self, tmp_path, monkeypatch, log):
        calls = []
        self._stub(monkeypatch, calls)
        assert moccarun.main([str(tmp_path / "sim"), "--squeue"]) == 1
        assert calls == []
        assert has(log, "ERROR", "takes no paths")

    def test_log_level_is_allowed_before_squeue(self, monkeypatch):
        calls = []
        self._stub(monkeypatch, calls)
        assert moccarun.main(["--logLevel", "DEBUG", "--squeue"]) == 0
        assert calls == [((), {"extra": []})]

    def test_failure_is_reported(self, monkeypatch):
        def boom(*a, **k):
            raise moccarun.MoccaError("squeue failed")

        monkeypatch.setattr(moccarun, "squeue", boom)
        assert moccarun.main(["--squeue"]) == 1


class TestSrunIsExclusive:
    @staticmethod
    def _calls(monkeypatch):
        calls = []
        monkeypatch.setattr(moccarun, "srun", lambda *a, **k: calls.append((a, k)))
        return calls

    def test_alone_names_the_current_directory(self, monkeypatch, tmp_path):
        calls = self._calls(monkeypatch)
        monkeypatch.chdir(tmp_path)
        assert moccarun.main(["--srun"]) == 0
        assert calls == [((), {"job_name": None, "extra": []})]

    def test_with_node(self, monkeypatch, tmp_path):
        calls = self._calls(monkeypatch)
        monkeypatch.chdir(tmp_path)
        assert moccarun.main(["--srun", "-w", "chuck-13"]) == 0
        assert calls == [((), {"job_name": None, "extra": ["-w", "chuck-13"]})]

    def test_with_job_name(self, monkeypatch, tmp_path):
        calls = self._calls(monkeypatch)
        monkeypatch.chdir(tmp_path)
        assert moccarun.main(["--srun", "-J", "myjob"]) == 0
        assert calls == [((), {"job_name": None, "extra": ["-J", "myjob"]})]

    def test_path_names_the_job(self, monkeypatch):
        calls = self._calls(monkeypatch)
        assert moccarun.main(["runs/sim", "--srun"]) == 0
        assert calls == [((), {"job_name": "sim", "extra": []})]

    def test_argument_after_srun_is_rejected(self, monkeypatch, log):
        calls = self._calls(monkeypatch)
        assert moccarun.main(["--srun", "chuck-13"]) == 1
        assert calls == [] and has(log, "ERROR", "not an srun argument")

    @pytest.mark.parametrize(
        "argv",
        [
            ["--run"],
            ["--run", "-J", "job"],
            ["--make"],
            ["--clean"],
            ["--grid", "{}"],
            ["-p", "short"],
            ["--from", "ref"],
            ["--moccaini", "{}"],
            ["--run-no-slurm"],
            ["--wait"],
            ["-k"],
            ["--grep", "x"],
        ],
    )
    def test_other_options_rejected(self, monkeypatch, argv, log):
        calls = self._calls(monkeypatch)
        assert moccarun.main(argv + ["--srun"]) == 1
        assert calls == [] and has(log, "ERROR", "--srun cannot be combined")

    def test_squeue_rejected(self, monkeypatch, log):
        calls = self._calls(monkeypatch)
        assert moccarun.main(["--srun", "--squeue"]) == 1
        assert calls == []
        assert has(log, "ERROR", "--srun cannot be combined with --squeue")

    def test_two_paths_rejected(self, monkeypatch, log):
        calls = self._calls(monkeypatch)
        assert moccarun.main(["a", "b", "--srun"]) == 1
        assert calls == [] and has(log, "ERROR", "at most one path")
