"""Measured current-operation progress parsing; zero Qt dependency."""

from __future__ import annotations

import re


def detail_from_message(message: str) -> tuple[int, int, str] | None:
    """Return `(completed, total, description)`, or `None` for ordinary log lines.

    A zero `total` indicates an indeterminate phase: never fabricate a percentage.
    """
    msg = message.strip()
    if not msg:
        return None
    match = re.search(r"(?:^|\s)\[detail\] (\d+)/(\d+) (.+)$", msg)
    if match:
        done, total = map(int, match.group(1, 2))
        return (min(done, total) if total else 0), total, match.group(3)

    # Ninja compile progress: [123/429] CC_GEN ...
    match = re.match(r"^\[(\d+)/(\d+)\]\s+(CC_GEN_HOT|CC_GEN|CC_RT|CC|CXX|LINK)\b", msg)
    if match:
        done, total = int(match.group(1)), int(match.group(2))
        if total > 0:
            return min(done, total), total, f"Compiling PS5 objects ({done}/{total})"

    # Loose RomFS packing: [romfs-pack] 50,000/304,243 files ( 16.4%)
    match = re.search(r"\[romfs-pack\]\s+([\d,]+)/([\d,]+)\s+files", msg)
    if match:
        done, total = (int(v.replace(",", "")) for v in match.groups())
        if total > 0:
            return min(done, total), total, f"Packing RomFS ({done:,}/{total:,} files)"

    # Offline shader pre-translation: gfx_shader: prepare: 18616 of 79171 pairs, ...
    match = re.search(r"prepare:\s+([\d,]+)\s+of\s+([\d,]+)\s+pairs", msg)
    if match:
        done, total = (int(v.replace(",", "")) for v in match.groups())
        if total > 0:
            return min(done, total), total, f"Translating PS5 shaders ({done:,}/{total:,})"

    # FTP upload progress: [upload] romfs.bin:  20% (3210.5/16262.6 MiB, 81.4 MiB/s)
    match = re.search(r"\[upload\]\s+([^:]+):\s+(\d{1,3})%", msg)
    if match and int(match.group(2)) <= 100:
        pct = int(match.group(2))
        return pct, 100, f"FTP upload {match.group(1).strip()} ({pct}%)"

    # Standard template patterns
    patterns = (
        (r"^\[cc\]\s+(\d+)/(\d+)(?:\s|$)", "Cross-compilation"),
        (r"^C generated:\s*(\d+)/(\d+) chunks", "C code generation"),
        (r"^\[shaders\]\s+([\d,]+)/([\d,]+) processed", "Shader translation"),
    )
    for pattern, label in patterns:
        match = re.search(pattern, msg)
        if match:
            done, total = (int(value.replace(",", "")) for value in match.groups())
            if total > 0:
                return min(done, total), total, f"{label}: {msg}"

    # Indeterminate major phases (total = 0)
    if msg.startswith("[ps5-totk] lift ExeFS"):
        return 0, 0, "Lifting ExeFS to C"
    if msg.startswith("[ps5-totk] ld.lld link") or msg.startswith("[ps5-totk] ps5-native-tool"):
        return 0, 0, "Linking & signing PS5 eboot.bin"
    if msg.startswith("[ps5-totk] Packing shader-cache.pack") or msg.startswith("[shaders] Repacking"):
        return 0, 0, "Packing shader-cache.pack"
    if msg.startswith("[ps5-totk] Generating PlayStation button prompts"):
        return 0, 0, "Generating PlayStation prompts"
    return None
