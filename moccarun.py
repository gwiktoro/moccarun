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
from argparse import REMAINDER, ArgumentParser, ArgumentTypeError
from functools import cache
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as dist_version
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
    "outputs": [
        "mocca",
        "mocca.ini",
        "mocca.slurm",
        "binary_nbody.dat",
        "single_nbody.dat",
    ],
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

GITLOG_FORMAT = "%C(yellow)%h%C(reset) %C(auto)%d%C(reset) %C(green)(%cd)%C(reset) %s %C(dim)- %an%C(reset)"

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

# MOCCA header type -> DuckDB type (all values fit in 64-bit columns)
DUCKDB_TYPES = {"DOUBLE": "DOUBLE", "INTEGER": "BIGINT", "LONG": "BIGINT"}
DUCKDB_STDIN = "/dev/stdin"
# whitespace -> single tabs, no leading tab (fast C tools, streamed)
DUCKDB_PIPELINE = (["tr", "-s", " ", "\t"], ["sed", "s/^\t//"])
# A snapshot marker line (`n tphys outputId ###`) becomes tsnap/nsnap/outputIdsnap
# columns of the rows that follow it. H is the header line count (passed through
# untouched, read_csv skips it).
SNAPSHOT_TAGGER = (
    'BEGIN{OFS="\t"; seen=0} NR<=H {print; next} '
    'index($0,"###"){ts=$2;ns=$1;oid=$3;seen=1;next} seen {print ts,ns,oid,$0}'
)

BASE_ALLOWED = {"paths", "version", "logLevel"}
STANDALONE_MODES = ("gitlog", "jupyterlab", "nodetunnel", "nvr", "squeue", "sql")
OPTION_ALIASES = {"--job-name": "-J", "--user": "-u", "--format": "-o"}


class MoccaError(ValueError):
    """User-facing error: reported by main() without a traceback."""


def fix_path(path: str | Path) -> Path:
    """Return `path` expanded and absolute as a Path."""
    return Path(path).expanduser().absolute()


def run(cmd: str | list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a command (`str` through the shell, list directly), capturing output by default."""
    kwargs.setdefault("shell", isinstance(cmd, str))
    kwargs.setdefault("capture_output", True)

    logger.debug(f"run {cmd=} {kwargs=}")
    return subprocess.run(cmd, check=kwargs.pop("check", False), **kwargs)


def git(*args, cwd) -> str | None:
    """Return stdout of a git command run in `cwd`, or None on failure."""
    p = run(["git", "-C", str(cwd), *args])
    return p.stdout.decode().strip() if p.returncode == 0 else None


def git_user_email() -> str | None:
    """Return `git config user.email`, or None if unavailable."""
    try:
        p = run(["git", "config", "--get", "user.email"])
    except OSError:
        return None
    return p.stdout.decode().strip() or None if p.returncode == 0 else None


def get_user_email(cli_email: str | None = None) -> str:
    """Get the email for SLURM notifications (CLI > MOCCARUN_EMAIL > git config > EMAIL)."""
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
        logger.warning(
            "no email found; leaving --mail-user unchanged (nothing will be submitted)"
        )
        return None


def clean_dir(path, keep=None):
    """Remove all entries in `path` whose names are not in `keep`."""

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
    """Return repository names from all git remote URLs (`.../mocca/mocca.git` -> `mocca`)."""
    out = git("config", "--get-regexp", r"^remote\..*\.url$", cwd=repo) or ""
    urls = (line.split(maxsplit=1)[1] for line in out.splitlines() if " " in line)
    return {re.split(r"[/:]", u.rstrip("/").removesuffix(".git"))[-1] for u in urls}


def validate_mocca_src(src) -> Path:
    """Validate `src` as MOCCA's tracked source directory and return its path."""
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
        f
        for f in MOCCA_SRC_TRACKED
        if not any(t == f or t.startswith(f + "/") for t in tracked)
    ]
    if missing:
        raise MoccaError(
            f"{src} is not MOCCA's src directory: not tracked by git: {missing}"
        )

    if not re.search(
        r"^mocca\s*:", (src / "makefile").read_text(errors="replace"), re.MULTILINE
    ):
        raise MoccaError(f"{src}/makefile has no 'mocca' target")

    for f in DEFAULT_INPUTS.values():  # tracked, but may be deleted in the working tree
        if not (src / f).is_file():
            raise MoccaError(f"{src / f} not found")

    return src


