#!/usr/bin/env python3
"""Append a Sparkle appcast item and refresh docs/appcast.xml (CI or local)."""

from __future__ import annotations

import argparse
import email.utils
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hearth_daemon.release_config import SPARKLE_APPCAST_REPO_PATH  # noqa: E402


def run_sign_update(sign_update_bin: Path, archive: Path) -> tuple[str, int]:
    """Return (edSignature, length) using Sparkle's sign_update."""
    proc = subprocess.run(
        [str(sign_update_bin), str(archive)],
        check=True,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    out = proc.stdout.strip()
    sig_match = re.search(r'sparkle:edSignature="([^"]+)"', out)
    len_match = re.search(r' length="(\d+)"', out)
    if not sig_match or not len_match:
        raise RuntimeError(f"Could not parse sign_update output:\n{out}\n{proc.stderr}")
    return sig_match.group(1), int(len_match.group(1))


def append_item(
    appcast_path: Path,
    *,
    title: str,
    short_version: str,
    build_version: str,
    enclosure_url: str,
    length: int,
    ed_signature: str | None,
) -> None:
    text = appcast_path.read_text(encoding="utf-8")
    if "</channel>" not in text:
        raise ValueError(f"Malformed appcast (no </channel>): {appcast_path}")

    enc = (
        f'url="{enclosure_url}" '
        f'sparkle:version="{build_version}" '
        f'sparkle:shortVersionString="{short_version}" '
        f'length="{length}" '
        f'type="application/octet-stream"'
    )
    if ed_signature:
        enc = f'{enc} sparkle:edSignature="{ed_signature}"'

    insert = f"""    <item>
      <title>{title}</title>
      <sparkle:version>{build_version}</sparkle:version>
      <sparkle:shortVersionString>{short_version}</sparkle:shortVersionString>
      <pubDate>{email.utils.formatdate(usegmt=True)}</pubDate>
      <enclosure {enc}/>
    </item>
"""
    appcast_path.write_text(text.replace("  </channel>", insert + "  </channel>", 1), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--appcast", type=Path, default=ROOT / SPARKLE_APPCAST_REPO_PATH)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--short-version", required=True)
    parser.add_argument("--build-version", required=True)
    parser.add_argument("--enclosure-url", required=True)
    parser.add_argument("--sign-update", type=Path, help="Path to Sparkle sign_update binary")
    parser.add_argument("--title", help="Item title (defaults to Version {short})")
    args = parser.parse_args()

    length = args.archive.stat().st_size
    ed_signature: str | None = None
    if args.sign_update and os.environ.get("SPARKLE_EDDSA_PRIVATE_KEY"):
        ed_signature, length = run_sign_update(args.sign_update, args.archive)
    elif args.sign_update:
        print("WARNING: SPARKLE_EDDSA_PRIVATE_KEY not set; enclosure will be unsigned", file=sys.stderr)

    title = args.title or f"Version {args.short_version}"
    append_item(
        args.appcast,
        title=title,
        short_version=args.short_version,
        build_version=args.build_version,
        enclosure_url=args.enclosure_url,
        length=length,
        ed_signature=ed_signature,
    )
    print(f"Updated {args.appcast}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())