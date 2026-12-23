FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git jq ripgrep build-essential \
      python3 python3-venv python3-pip sqlite3 openssh-client \
      gosu tini unzip xz-utils make procps \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# uv (Python package manager)
RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh

# OpenCode CLI
RUN curl -fsSL https://opencode.ai/update/api/latest/cli/opencode/opencode-linux-x64.tar.gz -o /tmp/opencode.tgz \
    && tar -xzf /tmp/opencode.tgz -C /usr/local/bin opencode \
    && chmod +x /usr/local/bin/opencode \
    && rm /tmp/opencode.tgz

# GitHub CLI (pinned release, verified against the published SHA256)
ARG GH_VERSION=2.108.0
ARG GH_SHA256=09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e
RUN curl -fsSL "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" -o /tmp/gh.tgz \
    && echo "${GH_SHA256}  /tmp/gh.tgz" | sha256sum -c - \
    && tar -xzf /tmp/gh.tgz -C /tmp \
    && install -m 0755 "/tmp/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.tgz "/tmp/gh_${GH_VERSION}_linux_amd64"

# Non-root development user (reuse UID/GID 1000)
RUN userdel -r ubuntu 2>/dev/null || true \
    && groupdel ubuntu 2>/dev/null || true \
    && groupadd -g 1000 dev \
    && useradd -m -u 1000 -g 1000 -s /bin/bash dev

COPY configure.py /usr/local/lib/devhub/configure.py
COPY devhub-git-sync.py /usr/local/lib/devhub/git_sync.py
COPY devhub-skills-sync.py /usr/local/lib/devhub/skills_sync.py
COPY devhub-port /usr/local/bin/devhub-port
COPY start.sh /usr/local/bin/devhub-start
COPY start-dev.sh /usr/local/bin/devhub-start-dev
RUN chmod +x /usr/local/bin/devhub-start /usr/local/bin/devhub-start-dev /usr/local/bin/devhub-port

ENV HOME=/home/dev
WORKDIR /home/dev/workspace

EXPOSE 4096 5173 8000

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/devhub-start"]
