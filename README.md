# MOCCARUN

MOCCA simulation runner for SLURM clusters.

## Installation

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
make install
```

Installs the `mrun` CLI from the current branch (`uv tool install .`).

The version is derived from git tags by [setuptools-scm](https://github.com/pypa/setuptools-scm) at build time, so `mrun --version` identifies the exact code: `0.2.0` on a tag, `0.2.0.dev4+g1a2b3c4` four commits later, with a `+...d20261210` suffix when the work tree is dirty. Nothing needs to be bumped by hand.

## Quick Start

```bash
# Prepare a simulation directory (default: dry-run, no submission)
mrun path/to/simulation

# Run it (submit to sbatch)
mrun path/to/simulation --run

# Run it locally, without sbatch or an email
mrun path/to/simulation --run-no-slurm

# Short alias for --partition
mrun path/to/simulation -p short

# Override mocca.ini parameters (JSON object, @file, or key=value;...)
mrun path/to/simulation --moccaini '{"tdelay_fraction": 0.0}'
mrun path/to/simulation --moccaini 'tdelay_fraction=0.0;n=7'
mrun path/to/simulation --moccaini @params.json   # or @params.jsonc (comments allowed)

# Compile MOCCA (once), then prepare
mrun path/to/simulation --make clean,large

# Just compile (no files are prepared; the path only locates MOCCA)
mrun path/to/simulation --make

# Start from another simulation's mocca.ini, mocca.slurm, *_nbody.dat (always overwrites)
mrun path/to/simulation --from path/to/reference

# Grid of simulations
mrun path/to/grid --grid '{"n": [1000, 2000]}' --from path/to/reference

# Clear outputs, keeping mocca.ini and mocca.slurm
mrun path/to/simulation --clean

# Clear everything except binary and data files
mrun path/to/simulation --clean all

# My jobs on the queue (wide job-name column)
mrun --squeue

# Submit a simulation, then list the queue
mrun path/to/simulation --squeue --run

# Replace existing #SBATCH lines with sbatch options (must be last)
mrun path/to/simulation --submit -J myjob -p short --time=1:00:00

# Job-name templates over several paths or a grid
mrun path/to/sim1 path/to/sim2 --run -J 'job_{f}_{d}'
mrun path/to/grid --grid '{"n": [1000, 2000]}' --run -J 'g_{d}'

# Interactive shell on a compute node (equivalent to the srun command shown by --help)
mrun --srun

# ... on a specific node, with more memory
mrun path/to/simulation --srun -w chuck-13 --mem-per-cpu=16GB

