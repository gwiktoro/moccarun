#!/usr/bin/env python3

import getpass
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from argparse import ArgumentParser, ArgumentTypeError, REMAINDER
from functools import cache
from importlib.metadata import PackageNotFoundError, version as dist_version
from itertools import product
from pathlib import Path

from loguru import logger

try:  # the installed distribution (setuptools-scm derives it from git tags)
    __VERSION__ = dist_version("moccarun")
except PackageNotFoundError:  # not installed: a plain source checkout
    __VERSION__ = "unknown"

# Code map: constants/errors -> helpers -> MOCCA discovery -> file editors ->
# SLURM commands -> standalone tools -> preparation/execution -> CLI parsing -> main().

# Name of the MOCCA git repository (last component of a remote URL, e.g. .../mocca/mocca.git)
MOCCA_REPO_NAME = "mocca"

# Paths (relative to src/) that must be tracked by git in the MOCCA repository.
# Together with the repository name they identify a MOCCA checkout: the files
# alone (e.g. a mocca.slurm) can exist anywhere.
MOCCA_SRC_TRACKED = (
    "makefile",
    "MOCCA/montcarl.f",
    "MOCCA/input.f",
    "MOCCA/version.f",
    "MOCCA/params.h",
    "mocca-default-1pop.ini",
    "mocca-default-2pop.ini",
    "mocca.slurm",
    "bse",
    "fewbody",
    "iniparser",
    "marsene",
)

# Default simulation inputs: name in simulation dir -> name in MOCCA src/
DEFAULT_INPUTS = {"mocca.ini": "mocca-default-2pop.ini", "mocca.slurm": "mocca.slurm"}

MOCCA_SIZES = {"small", "large"}
MOCCA_MAKE_OPTS = MOCCA_SIZES | {"clean"}
CLEAN_MODES = {
    "all": ["mocca.ini", "mocca.slurm"],
    "outputs": ["mocca", "mocca.ini", "mocca.slurm", "binary_nbody.dat", "single_nbody.dat"],
}

# partition -> (--time, --mem-per-cpu, hours)
PARTITIONS = {
    "short": ("36:00:00", "2999MB", 36),
    "long": ("336:00:00", "2999MB", 336),
    "bigmem": ("168:00:00", "5999MB", 168),
}
# fraction of the partition's time limit (in minutes) at which MOCCA stops gently (for restarts)
RUNMAXCPU_FRAC = 0.9

# queue listing: only the current user's jobs, with a wide job-name column (%.48j)
SQUEUE_FORMAT = "%.8i %.9P %.48j %.12u %.8T %.12M %.12l %.6D %R"
# allocation requested by --srun: nodes, job name (-J), resources, node (-w), interactive bash
SRUN_NODES = ["-N", "1"]
SRUN_RES = ["--mem-per-cpu=8GB", "-p", "bigmem"]
SRUN_SHELL = ["--pty", "bash"]

# params.h limits: size -> (NMAX, NBMAX3, NSUPZO)
PARAMS_H_SIZES = {"small": (2200000, 2200000, 400), "large": (5200000, 5200000, 600)}

SOURCE_SUFFIXES = {".f", ".f90", ".f95", ".f03", ".f08", ".h"}

# argparse dest -> option name, for the dests argparse renames
OPTION_NAMES = {"ref_dir": "from", "keep_mocca_binary": "keep-mocca-binary"}

# --submit values that are job-name templates ({f} and {d} are expanded)
JOB_NAME_KEYS = {"-J", "--job-name"}


class MoccaError(ValueError):
    """User-facing error: reported by main() without a traceback."""


def fix_path(path: str | Path) -> Path:
    """ensure that the path is Path() class and is absolute"""

    return Path(path).expanduser().absolute()


