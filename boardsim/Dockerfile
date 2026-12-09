# boardsim: one image with every external tool (ngspice, ARM GCC + newlib, Renode) and the
# Python package with the MCP server. Default command: the MCP server on stdio.
#
#   docker build -t boardsim .                          # full image (downloads Renode, ~600 MB)
#   docker build -t boardsim:slim --build-arg WITH_RENODE=0 .   # no Renode: Firmware sim reports
#                                                       #   "Renode not found", others work
#   docker run -i --rm -v "$PWD":/work boardsim         # MCP server (stdio); boards under /work
#   docker run --rm -v "$PWD":/work boardsim boardsim run /work/board.kicad_pcb /work/load.json
#
# Claude Code:  claude mcp add boardsim -- docker run -i --rm -v "$PWD":/work boardsim
FROM python:3.12-slim-bookworm

ARG WITH_RENODE=1
ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ngspice make ca-certificates curl \
      gcc-arm-none-eabi libnewlib-arm-none-eabi \
      libicu72 libssl3 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/boardsim
COPY scripts/ scripts/
# Renode portable (dotnet) release into /opt/renode, symlinked to /usr/local/bin/renode
RUN if [ "$WITH_RENODE" = "1" ]; then bash scripts/install_renode.sh; \
    else echo "Skipping Renode (WITH_RENODE=$WITH_RENODE)"; fi

COPY pyproject.toml ./
COPY src/ src/
COPY firmware/ firmware/
# editable install: the package ships a non-.py data file (renode/stm32g4.repl) that a built wheel omits
RUN pip install -e ".[mcp]"

WORKDIR /work
ENTRYPOINT []
CMD ["python", "-m", "boardsim.mcp_server"]
