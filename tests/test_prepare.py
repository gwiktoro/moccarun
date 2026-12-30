import subprocess

import pytest

import moccarun

from .conftest import has

EMAIL = "me@example.org"


def prep(path, **kw):
    kw.setdefault("user_email", EMAIL)
    moccarun.moccarun(path, **kw)


@pytest.fixture
def calls(monkeypatch):
    """record every command; sbatch and ./mocca are faked, everything else (git) runs"""
    recorded = []
    real = moccarun.run

    def spy(cmd, **k):
        recorded.append(cmd)
        if cmd[0] in ("sbatch", "./mocca"):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b"Submitted batch job 1", stderr=b""
            )
        return real(cmd, **k)

    monkeypatch.setattr(moccarun, "run", spy)
    return recorded


class TestDefaultPrepare:
    def test_new_dir_gets_defaults_and_binary(self, project):
        sim = project.runs / "sim"
        prep(sim)
        assert (sim / "mocca").read_text() == "binary"
        assert "n = 1000, 500" in (sim / "mocca.ini").read_text()
        assert (sim / "mocca.slurm").is_file()

    def test_slurm_job_name_mail_and_command(self, project):
        sim = project.runs / "sim"
        prep(sim)
        slurm = (sim / "mocca.slurm").read_text()
        assert "#SBATCH -J sim\n" in slurm
        assert (
            f"\n#SBATCH --mail-user={EMAIL}\n" in slurm
        )  # was commented out (##) in the template
        assert "\n./mocca > zzz\n" in slurm

    def test_slurm_without_partition_keeps_template_limits(self, project):
        sim = project.runs / "sim"
        prep(sim)
        slurm = (sim / "mocca.slurm").read_text()
        assert "--time=336:00:00" in slurm and "-p long" in slurm
        assert "runmaxcpu = 0" in (sim / "mocca.ini").read_text()

    @pytest.mark.parametrize(
        "partition, time, mem, runmaxcpu",
        [
            ("short", "36:00:00", "2999MB", 1944),
            ("long", "336:00:00", "2999MB", 18144),
            ("bigmem", "168:00:00", "5999MB", 9072),
        ],
    )
    def test_partition(self, project, partition, time, mem, runmaxcpu):
        sim = project.runs / "sim"
        prep(sim, partition=partition)
        slurm = (sim / "mocca.slurm").read_text()
        assert f"#SBATCH --time={time}\n" in slurm
        assert f"#SBATCH --mem-per-cpu={mem}\n" in slurm
        assert f"#SBATCH -p {partition}\n" in slurm
        assert f"runmaxcpu = {runmaxcpu}\n" in (sim / "mocca.ini").read_text()

    def test_explicit_runmaxcpu_wins_over_partition(self, project):
        sim = project.runs / "sim"
        prep(sim, partition="short", moccaini={"runmaxcpu": 5})
        assert "runmaxcpu = 5\n" in (sim / "mocca.ini").read_text()

    def test_escape_bin_restart(self, project):
        sim = project.runs / "sim"
        prep(sim, escape_bin_restart=True)
        assert (
            "./mocca --escape-bin-restart > zzz-escape-bin-restart"
            in (sim / "mocca.slurm").read_text()
        )

    def test_moccaini_keeps_comments_and_edits_only_active_key(self, project):
        sim = project.runs / "sim"
        prep(sim, moccaini={"n": 7, "fracb": 0.5})
        ini = (sim / "mocca.ini").read_text()
        assert "n = 7  # trailing comment\n" in ini and "fracb = 0.5\n" in ini
        assert "# fracb = 0.1\n" in ini and "# comment about n\n" in ini

    def test_moccaini_unknown_key(self, project):
        with pytest.raises(moccarun.MoccaError, match="nokey"):
            prep(project.runs / "sim", moccaini={"nokey": 1})

    def test_moccaini_commented_key_not_editable(self, project):
        (project.src / "mocca-default-2pop.ini").write_text("# only = 1\n")
        with pytest.raises(moccarun.MoccaError):
            prep(project.runs / "sim", moccaini={"only": 2})

    def test_moccaini_normalizes_spacing_and_keeps_comment(self, project):
        sim = project.runs / "sim"
        prep(sim, moccaini={"n": "2000,500"})
        assert "n = 2000, 500  # trailing comment\n" in (sim / "mocca.ini").read_text()

    def test_moccaini_no_changes_logged(self, project, log):
        sim = project.runs / "sim"
        prep(sim, moccaini={"n": 7})
        log.clear()
        prep(sim, moccaini={"n": 7})
        assert has(log, "INFO", "no changes")
        assert "n = 7  # trailing comment\n" in (sim / "mocca.ini").read_text()

    def test_default_ini_tcomp_not_below_limit(self, project, log):
        prep(
            project.runs / "sim", partition="short"
        )  # tcomp = 20160 > runmaxcpu = 1944
        assert not has(log, "WARNING", "tcomp")


