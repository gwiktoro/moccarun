from pathlib import Path

import pytest

import moccarun
from moccarun import parse_args


class TestParseArgs:
    """Tests for CLI argument parsing."""

    def test_grid_accepts_json_string(self):
        args = parse_args(["--grid", '{"n": [1, 2]}', "."])
        assert args.grid == '{"n": [1, 2]}'

    def test_moccaini_parses_json(self):
        args = parse_args(["--moccaini", '{"n": 100}', "."])
        assert args.moccaini == {"n": 100}


class TestMoccainiArg:
    def test_simple_format(self):
        args = parse_args(["--moccaini", "n=7;fracb=0.5", "."])
        assert args.moccaini == {"n": "7", "fracb": "0.5"}

    def test_simple_format_values_with_commas_and_spaces(self):
        args = parse_args(["--moccaini", "name=hello world;n=1000, 500", "."])
        assert args.moccaini == {"name": "hello world", "n": "1000, 500"}

    def test_simple_format_list_value_stays_a_string(self):
        assert parse_args(["--moccaini", "w0=[1,2]", "."]).moccaini == {"w0": "[1,2]"}

    def test_from_json_file(self, tmp_path):
        f = tmp_path / "params.json"
        f.write_text('{"n": 7}')
        assert parse_args(["--moccaini", f"@{f}", "."]).moccaini == {"n": 7}

    def test_from_jsonc_file(self, tmp_path):
        f = tmp_path / "params.jsonc"
        f.write_text('{\n  // comment\n  "n": 7 /* block */\n}\n')
        assert parse_args(["--moccaini", f"@{f}", "."]).moccaini == {"n": 7}

    def test_bad_values_rejected(self):
        for bad in ("garbage", "[1,2]", "noequals", '{"n": 7'):
            with pytest.raises(SystemExit):
                parse_args(["--moccaini", bad, "."])

    def test_missing_file_rejected(self):
        with pytest.raises(SystemExit):
            parse_args(["--moccaini", "@/nonexistent", "."])

    @pytest.mark.parametrize("partition", ["short", "long", "bigmem"])
    def test_partition(self, partition):
        assert parse_args(["--partition", partition, "."]).partition == partition
        assert parse_args(["-p", partition, "."]).partition == partition

    def test_partition_invalid_rejected(self):
        with pytest.raises(SystemExit):
            parse_args(["--partition", "invalid", "."])

    def test_log_level(self):
        assert parse_args(["."]).logLevel == "INFO"
        assert parse_args(["--logLevel", "DEBUG", "."]).logLevel == "DEBUG"

    def test_version_flag_accepted(self):
        assert parse_args(["--version"]).version is True

    def test_run_no_slurm_flag(self):
        assert parse_args(["--run-no-slurm", "."]).run_no_slurm is True

    def test_no_path_means_current_dir(self):
        from pathlib import Path

        assert moccarun.parse_args([]).paths == []
        assert moccarun.paths_of(moccarun.parse_args([])) == [Path(".")]
        assert moccarun.paths_of(moccarun.parse_args(["a", "b"])) == [
            Path("a"),
            Path("b"),
        ]

    def test_multiple_paths_accepted(self):
        assert len(parse_args(["path1", "path2", "path3"]).paths) == 3

    @pytest.mark.parametrize("flag", ["--dry-run", "--moccainipath=x", "--no-slurm"])
    def test_removed_flags_rejected(self, flag):
        with pytest.raises(SystemExit):
            parse_args([flag, "."])

    def test_mocca_paths_options(self):
        from pathlib import Path

        args = parse_args(
            [
                ".",
                "--mocca-src",
                "a",
                "--mocca-binary",
                "b",
                "--from",
                "c",
                "--keep-mocca-binary",
            ]
        )
        assert (args.mocca_src, args.mocca_binary, args.ref_dir) == (
            Path("a"),
            Path("b"),
            Path("c"),
        )
        assert args.keep_mocca_binary is True

    def test_keep_mocca_binary_default_false(self):
        assert parse_args(["."]).keep_mocca_binary is False

    def test_keep_mocca_binary_short_flag(self):
        assert parse_args(["-k", "."]).keep_mocca_binary is True


class TestCleanArg:
    def test_clean_without_value_defaults_to_outputs(self):
        assert parse_args([".", "--clean"]).clean == "outputs"

    @pytest.mark.parametrize("mode", ["all", "outputs"])
    def test_clean_modes(self, mode):
        assert parse_args([".", "--clean", mode]).clean == mode

    def test_clean_default_is_none(self):
        assert parse_args(["."]).clean is None

    def test_clean_invalid_rejected(self):
        with pytest.raises(SystemExit):
            parse_args([".", "--clean", "foo"])