def run(cmd: str | list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run subprocess command

    A `str` command is run through the shell, a list is run directly.
    capture_output=True if not specified in kwargs.

    Args
        cmd (str | list): command to run
        **kwargs : passed to subprocess.run()
    Returns
        subprocess.CompletedProcess
    """
    kwargs.setdefault("shell", isinstance(cmd, str))
    kwargs.setdefault("capture_output", True)

    logger.debug(f"run {cmd=} {kwargs=}")
    return subprocess.run(cmd, **kwargs)


def git(*args, cwd) -> str | None:
    """stdout of a git command run in `cwd`, None on failure"""
    p = run(["git", "-C", str(cwd), *args])
    return p.stdout.decode().strip() if p.returncode == 0 else None


def git_user_email() -> str | None:
    try:
        p = run(["git", "config", "--get", "user.email"])
    except OSError:
        return None
    return p.stdout.decode().strip() or None if p.returncode == 0 else None


def get_user_email(cli_email: str | None = None) -> str:
    """Get user email for SLURM notifications.

    Priority: CLI arg > MOCCARUN_EMAIL env > git config user.email > EMAIL env
    """
    if cli_email:
        logger.info(f"email for SLURM notifications: {cli_email} (--user-email)")
        return cli_email

    if env_email := os.environ.get("MOCCARUN_EMAIL"):
        logger.info(f"email for SLURM notifications: {env_email} (MOCCARUN_EMAIL)")
        return env_email

    if email := git_user_email():
        logger.info(f"email for SLURM notifications: {email} (git config user.email)")
        return email
    logger.warning("no email in git config (user.email), trying the EMAIL env var")

    if system_email := os.environ.get("EMAIL"):
        logger.info(f"email for SLURM notifications: {system_email} (EMAIL)")
        return system_email

    raise MoccaError(
        "No email provided. Set --user-email, MOCCARUN_EMAIL env var, "
        "configure git (git config --global user.email), or set EMAIL env var."
    )


def optional_user_email(cli_email: str | None = None) -> str | None:
    """Email for a run without submission; a missing one is only a warning."""
    try:
        return get_user_email(cli_email)
    except MoccaError:
        logger.warning("no email found; leaving --mail-user unchanged (nothing will be submitted)")
        return None


def clean_dir(path, keep=None):
    """Cleans the target directory from all files except those specified in `keep`"""

    path = fix_path(path)
    keep = keep or []

    doomed = sorted(item for item in path.iterdir() if item.name not in keep)
    logger.warning(f"cleaning {path}: removing {len(doomed)} item(s), keeping {keep}")
    for item in doomed:
        logger.debug(f"removing {item}")
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()


def remote_repo_names(repo) -> set[str]:
    """Repository names from the URLs of all git remotes (".../mocca/mocca.git" -> "mocca")"""
    out = git("config", "--get-regexp", r"^remote\..*\.url$", cwd=repo) or ""
    urls = (line.split(maxsplit=1)[1] for line in out.splitlines() if " " in line)
    return {re.split(r"[/:]", u.rstrip("/").removesuffix(".git"))[-1] for u in urls}


def validate_mocca_src(src) -> Path:
    """Verify that `src` is the src/ directory of the MOCCA git repository.

    Checks, in order:
    - the parent of `src` is the root of its own git repository (not e.g. an
      uninitialized submodule or a plain subdirectory of another repository);
    - that repository is named `MOCCA_REPO_NAME` on a git remote;
    - MOCCA-specific files (`MOCCA_SRC_TRACKED`) are tracked by git in `src`, and
      the makefile has the `mocca` target.

    Returns:
        the validated src path

    Raises:
        MoccaError: if any check fails
    """
    src = fix_path(src)
    repo = src.parent

    if not src.is_dir():
        raise MoccaError(f"not a directory: {src}")

    toplevel = git("rev-parse", "--show-toplevel", cwd=repo)
    if toplevel is None or Path(toplevel).resolve() != repo.resolve():
        raise MoccaError(
            f"{repo} is not a git repository root "
            "(uninitialized submodule? try: git submodule update --init)"
        )

    if MOCCA_REPO_NAME not in (names := remote_repo_names(repo)):
        raise MoccaError(
            f"{repo} is not the MOCCA repository: no git remote named "
            f"'{MOCCA_REPO_NAME}' (remote repository names: {sorted(names) or 'none'})"
        )

    tracked = (git("ls-files", "--", *MOCCA_SRC_TRACKED, cwd=src) or "").splitlines()
    missing = [
        f for f in MOCCA_SRC_TRACKED if not any(t == f or t.startswith(f + "/") for t in tracked)
    ]
    if missing:
        raise MoccaError(f"{src} is not MOCCA's src directory: not tracked by git: {missing}")

    if not re.search(r"^mocca\s*:", (src / "makefile").read_text(errors="replace"), re.M):
        raise MoccaError(f"{src}/makefile has no 'mocca' target")

    for f in DEFAULT_INPUTS.values():  # tracked, but may be deleted in the working tree
        if not (src / f).is_file():
            raise MoccaError(f"{src / f} not found")

    return src


def find_mocca_src_path(path=None) -> Path:
    """Find the MOCCA src/ directory: <git-root>/mocca/src, else <git-root>/src

    <git-root>/mocca/src is for a project containing MOCCA (e.g. as a submodule) and
    takes precedence; <git-root>/src is for MOCCA's own repository.
    The git root is that of `path` (default: current directory); `path` may not exist yet.

    Raises:
        MoccaError: if not in a git repository or no candidate is MOCCA's src
    """
    start = fix_path(path or Path.cwd())
    start = next(p for p in (start, *start.parents) if p.is_dir())

    root = git("rev-parse", "--show-toplevel", cwd=start)
    if root is None:
        raise MoccaError(f"{start} is not in a git repository; use --mocca-src")

    errors = []
    for candidate in (Path(root) / "mocca" / "src", Path(root) / "src"):
        try:
            return validate_mocca_src(candidate)
        except MoccaError as e:
            errors.append(f"{candidate}: {e}")
    raise MoccaError("MOCCA src not found:\n  " + "\n  ".join(errors))


def resolve_mocca_src(explicit=None, path=None) -> Path:
    """`--mocca-src` if given, otherwise <git-root>/mocca/src; always validated"""
    return validate_mocca_src(explicit) if explicit else find_mocca_src_path(path)


def resolve_mocca_binary(binary: Path) -> Path:
    """`--mocca-binary` may be the binary itself or a directory containing `mocca`"""
    binary = fix_path(binary)
    if binary.is_dir():
        binary /= "mocca"
    if not binary.is_file():
        raise MoccaError(f"mocca binary not found: {binary}")
    return binary


def format_ini_value(value):
    """normalize a value for mocca.ini: one space after each comma"""
    return ", ".join(part.strip() for part in str(value).split(","))


def _strip_jsonc_comments(text):
    """remove // and /* */ comments outside strings (JSONC)"""
    out, i, n = [], 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
            elif c == '"':
                in_str = False
                i += 1
            else:
                i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif c == "/" and text[i + 1 : i + 2] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "/" and text[i + 1 : i + 2] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def parse_moccaini(text):
    """--moccaini value: a JSON object or key=value;key2=value2 (values are strings)"""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            try:
                parsed = json.loads(_strip_jsonc_comments(stripped))
            except json.JSONDecodeError as e:
                raise ValueError(f"not a valid JSON object: {e}") from e
        if not isinstance(parsed, dict):
            raise ValueError('JSON must be an object like {"n": 7}')
        return parsed
    if "=" in stripped:
        result = {}
        for part in stripped.split(";"):
            part = part.strip()
            if not part:
                continue
            k, sep, v = part.partition("=")
            if not sep or not k.strip():
                raise ValueError(f"expected key=value, got: {part!r}")
            result[k.strip()] = v.strip()
        return result
    raise ValueError(f"not a JSON object or key=value list: {stripped[:50]!r}")


def moccaini_arg(arg):
    """argparse type for --moccaini: JSON, @file.json[.c] or key=value;..."""
    if not arg.startswith("@"):
        return parse_moccaini(arg)
    try:
        text = Path(arg[1:]).read_text()
    except OSError as e:
        raise ValueError(f"cannot read {arg[1:]}: {e}") from e
    return parse_moccaini(text)


def _warn_tcomp(ini_path, partition):
    """tcomp below the effective CPU limit: MOCCA would stop before the partition is used up

    Warns only when `partition` is given and the ini has a `tcomp` line; the limit is
    `runmaxcpu` (from the final ini, 0 if unset) or the partition's max time when 0
    """
    if partition is None:
        return
    text = ini_path.read_text()
    values = {}
    for key in ("tcomp", "runmaxcpu"):
        m = re.search(rf"^{key}[ \t]*=[ \t]*([^#\s][^#]*?)[ \t]*(#.*)?$", text, re.M)
        if m is None:
            continue
        try:
            values[key] = float(m.group(1).strip())
        except ValueError:
            pass
    tcomp = values.get("tcomp")
    if tcomp is None:
        return
    limit = PARTITIONS[partition][2] * 60
    runmaxcpu = values.get("runmaxcpu", 0.0)
    if runmaxcpu > 0:
        limit = min(runmaxcpu, limit)
    if tcomp < limit:
        what = "runmaxcpu" if runmaxcpu > 0 else "partition limit"
        logger.warning(
            f"{ini_path}: tcomp = {tcomp:g} min is below the {what} ({limit:g} min): "
            "MOCCA will stop before the partition time is used up"
        )


def set_moccaini(path, **kwargs):
    """make changes to mocca.ini file, keeping all comments

    Args:
        path (Path | str): path to mocca.ini file
        kwargs: key and values to update

    Raises:
        MoccaError: if a key is not set (or only commented out) in the file
    """

    path = fix_path(path)
    text = path.read_text()

    changed, already = [], 0
    for k, v in kwargs.items():
        pattern = re.compile(
            rf"^(?P<pre>{re.escape(k)}[ \t]*=[ \t]*)(?P<val>[^#\s][^#]*?)"
            r"(?P<comment>[ \t]*#.*)?[ \t]*$",
            re.M,
        )
        if (m := pattern.search(text)) is None:
            raise MoccaError(f"key not found in {path}: {k}")
        old, new = m.group("val").strip(), format_ini_value(v)
        logger.debug(f"mocca.ini: {k} = {old} -> {new}")
        if format_ini_value(old) == new:
            already += 1
            continue
        changed.append(f"{k} = {old} -> {new}")
        comment = m.group("comment")
        line = f"{k} = {new}  {comment.strip()}" if comment else f"{k} = {new}"
        text = text[: m.start()] + line + text[m.end() :]
    if changed:
        logger.info(f"mocca.ini: {', '.join(changed)}")
    elif already:
        logger.info("mocca.ini: no changes")

    path.write_text(text)


def sbatch_line_pattern(key):
    """regex matching an existing #SBATCH line for `key` (commented lines included)"""
    return re.compile(
        rf"^(?P<prefix>#+)SBATCH[ \t]+{re.escape(key)}(?=[ \t=]|$)(?P<rest>.*)$",
        re.M,
    )


def sbatch_line(key, value, sep) -> str:
    """one #SBATCH directive for a parsed --submit argument"""
    if value is None:
        return f"#SBATCH {key}"
    if sep == "=" and key.startswith("--"):
        return f"#SBATCH {key}={shlex.quote(value)}"
    return f"#SBATCH {key} {shlex.quote(value)}"


def set_moccaslurm(
    path,
    job_name=None,
    mail_user=None,
    partition=None,
    escape_bin_restart=False,
    sbatch_args=(),
):
    """updates the mocca.slurm file

    Args:
        path (Path | str): path to mocca.slurm file
        job_name (str): job name
        mail_user (str): notification email (also uncomments the line if needed)
        partition (str): one of PARTITIONS; sets partition, time limit and memory
        escape_bin_restart (bool): run MOCCA in the escapers' restart mode
        sbatch_args (iterable): (key, value, separator) raw sbatch arguments; each
            must match an existing #SBATCH line and is applied last (so it overrides
            the named options above)

    Raises:
        MoccaError: if a raw sbatch option has no matching #SBATCH line
    """

    path = fix_path(path)
    if not path.is_file() or path.name != "mocca.slurm":
        raise MoccaError(f"Not a mocca slurm file! {path=}")

    subs = []  # (regex, new line)
    if job_name is not None:
        subs.append((r"#+SBATCH -J .*", f"#SBATCH -J {shlex.quote(str(job_name))}"))
    if mail_user is not None:
        subs.append(
            (r"#+SBATCH --mail-user=.*", f"#SBATCH --mail-user={shlex.quote(str(mail_user))}")
        )
    if partition is not None:
        time, mem, _ = PARTITIONS[partition]
        subs += [
            (r"#+SBATCH --time=.*", f"#SBATCH --time={time}"),
            (r"#+SBATCH --mem-per-cpu=.*", f"#SBATCH --mem-per-cpu={mem}"),
            (r"#+SBATCH -p .*", f"#SBATCH -p {partition}"),
        ]
    subs.append(
        (r"\./mocca\b.*", mocca_command(escape_bin_restart)[1])
    )

    text = path.read_text()
    raw_subs = []
    for key, value, sep in sbatch_args:
        pattern = sbatch_line_pattern(key)
        if pattern.search(text) is None:
            raise MoccaError(f"{path}: no #SBATCH line for {key}")
        raw_subs.append((pattern, sbatch_line(key, value, sep)))

    for regex, line in subs:
        text, n = re.subn(rf"^{regex}$", lambda _: line, text, flags=re.M)
        if n == 0:
            logger.warning(f"{path.name}: nothing to update, no line matches /{regex}/")
        else:
            logger.info(f"{path.name}: {line}")
    for pattern, line in raw_subs:
        text = pattern.sub(lambda _: line, text)
        logger.info(f"{path.name}: {line}")
    path.write_text(text)


def mocca_command(escape_bin_restart=False) -> tuple[list[str], str]:
    """(argv, slurm-script line) of the command running MOCCA"""
    if escape_bin_restart:
        return (
            ["./mocca", "--escape-bin-restart"],
            "./mocca --escape-bin-restart > zzz-escape-bin-restart",
        )
    return ["./mocca"], "./mocca > zzz"


def squeue_command(user=None) -> list[str]:
    """argv listing `user` (default: the current user) jobs, with a wide name column"""
    return ["squeue", "-u", user or getpass.getuser(), "-o", SQUEUE_FORMAT]


def squeue(user=None) -> None:
    """List the current user's jobs on the queue (captured and printed, like grep_mocca)"""
    cmd = squeue_command(user)
    logger.info(f"queue: {' '.join(cmd)}")
    p = run(cmd)
    if p.returncode != 0:
        raise MoccaError(f"squeue failed:\n{p.stderr.decode().strip()}")
    print(p.stdout.decode())


def srun_command(job_name, extra=()) -> list[str]:
    """argv of an interactive shell on a compute node

    `extra` arguments are passed to srun after the defaults: one whose name matches
    a default (e.g. --mem-per-cpu=16GB) replaces it, any other is appended.
    """
    argv = ["srun", *SRUN_NODES, "-J", job_name, *SRUN_RES]
    for arg in extra:
        if not arg.startswith("-"):  # a value for the preceding flag: never dedup
            argv = argv + [arg]
            continue
        key = arg.split("=", 1)[0]
        out, i = [], 0
        while i < len(argv):
            a = argv[i]
            if a == key or a.startswith(key + "="):
                if a == key and key != "--pty" and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                    i += 2  # separate-value flag: drop its value too
                else:
                    i += 1
                continue
            out.append(a)
            i += 1
        argv = out + [arg]
    return argv + SRUN_SHELL


def srun(job_name=None, extra=()) -> None:
    """Interactive shell on a compute node, replacing this process

    `mrun --srun` is therefore equivalent to running the same `srun` from the shell: the
    terminal belongs to the shell until the session ends (nothing is waited for, captured
    or logged, and there is no exit code to return).

    Raises:
        OSError: if srun cannot be executed (reported by main())
    """
    cmd = srun_command(job_name or Path.cwd().name, extra)
    logger.info(f"running: {' '.join(cmd)}")
    os.execvp(cmd[0], cmd)


# STANDALONE TOOLS
#
# These modes run in the current directory and never touch the SLURM preparation
# core. Each one is alone (only --squeue may be added) and is dispatched before
# execute().


def free_port(port: int) -> bool:
    """True if nothing is listening on (or bound to) the local TCP port"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("", port))
        except OSError:
            return False
    return True


def port_in_use(port: int) -> bool:
    """True if something is listening on localhost:port"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


GITLOG_FORMAT = (
    "%C(yellow)%h%C(reset) %C(auto)%d%C(reset) %C(green)(%cd)%C(reset) %s %C(dim)- %an%C(reset)"
)


def gitlog(n: int = 20) -> int:
    """--gitlog [N]: fetch all remotes and graph the last N commits from all of them"""
    if n < 1:
        raise MoccaError(f"--gitlog needs a positive number of commits, given {n}")
    if run(["git", "fetch", "--all", "--prune"], capture_output=False).returncode != 0:
        raise MoccaError("git fetch failed; cannot show the remote history")
    log = run(
        [
            "git",
            "log",
            "--graph",
            "--remotes",
            "--author-date-order",
            f"-n{n}",
            "--date=relative",
            f"--pretty=format:{GITLOG_FORMAT}",
        ],
        capture_output=False,
    )
    return log.returncode


JUPYTER_PACKAGES = [
    "jupyter",
    "jupyterlab",
    "jupyterlab-execute-time",
    "jupyterlab-git",
    "nbdime",
    "tqdm",
    "jupyter-ruff",
    "jupyter-resource-usage",
]


def jupyterlab() -> int:
    """--jupyterlab: start Jupyter Lab, installing it (and extensions) with uv if missing"""
    if run(["uv", "run", "jupyter", "lab", "--version"]).returncode != 0:
        logger.info(f"installing Jupyter Lab: uv add {' '.join(JUPYTER_PACKAGES)}")
        if run(["uv", "add", *JUPYTER_PACKAGES], capture_output=False).returncode != 0:
            raise MoccaError("uv add failed; Jupyter Lab was not installed")
        setup_git = ["uv", "run", "nbdime", "config-git", "--enable"]
        if run(setup_git, capture_output=True).returncode != 0:
            raise MoccaError("nbdime config-git failed")
    return run(
        ["uv", "run", "jupyter", "lab", "--ResourceUseDisplay.track_cpu_percent=True"],
        capture_output=False,
    ).returncode


def nodetunnel(argv: list[str]) -> int:
    """--nodetunnel [LOCAL_PORT:]NODE:NODE_PORT [ssh options...]"""
    if not argv:
        raise MoccaError("--nodetunnel needs [LOCAL_PORT:]NODE:NODE_PORT")
    spec, *ssh_args = argv
    parts = spec.split(":")
    if len(parts) == 3:
        local_port, node, node_port = parts
    elif len(parts) == 2:
        node, node_port = parts
        local_port = node_port
    else:
        raise MoccaError(
            f"--nodetunnel usage: [LOCAL_PORT:]NODE:NODE_PORT [ssh options...], given {spec!r}"
        )
    try:
        local_port, node_port = int(local_port), int(node_port)
    except ValueError:
        raise MoccaError(f"--nodetunnel: ports must be numbers: {spec!r}") from None
    if not node:
        raise MoccaError(f"--nodetunnel: no node in {spec!r}")
    while not free_port(local_port):  # bump until the local port is free
        local_port += 1
    jump = os.environ.get("NODETUNNEL_JUMP", "chuck")
    logger.info(f"localhost:{local_port} -> {node}:{node_port} (via {jump})")
    cmd = [
        "ssh",
        "-N",
        "-J",
        jump,
        "-o",
        "ExitOnForwardFailure=yes",
        "-L",
        f"{local_port}:localhost:{node_port}",
        *ssh_args,
        node,
    ]
    return run(cmd, capture_output=False).returncode


def nvr(host_spec: str) -> int:
    """--nvr [user@]HOST[:PORT]: remote nvim in neovide through an ssh tunnel"""
    host, port = host_spec, 6666
    if ":" in host_spec:
        host, _, port_str = host_spec.rpartition(":")
        try:
            port = int(port_str)
        except ValueError:
            raise MoccaError(f"--nvr: the port must be a number: {host_spec!r}") from None
    if not host:
        raise MoccaError("--nvr needs [user@]HOST[:PORT]")
    local_port = port
    while port_in_use(local_port):  # first free local port, counting up
        local_port += 1
    sock = os.path.join(tempfile.gettempdir(), f"nvr.{os.getpid()}.{uuid.uuid4().hex}")
    master = [
        "ssh",
        "-f",
        "-N",
        "-M",
        "-S",
        sock,
        "-o",
        "ExitOnForwardFailure=yes",
        "-L",
        f"{local_port}:localhost:{port}",
        host,
    ]
    if run(master, capture_output=False).returncode != 0:
        raise MoccaError(f"--nvr: ssh tunnel to {host} failed")

    def listening() -> bool:
        check = ["ssh", "-S", sock, host, "bash", "-c", f": </dev/tcp/localhost/{port}"]
        return run(check).returncode == 0

    try:
        if not listening():
            raise MoccaError(f"--nvr: no nvim listening on {host}:{port}")
        while listening():
            rc = run(
                ["neovide", f"--server=localhost:{local_port}", "--no-tabs"],
                capture_output=False,
            ).returncode
            if rc != 0:
                return rc
        return 0
    finally:
        run(["ssh", "-S", sock, "-O", "exit", host])


# MOCCA header type -> DuckDB type (all values fit in 64-bit columns)
DUCKDB_TYPES = {"DOUBLE": "DOUBLE", "INTEGER": "BIGINT", "LONG": "BIGINT"}
# a snapshot marker line is `n tphys outputId ###`: its 4th column is not a number
MARKER_COLUMN = 4
DUCKDB_STDIN = "/dev/stdin"
# whitespace -> single tabs, no leading tab, line numbers (fast C tools, streamed)
DUCKDB_PIPELINE = (
    ["tr", "-s", " ", "\t"],
    ["sed", "s/^\t//"],
    ["nl", "-ba", "-w1", "-s\t"],
)


def read_mocca_header(path: Path) -> tuple[list[dict], int]:
    """(columns, number of header lines) from the JSON comment header of a .dat file"""
    lines = []
    with open(path) as f:
        for line in f:
            if not line.startswith("#"):
                break
            lines.append(line[1:])
    text = "".join(lines).strip()
    try:
        meta = json.loads(text)
    except json.JSONDecodeError as e:
        try:  # trailing garbage after the JSON list (same fix as moccalib)
            meta = json.loads(text[: text.rindex("]") + 1])
        except (ValueError, json.JSONDecodeError):
            raise MoccaError(f"{path}: cannot parse the column header: {e}") from None
    if not isinstance(meta, list) or not meta:
        raise MoccaError(f"{path}: no MOCCA column header found")
    return meta, len(lines)


def duckdb_columns(meta: list[dict]) -> str:
    """read_csv `columns` map: line number, then c1..cN with the header types"""
    cols = ["'ln': 'BIGINT'"]
    for i, col in enumerate(meta, 1):
        typ = "VARCHAR" if i == MARKER_COLUMN else DUCKDB_TYPES.get(col["type"], "VARCHAR")
        cols.append(f"'c{i}': '{typ}'")
    return "{" + ", ".join(cols) + "}"


def duckdb_csv(skip: int, meta: list[dict]) -> str:
    """read_csv() over the piped, tab-separated data (header lines skipped)"""
    return (
        f"read_csv('{DUCKDB_STDIN}', auto_detect=false, delim='\t', quote='', header=false, "
        f"null_padding=true, skip={skip}, columns={duckdb_columns(meta)})"
    )


def duckdb_select(meta: list[dict], alias: str = "") -> str:
    """c1..cN as the MOCCA names (the marker column is cast back from VARCHAR)"""
    prefix = f"{alias}." if alias else ""
    exprs = []
    for i, col in enumerate(meta, 1):
        expr = f"{prefix}c{i}"
        if i == MARKER_COLUMN:
            expr = f"TRY_CAST({expr} AS {DUCKDB_TYPES.get(col['type'], 'VARCHAR')})"
        exprs.append(f'{expr} AS "{col["name"]}"')
    return ", ".join(exprs)


def duckdb_system(meta: list[dict], skip: int) -> str:
    """CREATE TABLE system: every row, named and typed"""
    return f"CREATE TABLE system AS SELECT {duckdb_select(meta)} FROM {duckdb_csv(skip, meta)}"


def snapshot_markers(path: Path, skip: int) -> list[tuple[int, float, int, int]]:
    """(line, tsnap, nsnap, outputIdsnap) of every snapshot marker, from a fast grep pass"""
    markers = []
    for line in run(["grep", "-n", "###", str(path)]).stdout.decode().splitlines():
        ln, _, rest = line.partition(":")
        fields = rest.split()
        if int(ln) <= skip or len(fields) < 4:
            continue
        markers.append((int(ln), float(fields[1]), int(fields[0]), int(fields[2])))
    if not markers:
        raise MoccaError(f"{path}: no snapshot markers found")
    return markers


def duckdb_snapshot(
    meta: list[dict], skip: int, markers: list[tuple[int, float, int, int]]
) -> str:
    """CREATE VIEW snapshot: data rows tagged with their marker's tsnap/nsnap/outputIdsnap"""
    values = ", ".join(
        f"({ln}, {tsnap!r}, {nsnap}, {output_id})" for ln, tsnap, nsnap, output_id in markers
    )
    return (
        "CREATE VIEW snapshot AS "
        "SELECT m.tsnap AS tsnap, m.nsnap AS nsnap, m.outputIdsnap AS outputIdsnap, "
        f"{duckdb_select(meta, 's')} "
        f"FROM {duckdb_csv(skip, meta)} s "
        f"ASOF JOIN (VALUES {values}) m(mrow, tsnap, nsnap, outputIdsnap) ON s.ln > m.mrow "
        "WHERE s.c4 IS DISTINCT FROM '###'"
    )


def stream_into(path: Path, argv: list[str], sql: str) -> int:
    """feed `path` through DUCKDB_PIPELINE into `argv -c sql`; returns its exit code"""
    procs = []
    with open(path, "rb") as source:
        stdin = source
        try:
            for cmd in DUCKDB_PIPELINE:
                proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE)
                procs.append(proc)
                stdin = proc.stdout
            return subprocess.run([*argv, "-c", sql], stdin=stdin, check=False).returncode
        finally:
            for proc in procs:  # leftovers blocked on a pipe nobody read
                proc.kill()
                proc.wait()


