FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    gnupg \
    python3 \
    python3-pip \
    python3-venv \
    openjdk-17-jdk-headless \
    maven \
    g++ \
    cmake \
    make \
    libgtest-dev \
    catch2 \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Ensure non-root user (uid/gid 1000) exists for --user 1000:1000
RUN if ! id -u 1000 >/dev/null 2>&1; then \
        groupadd -g 1000 sandbox && useradd -m -u 1000 -g 1000 -s /bin/bash sandbox; \
    fi

WORKDIR /work
USER 1000:1000