def find_mocca_src_path(path=None) -> Path:
    """Find MOCCA's src/ directory (`<git-root>/mocca/src`, else `<git-root>/src`).

    Raises `MoccaError` if `path` is not in a git repository or no candidate validates.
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
    """Return the validated `--mocca-src` or discover MOCCA's src/ from `path`."""
    return validate_mocca_src(explicit) if explicit else find_mocca_src_path(path)


def resolve_mocca_binary(binary: Path) -> Path:
    """Return the mocca binary path (a file or a directory containing `mocca`)."""
    binary = fix_path(binary)
    if binary.is_dir():
        binary /= "mocca"
    if not binary.is_file():
        raise MoccaError(f"mocca binary not found: {binary}")
    return binary


def format_ini_value(value):
    """Normalize a value for `mocca.ini` (one space after each comma)."""
    return ", ".join(part.strip() for part in str(value).split(","))


def _strip_jsonc_comments(text):
    """Remove `//` and `/* */` comments outside strings (JSONC)."""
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
    """Parse a `--moccaini` value: JSON object or `key=value;key2=value2`."""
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
    """Parse a `--moccaini` argument (JSON, `@file`, or `key=value;...`)."""
    if not arg.startswith("@"):
        return parse_moccaini(arg)
    try:
        text = Path(arg[1:]).read_text()
    except OSError as e:
        raise ValueError(f"cannot read {arg[1:]}: {e}") from e
    return parse_moccaini(text)


def _ini_line_pattern(key):
    """Regex matching an active `key = value` line without its newline."""
    return re.compile(
        rf"^(?P<pre>{re.escape(key)}[ \t]*=[ \t]*)(?P<val>[^#\s][^#]*?)[ \t]*"
        r"(?P<comment>#.*)?$"
    )


def _ini_value(text: str, key: str) -> float | None:
    """Return the numeric value of an active `key = ...` line, if valid."""
    pattern = _ini_line_pattern(key)
    for line in text.splitlines():
        if m := pattern.match(line):
            try:
                return float(m.group("val").strip())
            except ValueError:
                return None
    return None


def _warn_tcomp(ini_path, partition):
    """Warn when `tcomp` is below the effective CPU limit for `partition`."""
    if partition is None:
        return
    text = ini_path.read_text()
    tcomp = _ini_value(text, "tcomp")
    if tcomp is None:
        return
    runmaxcpu = _ini_value(text, "runmaxcpu") or 0.0
    limit = (
        min(runmaxcpu, PARTITIONS[partition][2] * 60)
        if runmaxcpu > 0
        else PARTITIONS[partition][2] * 60
    )
    if tcomp < limit:
        what = "runmaxcpu" if runmaxcpu > 0 else "partition limit"
        logger.warning(
            f"{ini_path}: tcomp = {tcomp:g} min is below the {what} ({limit:g} min): "
            "MOCCA will stop before the partition time is used up"
        )


def set_moccaini(path, **kwargs):
    """Update `mocca.ini` values in place, preserving comments and formatting."""
    if not kwargs:
        return
    path = fix_path(path)
    with open(path, newline="") as f:
        lines = f.readlines()

    patterns = {k: _ini_line_pattern(k) for k in kwargs}
    matches = {}
    for i, line in enumerate(lines):
        eol = line[len(line.rstrip("\r\n")) :]
        body = line[: len(line) - len(eol)] if eol else line
        for k in kwargs:
            if k not in matches and (m := patterns[k].match(body)):
                matches[k] = (i, m, eol)
    if missing := [k for k in kwargs if k not in matches]:
        raise MoccaError(f"key not found in {path}: {missing[0]}")

    changed, already = [], 0
    for k, v in kwargs.items():
        idx, m, eol = matches[k]
        old, new = m.group("val").strip(), format_ini_value(v)
        logger.debug(f"mocca.ini: {k} = {old} -> {new}")
        if format_ini_value(old) == new:
            already += 1
            continue
        changed.append(f"{k} = {old} -> {new}")
        comment = m.group("comment")
        line = f"{k} = {new}  {comment.strip()}" if comment else f"{k} = {new}"
        lines[idx] = line + eol
    if changed:
        logger.info(f"mocca.ini: {', '.join(changed)}")
        with open(path, "w", newline="") as f:
            f.writelines(lines)
    elif already:
        logger.info("mocca.ini: no changes")


def sbatch_line_pattern(key):
    """Return the regex matching an existing `#SBATCH` line for `key` (commented lines included)."""
    return re.compile(
        rf"^(?P<prefix>#+)SBATCH[ \t]+{re.escape(key)}(?=[ \t=]|$)(?P<rest>.*)$",
        re.MULTILINE,
    )


