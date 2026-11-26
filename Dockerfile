FROM nousresearch/hermes-agent@sha256:ffa4fbb471c2bc8c85fbcfc629347585cc1586c86d2e6db465d01203ce696d95
USER root
RUN npm install --global --prefix /usr/local --no-audit --no-fund @openai/codex@0.160.0 && npm cache clean --force
USER 10000:10000
ENTRYPOINT ["/opt/hermes/bin/hermes"]