class TestMakeArg:
    def test_make_bare(self):
        assert parse_args([".", "--make"]).make == ""

    def test_make_opts(self):
        assert parse_args([".", "--make", "clean,large"]).make == "clean,large"

    @pytest.mark.parametrize("bad", ["path/to/sim", "find"])
    def test_make_invalid_rejected(self, bad):
        with pytest.raises(SystemExit):
            parse_args([".", "--make", bad])

    def test_make_two_sizes_rejected(self):
        with pytest.raises(SystemExit):
            parse_args([".", "--make", "small,large"])


class TestSubmitArg:
    def test_default_is_none(self):
        assert parse_args(["."]).submit is None

    @pytest.mark.parametrize("flag", ["--submit", "--run", "--sbatch", "-r"])
    def test_flag_without_tail(self, flag):
        args = parse_args([".", flag])
        assert (args.submit, args.paths) == ([], [Path(".")])

    def test_multiple_paths_before_flag(self):
        args = parse_args(["a", "b", "--run"])
        assert (args.submit, args.paths) == ([], [Path("a"), Path("b")])

    def test_sbatch_args_after_flag(self):
        args = parse_args(["a", "b", "--run", "-J", "job", "-p", "short"])
        assert args.paths == [Path("a"), Path("b")]
        assert args.submit == ["-J", "job", "-p", "short"]

    def test_paths_after_flag_are_sbatch_args(self):
        args = parse_args(["--run", "a", "b"])
        assert args.paths == []
        assert args.submit == ["a", "b"]
        with pytest.raises(moccarun.MoccaError, match="not an sbatch option"):
            moccarun.parse_sbatch_args(args.submit)


class TestParseSbatchArgs:
    def test_option_value_pairs(self):
        assert moccarun.parse_sbatch_args(["-J", "job", "-w", "node"]) == [
            ("-J", "job", " "),
            ("-w", "node", " "),
        ]

    def test_equals_and_bare_flag(self):
        assert moccarun.parse_sbatch_args(["--time=1:00:00", "--exclusive"]) == [
            ("--time", "1:00:00", "="),
            ("--exclusive", None, ""),
        ]

    def test_value_starting_with_dash_needs_equals(self):
        assert moccarun.parse_sbatch_args(["--comment=-foo"]) == [
            ("--comment", "-foo", "=")
        ]

    def test_bare_token_rejected(self):
        with pytest.raises(moccarun.MoccaError, match="not an sbatch option"):
            moccarun.parse_sbatch_args(["path"])

    def test_double_dash_rejected(self):
        with pytest.raises(moccarun.MoccaError, match="not an sbatch option"):
            moccarun.parse_sbatch_args(["--"])


class TestSubmitValidation:
    def test_run_no_slurm_rejected_with_submit(self, tmp_path):
        assert moccarun.main([str(tmp_path), "--run-no-slurm", "--run"]) == 1

    def test_grep_rejected(self, tmp_path):
        assert moccarun.main(["--grep", "foo", str(tmp_path), "--run"]) == 1

    @pytest.mark.parametrize(
        "tail",
        [
            ["--srun"],
            ["--squeue"],
            ["--make"],
            ["--clean"],
            ["--from", "ref"],
            ["--grid", "{}"],
            ["--submit"],
            ["--run-no-slurm"],
        ],
    )
    def test_mrun_options_in_tail_rejected(self, tmp_path, tail):
        assert moccarun.main([str(tmp_path), "--run", *tail]) == 1

    @pytest.mark.parametrize("tail", [["--wait"], ["--help"], ["--version"]])
    def test_options_with_before_hint_rejected(self, tmp_path, tail):
        assert moccarun.main([str(tmp_path), "--run", *tail]) == 1

    def test_path_in_tail_rejected(self, tmp_path):
        assert moccarun.main([str(tmp_path), "--run", "other"]) == 1


class TestSqueueArg:
    def test_default_is_none(self):
        assert parse_args(["."]).squeue is None

    def test_squeue_flag(self):
        assert parse_args(["--squeue"]).squeue == []

    def test_squeue_trailing_args(self):
        args = parse_args(["--squeue", "-u", "alice", "-o", "wide"])
        assert (args.squeue, args.paths) == (["-u", "alice", "-o", "wide"], [])