def sbatch_line(key, value, sep) -> str:
    """Return one `#SBATCH` directive for a parsed `--submit` argument."""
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
    """Update `mocca.slurm` in place; raw sbatch overrides are applied last."""

    path = fix_path(path)
    if not path.is_file() or path.name != "mocca.slurm":
        raise MoccaError(f"Not a mocca slurm file! {path=}")

    subs = []  # (regex, new line)
    if job_name is not None:
        subs.append((r"#+SBATCH -J .*", f"#SBATCH -J {shlex.quote(str(job_name))}"))
    if mail_user is not None:
        subs.append(
            (
                r"#+SBATCH --mail-user=.*",
                f"#SBATCH --mail-user={shlex.quote(str(mail_user))}",
            )
        )
    if partition is not None:
        time, mem, _ = PARTITIONS[partition]
        subs += [
            (r"#+SBATCH --time=.*", f"#SBATCH --time={time}"),
            (r"#+SBATCH --mem-per-cpu=.*", f"#SBATCH --mem-per-cpu={mem}"),
            (r"#+SBATCH -p .*", f"#SBATCH -p {partition}"),
        ]
    subs.append((r"\./mocca\b.*", mocca_command(escape_bin_restart)[1]))

    text = path.read_text()
    raw_subs = []
    for key, value, sep in sbatch_args:
        pattern = sbatch_line_pattern(key)
        if pattern.search(text) is None:
            raise MoccaError(f"{path}: no #SBATCH line for {key}")
        raw_subs.append((pattern, sbatch_line(key, value, sep)))

    for regex, line in subs:
        text, n = re.subn(
            rf"^{regex}$", lambda _, line=line: line, text, flags=re.MULTILINE
        )
        if n == 0:
            logger.warning(f"{path.name}: nothing to update, no line matches /{regex}/")
        else:
            logger.info(f"{path.name}: {line}")
    for pattern, line in raw_subs:
        text = pattern.sub(lambda _, line=line: line, text)
        logger.info(f"{path.name}: {line}")
    path.write_text(text)


def mocca_output(escape_bin_restart=False) -> str:
    """Return the output filename of a local MOCCA run."""
    return "zzz-escape-bin-restart" if escape_bin_restart else "zzz"


def mocca_command(escape_bin_restart=False) -> tuple[list[str], str]:
    """Return the argv and SLURM-script line that run MOCCA."""
    argv = ["./mocca"] + (["--escape-bin-restart"] if escape_bin_restart else [])
    return argv, f"{' '.join(argv)} > {mocca_output(escape_bin_restart)}"


def _merge_args(argv: list[str], extra) -> list[str]:
    """Apply extra options to `argv`, replacing matching defaults and values."""
    argv = list(argv)
    for arg in extra:
        if not arg.startswith("-"):
            argv.append(arg)
            continue
        key = arg.split("=", 1)[0]
        key = OPTION_ALIASES.get(key, key)
        out, i = [], 0
        while i < len(argv):
            a = argv[i]
            akey = a.split("=", 1)[0]
            akey = OPTION_ALIASES.get(akey, akey)
            if akey == key:
                if (
                    a == key
                    and key != "--pty"
                    and i + 1 < len(argv)
                    and not argv[i + 1].startswith("-")
                ):
                    i += 2
                else:
                    i += 1
                continue
            out.append(a)
            i += 1
        argv = out + [arg]
    return argv


def squeue_command(user=None, extra=()) -> list[str]:
    """Return the squeue argv for `user` (default: current user)."""
    return _merge_args(
        ["squeue", "-u", user or getpass.getuser(), "-o", SQUEUE_FORMAT], extra
    )


def squeue(user=None, extra=()) -> int:
    """List the current user's SLURM jobs."""
    cmd = squeue_command(user, extra)
    logger.info(f"queue: {' '.join(cmd)}")
    p = run(cmd)
    if p.returncode != 0:
        raise MoccaError(f"squeue failed:\n{p.stderr.decode().strip()}")
    print(p.stdout.decode())
    return 0


def srun_command(job_name, extra=()) -> list[str]:
    """Return the srun argv for an interactive shell on a compute node."""
    return (
        _merge_args(["srun", *SRUN_NODES, "-J", job_name, *SRUN_RES], extra)
        + SRUN_SHELL
    )