def duckdb_query(sql: str) -> int:
    """--duckdb SQL: query system.dat/snapshot.dat of the current directory"""
    if not sql.strip():
        raise MoccaError("--duckdb needs a SQL query")
    if shutil.which("duckdb") is None:
        raise MoccaError(
            "duckdb not found; install the DuckDB CLI: https://duckdb.org/docs/installation/"
        )
    system, snapshot = Path("system.dat"), Path("snapshot.dat")
    if not system.is_file() and not snapshot.is_file():
        raise MoccaError(f"no system.dat or snapshot.dat in {Path.cwd()}")

    with tempfile.TemporaryDirectory(prefix="mrun-duckdb.") as tmp:
        duck = ["duckdb", str(Path(tmp) / "data.duckdb")]
        setup = []
        if system.is_file():
            meta, skip = read_mocca_header(system)
            setup.append(duckdb_system(meta, skip))
        snapshot_sql = None
        # the marker pre-pass reads the whole snapshot: only do it if the query uses it
        if snapshot.is_file() and re.search(r"\bsnapshot\b", sql, re.IGNORECASE):
            meta, skip = read_mocca_header(snapshot)
            snapshot_sql = duckdb_snapshot(meta, skip, snapshot_markers(snapshot, skip))

        if snapshot_sql is None:  # system.dat only: one process, one stream
            return stream_into(system, duck, ";\n".join([*setup, sql]))
        # system.dat is small: load it first, then stream snapshot.dat with the query
        if setup and (rc := stream_into(system, duck, ";\n".join(setup))) != 0:
            return rc
        return stream_into(snapshot, duck, f"{snapshot_sql};\n{sql}")