class TestSetMoccaini:
    def test_preserves_untouched_lines_and_crlf(self, tmp_path):
        path = tmp_path / "mocca.ini"
        original = b"[Technical]\r\n  tcomp = 20160.0  # keep\r\nn=1000,500 # c\r\nkeep = 1   # weird\r\n"
        path.write_bytes(original)
        moccarun.set_moccaini(path, n="2000,500")
        assert path.read_bytes() == (
            b"[Technical]\r\n  tcomp = 20160.0  # keep\r\n"
            b"n = 2000, 500  # c\r\nkeep = 1   # weird\r\n"
        )

    def test_no_write_when_empty_or_unchanged(self, tmp_path):
        path = tmp_path / "mocca.ini"
        path.write_bytes(b"n=1000,500 # c\n")
        before = path.stat().st_mtime_ns
        moccarun.set_moccaini(path)
        moccarun.set_moccaini(path, n="1000, 500")
        assert path.read_bytes() == b"n=1000,500 # c\n"
        assert path.stat().st_mtime_ns == before

    def test_missing_key_is_an_error(self, tmp_path):
        path = tmp_path / "mocca.ini"
        path.write_text("[Technical]\ntcomp = 1\n")
        with pytest.raises(moccarun.MoccaError, match="nokey"):
            moccarun.set_moccaini(path, nokey="1")


class TestMakeAlone:
    @staticmethod
    def _stub_compile(monkeypatch, project):
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: EMAIL)
        monkeypatch.setattr(moccarun, "resolve_mocca_src", lambda *a, **k: project.src)
        monkeypatch.setattr(moccarun, "make_mocca", lambda *a, **k: None)

    def test_make_alone_creates_nothing(self, project, monkeypatch, log):
        self._stub_compile(monkeypatch, project)
        sim = project.runs / "sim"
        assert moccarun.main([str(sim), "--make"]) == 0
        assert not sim.exists()
        assert has(log, "INFO", "nothing to prepare")

    def test_make_with_run_prepares(self, project, calls, monkeypatch):
        self._stub_compile(monkeypatch, project)
        sim = project.runs / "sim"
        assert moccarun.main([str(sim), "--make", "--run"]) == 0
        assert (sim / "mocca").is_file()
        assert (sim / "mocca.ini").is_file()


class TestTcompWarning:
    @staticmethod
    def _sim(project, ini):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "mocca.ini").write_text(ini)
        (sim / "mocca.slurm").write_text("#SBATCH -J x\n./mocca > zzz\n")
        return sim

    @staticmethod
    def _ini(tcomp="500.0", runmaxcpu="0"):
        return f"[A]\ntcomp = {tcomp}\nrunmaxcpu = {runmaxcpu}\n"

    def test_tcomp_below_runmaxcpu_warns(self, project, log):
        prep(self._sim(project, self._ini()), partition="short")
        assert has(log, "WARNING", "tcomp = 500")

    def test_tcomp_below_partition_limit_warns_when_runmaxcpu_zero(self, project, log):
        prep(
            self._sim(project, self._ini()),
            partition="short",
            moccaini={"runmaxcpu": 0},
        )
        assert has(log, "WARNING", "partition limit")

    def test_no_warning_without_partition(self, project, log):
        prep(self._sim(project, self._ini()))
        assert not has(log, "WARNING", "tcomp")

    def test_no_warning_when_tcomp_above_limit(self, project, log):
        prep(self._sim(project, self._ini(tcomp="99999")), partition="short")
        assert not has(log, "WARNING", "tcomp")

    def test_no_warning_when_tcomp_absent(self, project, log):
        prep(self._sim(project, "[A]\nrunmaxcpu = 0\n"), partition="short")
        assert not has(log, "WARNING", "tcomp")

    def test_moccaini_tcomp_overrides_and_silences(self, project, log):
        prep(
            self._sim(project, self._ini()),
            partition="short",
            moccaini={"tcomp": 99999},
        )
        assert not has(log, "WARNING", "tcomp")