def srun(job_name=None, extra=()) -> None:
    """Replace this process with an interactive shell on a compute node."""
    cmd = srun_command(job_name or Path.cwd().name, extra)
    logger.info(f"running: {' '.join(cmd)}")
    os.execvp(cmd[0], cmd)


# STANDALONE TOOLS
#
# These modes run in the current directory and never touch the SLURM preparation
# core. Each must be the only command and is dispatched before execute().


def free_port(port: int) -> bool:
    """Return True if nothing is listening on (or bound to) the local TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("", port))
        except OSError:
            return False
    return True


def gitlog(n: int = 20) -> int:
    """Fetch all remotes and graph the last `n` commits from all of them."""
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


def jupyterlab() -> int:
    """Start Jupyter Lab, installing it (and its extensions) with uv if missing."""
    if run(["uv", "run", "jupyter", "lab", "--version"]).returncode != 0:
        install = ["uv", "add", *JUPYTER_PACKAGES]
        logger.info(f"running: {' '.join(install)}")
        if run(install, capture_output=False).returncode != 0:
            raise MoccaError("uv add failed; Jupyter Lab was not installed")
        setup_git = ["uv", "run", "nbdime", "config-git", "--enable"]
        logger.info(f"running: {' '.join(setup_git)}")
        if run(setup_git, capture_output=True).returncode != 0:
            raise MoccaError("nbdime config-git failed")
    start = [
        "uv",
        "run",
        "jupyter",
        "lab",
        "--ResourceUseDisplay.track_cpu_percent=True",
    ]
    logger.info(f"running: {' '.join(start)}")
    return run(start, capture_output=False).returncode


def nodetunnel(argv: list[str]) -> int:
    """Forward a local port to `NODE:NODE_PORT` through SSH."""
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


def nvr(host_spec: str = "6666") -> int:
    """Open nvim in neovide at `HOST:PORT` (bare value is PORT)."""
    host, port = "localhost", host_spec  # no colon => port
    if ":" in host_spec:
        host, _, port = host_spec.rpartition(":")
        host = host or "localhost"
        port = port or "6666"
    if not port.isdigit():
        raise MoccaError(f"--nvr: the port must be a number: {host_spec!r}")
    return run(
        ["neovide", f"--server={host}:{port}", "--no-tabs"], capture_output=False
    ).returncode


def read_mocca_header(path: Path) -> tuple[list[dict], int]:
    """Return the JSON header columns and line count of a MOCCA `.dat` file."""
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


def duckdb_columns(meta: list[dict], markers: bool = False) -> str:
    """Return the `read_csv` columns map for `c1..cN` with header types and markers."""
    cols = (
        ["'tsnap': 'DOUBLE'", "'nsnap': 'BIGINT'", "'outputIdsnap': 'BIGINT'"]
        if markers
        else []
    )
    cols += [
        f"'c{i}': '{DUCKDB_TYPES.get(col['type'], 'VARCHAR')}'"
        for i, col in enumerate(meta, 1)
    ]
    return "{" + ", ".join(cols) + "}"


def duckdb_csv(skip: int, meta: list[dict], markers: bool = False) -> str:
    """Return `read_csv()` over the piped, tab-separated data (header skipped)."""
    return (
        f"read_csv('{DUCKDB_STDIN}', auto_detect=false, delim='\t', quote='', header=false, "
        f"null_padding=true, skip={skip}, columns={duckdb_columns(meta, markers)})"
    )


def duckdb_select(meta: list[dict]) -> str:
    """Return `c1..cN` selected as MOCCA column names."""
    return ", ".join(f'c{i} AS "{col["name"]}"' for i, col in enumerate(meta, 1))


def duckdb_system(meta: list[dict], skip: int) -> str:
    """Return SQL creating table `system` with every row named and typed."""
    return f"CREATE TABLE system AS SELECT {duckdb_select(meta)} FROM {duckdb_csv(skip, meta)}"


def duckdb_snapshot(meta: list[dict], skip: int) -> str:
    """Return SQL creating view `snapshot` tagged with marker columns."""
    return (
        "CREATE VIEW snapshot AS SELECT tsnap, nsnap, outputIdsnap, "
        f"{duckdb_select(meta)} FROM {duckdb_csv(skip, meta, markers=True)}"
    )


def stream_into(path: Path, argv: list[str], sql: str, pipeline=DUCKDB_PIPELINE) -> int:
    """Stream `path` through `pipeline` into `argv -c sql`; return the exit code."""
    procs = []
    with open(path, "rb") as source:
        stdin = source
        try:
            for cmd in pipeline:
                proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE)
                procs.append(proc)
                stdin = proc.stdout
            rc = subprocess.run([*argv, "-c", sql], stdin=stdin, check=False).returncode
        finally:
            for proc in procs:  # leftovers blocked on a pipe nobody read
                proc.kill()
                proc.wait()
    if rc != 0:
        logger.error(f"duckdb exited with code {rc}" + (" (killed?)" if rc < 0 else ""))
    return rc


def run_sql(sql: str) -> int:
    """Query `system.dat` and/or `snapshot.dat` in the current directory with DuckDB."""
    if not sql.strip():
        raise MoccaError("--sql needs a SQL query")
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
        snapshot_pipeline = DUCKDB_PIPELINE
        # only stream the snapshot if the query uses it
        if snapshot.is_file() and re.search(r"\bsnapshot\b", sql, re.IGNORECASE):
            meta, skip = read_mocca_header(snapshot)
            snapshot_sql = duckdb_snapshot(meta, skip)
            snapshot_pipeline = (
                *DUCKDB_PIPELINE,
                ["awk", "-v", f"H={skip}", SNAPSHOT_TAGGER],
            )

        if snapshot_sql is None:  # system.dat only: one process, one stream
            return stream_into(system, duck, ";\n".join([*setup, sql]))
        # system.dat is small: load it first, then stream snapshot.dat with the query
        if setup and (rc := stream_into(system, duck, ";\n".join(setup))) != 0:
            return rc
        return stream_into(snapshot, duck, f"{snapshot_sql};\n{sql}", snapshot_pipeline)


def prepare_inputs(path: Path, ref_dir, get_src):
    """Copy simulation inputs into `path`.

    With `ref_dir`, overwrite from it (including `*_nbody.dat`); otherwise create
    only missing default files from `get_src()`.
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
    """Prepare `path`, then submit to sbatch or run locally if `run_sim` is set."""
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
            logger.info(
                f"keeping existing binary {path / 'mocca'} (--keep-mocca-binary)"
            )
        else:
            logger.warning(
                f"--keep-mocca-binary given but there is no {path / 'mocca'}"
            )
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
        logger.info(
            f"prepared {path}; not started (use --run or --run-no-slurm to execute)"
        )
        return

    if not (path / "mocca").is_file():
        raise MoccaError(f"no mocca binary in {path}")

    if local_run:
        argv, _ = mocca_command(escape_bin_restart)
        out = mocca_output(escape_bin_restart)
        logger.info(f"running {' '.join(argv)} locally in {path} (output: {out})")
        with open(path / out, "w") as f:
            p = run(argv, cwd=path, stdout=f, capture_output=False)
        if p.returncode != 0:
            raise MoccaError(
                f"{' '.join(argv)} failed in {path}: exit code {p.returncode}"
            )
        logger.info(f"{path.name}: local run finished")
    else:
        cmd = ["sbatch", *(["--wait"] if wait else []), "mocca.slurm"]
        logger.info(f"submitting: {' '.join(cmd)} (in {path})")
        p = run(cmd, cwd=path)
        if p.returncode != 0:
            raise MoccaError(f"cannot submit slurm job:\n{p.stderr.decode().strip()}")
        logger.info(p.stdout.decode().strip())


