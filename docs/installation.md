# Installation

The `flint` module itself is built in pure Python and can be installed using `pip`. We highly recommend using [uv](https://docs.astral.sh/uv/) for speedy installation.

We publish releases on PyPI:

```bash
# PyPI release
pip install askap-flint
```

You can also install directly from the git repository:

```bash
# Direct git install (latest push)
pip install git+https://github.com/flint-crew/flint.git
```

Or, from a local clone:

```bash
git clone https://github.com/flint-crew/flint.git
cd flint
pip install -e .
```

## Python support

We are currently supporting Python >=3.11, which is enforced in the `pyproject.toml`:

```toml
requires-python = ">=3.11"
```

The `dp3` extra (also pulled in by `iono` and `all`) has no Python 3.14 wheels until DP3 6.7.0 is released.

## External Dependencies

For compiled tools, `flint` uses `singularity` containers. Users must install `singularity` or `apptainer` on their system for these to work. If given the choice, install `apptainer`, which is the community developed and maintained fork of `singularity`.

`Flint` does not attempt to install `singularity` or `apptainer` .

## Containerised install

We now support a containerised installation. Note that these containers internally contain `apptainer`. We have not tested nested containers for stability. The primary build script is available in `containers/Dockerfile`. We also provide pre-built images on [GitHub](https://github.com/flint-crew/flint/pkgs/container/flint). You can pull these by running either:

```bash
# Using Docker
# If on ARM (i.e. Apple Silicon) the `--platform=linux/x86_64` is required
docker pull ghcr.io/flint-crew/flint:{tag} --platform=linux/x86_64
```

or

```bash
# Using apptainer/singulartiy
singularity pull docker://ghcr.io/flint-crew/flint:{tag}
```

See the [GitHub packages](https://github.com/flint-crew/flint/pkgs/container/flint) page for the list of available version tags.

To test a version of `flint` that is not released, such as a pull request, branch or commit, build a container of it with the **Try a flint container** workflow: open Actions, then **Try a flint container**, then **Run workflow**, and type a pull request number, branch, tag or commit. Or, from a terminal:

```bash
gh workflow run docker-try.yml -f ref=478
```

The image is pushed as `ghcr.io/flint-crew/flint:try-<label>`, where the label is `pr-<number>`, the branch or tag name, or the commit. The run summary lists the `apptainer pull` command.

The image installs `flint` with its `all` optional dependencies: `casa`, `rmsynth`, `dp3`, `iono` and `extras`. `extras` adds `vis_download`, which downloads visibilities and holography from CASDA. Run `casda_login <username>` once to store your CASDA password, and later `vis_download --username <username> <sbid>` runs will not ask for it (setting `CASDA_USERNAME` works in place of `--username`). The password is stored unencrypted in `~/.local/share/python_keyring/keyring_pass.cfg`, and only you can read the file.

To run pipelines from the container on a Slurm cluster, see [Running flint from its container on Slurm](container_slurm.md).

## Containers

We separately maintain a set of required containers. Pre-built containers are hosted on the [GitHub container registry](https://github.com/orgs/flint-crew/packages?repo_name=flint-containers), and the underlying build scripts can be found over in the [`flint-containers` repository](https://github.com/flint-crew/flint-containers).

With `flint` installed, you can use the `flint_containers` CLI to download or check the required containers:

```{argparse}
:ref: flint.containers.get_parser
:prog: flint_containers
:path: download
```

Each container release `{tag}` is published in three builds:

| Tag | `--cpu` | Runs on |
| --- | --- | --- |
| `{tag}` | `portable` (default) | Any 64-bit x86 or ARM CPU |
| `{tag}-x86-64-v3` | `x86-64-v3` | x86 CPUs with AVX2 (most Intel and AMD CPUs from about 2015) |
| `{tag}-x86-64-v4` | `x86-64-v4` | x86 CPUs with AVX-512 (e.g. Intel Sapphire Rapids, AMD Zen 4) |

The `-x86-64-v3` and `-x86-64-v4` builds are faster, but will not start on a CPU
that lacks those instructions. `--cpu auto` picks the highest level the machine
running the command supports, based on the flags in `/proc/cpuinfo`, and falls
back to `portable` on non-x86 machines.

The default release is `v1.6.0`, which is also the oldest this version of `flint`
supports. Pass `--tag` to download a newer one.

```{admonition} Caution
:class: caution

On a cluster, run the download (or at least `--cpu auto`) on a compute node rather than the login node, e.g. through `srun` or a batch job. Login and compute nodes often have different CPUs, and a container built for a newer CPU than the one it runs on fails with an "illegal instruction" error. If the compute nodes are mixed, pick the level the oldest of them supports.

Containers that already exist in the download directory are not replaced, so use a new directory (or remove the old files) when changing `--cpu`.
```

In a future release it is planned that tasks or processes that require a container
will internally resolve them automatically. For the moment though it is expected
that the user provides the appropriate set of paths through CLI keyword arguments.

## Catalogues

Some functions within `flint` require access to known external catalogues. These may be downloaded via

```{argparse}
:ref: flint.catalogue.get_parser
:prog: flint_catalgoues
:path: download
```

Once these catalogues have been downloaded the `reference_directory` will be required as an input into key functions. The `flint` infrastructure will then access the appropriate reference catalogue as required.

```{admonition} Caution
:class: caution

Internally the `astroquery` package is used to manage catalogue downloads from `vizier`. Should these fail (.e.g. due to disk quota issues) be sure to clear the `astropy` cache space be re-attempting. Situations have been noted where incomplete file downloads are stored in `astropy`'s cache space, leading `astroquery` to erroneously believe a query request is available. A `UnpicklingError: pickle data was truncated` error is a typical indicator of this.
```

## Installing casacore

Provided an appropriate environment, installinf `flint` should be as simple as a
`pip install`. However, on some systems there are interactions with `casacore` and building
`python-casacore` appropriately. Issues have been noted when interacting with
large measurement sets across components with different `casacore` versions.
This seems to happen even across container boundaries (i.e. different versions
in containers might play a role). The exact cause is not at all understood, but
it appears to be related to the version of `python-casacore`, `numpy` and
whether pre-built wheels are used. In recent releases this problem does appear
to have been eliminated, almost certainly in upstream dependencies.

In practise it might be easier to leverage `conda` to install the appropriate
`boost` and `casacore` libraries.

We have split out the `pip` dependencies that rely on `python-casacore`. These
can be installed by running from within thg `git clone` `flint` repository folder:

```bash
pip install '.[casa]'
```

A helpful script below may be of use.

```bash
BRANCH="main" # replace this with appropriate branch or tag
DIR="flint_${BRANCH}"
PYVERSION="3.12"

mkdir "${DIR}" || exit
cd "${DIR}" || exit


git clone git@github.com:tjgalvin/flint.git && \
        cd flint && \
        git checkout "${BRANCH}"

conda create -y  -n "${DIR}" python="${PYVERSION}" &&  \
        source /home/$(whoami)/.bashrc && \
        conda activate "${DIR}" && \
        conda install -y -c conda-forge boost casacore && \
        PIP_NO_BINARY="python-casacore" pip install -e '.[casa]'
```

This should set up an appropriate environment that is compatible with the
containers currently being used. Do note though that we are not attempting
to install or configure `apptainer`.