class TestExistingConfigs:
    def test_existing_configs_untouched(self, project):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "mocca.ini").write_text("[A]\nmine = 1\n")
        (sim / "mocca.slurm").write_text("#SBATCH -J x\n./mocca > zzz\n")
        prep(sim)
        assert (sim / "mocca.ini").read_text() == "[A]\nmine = 1\n"
        assert (
            "#SBATCH -J sim\n" in (sim / "mocca.slurm").read_text()
        )  # patched, not replaced

    def test_only_missing_file_created(self, project):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "mocca.ini").write_text("[A]\nmine = 1\n")
        prep(sim)
        assert (sim / "mocca.ini").read_text() == "[A]\nmine = 1\n"
        assert (sim / "mocca.slurm").is_file()

    def test_updates_apply_to_existing_config(self, project):
        sim = project.runs / "sim"
        prep(sim)
        prep(sim, moccaini={"n": 3}, partition="short")
        ini = (sim / "mocca.ini").read_text()
        assert "n = 3  # trailing comment\n" in ini and "runmaxcpu = 1944\n" in ini


class TestFrom:
    @pytest.fixture
    def ref(self, tmp_path):
        ref = tmp_path / "ref"
        ref.mkdir()
        (ref / "mocca.ini").write_text("[A]\nn = 5\n")
        (ref / "mocca.slurm").write_text("#SBATCH -J r\n./mocca > zzz\n")
        (ref / "binary_nbody.dat").write_text("b")
        (ref / "single_nbody.dat").write_text("s")
        (ref / "mocca").write_text("REF BINARY")
        return ref

    def test_overwrites_existing_and_copies_nbody(self, project, ref):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "mocca.ini").write_text("[A]\nn = 1\n")
        prep(sim, ref_dir=ref)
        assert (sim / "mocca.ini").read_text() == "[A]\nn = 5\n"
        assert (sim / "binary_nbody.dat").read_text() == "b"
        assert (sim / "single_nbody.dat").read_text() == "s"

    def test_binary_never_from_ref(self, project, ref):
        sim = project.runs / "sim"
        prep(sim, ref_dir=ref)
        assert (sim / "mocca").read_text() == "binary"  # from mocca/src

    def test_moccaini_applied_after_from(self, project, ref):
        sim = project.runs / "sim"
        prep(sim, ref_dir=ref, moccaini={"n": 7})
        assert (sim / "mocca.ini").read_text() == "[A]\nn = 7\n"

    def test_clean_runs_after_from_copy(self, project, ref):
        sim = project.runs / "sim"
        prep(sim, ref_dir=ref, clean="all")
        assert (sim / "mocca.ini").read_text() == "[A]\nn = 5\n"  # kept
        assert (
            "#SBATCH -J sim\n./mocca > zzz\n" in (sim / "mocca.slurm").read_text()
        )  # job name reset to dir name
        assert not (
            sim / "binary_nbody.dat"
        ).exists()  # from ref, then removed by clean
        assert not (sim / "single_nbody.dat").exists()
        assert (sim / "mocca").read_text() == "binary"  # binary copied after clean

    def test_clean_removes_stale_outputs_after_copy(self, project, ref):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "zzz").write_text("out")
        prep(sim, ref_dir=ref, clean="outputs")
        assert not (sim / "zzz").exists()
        assert (
            sim / "binary_nbody.dat"
        ).read_text() == "b"  # outputs mode keeps data files

    def test_keep_binary_with_from_copies_no_binary(self, project, ref):
        sim = project.runs / "sim"
        prep(sim, ref_dir=ref, keep_mocca_binary=True)
        assert not (sim / "mocca").exists()

    def test_ref_without_configs(self, project, tmp_path):
        with pytest.raises(moccarun.MoccaError, match="--from"):
            prep(project.runs / "sim", ref_dir=tmp_path)

    def test_from_needs_no_mocca_src_when_keeping_binary(self, tmp_path, ref):
        """no git/MOCCA lookup at all when nothing is taken from MOCCA's src/"""
        sim = tmp_path / "sim"
        prep(sim, ref_dir=ref, keep_mocca_binary=True)
        assert (sim / "mocca.ini").is_file()