class TestSrunArg:
    def test_default_is_none(self):
        assert parse_args(["."]).srun is None

    def test_bare_srun_is_empty_list(self):
        assert parse_args(["--srun"]).srun == []

    def test_srun_extra_args(self):
        assert parse_args(["--srun", "-w", "chuck-13"]).srun == ["-w", "chuck-13"]

    def test_srun_extra_args_override_and_append(self):
        argv = ["--srun", "--mem-per-cpu=16GB", "-J", "myjob"]
        assert parse_args(argv).srun == ["--mem-per-cpu=16GB", "-J", "myjob"]

    def test_srun_after_path(self):
        args = parse_args(["runs/sim", "--srun"])
        assert (args.srun, args.paths) == ([], [Path("runs/sim")])


class TestMainChaining:
    """main() chains: compile once -> per path: prepare (clean inside, after the input copy) -> run.
    --make without any preparing option only compiles (a bare path just locates MOCCA)."""

    @staticmethod
    def _run(argv, monkeypatch):
        order = []
        monkeypatch.setattr(moccarun, "resolve_mocca_src", lambda *a, **k: "src")
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: "me@example.org")
        monkeypatch.setattr(
            moccarun, "make_mocca", lambda *a, **k: order.append("make")
        )
        monkeypatch.setattr(
            moccarun, "clean_dir", lambda *a, **k: order.append("clean")
        )
        monkeypatch.setattr(moccarun, "moccarun", lambda *a, **k: order.append("run"))
        assert moccarun.main(argv) == 0
        return order

    def test_clean_inside_prepare_not_a_separate_step(self, tmp_path, monkeypatch):
        assert self._run(
            [str(tmp_path), "--make", "--clean", "--run"], monkeypatch
        ) == ["make", "run"]

    def test_make_alone_only_compiles(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path), "--make"], monkeypatch) == ["make"]

    def test_make_with_path_only_compiles(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path / "a"), "--make"], monkeypatch) == ["make"]

    def test_make_with_mocca_src_only_compiles(self, tmp_path, monkeypatch):
        assert self._run(
            [str(tmp_path), "--make", "--mocca-src", "x"], monkeypatch
        ) == ["make"]

    def test_make_then_run(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path), "--make", "--run"], monkeypatch) == [
            "make",
            "run",
        ]

    def test_make_with_partition_prepares(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path), "--make", "-p", "short"], monkeypatch) == [
            "make",
            "run",
        ]

    def test_default_only_prepares(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path)], monkeypatch) == ["run"]

    def test_clean_with_run(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path), "--clean", "all"], monkeypatch) == ["run"]

    def test_clean_skips_missing_dir(self, tmp_path, monkeypatch):
        assert self._run([str(tmp_path / "new"), "--clean"], monkeypatch) == ["run"]

    def test_make_needs_single_path(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(moccarun, "resolve_mocca_src", lambda *a, **k: "src")
        monkeypatch.setattr(
            moccarun, "make_mocca", lambda *a, **k: calls.append("make")
        )
        assert moccarun.main([str(tmp_path / "a"), str(tmp_path / "b"), "--make"]) == 1
        assert calls == []

    def test_grid_expands_paths_and_ini(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: "me@example.org")
        monkeypatch.setattr(
            moccarun,
            "moccarun",
            lambda path, *a, **k: calls.append((path.name, k["moccaini"])),
        )
        argv = [
            str(tmp_path),
            "--grid",
            '{"n": [1, 2], "w0": [3]}',
            "--moccaini",
            '{"fracb": 0.5}',
        ]
        assert moccarun.main(argv) == 0
        assert calls == [
            ("n=1_w0=3", {"fracb": 0.5, "n": 1, "w0": 3}),
            ("n=2_w0=3", {"fracb": 0.5, "n": 2, "w0": 3}),
        ]

    def test_grid_needs_single_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: "me@example.org")
        assert moccarun.main(["a", "b", "--grid", "{}"]) == 1

    def test_grid_overrides_moccaini(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: "me@example.org")
        monkeypatch.setattr(
            moccarun,
            "moccarun",
            lambda path, *a, **k: calls.append((path.name, k["moccaini"])),
        )
        argv = [
            str(tmp_path),
            "--grid",
            '{"n": [1, 2]}',
            "--moccaini",
            '{"n": 99, "fracb": 0.5}',
        ]
        assert moccarun.main(argv) == 0
        assert calls == [
            ("n=1", {"fracb": 0.5, "n": 1}),
            ("n=2", {"fracb": 0.5, "n": 2}),
        ]

    def test_error_returns_nonzero(self, tmp_path, monkeypatch):
        def fail(*a, **k):
            raise moccarun.MoccaError("boom")

        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: "me@example.org")
        monkeypatch.setattr(moccarun, "moccarun", fail)
        assert moccarun.main([str(tmp_path)]) == 1


