# BioA container image: Python + R runtime + preinstalled skill R packages.
#
# Build:
#   docker build -t rdax/bioa:latest .
# Run (mount current dir as project data root and a persistent BioA state dir):
#   docker run -it --rm \
#     -v "$(pwd):/data" \
#     -v "$HOME/.bioa:/data/bioa" \
#     rdax/bioa:latest BioA /data
#
# Optional LLM config: mount your .env (never bake API keys into the image):
#   -v "$HOME/.config/bioa/.env:/app/BioA/.env:ro"
FROM condaforge/miniforge3:latest

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    DEBIAN_FRONTEND=noninteractive

# System libraries commonly needed to build R/Bioconductor packages.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        libcurl4-openssl-dev \
        libssl-dev \
        libxml2-dev \
        libpng-dev \
        libjpeg-dev \
        libfreetype6-dev \
        libsqlite3-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/BioA

# Dedicated Conda env containing both Python and R.
RUN mamba create -y -n bioa -c conda-forge \
        python=3.11 "r-base>=4.3" pip \
    && mamba clean -afy
ENV PATH=/opt/conda/envs/bioa/bin:${PATH}

# Prefer conda-forge/bioconda binaries to avoid compiling heavy packages;
# any package not available from conda is completed by our installer below.
RUN mamba install -y -n bioa -c conda-forge -c bioconda \
        r-ggplot2 r-jsonlite r-data.table r-gridextra r-pheatmap \
        r-proc r-survival r-igraph r-wgcna r-ggrepel \
        bioconductor-edger bioconductor-limma bioconductor-deseq2 \
        bioconductor-annotationdbi bioconductor-org.hs.eg.db bioconductor-go.db \
    || true \
    && mamba clean -afy

COPY pyproject.toml README.md ./
COPY bioa ./bioa
COPY skills ./skills

RUN python -m pip install --no-cache-dir -e . \
    && BIOA_PKG_BACKEND=rscript python -m bioa --install-r-packages

# Keep BioA runtime state in a mounted volume; project results are written to
# <project data_root>/BioA_results (for example /data/BioA_results).
ENV BIOA_DATA_DIR=/data/bioa \
    BIOA_DATABASE_URL=sqlite:////data/bioa/bioa.db \
    BIOA_OUTPUT_MODE=project
RUN mkdir -p /data/bioa
VOLUME ["/data"]

CMD ["BioA"]