def make_mocca(src, opts=None) -> None:
    """Compile MOCCA in `src`; `opts` may include `clean` and one size.

    With `clean`, verify the binary was rebuilt.
    """
    opts = set(filter(None, opts or []))
    if unknown := opts - MOCCA_MAKE_OPTS:
        raise MoccaError(f"Unknown options: {sorted(unknown)}")
    if len(sizes := opts & MOCCA_SIZES) > 1:
        raise MoccaError("--make: choose at most one size from small, large")

    src = fix_path(src)

    if size := next(iter(sizes), None):
        nmax, nbmax3, nsupzo = PARAMS_H_SIZES[size]
        params = src / "MOCCA/params.h"
        text = params.read_text()
        for key, val in {"NMAX": nmax, "NBMAX3": nbmax3, "NSUPZO": nsupzo}.items():
            text, n = re.subn(rf"\b{key}=\d+", f"{key}={val}", text)
            if n == 0:
                logger.warning(f"{params}: {key} not found, not changed")
        params.write_text(text)
        logger.info(
            f"{params}: NMAX={nmax}, NBMAX3={nbmax3}, NSUPZO={nsupzo} ('{size}')"
        )

    mocca_bin = src / "mocca"
    existed_before = mocca_bin.is_file()
    bin_mtime_before = mocca_bin.stat().st_mtime if existed_before else 0

    for target in (["clean"] if "clean" in opts else []) + ["debug"]:
        logger.info(f"running 'make {target}' in {src}")
        p = run(["make", target], cwd=src, capture_output=False)
        if p.returncode != 0:
            raise MoccaError(
                f"compilation failed: 'make {target}' exit code {p.returncode}"
            )
    if not mocca_bin.is_file():
        raise MoccaError(f"mocca binary not created: {mocca_bin}")
    if (
        "clean" in opts
        and existed_before
        and mocca_bin.stat().st_mtime <= bin_mtime_before
    ):
        raise MoccaError(f"mocca binary not rebuilt after 'make clean': {mocca_bin}")
    logger.info(f"compiled {mocca_bin}")


