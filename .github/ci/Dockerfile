# CI runtime for odoo-omnichannel.
# Publish immutable tags ghcr.io/hongquangminh/odoo-omnichannel-ci:sha-<git sha>.
# The tag 20.0-20261102 names this base image. Do not consume a floating :latest.
FROM odoo:20.0-20261102

USER root

ARG OCA_QUEUE_SHA=8ef39564c562fb57c828904443d780f37a47e84e

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && pip3 install --break-system-packages --no-cache-dir \
        openupgradelib==3.13.7 \
        flake8==7.5.0 \
        pylint==4.0.10 \
        pylint-odoo==10.0.12 \
    && git init --quiet /opt/oca-queue \
    && git -C /opt/oca-queue fetch --depth 1 --quiet \
        https://github.com/OCA/queue.git "$OCA_QUEUE_SHA" \
    && git -C /opt/oca-queue checkout --detach --quiet FETCH_HEAD \
    && rm -rf /opt/oca-queue/.git \
    && git config --system --add safe.directory '*'

USER odoo
