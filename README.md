# MOCCARUN

MOCCA simulation runner for SLURM clusters.

## Installation

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
make install
```

Installs the `mrun` CLI with `uv tool install --force --no-cache .`. The version is
derived from git tags by [setuptools-scm](https://github.com/pypa/setuptools-scm) at
build time: `mrun --version` reports e.g. `2.0.0` on a tag, `2.0.0.dev4+g1a2b3c4`
four commits later, with a `+...dYYYYMMDD` suffix when the work tree is dirty.

## Quick Start

```bash
# Prepare a simulation directory (no submission)
mrun path/to/simulation

# Submit it (sbatch); -p/--partition sets partition, time, memory and runmaxcpu
mrun path/to/simulation -p short --run

# Run locally, without sbatch or an email
mrun path/to/simulation --run-no-slurm

# Override mocca.ini values (JSON object, @file, or key=value;...)
mrun path/to/simulation --moccaini '{"tdelay_fraction": 0.0}'
mrun path/to/simulation --moccaini 'tdelay_fraction=0.0;n=7'
mrun path/to/simulation --moccaini @params.json   # or @params.jsonc

# Compile MOCCA, then prepare; --make alone only compiles
mrun path/to/simulation --make clean,large
mrun path/to/simulation --make

# Start from another simulation's mocca.ini, mocca.slurm and *_nbody.dat
mrun path/to/simulation --from path/to/reference

# Grid of simulations; {f} is the directory name, {d} the target index
mrun path/to/grid --grid '{"n": [1000, 2000]}' --run -J 'job_{f}_{d}'

# Clean outputs (keeps binary+data+ini+slurm); clean all keeps only ini+slurm
mrun path/to/simulation --clean
mrun path/to/simulation --clean all

# Queue and interactive compute shell
mrun --squeue
mrun --squeue -u alice --states=RUNNING
mrun path/to/simulation --srun -w chuck-13 --mem-per-cpu=16GB

# Standalone tools (run in the current directory)
mrun --gitlog 10
mrun --grep 'subroutine foo'
mrun --jupyterlab
mrun --nodetunnel 8888:chuck-13:8888
mrun --nvr chuck:6666
mrun --sql "SELECT tsnap, count(*) FROM snapshot GROUP BY ALL"
```

## Preparation

`mrun` creates the simulation directory and copies `mocca.ini` (from
`mocca-default-2pop.ini`) and `mocca.slurm` from MOCCA's `src/` only when missing;
existing files are never overwritten unless `--from DIR` is given (which copies
`mocca.ini`, `mocca.slurm` and `*_nbody.dat` from `DIR`). The `mocca` binary is copied
from `<mocca-src>/mocca` (or `--mocca-binary PATH`) on every run; `-k`/`--keep-mocca-binary`
keeps the existing binary. `--from` never copies a binary.

- **MOCCA source**: looked up in `<git-root>/mocca/src` (submodule/subdirectory),
  else `<git-root>/src` (MOCCA's own repository); candidates are accepted only when
  a remote is named `mocca` and MOCCA-specific files are tracked by git there.
  `--mocca-src PATH` overrides this, with the same verification.
- **`--moccaini`**: accepts a JSON object, `@params.json`/`@params.jsonc` (comments
  allowed), or `key=value;key2=value2`. Applied to the copied or `--from` file before
  `--grid`, so grid values win. Only edited lines are normalized (`key = value  # comment`);
  all other lines and line endings are preserved. Changes are logged (`no changes` if
  nothing differs).
- **`--clean`**: runs after the input copy and before the binary copy. `outputs`
  (default) keeps `mocca`, `mocca.ini`, `mocca.slurm`, `binary_nbody.dat` and
  `single_nbody.dat`; `all` keeps only `mocca.ini` and `mocca.slurm`.
- **`--make`**: compiles MOCCA before preparing (`clean`, `small`, `large`; at most
  one size), or only compiles when no other preparing option is given. It takes at
  most one path. `--grid` takes exactly one path; grid changes are merged after
  `--moccaini`.
- **Paths** are positional and go before option values. A path after `--make` or
  `--clean` is an unexpected option value; a path after `--submit` is an sbatch argument.
  A failing simulation does not stop the remaining targets; `mrun` logs a summary and
  exits with 1 if any failed.

## SLURM execution

`--run` (aliases `-r`, `--submit`, `--sbatch`) must be last: every following argument
is an sbatch option that replaces the matching existing `#SBATCH` line in `mocca.slurm`
(commented `##SBATCH` lines included). Keys are exact (`-J`, not `--job-name`); a missing
line is an error. A value starting with `-` must use `=`, e.g. `--submit --comment=-foo`.
Raw sbatch options are applied last and override `-p`/--user-email/default job names;
raw `-p`/--time/--mem-per-cpu only edit `mocca.slurm`, while `runmaxcpu` follows
`-p/--partition` (or stays unchanged).