def prepare_inputs(path: Path, ref_dir, get_src):
    """Put mocca.ini and mocca.slurm (and *_nbody.dat from `ref_dir`) in the simulation dir

    - `ref_dir` given: its files always overwrite the ones in `path`
    - otherwise: only missing files are copied, from MOCCA's src/ defaults
      (mocca-default-2pop.ini is copied as mocca.ini); existing files are never touched
    """
    if ref_dir is not None:
        ref_dir = fix_path(ref_dir)
        for name in DEFAULT_INPUTS:
            if not (ref_dir / name).is_file():
                raise MoccaError(f"{name} not found in --from directory {ref_dir}")
        for f in [*(ref_dir / n for n in DEFAULT_INPUTS), *ref_dir.glob("*_nbody.dat")]:
            overwritten = " (overwriting)" if (path / f.name).exists() else ""
            logger.info(f"copying {f} -> {path / f.name}{overwritten}")
            shutil.copy2(f, path / f.name)
        return

    for name, default in DEFAULT_INPUTS.items():
        if (path / name).exists():
            logger.info(f"keeping existing {path / name} (use --from to overwrite)")
        else:
            src_file = get_src() / default
            logger.info(f"creating {path / name} from {src_file}")
            shutil.copy2(src_file, path / name)


def moccarun(
    path,
    user_email,
    mocca_src=None,
    ref_dir=None,
    mocca_binary=None,
    keep_mocca_binary=False,
    moccaini=None,
    partition=None,
    wait=False,
    run_sim=False,
    local_run=False,
    escape_bin_restart=False,
    job_name=None,
    clean=None,
    sbatch_args=(),
):
    """Prepare a simulation directory and, only if `run_sim`, start it.

    Preparation: mocca.ini and mocca.slurm (see prepare_inputs), `clean` (only what
    is left after the copy), the mocca binary (from `mocca_binary` or MOCCA's src/;
    skipped with `keep_mocca_binary`), then updates of mocca.ini (`moccaini`,
    `partition`) and mocca.slurm (`job_name`, `mail_user`, `sbatch_args`).
    Nothing is submitted to SLURM or executed unless `run_sim` is set; with
    `local_run` MOCCA is executed directly instead of being submitted to sbatch.
    """
    path = fix_path(path)

    if not path.is_dir():
        logger.info(f"creating directory {path}")
    path.mkdir(parents=True, exist_ok=True)

    @cache
    def get_src():
        src = resolve_mocca_src(mocca_src, path)
        logger.info(f"using MOCCA src: {src}")
        return src

    prepare_inputs(path, ref_dir, get_src)

    if clean is not None:
        clean_dir(path, keep=CLEAN_MODES[clean])

    if keep_mocca_binary:
        if (path / "mocca").is_file():
            logger.info(f"keeping existing binary {path / 'mocca'} (--keep-mocca-binary)")
        else:
            logger.warning(f"--keep-mocca-binary given but there is no {path / 'mocca'}")
    else:
        binary = resolve_mocca_binary(mocca_binary or get_src() / "mocca")
        logger.info(f"copying binary {binary} -> {path / 'mocca'}")
        shutil.copy2(binary, path / "mocca")

    ini = dict(moccaini or {})
    if partition is not None:
        hours = PARTITIONS[partition][2]
        ini = {"runmaxcpu": int(RUNMAXCPU_FRAC * hours * 60)} | ini
    set_moccaini(path / "mocca.ini", **ini)
    _warn_tcomp(path / "mocca.ini", partition)

    set_moccaslurm(
        path / "mocca.slurm",
        job_name=job_name or path.name,
        mail_user=user_email,
        partition=partition,
        escape_bin_restart=escape_bin_restart,
        sbatch_args=sbatch_args,
    )

    if not run_sim:
        logger.info(f"prepared {path}; not started (use --run or --run-no-slurm to execute)")
        return

    if not (path / "mocca").is_file():
        raise MoccaError(f"no mocca binary in {path}")

    if local_run:
        argv, _ = mocca_command(escape_bin_restart)
        out = "zzz-escape-bin-restart" if escape_bin_restart else "zzz"
        logger.info(f"running {' '.join(argv)} locally in {path} (output: {out})")
        with open(path / out, "w") as f:
            p = run(argv, cwd=path, stdout=f, capture_output=False)
        if p.returncode != 0:
            raise MoccaError(f"{' '.join(argv)} failed in {path}: exit code {p.returncode}")
        logger.info(f"{path.name}: local run finished")
    else:
        cmd = ["sbatch", *(["--wait"] if wait else []), "mocca.slurm"]
        logger.info(f"submitting: {' '.join(cmd)} (in {path})")
        p = run(cmd, cwd=path)
        if p.returncode != 0:
            raise MoccaError(f"cannot submit slurm job:\n{p.stderr.decode().strip()}")
        logger.info(p.stdout.decode().strip())


