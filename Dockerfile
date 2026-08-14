# Intake container for Marvin components.
#
# Nothing is compiled here: only downloading, verification and packaging.
# qemu-user is needed to smoke-run arm64 binaries (`--version`) on x86 — the
# only legitimate use of emulation here: confirm that the binary starts at all
# before it ends up in the image.
FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
	curl ca-certificates \
	unzip tar xz-utils zstd \
	binutils file \
	python3 python3-yaml \
	qemu-user-static \
	&& rm -rf /var/lib/apt/lists/*

WORKDIR /work