- **`--partition` / `-p`**: one of `short`, `long`, `bigmem`; updates partition, time
  limit and memory in a prepared `mocca.slurm` and sets `runmaxcpu` to 90% of the
  partition limit. A `tcomp` below the effective limit is warned about.
- **`--wait`**: passes `--wait` to sbatch to wait for the submitted job.
- **`--escape-bin-restart`**: runs `./mocca --escape-bin-restart > zzz-escape-bin-restart`
  (default output is `zzz`).
- **`--run-no-slurm`**: runs MOCCA locally instead of submitting; no email is needed
  and it cannot be combined with `--submit` or `--srun`.
- **Job-name templates**: `{f}` expands to the simulation directory name and `{d}` to
  the target index for multiple paths or grid targets, e.g. `-J 'job_{f}_{d}'`.

## Email and logging

SLURM notifications use email in this priority: `--user-email` CLI arg,
`MOCCARUN_EMAIL` env var, `git config user.email`, then `EMAIL` env var. Missing
email is an error with `--submit`, but only a warning when preparing or using
`--run-no-slurm`; it leaves `##SBATCH --mail-user` unchanged. `--submit --mail-user=...`
overrides detection.

Logs go to stderr at `INFO` by default and include every action, warning and failure.
`--logLevel DEBUG` adds time, location and executed commands; `WARNING`/`ERROR` quiet
it down. A `tcomp` in `mocca.ini` below the effective CPU limit (`runmaxcpu`, or the
partition limit when `runmaxcpu = 0`) is reported as a warning.

## Queue, compute nodes and standalone tools

`--squeue` is a standalone mode and must be last: trailing arguments are passed to
`squeue`. It lists only the current user's jobs with a wide job-name column
(`squeue -u <current user> -o <format>`) and prints the result. `-u`/`--user` replaces
the default user filter and `-o`/`--format` replaces the default format; other squeue
options are allowed. It cannot be combined with simulation options, `--user-email`
or `--srun` (only `--version`/`--logLevel` may precede it).

`--srun` opens an interactive shell on a compute node, named after the current
directory or an optional single path: `srun -N 1 -J <name> --mem-per-cpu=8GB -p bigmem
--pty bash`. Arguments after `--srun` override matching defaults (`-J NAME`, `-w NODE`,
`--mem-per-cpu=16GB`, ...). `mrun` becomes `srun`, so the terminal belongs to the
session until it ends; it cannot be combined with other options.

| standalone option | what it does |
|---|---|
| `--gitlog [N]` | `git fetch --all --prune`, then graph the last N (default 20) commits from all remotes |
| `--grep PATTERN [PATH]` | search MOCCA's Fortran sources/headers (-nH); uses the MOCCA checkout for PATH or the current directory |
| `--jupyterlab` | start Jupyter Lab; if missing, `uv add` Jupyter Lab + extensions and enable `nbdime` git integration first |
| `--nodetunnel [L:]NODE:P [ssh args...]` | port forward through `ssh -N -J $NODETUNNEL_JUMP` (jump host default `chuck`); bumps the local port until free; must be last |
| `--nvr [HOST:][PORT]` | open nvim in neovide (`--server HOST:PORT`, default `localhost:6666`); no colon means PORT |
| `--sql SQL` | run SQL on `system.dat`/`snapshot.dat` of the current directory |

Standalone tools run in the current directory and must be the only command (plus their
own arguments); only `--squeue` is its own exclusive standalone mode.

`--sql` (needs the DuckDB CLI) exposes two views built on the fly from the files' own
JSON headers: `system` and `snapshot`. In `snapshot`, every row carries its marker values
`tsnap`, `nsnap` and `outputIdsnap`. Data is streamed through `tr`/`sed`/`awk` into
DuckDB, so nothing is loaded into memory: each query scans the file once and parses only
referenced columns. To materialize for repeated slice queries:
`mrun --sql "COPY (SELECT * FROM snapshot) TO 'snapshot.parquet'"`.

## Development

```bash
make sync        # uv sync --extra dev
make test        # uv run pytest
make clean
```

Code map for the single-module CLI (`moccarun.py`): constants and `MoccaError` →
path/subprocess/email helpers → MOCCA discovery → `mocca.ini`/`mocca.slurm` editors →
SLURM commands and standalone tools → DuckDB/`--sql` → preparation/execution →
CLI parsing/validation/grid → `main()`.

Optional lint: `uv tool run ruff check moccarun.py tests` (not enforced by CI).

---

## License

See [LICENSE](LICENSE) for details.
