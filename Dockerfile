# Контейнер intake компонентов Marvin.
#
# Здесь ничего не компилируется: только скачивание, проверка и упаковка.
# qemu-user нужен для smoke-запуска arm64-бинарников (`--version`) на x86 —
# это единственное допустимое применение эмуляции: убедиться, что бинарник
# вообще стартует, до того как он попадёт в образ.
FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
	curl ca-certificates \
	unzip tar xz-utils zstd \
	binutils file \
	python3 python3-yaml \
	qemu-user-static \
	&& rm -rf /var/lib/apt/lists/*

WORKDIR /work