def grep_mocca(src, pattern) -> None:
    """Search MOCCA's Fortran sources and headers for `pattern`."""
    files = sorted(str(f) for f in src.rglob("*") if f.suffix in SOURCE_SUFFIXES)
    if not files:
        raise MoccaError(f"no Fortran source files found in {src}")
    logger.info(f"grep '{pattern}' in {len(files)} files under {src}")
    p = run(["grep", "-nH", "-e", pattern, *files])
    if p.returncode == 0:
        print(p.stdout.decode())
    elif p.returncode == 1:
        logger.warning(f"no matches for '{pattern}'")
    else:
        raise MoccaError(f"grep failed: {p.stderr.decode().strip()}")


def make_opts(s):
    """Validate comma-separated --make options."""
    opts = set(s.split(",")) - {""}
    if unknown := opts - MOCCA_MAKE_OPTS:
        raise ArgumentTypeError(f"unknown --make option(s): {sorted(unknown)}")
    if len(opts & MOCCA_SIZES) > 1:
        raise ArgumentTypeError("--make: choose at most one size from small, large")
    return s


def parse_args(args=None):
    """Parse command-line arguments."""
    parser = ArgumentParser(
        description="MOCCA simulation runner for SLURM clusters. Without --run/--submit, "
        "simulations are only prepared; --run-no-slurm executes MOCCA locally."
    )

    parser.add_argument(
        "paths",
        type=Path,
        default=[],
        nargs="*",
        help="simulation directories (created if missing; default: current one)",
    )
    parser.add_argument(
        "--grep",
        type=str,
        default=None,
        help="search MOCCA source files for PATTERN (uses --mocca-src or a MOCCA checkout)",
    )

    mocca = parser.add_argument_group("MOCCA source and build")
    mocca.add_argument(
        "--mocca-src",
        type=Path,
        default=None,
        help="MOCCA's src/ directory (default: <git-root>/mocca/src, else <git-root>/src)",
    )
    mocca.add_argument(
        "--make",
        type=make_opts,
        nargs="?",
        default=None,
        const="",
        help="compile MOCCA before preparing (comma-separated: clean,small,large; "
        "at most one path and one size)",
    )
    mocca.add_argument(
        "--mocca-binary",
        type=Path,
        default=None,
        help="copy this binary instead of <mocca-src>/mocca",
    )
    mocca.add_argument(
        "-k",
        "--keep-mocca-binary",
        action="store_true",
        help="do not copy the binary; keep the existing one in the simulation directory",
    )

    prep = parser.add_argument_group("simulation preparation")
    prep.add_argument(
        "--from",
        type=Path,
        default=None,
        dest="ref_dir",
        help="reference directory whose mocca.ini, mocca.slurm and *_nbody.dat "
        "always overwrite simulation files (never copies the binary)",
    )
    prep.add_argument(
        "--moccaini",
        type=moccaini_arg,
        default=None,
        help="mocca.ini changes: JSON object, @FILE (JSON/JSONC), or key=value;... "
        "(applied before --grid)",
    )
    prep.add_argument(
        "--grid",
        type=str,
        default=None,
        help="JSON object string or file defining a parameter grid (exactly one path)",
    )
    prep.add_argument(
        "--clean",
        nargs="?",
        const="outputs",
        default=None,
        choices=CLEAN_MODES,
        help="clean simulation files: outputs (default) keeps mocca and *_nbody.dat "
        "plus mocca.ini/mocca.slurm; all keeps only mocca.ini/mocca.slurm",
    )

    slurm = parser.add_argument_group("SLURM execution")
    slurm.add_argument(
        "--user-email",
        type=str,
        default=None,
        help="email for SLURM notifications (default: MOCCARUN_EMAIL, git config "
        "user.email, then EMAIL; required with --submit)",
    )
    slurm.add_argument(
        "-p",
        "--partition",
        type=str,
        choices=list(PARTITIONS),
        default=None,
        help="SLURM partition; sets its time, memory and runmaxcpu limit (default: keep)",
    )
    slurm.add_argument(
        "--run-no-slurm",
        action="store_true",
        help="run MOCCA locally instead of sbatch (output zzz, or "
        "zzz-escape-bin-restart with --escape-bin-restart; no email needed)",
    )
    slurm.add_argument(
        "-r",
        "--submit",
        "--run",
        "--sbatch",
        dest="submit",
        nargs=REMAINDER,
        default=None,
        metavar="SBATCH_ARG",
        help="submit simulation(s); must be last: following arguments are sbatch "
        "options replacing matching #SBATCH lines (e.g. --run -J myjob); without "
        "it only prepare files",
    )
    slurm.add_argument(
        "--escape-bin-restart",
        action="store_true",
        help="run MOCCA with --escape-bin-restart (output zzz-escape-bin-restart)",
    )
    slurm.add_argument(
        "--wait",
        action="store_true",
        help="pass --wait to sbatch (wait for submitted jobs to finish)",
    )

    queue = parser.add_argument_group("queue and compute nodes")
    queue.add_argument(
        "--squeue",
        nargs=REMAINDER,
        default=None,
        metavar="ARG",
        help="list your SLURM jobs (standalone; must be last); following arguments "
        "are passed to squeue",
    )
    queue.add_argument(
        "--srun",
        nargs=REMAINDER,
        default=None,
        metavar="ARG",
        help="interactive shell on a compute node (srun -N 1 -J NAME --mem-per-cpu=8GB "
        "-p bigmem --pty bash); NAME is the directory name or path; following "
        "arguments are passed to srun; cannot be combined with other options",
    )

    standalone = parser.add_argument_group("standalone tools (current directory only)")
    standalone.add_argument(
        "--gitlog",
        nargs="?",
        const=20,
        type=int,
        default=None,
        metavar="N",
        help="fetch all remotes and graph the last N commits from all of them (default 20)",
    )
    standalone.add_argument(
        "--jupyterlab",
        action="store_true",
        help="start Jupyter Lab (installs it and its extensions with uv if missing)",
    )
    standalone.add_argument(
        "--nodetunnel",
        nargs=REMAINDER,
        default=None,
        metavar="ARG",
        help="ssh tunnel [LOCAL_PORT:]NODE:NODE_PORT [ssh options...]; jump host "
        "from NODETUNNEL_JUMP (default chuck); must be last",
    )
    standalone.add_argument(
        "--nvr",
        nargs="?",
        const="6666",
        type=str,
        default=None,
        metavar="[HOST:][PORT]",
        help="open nvim in neovide (--server HOST:PORT; default localhost:6666); "
        "no colon means PORT",
    )
    standalone.add_argument(
        "--sql",
        type=str,
        default=None,
        metavar="SQL",
        help="run SQL on system.dat/snapshot.dat of the current directory "
        "(views: system, snapshot with tsnap, nsnap, outputIdsnap)",
    )

    misc = parser.add_argument_group("misc")
    misc.add_argument("--version", action="store_true", help="show version and exit")
    misc.add_argument(
        "--logLevel",
        action="store",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="logging level (default INFO)",
        default="INFO",
    )

    return parser.parse_args(args)