def make_mocca(src, opts=None) -> None:
    """Compiles MOCCA code

    Applies changes to internal params if needed and verifies a fresh binary
    was produced.

    Raises:
        MoccaError: if compilation fails or no fresh binary was produced

    Args:
        src (Path | str): path to MOCCA's src/
        opts (List[str]): options for compilation
            clean - do cleaning before compilation (forces a fresh binary)
            small | large - changes params.h to account for small or large memory usage (use only one!)
    """
    opts = set(filter(None, opts or []))
    if unknown := opts - MOCCA_MAKE_OPTS:
        raise MoccaError(f"Unknown options: {unknown=}")

    src = fix_path(src)

    if size := next(iter(opts & MOCCA_SIZES), None):
        nmax, nbmax3, nsupzo = PARAMS_H_SIZES[size]
        params = src / "MOCCA/params.h"
        text = params.read_text()
        for key, val in {"NMAX": nmax, "NBMAX3": nbmax3, "NSUPZO": nsupzo}.items():
            text, n = re.subn(rf"\b{key}=\d+", f"{key}={val}", text)
            if n == 0:
                logger.warning(f"{params}: {key} not found, not changed")
        params.write_text(text)
        logger.info(f"{params}: NMAX={nmax}, NBMAX3={nbmax3}, NSUPZO={nsupzo} ('{size}')")

    mocca_bin = src / "mocca"
    existed_before = mocca_bin.is_file()
    bin_mtime_before = mocca_bin.stat().st_mtime if existed_before else 0

    for target in (["clean"] if "clean" in opts else []) + ["debug"]:
        logger.info(f"running 'make {target}' in {src}")
        p = run(["make", target], cwd=src, capture_output=False)
        if p.returncode != 0:
            raise MoccaError(f"compilation failed: 'make {target}' exit code {p.returncode}")
    if not mocca_bin.is_file():
        raise MoccaError(f"mocca binary not created: {mocca_bin}")
    if "clean" in opts and existed_before and mocca_bin.stat().st_mtime <= bin_mtime_before:
        raise MoccaError(f"mocca binary not rebuilt after 'make clean': {mocca_bin}")
    logger.info(f"compiled {mocca_bin}")


