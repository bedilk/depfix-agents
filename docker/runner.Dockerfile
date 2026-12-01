# The sandbox image for the hosted App: each dependency install and test run
# of a customer repository happens in a throwaway container of this image
# (see depfix.verify.sandbox.container_argv). It holds language toolchains
# only -- no depfix code, no credentials.
FROM node:20-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip \
        ruby-full bundler \
        golang-go \
        git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sf /usr/bin/python3 /usr/local/bin/python \
    && corepack enable

# Run as whatever uid the worker passes (--user); HOME is the job directory.
WORKDIR /tmp