def parse_sbatch_args(tokens):
    """Parse --submit arguments into (key, value, separator) updates."""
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
        elif i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
            value = tokens[i + 1]
            if "\n" in value:
                raise MoccaError("newline in --submit value")
            updates.append((token, value, " "))
            i += 2
        else:
            updates.append((token, None, ""))
            i += 1
    return updates


def validate_submit_args(args):
    """Validate and parse --submit arguments; return sbatch updates."""
    if args.submit is None:
        return []
    updates = parse_sbatch_args(args.submit)
    if args.run_no_slurm:
        raise MoccaError("--submit cannot be combined with --run-no-slurm")
    if args.grep is not None:
        raise MoccaError("--submit cannot be combined with --grep")
    for key, _, _ in updates:
        if key in {"--srun", "--run-no-slurm", "--grep"}:
            raise MoccaError(f"{key} cannot be combined with --submit")
    return updates


def _grid_token(value) -> str:
    """Turn a grid key or value into a path-safe token."""
    return re.sub(r"[/\\\s]+", "_", str(value))


def grid_targets(base: str | Path, grid_arg: str):
    """Yield (path, mocca.ini changes) for every grid point."""
    grid_file = Path(grid_arg)
    try:
        grid = json.loads(grid_file.read_text() if grid_file.is_file() else grid_arg)
    except json.JSONDecodeError as e:
        raise MoccaError(f"--grid is neither a JSON file nor a JSON string: {e}") from e
    if not isinstance(grid, dict):
        raise MoccaError("--grid must be a JSON object of parameter -> value(s)")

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
            f"{_grid_token(k)}={_grid_token(v)}" for k, v in changes.items()
        )
        yield Path(base) / name, changes


