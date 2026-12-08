#!/usr/bin/env python3
"""Check a hearth-nb wheel directory against requirements.hashes.lock.

Wheels built or pinned locally (hearth-nb, pip==26.3, wheel==0.48.0) are not
in the lock. Every other wheel's sha256 must be one of the lock hashes.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

HASH_RE = re.compile(r"sha256:([0-9a-f]{64})")
LOCAL_PREFIXES = (
    "hearth_nb-",
    "pip-26.3-",
    "wheel-0.48.0-",
)


def lock_hashes(lock_path: Path) -> set[str]:
    return set(HASH_RE.findall(lock_path.read_text(encoding="utf-8")))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _built_macos_x86_cryptography(name: str) -> bool:
    """PyPI cryptography >=49 has no macOS x86_64 wheel. The packager builds that one."""
    return (
        name.startswith("cryptography-")
        and "macosx" in name
        and ("x86_64" in name or "universal2" in name)
    )


def verify(
    lock_path: Path,
    wheels_dir: Path,
    *,
    require_macos_archs: bool,
    cryptography_sdist_sha256: str | None = None,
) -> None:
    hashes = lock_hashes(lock_path)
    if not hashes:
        raise SystemExit(f"error: no hashes in {lock_path}")
    wheels = sorted(path for path in wheels_dir.glob("*.whl") if path.is_file())
    if not wheels:
        raise SystemExit(f"error: no wheels in {wheels_dir}")
    for path in wheels_dir.iterdir():
        if not path.is_file():
            continue
        if path.name.endswith(".whl"):
            continue
        if path.suffix in {".gz", ".zip"} or path.name.endswith(".tar.gz"):
            raise SystemExit(f"error: refusing non-wheel artifact {path.name}")
    missing: list[str] = []
    for wheel in wheels:
        if wheel.name.startswith(LOCAL_PREFIXES):
            continue
        digest = sha256_file(wheel)
        if digest in hashes:
            continue
        if (
            _built_macos_x86_cryptography(wheel.name)
            and cryptography_sdist_sha256
            and cryptography_sdist_sha256 in hashes
        ):
            continue
        missing.append(f"{wheel.name} sha256:{digest}")
    if missing:
        detail = "\n".join(missing)
        raise SystemExit(f"error: wheel hash not in lock:\n{detail}")
    if require_macos_archs:
        names = [wheel.name for wheel in wheels]
        arm = [name for name in names if "arm64" in name or "universal2" in name]
        x86 = [name for name in names if "x86_64" in name or "universal2" in name]
        if not arm or not x86:
            raise SystemExit("error: wheelhouse is missing arm64 or x86_64 macOS wheels")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-macos-archs", action="store_true")
    parser.add_argument(
        "--cryptography-sdist-sha256",
        default="",
        help="sha256 of the cryptography sdist, which must itself be in the lock",
    )
    parser.add_argument("lock")
    parser.add_argument("wheels")
    args = parser.parse_args(argv)
    verify(
        Path(args.lock),
        Path(args.wheels),
        require_macos_archs=args.require_macos_archs,
        cryptography_sdist_sha256=args.cryptography_sdist_sha256 or None,
    )
    print(f"wheelhouse hash check OK ({args.wheels})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