class TestCleanDir:
    def test_removes_all_but_kept(self, tmp_path):
        (tmp_path / "mocca.ini").write_text("")
        (tmp_path / "out.dat").write_text("")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "x").write_text("")
        moccarun.clean_dir(tmp_path, keep=["mocca.ini"])
        assert [p.name for p in tmp_path.iterdir()] == ["mocca.ini"]


class _FakeProc:
    def __init__(self, returncode=0):
        self.returncode = returncode


class TestMakeMocca:
    """Tests for make_mocca() return-code and fresh-binary verification."""

    def test_compile_failure_exits(self, tmp_path, monkeypatch):
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: _FakeProc(1))
        with pytest.raises(moccarun.MoccaError):
            moccarun.make_mocca(tmp_path, opts=["clean"])

    def test_missing_binary_exits(self, tmp_path, monkeypatch):
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: _FakeProc(0))
        with pytest.raises(moccarun.MoccaError):
            moccarun.make_mocca(tmp_path, opts=["clean"])

    def test_stale_binary_exits(self, tmp_path, monkeypatch):
        (tmp_path / "mocca").write_text("")
        monkeypatch.setattr(moccarun, "run", lambda cmd, **k: _FakeProc(0))
        with pytest.raises(moccarun.MoccaError):
            moccarun.make_mocca(tmp_path, opts=["clean"])

    def test_fresh_binary_ok(self, tmp_path, monkeypatch):
        def fake_run(cmd, **k):
            (tmp_path / "mocca").write_text("binary")
            return _FakeProc(0)

        monkeypatch.setattr(moccarun, "run", fake_run)
        moccarun.make_mocca(tmp_path, opts=["clean"])

    def test_make_commands_run_in_src(self, tmp_path, monkeypatch):
        calls = []

        def fake_run(cmd, **k):
            calls.append((cmd, k["cwd"]))
            (tmp_path / "mocca").write_text("binary")
            return _FakeProc(0)

        monkeypatch.setattr(moccarun, "run", fake_run)
        moccarun.make_mocca(tmp_path, opts=["clean"])
        assert calls == [(["make", "clean"], tmp_path), (["make", "debug"], tmp_path)]

    def test_size_edits_params_h(self, tmp_path, monkeypatch):
        (tmp_path / "MOCCA").mkdir()
        params = tmp_path / "MOCCA" / "params.h"
        params.write_text(
            "      PARAMETER (NMAX=3276007,NBMAX3=1596002,NZONMA=20100,NSUPZO=400)\n"
        )

        def fake_run(cmd, **k):
            (tmp_path / "mocca").write_text("binary")
            return _FakeProc(0)

        monkeypatch.setattr(moccarun, "run", fake_run)
        moccarun.make_mocca(tmp_path, opts=["large"])
        assert params.read_text() == (
            "      PARAMETER (NMAX=5200000,NBMAX3=5200000,NZONMA=20100,NSUPZO=600)\n"
        )


class TestGridTargets:
    """Grid values: scalars/strings are one value, lists stay sequences."""

    def test_scalar_and_string_become_single_values(self, tmp_path):
        assert list(moccarun.grid_targets(tmp_path, '{"n": 100}')) == [
            (tmp_path / "n=100", {"n": 100})
        ]
        assert list(moccarun.grid_targets(tmp_path, '{"n": "ab"}')) == [
            (tmp_path / "n=ab", {"n": "ab"})
        ]

    def test_list_stays_multiple(self, tmp_path):
        assert [
            p.name for p, _ in moccarun.grid_targets(tmp_path, '{"n": [1, 2]}')
        ] == [
            "n=1",
            "n=2",
        ]

    def test_path_separators_are_sanitised(self, tmp_path):
        targets = list(moccarun.grid_targets(tmp_path, '{"n": ["a/b", "x y"]}'))
        assert [p.name for p, _ in targets] == ["n=a_b", "n=x_y"]
        assert all(p.parent == tmp_path for p, _ in targets)

    def test_non_object_rejected(self, tmp_path):
        with pytest.raises(moccarun.MoccaError, match="JSON object"):
            list(moccarun.grid_targets(tmp_path, "[1, 2]"))

    def test_unsupported_value_rejected(self, tmp_path):
        with pytest.raises(moccarun.MoccaError, match="unsupported value"):
            list(moccarun.grid_targets(tmp_path, '{"n": {"a": 1}}'))