class TestBinary:
    def test_keep_mocca_binary_leaves_existing_binary(self, project):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "mocca").write_text("old")
        prep(sim, keep_mocca_binary=True)
        assert (sim / "mocca").read_text() == "old"

    def test_default_overwrites_existing_binary(self, project):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        (sim / "mocca").write_text("old")
        prep(sim)
        assert (sim / "mocca").read_text() == "binary"

    def test_binary_picked_up_after_recompile(self, project):
        sim = project.runs / "sim"
        prep(sim)
        (project.src / "mocca").write_text("rebuilt")
        prep(sim)
        assert (sim / "mocca").read_text() == "rebuilt"

    def test_mocca_binary_override(self, project, tmp_path):
        custom = tmp_path / "custom_mocca"
        custom.write_text("custom")
        sim = project.runs / "sim"
        prep(sim, mocca_binary=custom)
        assert (sim / "mocca").read_text() == "custom"

    def test_mocca_src_override_for_defaults_and_binary(self, tmp_path, project):
        from .conftest import make_mocca_repo

        other = tmp_path / "other_mocca"
        other.mkdir()
        other_src = make_mocca_repo(other)
        (other_src / "mocca").write_text("other binary")
        sim = tmp_path / "elsewhere" / "sim"  # not inside any git repo
        prep(sim, mocca_src=other_src)
        assert (sim / "mocca").read_text() == "other binary"

    def test_missing_binary_in_src(self, project):
        (project.src / "mocca").unlink()
        with pytest.raises(moccarun.MoccaError, match="binary not found"):
            prep(project.runs / "sim")


class TestExecutionModes:
    def test_no_sbatch_by_default(self, project, calls):
        prep(project.runs / "sim")
        assert not any(c[0] in ("sbatch", "./mocca") for c in calls)

    def test_local_run_without_run_does_nothing(self, project, calls):
        prep(project.runs / "sim", local_run=True, wait=True)
        assert not any(c[0] in ("sbatch", "./mocca") for c in calls)

    def test_run_submits(self, project, calls):
        prep(project.runs / "sim", run_sim=True)
        assert ["sbatch", "mocca.slurm"] in calls

    def test_run_wait(self, project, calls):
        prep(project.runs / "sim", run_sim=True, wait=True)
        assert ["sbatch", "--wait", "mocca.slurm"] in calls

    def test_run_local(self, project, calls):
        prep(project.runs / "sim", run_sim=True, local_run=True)
        assert ["./mocca"] in calls and not any(c[0] == "sbatch" for c in calls)

    def test_run_without_binary_fails(self, project, calls):
        with pytest.raises(moccarun.MoccaError, match="no mocca binary"):
            prep(project.runs / "sim", run_sim=True, keep_mocca_binary=True)


class TestEmailOptionality:
    @staticmethod
    def _no_email(monkeypatch):
        def no_email(e=None):
            raise moccarun.MoccaError("No email provided")

        monkeypatch.setattr(moccarun, "get_user_email", no_email)

    def test_prepare_without_email_warns_and_keeps_commented_line(
        self, project, calls, monkeypatch, log
    ):
        self._no_email(monkeypatch)
        sim = project.runs / "sim"
        assert moccarun.main([str(sim)]) == 0
        assert "##SBATCH --mail-user" in (sim / "mocca.slurm").read_text()
        assert has(log, "WARNING", "leaving --mail-user unchanged")
        assert not any(c[0] == "sbatch" for c in calls)

    def test_run_no_slurm_without_email_runs_locally(
        self, project, calls, monkeypatch, log
    ):
        self._no_email(monkeypatch)
        sim = project.runs / "sim"
        assert moccarun.main([str(sim), "--run-no-slurm"]) == 0
        assert ["./mocca"] in calls and not any(c[0] == "sbatch" for c in calls)
        assert has(log, "INFO", "run locally")

    def test_submit_without_email_is_an_error(self, project, calls, monkeypatch, log):
        self._no_email(monkeypatch)
        sim = project.runs / "sim"
        assert moccarun.main([str(sim), "--run"]) == 1
        assert has(log, "ERROR", "No email provided")
        assert not any(c[0] in ("sbatch", "./mocca") for c in calls)


class TestValidationErrors:
    def test_bad_slurm_path_is_a_mocca_error(self, project):
        with pytest.raises(moccarun.MoccaError, match="Not a mocca slurm file"):
            moccarun.set_moccaslurm(project.runs / "missing.slurm")

    def test_unknown_make_option_is_a_mocca_error(self, project):
        with pytest.raises(moccarun.MoccaError, match="Unknown options"):
            moccarun.make_mocca(project.src, opts=["bogus"])