def grep_mocca(src, pattern) -> None:
    """grep -n `pattern` in MOCCA's Fortran sources and headers"""
    files = sorted(str(f) for f in src.rglob("*") if f.suffix in SOURCE_SUFFIXES)
    logger.info(f"grep '{pattern}' in {len(files)} files under {src}")
    p = run(["grep", "-nH", "-e", pattern, *files])
    if p.returncode == 0:
        print(p.stdout.decode())
    elif p.returncode == 1:
        logger.warning(f"no matches for '{pattern}'")
    else:
        raise MoccaError(f"grep failed: {p.stderr.decode().strip()}")


def make_opts(s):
    """Validate comma-separated --make options against MOCCA_MAKE_OPTS."""
    if unknown := set(s.split(",")) - MOCCA_MAKE_OPTS - {""}:
        raise ArgumentTypeError(f"unknown --make option(s): {sorted(unknown)}")
    return s


def parse_args(args=None):
    # Create the argument parser
    parser = ArgumentParser(
        description=f"""MOCCA simulation runner - prepare, compile and run MOCCA simulations on SLURM clusters.

Without --run/--submit nothing is submitted or executed: simulation directories are only prepared.

VERSION: {__VERSION__}
"""
    )

    # PATH
    parser.add_argument(
        "paths",
        type=Path,
        default=[],
        nargs="*",
        help="simulation directories (created if missing; default: the current one)",
    )

    parser.add_argument(
        "--grep", type=str, default=None, help="performs grep on MOCCA code files"
    )

    # MOCCA CODE AND INPUT FILES
    parser.add_argument(
        "--mocca-src",
        type=Path,
        default=None,
        help="MOCCA's src/ directory (default: <git-root>/mocca/src, else <git-root>/src); "
        "used for compilation, default input files and the mocca binary",
    )
    parser.add_argument(
        "--make",
        type=make_opts,
        nargs="?",
        default=None,
        const="",
        help="compile MOCCA in its src/ before preparing (comma-separated: clean,small,large); at most one path",
    )
    parser.add_argument(
        "--from",
        type=Path,
        default=None,
        dest="ref_dir",
        help="directory with reference mocca.ini, mocca.slurm and *_nbody.dat; "
        "they always overwrite the files in the simulation directory "
        "(by default only missing mocca.ini and mocca.slurm are created, "
        "from MOCCA's mocca-default-2pop.ini and mocca.slurm). "
        "The mocca binary is never copied from here",
    )
    parser.add_argument(
        "--mocca-binary",
        type=Path,
        default=None,
        help="copy this mocca binary (or the `mocca` in this directory) instead of <mocca-src>/mocca",
    )
    parser.add_argument(
        "-k",
        "--keep-mocca-binary",
        action="store_true",
        help="do not copy the mocca binary into the simulation directory "
        "(keep the one already there). Config files are not affected: "
        "existing ones are never overwritten unless --from is given",
    )

    # MOCCAINIT
    parser.add_argument(
        "--moccaini",
        type=moccaini_arg,
        default=None,
        help="changes in mocca.ini: JSON object, @file.json|.jsonc or key=value;... "
        "(applied to the copied/--from file, before --grid values)",
    )

    # GRID
    parser.add_argument(
        "--grid",
        type=str,
        default=None,
        help="JSON string (or file) defining the simulation's grid (exactly one path)",
    )

    # SLURM
    parser.add_argument(
        "--user-email",
        type=str,
        default=None,
        help="user email for slurm notification (auto-detected from git config if not provided)",
    )
    parser.add_argument(
        "-p",
        "--partition",
        type=str,
        choices=list(PARTITIONS),
        default=None,
        help="slurm partition name (default: not change)",
    )

    # QUEUE / COMPUTE NODE
    parser.add_argument(
        "--squeue",
        action="store_true",
        help="list the current user's jobs on the queue (wide job-name column); "
        "with simulation options, listed last, after they are done",
    )
    parser.add_argument(
        "--srun",
        nargs=REMAINDER,
        default=None,
        metavar="ARG",
        help=f"interactive shell on a compute node: {' '.join(srun_command('NAME'))}; "
        "NAME is the current directory (or the given path), override with -J; "
        "arguments after --srun are passed to srun (-w NODE, --mem-per-cpu=16GB, ...); "
        "cannot be combined with other options",
    )

    # EXECUTION
    parser.add_argument(
        "--run-no-slurm",
        action="store_true",
        help="run MOCCA locally in the simulation directory (./mocca > zzz); "
        "no sbatch submission and no email needed; cannot be combined with --submit",
    )
    parser.add_argument(
        "-r",
        "--submit",
        "--run",
        "--sbatch",
        dest="submit",
        nargs=REMAINDER,
        default=None,
        metavar="SBATCH_ARG",
        help="submit the simulation(s); must be the last option: every following "
        "argument is an sbatch option that replaces the matching #SBATCH line in "
        "mocca.slurm (e.g. --run -J myjob -p short). Without it only prepare files",
    )
    parser.add_argument(
        "--escape-bin-restart",
        action="store_true",
        help="calculate escapers evolution on a calculated simulation",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        help="wait for simulation to finish (e.g. when used in a pipe)",
    )

    parser.add_argument(
        "--clean",
        nargs="?",
        const="outputs",
        default=None,
        choices=CLEAN_MODES,
        help="Clean simulation files. 'outputs' (default): keep mocca, mocca.ini, mocca.slurm, binary_nbody.dat, single_nbody.dat; 'all': keep only mocca.ini, mocca.slurm",
    )

    # STANDALONE TOOLS (each runs alone, in the current directory; only --squeue may be added)
    parser.add_argument(
        "--gitlog",
        nargs="?",
        const=20,
        type=int,
        default=None,
        metavar="N",
        help="fetch all remotes and show the last N commits from all of them as a graph "
        "(default 20)",
    )
    parser.add_argument(
        "--jupyterlab",
        action="store_true",
        help="start Jupyter Lab (installs it and its extensions with uv if missing)",
    )
    parser.add_argument(
        "--nodetunnel",
        nargs=REMAINDER,
        default=None,
        metavar="ARG",
        help="ssh tunnel to a cluster node: [LOCAL_PORT:]NODE:NODE_PORT [ssh options...]; "
        "jump host from NODETUNNEL_JUMP (default chuck); must be last",
    )
    parser.add_argument(
        "--nvr",
        type=str,
        default=None,
        metavar="HOST[:PORT]",
        help="open a remote nvim in neovide through an ssh tunnel (port default 6666)",
    )
    parser.add_argument(
        "--duckdb",
        type=str,
        default=None,
        metavar="SQL",
        help="run SQL on system.dat/snapshot.dat of the current directory "
        "(views: system, snapshot with tsnap, nsnap, outputIdsnap)",
    )

    # MISC
    parser.add_argument("--version", action="store_true", help="show version and exit")
    parser.add_argument(
        "--logLevel",
        action="store",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="set logging level (default INFO)",
        default="INFO",
    )

    args = parser.parse_args(args)
    return args


