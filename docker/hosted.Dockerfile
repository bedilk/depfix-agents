# depfix serve / worker / scheduler. Built on the regular depfix image, plus
# the Docker CLI the worker uses to start sandbox containers.
FROM depfix:local

USER root
ARG DOCKER_VERSION=27.3.1
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && ARCH="$(dpkg --print-architecture)" \
    && case "$ARCH" in amd64) D=x86_64 ;; arm64) D=aarch64 ;; *) exit 1 ;; esac \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${D}/docker-${DOCKER_VERSION}.tgz" \
       | tar -xz -C /usr/local/bin --strip-components=1 docker/docker \
    && apt-get purge -y curl && rm -rf /var/lib/apt/lists/*
USER depfix
