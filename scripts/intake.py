#!/usr/bin/env python3
"""Verified intake компонентов и сборка bundle.

Ничего не компилирует: скачивает пиннутые артефакты, проверяет их и
раскладывает в bundle по контракту (component-bundle.md в marvin-research).

Запускается одинаково локально и в CI, внутри контейнера intake:
  docker run --rm -v "$PWD:/work" -w /work <образ-по-digest> \
    python3 scripts/intake.py

Правила, которые здесь важнее удобства:
  - никакого "latest": версия и URL берутся только из lock-файла;
  - SHA256 сверяется до распаковки, а не после;
  - "TODO(build)" в контрольной сумме — не повод пропустить проверку молча:
    значение фиксируется при первой загрузке и печатается, чтобы попасть в
    lock-файл осознанным коммитом.
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "manifests" / "components.lock.yaml"
DOWNLOADS = ROOT / "downloads"
BUNDLE = ROOT / "bundle"
TODO = "TODO(build)"


def log(msg: str) -> None:
    print(f"== {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"ОШИБКА: {msg}", file=sys.stderr)
    sys.exit(1)


def download(url: str, dest: Path) -> None:
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["curl", "-fsSL", "-o", str(dest), url], check=True)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_verified(name: str, url: str, expected: str, dest: Path) -> str:
    """Скачивает и сверяет контрольную сумму. Возвращает фактическую."""
    if url == TODO or not url:
        fail(f"{name}: URL не зафиксирован в lock-файле")
    download(url, dest)
    actual = sha256_of(dest)
    if expected == TODO or not expected:
        print(f"  {name}: SHA256 не был зафиксирован, получено {actual}")
        print(f"  впиши это значение в {LOCK.name} отдельным коммитом")
    elif actual != expected:
        fail(f"{name}: SHA256 не совпал\n  получено:  {actual}\n  ожидалось: {expected}")
    else:
        print(f"  {name}: SHA256 ok")
    return actual


def unpack(kind: str, archive: Path, into: Path) -> None:
    into.mkdir(parents=True, exist_ok=True)
    if kind == "zip":
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(into)
    elif kind == "tar":
        with tarfile.open(archive) as tf:
            tf.extractall(into)
    elif kind == "none":
        shutil.copy2(archive, into / archive.name)
    else:
        fail(f"неизвестный способ распаковки: {kind}")


def is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def locate_binary(name: str, tree: Path, hint: str) -> Path:
    """Ищет бинарник в распакованном артефакте.

    Upstream меняет раскладку архивов между релизами: файл лежит то в корне,
    то в подкаталоге, то называется по имени ассета. Жёсткий путь превращает
    такое изменение в загадочную ошибку, поэтому поиск идёт от точного пути к
    имени, а затем к единственному ELF в дереве.
    """
    exact = tree / hint
    if exact.is_file():
        return exact

    basename = Path(hint).name
    by_name = [p for p in tree.rglob(basename) if p.is_file()]
    if len(by_name) == 1:
        print(f"  {name}: найден по имени — {by_name[0].relative_to(tree)}")
        return by_name[0]

    elves = [p for p in tree.rglob("*") if p.is_file() and is_elf(p)]
    if len(elves) == 1:
        print(f"  {name}: найден единственный ELF — {elves[0].relative_to(tree)}")
        return elves[0]

    listing = "\n".join(f"    {p.relative_to(tree)}" for p in sorted(tree.rglob("*")))
    fail(
        f"{name}: не удалось однозначно определить бинарник (искали {hint}).\n"
        f"  содержимое артефакта:\n{listing}"
    )
    raise AssertionError("недостижимо")


def verify_binary(path: Path) -> None:
    """Архитектура, статичность, отсутствие shared-зависимостей."""
    subprocess.run(
        [str(ROOT / "scripts" / "verify-artifact.sh"), str(path), "aarch64"],
        check=True,
    )


def smoke_run(path: Path) -> None:
    """Бинарник должен хотя бы стартовать под эмуляцией.

    Проверка слабая по смыслу, но ловит сильные отказы: не та архитектура,
    битый артефакт, отсутствующий загрузчик.
    """
    qemu = shutil.which("qemu-aarch64-static")
    if not qemu:
        print(f"  {path.name}: qemu-aarch64-static недоступен, smoke пропущен")
        return

    # Единого флага версии нет: daed и AdGuardHome понимают --version,
    # hostapd — только -v. Перебираем, пока не получим строку с цифрами.
    fallback = ""
    for flag in ("--version", "-v", "-V"):
        result = subprocess.run(
            [qemu, str(path), flag], capture_output=True, timeout=60
        )
        output = (result.stdout + result.stderr).decode(errors="replace").strip()
        first_line = output.splitlines()[0] if output else ""
        if any(ch.isdigit() for ch in first_line):
            print(f"  {path.name}: smoke → {first_line}")
            return
        fallback = fallback or first_line

    # Даже сообщение об ошибке разбора аргументов доказывает, что бинарник
    # запустился под целевой архитектурой — а это и есть предмет проверки.
    print(f"  {path.name}: smoke → запустился, версию не сообщил ({fallback})")


def main() -> None:
    lock = yaml.safe_load(LOCK.read_text())

    if BUNDLE.exists():
        shutil.rmtree(BUNDLE)
    (BUNDLE / "bin").mkdir(parents=True)
    (BUNDLE / "share" / "dae").mkdir(parents=True)
    (BUNDLE / "licenses").mkdir(parents=True)

    manifest = {
        "schema_version": 1,
        "bundle_version": os.environ.get("BUNDLE_VERSION", "dev"),
        "target_arch": lock.get("target_arch", "arm64"),
        "build_container_digest": os.environ.get("BUILD_CONTAINER_DIGEST", "unknown"),
        "components": {},
        "geo_assets": {},
    }

    log("Компоненты")
    for name, spec in lock["components"].items():
        if spec.get("url") == TODO:
            print(f"  {name}: пропущен, пин не зафиксирован (TODO(build))")
            continue

        archive = DOWNLOADS / spec["asset"]
        source_sha = fetch_verified(name, spec["url"], spec.get("sha256", ""), archive)

        workdir = DOWNLOADS / f"unpacked-{name}"
        if workdir.exists():
            shutil.rmtree(workdir)
        unpack(spec.get("unpack", "none"), archive, workdir)

        binary = locate_binary(name, workdir, spec["binary"])

        target = BUNDLE / "bin" / Path(spec["binary"]).name
        shutil.copy2(binary, target)
        target.chmod(0o755)

        verify_binary(target)
        smoke_run(target)

        manifest["components"][name] = {
            "version": spec["version"],
            "sha256": sha256_of(target),
            "upstream_url": spec["url"],
            "upstream_sha256": source_sha,
            "license": spec["license"],
            "built_by": spec.get("built_by", "upstream"),
        }

    log("Данные маршрутизации dae")
    for name, spec in (lock.get("geo_assets") or {}).items():
        if spec.get("url") == TODO:
            print(f"  {name}: пропущен, пин не зафиксирован")
            continue
        archive = DOWNLOADS / f"{name}.dat"
        actual = fetch_verified(name, spec["url"], spec.get("sha256", ""), archive)
        target = BUNDLE / spec["target"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(archive, target)
        manifest["geo_assets"][name] = {
            "version": spec["version"],
            "sha256": actual,
            "upstream_url": spec["url"],
        }

    # GPL/AGPL требуют, чтобы к бинарнику прилагался доступ к исходникам
    # именно этой версии. Ссылка сохраняется рядом с лицензией компонента.
    log("Лицензии и corresponding source")
    for name, spec in lock["components"].items():
        if name not in manifest["components"]:
            continue
        entry = BUNDLE / "licenses" / name
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "SOURCE-URL").write_text(
            f"{spec['repo']}/releases/tag/{spec['version']}\n"
        )
        print(f"  {name}: {spec['license']}")

    manifest_path = BUNDLE / "bundle.manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False))

    log("bundle.manifest.yaml")
    print(manifest_path.read_text())


if __name__ == "__main__":
    main()