def parse_sbatch_args(tokens):
    """Parse --submit arguments into (key, value, separator) updates.

    A value may be attached with '=' or be the next argument. A token starting
    with '-' starts a new option, so values that start with '-' need '='.
    `value` is None for a bare flag.
    """
    updates = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token.startswith("-") or token in ("-", "--"):
            raise MoccaError(
                f"not an sbatch option: {token!r}; "
                "paths and mrun options must come before --submit"
            )
        if "\n" in token:
            raise MoccaError("newline in --submit argument")
        if "=" in token:
            key, value = token.split("=", 1)
            if not key or key in ("-", "--"):
                raise MoccaError(f"not an sbatch option: {token!r}")
            if "\n" in value:
                raise MoccaError("newline in --submit value")
            updates.append((key, value, "="))
            i += 1
            continue

        key = token
        if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
            value = tokens[i + 1]
            if "\n" in value:
                raise MoccaError("newline in --submit value")
            updates.append((key, value, " "))
            i += 2
        else:
            updates.append((key, None, ""))
            i += 1
    return updates


def validate_submit_args(args):
    """Validate and parse --submit; returns the parsed sbatch updates."""
    if args.submit is None:
        return []

    updates = parse_sbatch_args(args.submit)
    if args.run_no_slurm:
        raise MoccaError("--submit cannot be combined with --run-no-slurm")
    if args.grep is not None:
        raise MoccaError("--submit cannot be combined with --grep")
    for key, _, _ in updates:
        if key in ("--srun", "--run-no-slurm"):
            raise MoccaError(f"{key} cannot be combined with --submit")
        if key == "--grep":
            raise MoccaError("--grep cannot be combined with --submit")
    # Other mrun options in the tail fail naturally: they have no #SBATCH line.
    return updates


def grid_targets(base: str | Path, grid_arg: str):
    """(path, mocca.ini changes) for every point of the grid, JSON string or file."""
    grid_file = Path(grid_arg)
    try:
        grid = json.loads(grid_file.read_text() if grid_file.is_file() else grid_arg)
    except json.JSONDecodeError as e:
        raise MoccaError(f"--grid is neither a JSON file nor a JSON string: {e}") from e
    if not isinstance(grid, dict):
        raise MoccaError("--grid must be a JSON object of parameter -> value(s)")

    # A scalar or a string is a single value, not a sequence to iterate over.
    values = {}
    for key, val in grid.items():
        if isinstance(val, (list, tuple)):
            values[key] = val
        elif isinstance(val, (str, int, float, bool)):
            values[key] = [val]
        else:
            raise MoccaError(f"--grid: unsupported value for {key!r}: {val!r}")

    for vals in product(*values.values()):
        changes = dict(zip(values.keys(), vals))
        name = "_".join(
            f"{re.sub(r'[/\\\s]+', '_', str(k))}={re.sub(r'[/\\\s]+', '_', str(v))}"
            for k, v in changes.items()
        )
        yield Path(base) / name, changes


def paths_of(args) -> list[Path]:
    """simulation directories: the positional paths, or the current one if none was given"""
    return args.paths or [Path(".")]


def other_options(args, allowed: set[str]) -> list[str]:
    """--option names of given options outside `allowed`, sorted (bare flags count).

    Derived straight from the parsed arguments, so option groups need no registry.
    """
    return sorted(
        "--" + OPTION_NAMES.get(k, k.replace("_", "-"))
        for k, v in vars(args).items()
        if k not in allowed and v not in (None, False)
    )


BASE_ALLOWED = {"paths", "version", "logLevel"}


def work_requested(args) -> bool:
    """True if a simulation has to be prepared or run, so that --squeue comes after it"""
    return (
        bool(args.paths)
        or any(getattr(args, d) is not None for d in ("make", "clean", "grid"))
        or args.submit is not None
        or args.run_no_slurm
    )


def prepare_requested(args) -> bool:
    """True if any option requiring the simulation dir to be prepared was given.

    --make alone (and --mocca-src, which only locates MOCCA) just compiles.
    """
    return bool(other_options(args, BASE_ALLOWED | {"make", "mocca_src", "squeue"}))


