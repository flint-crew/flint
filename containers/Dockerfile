# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM condaforge/miniforge3:26.9.4-2@sha256:3a0d9b6b5d8b9059aca9b82ee7660b5f558b71fe764b94dea294549e88287bcf
COPY --from=uv /uv /uvx /bin/

ENV DEBIAN_FRONTEND=noninteractive

# Install apptainer, and the glib that the DP3 wheel expects from the system
WORKDIR /tmp
RUN apt-get update && apt-get install -y wget rsync libglib2.0-0t64 && \
    DEBIAN_FRONTEND=noninteractive  apt-get install -y --no-install-recommends tzdata && \
    wget https://github.com/apptainer/apptainer/releases/download/v1.4.0/apptainer_1.4.0_amd64.deb && \
    apt-get install -y ./apptainer_1.4.0_amd64.deb && \
    rm ./apptainer_1.4.0_amd64.deb && \
    apt-get autoremove -y && apt-get clean -y && rm -rf /var/lib/apt/lists/*

WORKDIR /root
RUN conda install -y -c conda-forge python=3.12 boost casacore compilers && \
    conda clean --all --yes

# Make RUN commands use the conda environment
SHELL ["conda", "run", "-n", "base", "/bin/bash", "-c"]

# "--all-extras" for the dev container
ARG EXTRAS="--extra all"

# Dependencies before the code, so a code change doesn't reinstall them.
# They go into conda's base, keeping conda's own packages.
WORKDIR /flint
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    UV_PROJECT_ENVIRONMENT=/opt/conda UV_LINK_MODE=copy \
    uv sync --frozen --inexact --compile-bytecode --no-install-project ${EXTRAS}
# Fail the build if casacore or DP3 cannot load their libraries
RUN python -c "import casacore, dp3"

COPY . /flint
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=/opt/conda UV_LINK_MODE=copy \
    uv sync --frozen --inexact --compile-bytecode ${EXTRAS}

# The plain file keyring, so the CASDA password saved by casda_login is read without asking for another
ENV PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring

WORKDIR /root
