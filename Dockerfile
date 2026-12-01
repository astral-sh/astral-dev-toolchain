# syntax=docker/dockerfile:1

ARG UV_VERSION=0.13.8
ARG GO_VERSION=1.27.3
ARG UBUNTU_SNAPSHOT=20260127T200000Z
ARG MACOSX_SDK_SHA=041600eda65c6a668f66cb7d56b7d1da3e8bcc93
# Users can override this through the host CLI's --bootstrap-image option.
ARG BOOTSTRAP_IMAGE=ghcr.io/astral-sh/astral-dev-toolchain-bootstrap:latest

FROM ubuntu:26.04@sha256:4095ef613201918336b5d7d00be15d8b09c72ddb77c80bca249c255887a64d87 AS ubuntu-build-deps

ARG TARGETARCH
ARG UBUNTU_SNAPSHOT

# ca-certificates are required before using the snapshot.
RUN --mount=type=cache,id=astral-ubuntu-apt-lists-${TARGETARCH}-v4,target=/var/lib/apt/lists,sharing=locked \
    --mount=type=cache,id=astral-ubuntu-apt-archives-${TARGETARCH}-v1,target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && DEBIAN_FRONTEND=noninteractive apt install -y --no-install-recommends --update ca-certificates \
    && sed -i "s|^URIs: .*|URIs: https://snapshot.ubuntu.com/ubuntu/${UBUNTU_SNAPSHOT}/|" \
        /etc/apt/sources.list.d/ubuntu.sources \
    && apt update \
    && DEBIAN_FRONTEND=noninteractive apt install -y --no-install-recommends \
        git

FROM ubuntu-build-deps AS base

ENV HOME=/app
ENV CARGO_HOME=${HOME}/rust/cargo
ENV RUSTUP_HOME=${HOME}/rust/rustup
ENV UV_CACHE_DIR=${HOME}/.cache/uv
ENV UV_LINK_MODE=copy
ENV UV_NO_DEV=1
ENV UV_PYTHON_INSTALL_DIR=${HOME}/python/interpreter
ENV XWIN_CACHE_DIR=${HOME}/xwin-cache

WORKDIR ${HOME}

# Download the macOS cross-compilation SDK independently from Python and Rust.
FROM ubuntu-build-deps AS macos-sdk

ARG MACOSX_SDK_SHA

# TODO: Replace with https://github.com/joseluisq/macosx-sdks?
RUN --mount=type=tmpfs,target=/tmp/scratch \
    cd /tmp/scratch \
    && git clone --filter=blob:none --no-checkout https://github.com/phracker/MacOSX-SDKs \
    && cd MacOSX-SDKs \
    && git sparse-checkout set MacOSX11.3.sdk \
    && git checkout -q ${MACOSX_SDK_SHA} \
    && mkdir -p /app \
    && mv MacOSX11.3.sdk /app/macos-sdk \
    && rm -rf /app/macos-sdk/usr/share/man

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM golang:${GO_VERSION} AS go

# Install the pinned Python independently from either Python package.
FROM base AS python

ARG TARGETARCH

COPY --from=uv /uv /uvx /bin/
COPY .python-version ./
RUN --mount=type=cache,id=astral-uv-${TARGETARCH},target=/app/.cache/uv,sharing=locked \
    uv python install

FROM python AS bootstrap-deps

ARG TARGETARCH
WORKDIR ${HOME}/bootstrap-workspace
ENV PATH="${HOME}/bootstrap-workspace/.venv/bin:${CARGO_HOME}/bin:${PATH}"

COPY .python-version pyproject.toml uv.lock ./
COPY packages/astral-dev-toolchain-bootstrap/pyproject.toml packages/astral-dev-toolchain-bootstrap/pyproject.toml
RUN --mount=type=cache,id=astral-uv-${TARGETARCH},target=/app/.cache/uv,sharing=locked \
    uv sync --frozen \
        --package astral-dev-toolchain-bootstrap \
        --no-install-workspace

COPY --link packages/astral-dev-toolchain-bootstrap packages/astral-dev-toolchain-bootstrap
COPY --link image/toolchain.toml ${HOME}/toolchain-image.toml
RUN --mount=type=cache,id=astral-uv-${TARGETARCH},target=/app/.cache/uv,sharing=locked \
    uv sync --frozen \
        --package astral-dev-toolchain-bootstrap \
        --no-editable

# Provision the toolchain only after the complete bootstrap environment has
# been validated and cached.
FROM bootstrap-deps AS provisioned