def execute_srun(args) -> int:
    """--srun: an interactive shell, alone or with a single path naming the job"""
    if len(args.paths) > 1:
        raise MoccaError(f"--srun takes at most one path, given {len(args.paths)}")
    if others := other_options(args, BASE_ALLOWED | {"srun"}):
        raise MoccaError(f"--srun cannot be combined with {', '.join(others)}")
    extra = args.srun or []
    if extra and not extra[0].startswith("-"):
        raise MoccaError(f"--srun: not an srun argument: {extra[0]} (paths go before --srun)")
    if any(arg.split("=", 1)[0] in {"--submit", "--run", "--sbatch"} for arg in extra):
        raise MoccaError("--srun cannot be combined with --submit")
    job_name = args.paths[0].name if args.paths else None
    srun(job_name=job_name, extra=extra)
    return 0  # not reached: srun replaces this process


STANDALONE_MODES = ("gitlog", "jupyterlab", "nodetunnel", "nvr", "duckdb")


def execute_standalone(args) -> int | None:
    """Run a standalone tool mode, if one was given; --squeue may be added to it"""
    mode = next((m for m in STANDALONE_MODES if getattr(args, m) not in (None, False)), None)
    if mode is None:
        return None
    option = "--" + OPTION_NAMES.get(mode, mode.replace("_", "-"))
    if args.paths:
        raise MoccaError(f"{option} runs in the current directory and takes no paths")
    if others := other_options(args, BASE_ALLOWED | {mode, "squeue"}):
        raise MoccaError(f"{option} cannot be combined with {', '.join(others)}")
    rc = {
        "gitlog": lambda: gitlog(args.gitlog),
        "jupyterlab": jupyterlab,
        "nodetunnel": lambda: nodetunnel(args.nodetunnel),
        "nvr": lambda: nvr(args.nvr),
        "duckdb": lambda: duckdb_query(args.duckdb),
    }[mode]()
    if args.squeue:
        squeue()
    return rc


def execute(args) -> int:
    """Run the requested actions: --srun alone, or simulations and finally --squeue"""
    if args.srun is not None:
        return execute_srun(args)

    submit_updates = validate_submit_args(args)
    paths = paths_of(args)

    if args.grep is not None:
        grep_mocca(resolve_mocca_src(args.mocca_src, paths[0]), args.grep)
        rc = 0
    elif args.squeue and not work_requested(args):
        rc = 0  # nothing to prepare: the queue listing is all that was asked for
        if ignored := other_options(args, BASE_ALLOWED | {"squeue"}):
            logger.warning(f"--squeue only: ignoring {', '.join(ignored)}")
    else:
        rc = execute_simulations(args, submit_updates)

    if args.squeue:
        squeue()
    return rc


def execute_simulations(args, submit_updates=None) -> int:
    """Prepare (and, with --submit, start) every simulation; returns 0 if all succeeded"""
    paths = paths_of(args)
    if submit_updates is None:
        submit_updates = parse_sbatch_args(args.submit or [])

    if args.make is not None and len(paths) > 1:
        raise MoccaError(f"--make needs at most one path, given {len(paths)}")

    # (path, extra mocca.ini changes) for every simulation
    if args.grid is not None:
        if len(paths) != 1:
            raise MoccaError(f"--grid needs exactly one path, given {len(paths)}")
        targets = list(grid_targets(paths[0], args.grid))
        logger.info(f"grid: {len(targets)} simulation(s) in {fix_path(paths[0])}")
    else:
        targets = [(p, {}) for p in paths]

    # compile once, then per simulation: clean -> prepare -> run
    if args.make is not None:
        make_mocca(
            resolve_mocca_src(args.mocca_src, paths[0]), opts=args.make.split(",")
        )
        if not prepare_requested(args):
            logger.info("compiled; nothing to prepare (--make without other options)")
            return 0

    raw_mail = any(key == "--mail-user" for key, _, _ in submit_updates)
    if raw_mail:
        if args.user_email:
            logger.warning("--submit --mail-user overrides --user-email")
        user_email = None
    elif args.submit is not None:
        user_email = get_user_email(args.user_email)  # required to submit
    else:
        user_email = optional_user_email(args.user_email)  # prepare/local run only

    raw_partition = any(
        key in {"-p", "--partition", "--time", "--mem-per-cpu"}
        for key, _, _ in submit_updates
    )
    if raw_partition and args.partition:
        logger.warning(
            "--submit sbatch options override mocca.slurm values set by --partition; "
            "runmaxcpu still follows --partition"
        )
    elif any(key in {"-p", "--partition"} for key, _, _ in submit_updates):
        logger.warning(
            "--submit -p/--partition edits only mocca.slurm; runmaxcpu is not recalculated"
        )

    submitting = args.submit is not None
    local_run = args.run_no_slurm
    if local_run and args.wait:
        logger.warning("--wait has no effect with --run-no-slurm")
    failed = []
    for i, (path, changes) in enumerate(targets):
        logger.info(f"== {fix_path(path)}")
        try:
            sbatch_args = []
            for key, value, sep in submit_updates:
                if key in JOB_NAME_KEYS and value is not None:
                    try:
                        value = value.format(f=fix_path(path).name, d=i)
                    except (KeyError, IndexError, ValueError):
                        raise MoccaError(
                            f"bad --submit job name template: {value}"
                        )
                sbatch_args.append((key, value, sep))
            moccarun(
                path,
                user_email,
                mocca_src=args.mocca_src,
                ref_dir=args.ref_dir,
                mocca_binary=args.mocca_binary,
                keep_mocca_binary=args.keep_mocca_binary,
                moccaini=(args.moccaini or {}) | changes,
                partition=args.partition,
                wait=args.wait,
                run_sim=submitting or local_run,
                local_run=local_run,
                escape_bin_restart=args.escape_bin_restart,
                clean=args.clean,
                sbatch_args=sbatch_args,
            )
        except (MoccaError, OSError) as e:
            logger.error(f"{path}: {e}")
            failed.append(path)

    done = len(targets) - len(failed)
    what = (
        "started"
        if submitting
        else "run locally"
        if local_run
        else "prepared, not started (use --run or --run-no-slurm)"
    )
    logger.info(f"finished: {done}/{len(targets)} simulation(s) {what}")
    if failed:
        logger.error(f"failed: {', '.join(str(p) for p in failed)}")
    return 1 if failed else 0


def setup_logging(level="INFO"):
    """Log to stderr: `LEVEL message`; DEBUG adds time and code location"""
    fmt = "<level>{level: <7}</level> {message}"
    if level == "DEBUG":
        fmt = "<green>{time:HH:mm:ss}</green> " + fmt + " <dim>({function}:{line})</dim>"
    logger.remove()
    logger.add(sys.stderr, level=level, format=fmt)


def main(argv=None) -> int:
    args = parse_args(argv)
    setup_logging(args.logLevel)

    if args.version:
        print(f"mrun {__VERSION__}")
        return 0

    logger.debug(f"{args=}")
    try:
        if (rc := execute_standalone(args)) is not None:
            return rc
        return execute(args)
    except MoccaError as e:
        logger.error(e)
    except OSError as e:
        logger.error(f"{type(e).__name__}: {e}")
    except KeyboardInterrupt:
        logger.error("interrupted")
    return 1


if __name__ == "__main__":
    sys.exit(main())