class TestRunJobName:
    """--run -J NAME: {f} (simulation dir name) and {d} (0-based global counter)."""

    @staticmethod
    def _main(monkeypatch, argv):
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: EMAIL)
        return moccarun.main(argv)

    def test_template(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--run", "-J", "job_{f}_{d}"]) == 0
        assert "#SBATCH -J job_sim_0\n" in (sim / "mocca.slurm").read_text()
        assert ["sbatch", "mocca.slurm"] in calls

    def test_plain_name(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--run", "-J", "myjob"]) == 0
        assert "#SBATCH -J myjob\n" in (sim / "mocca.slurm").read_text()

    def test_name_with_space_is_quoted(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--run", "-J", "my job"]) == 0
        slurm = (sim / "mocca.slurm").read_text()
        assert "#SBATCH -J 'my job'\n" in slurm
        assert "\n#SBATCH --mail-user" in slurm  # no injected directive

    def test_dot_path_uses_resolved_dir_name(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        sim.mkdir(parents=True)
        monkeypatch.chdir(sim)
        assert self._main(monkeypatch, [".", "--run", "-J", "job_{f}"]) == 0
        assert "#SBATCH -J job_sim\n" in (sim / "mocca.slurm").read_text()

    def test_wait_before_submit(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--wait", "--run"]) == 0
        assert ["sbatch", "--wait", "mocca.slurm"] in calls

    def test_counter_increments_over_paths(self, project, calls, monkeypatch):
        a, b = project.runs / "a", project.runs / "b"
        assert self._main(monkeypatch, [str(a), str(b), "--run", "-J", "x_{d}"]) == 0
        assert "#SBATCH -J x_0\n" in (a / "mocca.slurm").read_text()
        assert "#SBATCH -J x_1\n" in (b / "mocca.slurm").read_text()

    def test_counter_increments_over_grid(self, project, calls, monkeypatch):
        base = project.runs / "grid"
        argv = [str(base), "--grid", '{"n": [1, 2]}', "--run", "-J", "g_{d}"]
        assert self._main(monkeypatch, argv) == 0
        assert "#SBATCH -J g_0\n" in (base / "n=1" / "mocca.slurm").read_text()
        assert "#SBATCH -J g_1\n" in (base / "n=2" / "mocca.slurm").read_text()

    def test_bad_template(self, project, calls, monkeypatch, log):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--run", "-J", "bad_{x}"]) == 1
        assert has(log, "ERROR", "bad --submit job name template")


class TestSubmitSbatchLines:
    @staticmethod
    def _main(monkeypatch, argv):
        monkeypatch.setattr(moccarun, "get_user_email", lambda e=None: EMAIL)
        return moccarun.main(argv)

    def test_raw_overrides_template_line(self, project, calls, monkeypatch, log):
        sim = project.runs / "sim"
        argv = [str(sim), "--run", "-J", "myjob", "--time=1:00:00"]
        assert self._main(monkeypatch, argv) == 0
        slurm = (sim / "mocca.slurm").read_text()
        assert "#SBATCH -J myjob\n" in slurm
        assert "#SBATCH --time=1:00:00\n" in slurm
        assert "#SBATCH --time=336:00:00\n" not in slurm
        assert has(log, "INFO", "#SBATCH --time=1:00:00")

    def test_raw_wins_over_partition(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        argv = [str(sim), "-p", "short", "--run", "--time=1:00:00"]
        assert self._main(monkeypatch, argv) == 0
        slurm = (sim / "mocca.slurm").read_text()
        assert "#SBATCH -p short\n" in slurm
        assert "#SBATCH --time=1:00:00\n" in slurm
        assert "#SBATCH --mem-per-cpu=2999MB\n" in slurm

    def test_raw_mail_user_skips_detection(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        monkeypatch.setattr(
            moccarun,
            "get_user_email",
            lambda e=None: pytest.fail("should not be called"),
        )
        assert (
            self._main(monkeypatch, [str(sim), "--run", "--mail-user=raw@example.org"])
            == 0
        )
        assert (
            "#SBATCH --mail-user=raw@example.org\n" in (sim / "mocca.slurm").read_text()
        )

    def test_commented_line_is_updated(self, project, calls, monkeypatch):
        sim = project.runs / "sim"
        assert (
            self._main(monkeypatch, [str(sim), "--run", "--mail-user=new@example.org"])
            == 0
        )
        slurm = (sim / "mocca.slurm").read_text()
        assert "#SBATCH --mail-user=new@example.org\n" in slurm
        assert "##SBATCH --mail-user" not in slurm

    def test_missing_line_is_an_error(self, project, calls, monkeypatch, log):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--run", "-w", "node"]) == 1
        assert has(log, "ERROR", "no #SBATCH line for -w")
        assert "-w node" not in (sim / "mocca.slurm").read_text()

    def test_exact_key_only(self, project, calls, monkeypatch, log):
        sim = project.runs / "sim"
        assert self._main(monkeypatch, [str(sim), "--run", "--job-name=myjob"]) == 1
        assert has(log, "ERROR", "no #SBATCH line for --job-name")
