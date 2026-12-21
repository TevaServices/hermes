# LiteLLM gateway image — upstream image with this repo's config baked in.
#
# Built from repo-root context (build_path "." in the komodo repo's
# [[build]] litellm; local: `mise run up`):
#   docker build -f docker/litellm/Dockerfile .
#
# config/litellm.yaml is COPYed as the final layer, so a config-only push
# invalidates just that layer: the rebuild emits a new image ID, and the
# deploy's `compose up` recreates the litellm service on the image change.
# That IS the config restart path — no bind mount to stale-out, no manual
# restart. Compose-side: compose/litellm.compose.yml (image: litellm:main).
#
# Base: the multi-arch release image (v1.114.2 publishes amd64 + arm64).
# Bump this pin deliberately and rebuild on the host (docker pull then push).
FROM ghcr.io/berriai/litellm:v1.114.2

COPY config/litellm.yaml /app/config.yaml