def paths_of(args) -> list[Path]:
    """Return the positional paths, or the current directory if none were given."""
    return args.paths or [Path(".")]


def _given(value) -> bool:
    """Return whether an argparse value was supplied."""
    return value is not None and value is not False


def other_options(args, allowed: set[str]) -> list[str]:
    """Return sorted option names given outside `allowed`."""
    return sorted(
        "--" + OPTION_NAMES.get(k, k.replace("_", "-"))
        for k, v in vars(args).items()
        if k not in allowed and _given(v)
    )


def prepare_requested(args) -> bool:
    """Return True if an option requiring simulation preparation was given."""
    return bool(other_options(args, BASE_ALLOWED | {"make", "mocca_src"}))


def execute_srun(args) -> int:
    """Run --srun as an interactive shell, alone or with one job path."""
    if len(args.paths) > 1:
        raise MoccaError(f"--srun takes at most one path, given {len(args.paths)}")
    if others := other_options(args, BASE_ALLOWED | {"srun"}):
        raise MoccaError(f"--srun cannot be combined with {', '.join(others)}")
    extra = args.srun or []
    if extra and not extra[0].startswith("-"):
        raise MoccaError(
            f"--srun: not an srun argument: {extra[0]} (paths go before --srun)"
        )
    keys = {arg.split("=", 1)[0] for arg in extra}
    if keys & {"--submit", "--run", "--sbatch"}:
        raise MoccaError("--srun cannot be combined with --submit")
    if "--squeue" in keys:
        raise MoccaError("--srun cannot be combined with --squeue")
    job_name = args.paths[0].name if args.paths else None
    srun(job_name=job_name, extra=extra)
    return 0  # not reached: srun replaces this process


def execute_standalone(args) -> int | None:
    """Run an exclusive standalone tool, if requested."""
    mode = next((m for m in STANDALONE_MODES if _given(getattr(args, m))), None)
    if mode is None:
        return None
    option = "--" + OPTION_NAMES.get(mode, mode.replace("_", "-"))
    if args.paths:
        raise MoccaError(f"{option} runs in the current directory and takes no paths")
    if others := other_options(args, BASE_ALLOWED | {mode}):
        raise MoccaError(f"{option} cannot be combined with {', '.join(others)}")
    rc = {
        "gitlog": lambda: gitlog(args.gitlog),
        "jupyterlab": jupyterlab,
        "nodetunnel": lambda: nodetunnel(args.nodetunnel),
        "nvr": lambda: nvr(args.nvr),
        "squeue": lambda: squeue(extra=args.squeue or []),
        "sql": lambda: run_sql(args.sql),
    }[mode]()
    return 0 if rc is None else rc


def execute(args) -> int:
    """Run --srun, --grep, or the simulation workflow."""
    if args.srun is not None:
        return execute_srun(args)

    submit_updates = validate_submit_args(args)
    paths = paths_of(args)
    if args.grep is not None:
        grep_mocca(resolve_mocca_src(args.mocca_src, paths[0]), args.grep)
        return 0
    return execute_simulations(args, submit_updates)


def execute_simulations(args, submit_updates) -> int:
    """Prepare (and, with --submit, start) every simulation; return 0 if all succeeded."""
    paths = paths_of(args)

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
                        raise MoccaError(f"bad --submit job name template: {value}")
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
    """Log to stderr: `LEVEL message`; DEBUG adds time and code location."""
    fmt = "<level>{level: <7}</level> {message}"
    if level == "DEBUG":
        fmt = (
            "<green>{time:HH:mm:ss}</green> " + fmt + " <dim>({function}:{line})</dim>"
        )
    logger.remove()
    logger.add(sys.stderr, level=level, format=fmt)


def main(argv=None) -> int:
    """Run the CLI and return the process exit code."""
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