ARG TARGETARCH

# Start a new cache: existing rustup profiles and xwin caches retain optional
# components even when the configuration stops requesting them.
RUN --mount=type=cache,id=astral-bootstrap-${TARGETARCH}-v2,target=/var/cache/astral-bootstrap,sharing=locked \
    mkdir -p \
        /var/cache/astral-bootstrap/rust \
        /var/cache/astral-bootstrap/xwin-cache \
    && CARGO_HOME=/var/cache/astral-bootstrap/rust/cargo \
       RUSTUP_HOME=/var/cache/astral-bootstrap/rust/rustup \
       XWIN_CACHE_DIR=/var/cache/astral-bootstrap/xwin-cache \
       .venv/bin/astral-dev-toolchain-bootstrap --config ${HOME}/toolchain-image.toml \
    && mkdir -p ${HOME}/rust ${HOME}/xwin-cache \
    && cp -a /var/cache/astral-bootstrap/rust/. ${HOME}/rust/ \
    && cp -a /var/cache/astral-bootstrap/xwin-cache/. ${HOME}/xwin-cache/ \
    && chmod -R a+rwX ${HOME}/rust ${HOME}/xwin-cache

# This is the slow-moving image published by the bootstrap-v* workflow.
FROM provisioned AS bootstrap-image

ARG TARGETARCH

COPY --from=go /usr/local/go /usr/local/go
ENV PATH="/usr/local/go/bin:${PATH}"
ENV GOTOOLCHAIN=local

# Install manually allowlisted build dependencies.
# llvm provides llvm-mt, which lld-link expects as mt.exe for manifest embedding.
# Clang provides clang-cl for Windows builds.
# CMake supports Rust crates with C or C++ components, such as mimalloc.
RUN --mount=type=cache,id=astral-ubuntu-runtime-apt-lists-${TARGETARCH}-v2,target=/var/lib/apt/lists,sharing=locked \
    --mount=type=cache,id=astral-ubuntu-apt-archives-${TARGETARCH}-v1,target=/var/cache/apt,sharing=locked \
    apt update \
    && DEBIAN_FRONTEND=noninteractive apt install -y --no-install-recommends \
        build-essential \
        llvm \
        clang \
        cmake \
        pkg-config \
    && ln -s /usr/bin/llvm-mt /usr/bin/mt.exe

COPY --link --chmod=a+rX --from=macos-sdk ${HOME}/macos-sdk ${HOME}/macos-sdk

# macOS cross-compilation SDK environment.
ENV SDKROOT=${HOME}/macos-sdk
ENV CFLAGS_x86_64_apple_darwin="-isystem ${SDKROOT}/usr/include -iframework ${SDKROOT}/System/Library/Frameworks"
ENV CFLAGS_aarch64_apple_darwin="-isystem ${SDKROOT}/usr/include -iframework ${SDKROOT}/System/Library/Frameworks"
ENV CARGO_TARGET_X86_64_APPLE_DARWIN_RUSTFLAGS="-C link-arg=-F${SDKROOT}/System/Library/Frameworks -C link-arg=-L${SDKROOT}/usr/lib"
ENV CARGO_TARGET_AARCH64_APPLE_DARWIN_RUSTFLAGS="-C link-arg=-F${SDKROOT}/System/Library/Frameworks -C link-arg=-L${SDKROOT}/usr/lib"

RUN cargo --version \
    && rustc --version \
    && go version \
    && uv --version \
    && clang --version \
    && cmake --version \
    && command -v llvm-mt

# Backport https://github.com/CycloneDX/cyclonedx-rust-cargo/pull/899
# until Maturin ships relative SBOM component references.
FROM ${BOOTSTRAP_IMAGE} AS maturin
WORKDIR /tmp/maturin
ADD --checksum=sha256:a43a8ce22bc9ae6a9bfefae5fc0701f4f23ecf4b5238203cd52617d766cc9648 https://static.crates.io/crates/maturin/maturin-1.16.0.crate maturin.crate
ADD --checksum=sha256:5d162f67705f0f5038759d73bf546a083bf30e8677c2e944b416bca48d9d69a8 https://static.crates.io/crates/cargo-cyclonedx/cargo-cyclonedx-0.5.9.crate cyclone.crate
COPY image/patches/cargo-cyclonedx.patch .
RUN tar xzf maturin.crate && tar xzf cyclone.crate \
    && patch -d cargo-cyclonedx-0.5.9 -p2 < cargo-cyclonedx.patch \
    && cd maturin-1.16.0 \
    && cargo build --locked --release --bin maturin \
        --config 'paths=["/tmp/maturin/cargo-cyclonedx-0.5.9"]' \
    && cp target/release/maturin /tmp/maturin-bin

