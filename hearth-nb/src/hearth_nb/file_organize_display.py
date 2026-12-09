"""Escape untrusted path segments for model and confirm text (HEA-91)."""

from pathlib import Path

_BIDI = (0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069)
_LINE_SEP = (0x0085, 0x2028, 0x2029)


def escape_path_segment(name: str) -> str:
    out: list[str] = []
    for ch in str(name or ""):
        o = ord(ch)
        if ch in {'"', "\\"}:
            out.append(f"\\{ch}")
        elif o < 32 or o == 127 or o in _BIDI or o in _LINE_SEP:
            out.append(f"\\u{o:04x}")
        else:
            out.append(ch)
    return "".join(out)


def quote_path_literal(path: Path | str) -> str:
    return f'"{escape_path_segment(str(path))}"'
