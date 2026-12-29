# The worker of docs/shared-worker.md, from a wheel in dist/ that is already
# built and tested. The image contains no Silero model. See docker/README.md.
FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

LABEL org.opencontainers.image.source=https://github.com/ynishimura/koetaba \
    org.opencontainers.image.description="Shared Silero VAD worker for many calls" \
    org.opencontainers.image.licenses=MIT

ENV PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_ROOT_USER_ACTION=ignore \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN --mount=type=bind,source=docker/requirements.txt,target=/build/requirements.txt \
    --mount=type=bind,source=dist,target=/build/dist \
    pip install --no-deps --only-binary :all: --require-hashes -r /build/requirements.txt \
    && pip install --no-deps --no-index --find-links /build/dist koetaba \
    && install -d -o 10001 -g 10001 -m 0700 /run/koetaba

# Both sides of the socket must have this user, and nobody else can enter.
USER 10001:10001
ENTRYPOINT ["koetaba"]
CMD ["serve", "/run/koetaba/vad.sock", "--model", "/models/silero_vad.onnx"]
HEALTHCHECK --interval=10s --timeout=6s --retries=3 --start-period=30s --start-interval=1s \
    CMD ["koetaba", "status", "/run/koetaba/vad.sock"]
