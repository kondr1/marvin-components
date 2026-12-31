#!/usr/bin/env python3
"""Verified intake of components and bundle assembly.

Compiles nothing: downloads the pinned artifacts, verifies them and lays them
out into a bundle according to the contract (component-bundle.md in
marvin-research).

Runs identically locally and in CI, inside the intake container:
  docker run --rm -v "$PWD:/work" -w /work <image-by-digest> \
    python3 scripts/intake.py

Rules that outrank convenience here:
  - no "latest": the version and the URL come from the lock file only;
  - SHA256 is checked before unpacking, not after;
  - a "TODO(build)" checksum is no excuse to skip verification silently: the
    value is captured on the first download and printed, so that it lands in
    the lock file through a deliberate commit.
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
    print(f"ERROR: {msg}", file=sys.stderr)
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
    """Download and verify the checksum. Returns the actual one."""
    if url == TODO or not url:
        fail(f"{name}: URL is not pinned in the lock file")
    if dest.exists() and sha256_of(dest) != expected:
        dest.unlink()
    download(url, dest)
    actual = sha256_of(dest)
    if expected == TODO or not expected:
        print(f"  {name}: SHA256 was not pinned, got {actual}")
        print(f"  record this value in {LOCK.name} in a separate commit")
    elif actual != expected:
        fail(f"{name}: SHA256 mismatch\n  got:      {actual}\n  expected: {expected}")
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
            for member in tf:
                path = Path(member.name)
                if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                    fail(f"unsupported archive entry: {member.name}")
                if member.isfile():
                    target = into / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with tf.extractfile(member) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
    elif kind == "none":
        shutil.copy2(archive, into / archive.name)
    else:
        fail(f"unknown unpack method: {kind}")


def is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(4) == b"\x7fELF"
    except OSError:
        return False


def locate_binary(name: str, tree: Path, hint: str) -> Path:
    """Find the binary inside the unpacked artifact.

    Upstream changes the archive layout between releases: the file sits in the
    root, or in a subdirectory, or is named after the asset. A hardcoded path
    turns such a change into a cryptic failure, so the search goes from the
    exact path to the file name, and then to the only ELF in the tree.
    """
    exact = tree / hint
    if exact.is_file():
        return exact

    basename = Path(hint).name
    by_name = [p for p in tree.rglob(basename) if p.is_file()]
    if len(by_name) == 1:
        print(f"  {name}: found by name — {by_name[0].relative_to(tree)}")
        return by_name[0]

    elves = [p for p in tree.rglob("*") if p.is_file() and is_elf(p)]
    if len(elves) == 1:
        print(f"  {name}: found the only ELF — {elves[0].relative_to(tree)}")
        return elves[0]

    listing = "\n".join(f"    {p.relative_to(tree)}" for p in sorted(tree.rglob("*")))
    fail(
        f"{name}: could not unambiguously identify the binary (looked for {hint}).\n"
        f"  artifact contents:\n{listing}"
    )
    raise AssertionError("unreachable")


def verify_binary(path: Path) -> None:
    """Architecture, staticness, absence of shared-library dependencies."""
    subprocess.run(
        [str(ROOT / "scripts" / "verify-artifact.sh"), str(path), "aarch64"],
        check=True,
    )


def smoke_run(path: Path) -> None:
    """The binary must at least start under emulation.

    A weak check in principle, but it catches the hard failures: wrong
    architecture, corrupted artifact, missing loader.
    """
    qemu = shutil.which("qemu-aarch64-static")
    if not qemu:
        fail("qemu-aarch64-static unavailable")
        return

    # There is no single version flag: dae and AdGuardHome understand
    # --version, hostapd only -v. Try them until a line with digits comes back.
    fallback = ""
    for flag in ("--version", "-v", "-V"):
        result = subprocess.run(
            [qemu, str(path), flag], capture_output=True, timeout=60
        )
        output = (result.stdout + result.stderr).decode(errors="replace").strip()
        first_line = output.splitlines()[0] if output else ""
        if path.name in ("dae", "AdGuardHome") and result.returncode != 0:
            fail(f"{path.name} did not start: {output[:300]}")
        if any(ch.isdigit() for ch in first_line):
            print(f"  {path.name}: smoke → {first_line}")
            return
        fallback = fallback or first_line

    # Even an argument-parsing error message proves that the binary ran under
    # the target architecture — which is exactly what this check is about.
    print(f"  {path.name}: smoke → started, reported no version ({fallback})")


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

    log("Components")
    for name, spec in lock["components"].items():
        if spec.get("url") == TODO:
            print(f"  {name}: skipped, pin not recorded yet (TODO(build))")
            continue

        archive = DOWNLOADS / spec["asset"]
        source_sha = fetch_verified(name, spec["url"], spec.get("sha256", ""), archive)

        workdir = DOWNLOADS / f"unpacked-{name}"
        if workdir.exists():
            shutil.rmtree(workdir)
        unpack(spec.get("unpack", "none"), archive, workdir)

        if name == "doona":
            if not (workdir / "index.html").is_file() or not (workdir / "assets").is_dir():
                fail("doona: missing frontend assets")
            if any(p.is_symlink() for p in workdir.rglob("*")):
                fail("doona: unexpected symlink")
            shutil.copytree(workdir, BUNDLE / spec["target"])
            manifest["components"][name] = {
                "version": spec["version"], "upstream_url": spec["url"],
                "upstream_sha256": source_sha, "license": spec["license"],
                "target": spec["target"],
            }
            continue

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

    log("dae routing data")
    for name, spec in (lock.get("geo_assets") or {}).items():
        if spec.get("url") == TODO:
            print(f"  {name}: skipped, pin not recorded yet")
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

    # GPL/AGPL require that the binary be accompanied by access to the sources
    # of exactly this version. The link is stored next to the component license.
    log("Licenses and corresponding source")
    for name, spec in lock["components"].items():
        if name not in manifest["components"]:
            continue
        entry = BUNDLE / "licenses" / name
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "SOURCE-URL").write_text(
            f"{spec['repo']}/releases/tag/{spec['version']}\n"
        )
        print(f"  {name}: {spec['license']}")

    with (BUNDLE / "SHA256SUMS").open("w") as sums:
        for item in sorted(BUNDLE.rglob("*")):
            if item.is_file() and item.name != "SHA256SUMS":
                sums.write(f"{sha256_of(item)}  {item.relative_to(BUNDLE)}\n")

    manifest_path = BUNDLE / "bundle.manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False))

    log("bundle.manifest.yaml")
    print(manifest_path.read_text())


if __name__ == "__main__":
    main()