# Standalone tools (each runs alone in the current directory; --squeue may be added)
mrun --gitlog 10                        # graph the last 10 commits from all remotes
mrun --jupyterlab                       # start Jupyter Lab (installed with uv if missing)
mrun --nodetunnel 8888:chuck-13:8888     # ssh -L 8888:localhost:8888 (via $NODETUNNEL_JUMP)
mrun --nvr me@chuck:6666                 # remote nvim in neovide through an ssh tunnel
mrun --sql "SELECT tsnap, count(*) FROM snapshot GROUP BY ALL"   # in a sim dir
```

## Key Features

- **Default is dry-run**: `mrun` only prepares files; use `-r`/`--submit`/`--run`/`--sbatch` to submit to sbatch
- **Submission is last**: `--submit` (and its aliases) must be the last option; every following argument is an sbatch option. Paths and mrun options go before it. Example: `mrun dir1 dir2 --run -J 'job_{f}_{d}'`
- **Sbatch overrides**: each `--submit` argument replaces the matching existing `#SBATCH` line in `mocca.slurm` (commented `##SBATCH` lines included); keys are exact (`-J`, not `--job-name`). A missing line is an error. Raw sbatch options are applied last, so they override `-p`/`--user-email`/default job name. A value that starts with `-` must use `=`: `--submit --comment=-foo`. Raw `-p`/`--time`/`--mem-per-cpu` only edit `mocca.slurm`; `runmaxcpu` still follows `-p`/`--partition` (or stays unchanged)
- **Linear chaining**: `--make`, `--clean`, `--submit` compose as compile → prepare (with `--clean` after the input copy) → run per path. `--make` alone (no other preparing option) only compiles — a bare path just locates MOCCA, nothing is created or copied. `--make` and `--grid` each require at most/exactly one path
- **`--clean`**: clean output files (`outputs` keeps binary+data files; `all` keeps only ini+slurm). Runs **after** the `mocca.ini`/`mocca.slurm`/`*_nbody.dat` copy (from MOCCA's src or `--from`), before the binary copy — so `--from ref --clean all` starts from ref's configs with no nbody.dat files
- **`--squeue`**: lists only your jobs, with a wide job-name column (`%.48j`); alone it just lists the queue (other options are reported as ignored), otherwise it runs **last**, after the simulations it was combined with. Put it before `--submit` (`mrun dir --squeue --run`); a trailing `--squeue` is an sbatch argument
- **`--srun`**: interactive shell on a compute node: `srun -N 1 -J <name> --mem-per-cpu=8GB -p bigmem --pty bash`. The job is named after the current directory (or the given path). Arguments after `--srun` are passed to srun, overriding the defaults (`-J NAME`, `-w NODE`, `--mem-per-cpu=16GB`, ...). `mrun` **becomes** `srun` (nothing is waited for, captured or logged, and there is no exit code): the terminal belongs to the session until it ends. It cannot be combined with any other option (a single path, only naming the job, is allowed)
- **Paths are positional**: place them before option values, e.g. `mrun path/to/sim --make clean,large`. A path after `--make`/`--clean` is rejected as an unexpected option value; a path after `--submit` is rejected as an sbatch argument
- **MOCCA code**: looked up in `<git-root>/mocca/src` (MOCCA as a submodule/subdirectory of your project), else `<git-root>/src` (inside MOCCA's own repository); the first takes precedence. A candidate is accepted only if its git repository is named `mocca` on a remote and MOCCA-specific files are tracked by git there. Override with `--mocca-src PATH` (verified the same way)
- **Preparation** (default `mrun`): creates the directory; copies `mocca.ini` (from `mocca-default-2pop.ini`) and `mocca.slurm` from MOCCA's `src/` **only if missing** (existing files are never overwritten, but `--moccaini`, `-p`, email, job name are still applied); `--from DIR` always overwrites them from `DIR`
- **`--moccaini`**: changes `mocca.ini` values. Accepts a JSON object (`'{"n": 7}'`), a file (`@params.json`, `@params.jsonc` with comments), or `key=value;key2=value2` (values are strings, spaces around `=` and `,` optional). Applied to the copied/`--from` file, **before** `--grid` (so grid values win). Edited lines are normalized (`key = value`, one space after each comma, two spaces before a kept comment); changes are logged (`mocca.ini: n = 1000 -> 7`, or `no changes`)
- **`mocca` binary**: copied from `<mocca-src>/mocca` (after `--make`, if given) on every run, never from `--from`. `--mocca-binary PATH` copies a specific binary instead; `-k`/`--keep-mocca-binary` does not copy it (keeps the existing one)
- **Logging**: every action (directories created, files copied/kept/overwritten, `mocca.ini`/`mocca.slurm` edits, compilation, submission, cleaning), warning and rejection is logged to stderr at the default `INFO` level; a failing simulation does not stop the others, a summary is printed and the exit code is 1. `--logLevel DEBUG` adds the executed commands, `WARNING`/`ERROR` quiet it down. A `tcomp` in `mocca.ini` below the effective CPU limit (`runmaxcpu`, or the partition max when `runmaxcpu = 0`) is reported as a warning — MOCCA would then stop before the partition time is used up
- **Nothing is submitted without `--submit`**: `mrun` only prepares files by default. `--run-no-slurm` executes MOCCA locally instead of submitting; it cannot be combined with `--submit` (nor with `--srun`)
- **Email**: auto-detected from CLI arg, env var, or git config. It is required to submit; without it a prepare or `--run-no-slurm` only warns and leaves `##SBATCH --mail-user` unchanged. `--submit --mail-user=...` overrides detection

## Standalone tools

These modes are independent of the SLURM core. Each one must be the only command
(plus its own arguments); only `--squeue` may be added. They work in the current
directory.

| option | what it does |
|---|---|
| `--gitlog [N]` | `git fetch --all --prune`, then a graph of the last N (default 20) commits from all remotes |
| `--jupyterlab` | starts Jupyter Lab; if it is missing, `uv add` of Jupyter Lab + extensions and `nbdime config-git --enable` first |
| `--nodetunnel [L:]NODE:P [ssh args...]` | port forward to a cluster node (`ssh -N -J $NODETUNNEL_JUMP ...`, jump host default `chuck`); the local port is bumped until free; must be last |
| `--nvr [HOST][:PORT]` | tunnels to a remote nvim (`--listen`, default port 6666) and opens neovide on it; host defaults to `localhost`, a bare value is the port |
| `--sql SQL` | runs SQL on `system.dat` / `snapshot.dat` of the current simulation directory |

`--sql` (needs the DuckDB CLI) exposes two views built on the fly from the files'
own JSON headers: `system` and `snapshot`. In `snapshot`, every row carries its
marker values `tsnap`, `nsnap` and `outputIdsnap`. The data is streamed through
`tr`/`sed`/`awk` into DuckDB, so nothing is loaded into memory: a query scans the
file once, but only the columns it references are parsed. For repeated slice
queries, materialize once:
`mrun --sql "COPY (SELECT * FROM snapshot) TO 'snapshot.parquet'"` and query
the Parquet file afterwards.

## Email

SLURM notifications use email auto-detected in this priority:
1. `--user-email` CLI arg
2. `MOCCARUN_EMAIL` env var
3. `git config user.email`
4. `EMAIL` env var

Missing email is an error with `--submit`, but only a warning when preparing or running locally (`--run-no-slurm`).

## Development

```bash
make sync        # uv sync --extra dev
make test        # uv run pytest
make clean
```

Code map for the single-module CLI (`moccarun.py`): constants and `MoccaError` → path/subprocess/email helpers → MOCCA discovery → `mocca.ini`/`mocca.slurm` editors → SLURM commands → `moccarun()`/`make_mocca()` → `parse_args()`/validation/grid → `main()`.

Optional lint: `uv tool run ruff check moccarun.py tests` (not enforced by CI).

---

## License

See [LICENSE](LICENSE) for details.
test
test