FROM ${BOOTSTRAP_IMAGE} AS patched-crates
WORKDIR /tmp/crates
RUN mkdir /opt/patched-crates

# https://github.com/briansmith/ring/pull/2888
COPY image/patches/ring.patch .
ADD --checksum=sha256:a4689e6c2294d81e88dc6261c768b63bc4fcdb852be6d1352498b114f61383b7 https://static.crates.io/crates/ring/ring-0.17.14.crate ring-0.17.14.crate
RUN tar xzf ring-0.17.14.crate -C /opt/patched-crates \
    && patch -d /opt/patched-crates/ring-0.17.14 -p1 < ring.patch

# https://github.com/alexcrichton/openssl-src-rs/pull/297
COPY image/patches/openssl-src.patch .
ADD --checksum=sha256:a8e8cbfd3a4a8c8f089147fd7aaa33cf8c7450c4d09f8f80698a0cf093abeff4 https://static.crates.io/crates/openssl-src/openssl-src-300.6.0+3.6.2.crate openssl-src-300.6.0+3.6.2.crate
RUN tar xzf openssl-src-300.6.0+3.6.2.crate -C /opt/patched-crates \
    && patch -d /opt/patched-crates/openssl-src-300.6.0+3.6.2 -p1 < openssl-src.patch
ADD --checksum=sha256:46eb8fb9fb3b61ce1c0f8a026c4c1a0714d3a9e138e7fbde78753ce2babc3846 https://static.crates.io/crates/openssl-src/openssl-src-300.6.1+3.6.3.crate openssl-src-300.6.1+3.6.3.crate
RUN tar xzf openssl-src-300.6.1+3.6.3.crate -C /opt/patched-crates \
    && patch -d /opt/patched-crates/openssl-src-300.6.1+3.6.3 -p1 < openssl-src.patch

FROM ${BOOTSTRAP_IMAGE} AS zygote

# https://github.com/rust-lang/rust/pull/165971 (Rust 1.102)
ENV ASTRAL_WINDOWS_RUST=nightly-2026-11-29
RUN rustup toolchain install "$ASTRAL_WINDOWS_RUST" --profile minimal --no-self-update \
    --target x86_64-pc-windows-msvc --target aarch64-pc-windows-msvc

ARG TARGETARCH

# Keep uv in sync with the workspace even when the bootstrap image predates it.
COPY --from=uv /uv /uvx /bin/
WORKDIR ${HOME}/zygote-workspace
COPY .python-version pyproject.toml uv.lock ./
COPY packages/astral-dev-toolchain-core/pyproject.toml packages/astral-dev-toolchain-core/pyproject.toml
COPY packages/astral-dev-toolchain-zygote/pyproject.toml packages/astral-dev-toolchain-zygote/pyproject.toml
RUN --mount=type=cache,id=astral-uv-${TARGETARCH},target=/app/.cache/uv,sharing=locked \
    uv sync --frozen \
        --package astral-dev-toolchain-zygote \
        --no-install-workspace

COPY --link packages/astral-dev-toolchain-core packages/astral-dev-toolchain-core
COPY --link packages/astral-dev-toolchain-zygote packages/astral-dev-toolchain-zygote
RUN --mount=type=cache,id=astral-uv-${TARGETARCH},target=/app/.cache/uv,sharing=locked \
    uv sync --frozen \
        --package astral-dev-toolchain-zygote \
        --no-editable

ENV PATH="${HOME}/zygote-workspace/.venv/bin:${PATH}"

COPY --from=patched-crates /opt/patched-crates /app/patched-crates
COPY --from=maturin /tmp/maturin-bin ${HOME}/zygote-workspace/.venv/bin/maturin

# Native build scripts find llvm-lib on PATH. Put the wrapper first so it
# can give /usr/bin/llvm-lib relative member names for Windows archives.
RUN ln -s astral-dev-toolchain-lib .venv/bin/llvm-lib

RUN maturin --version \
    && python-zig version \
    && astral-dev-toolchain-zygote --help

# Keep wheel and SBOM timestamps independent of the build time.
ENV SOURCE_DATE_EPOCH=0

ENTRYPOINT ["astral-dev-toolchain-zygote"]
