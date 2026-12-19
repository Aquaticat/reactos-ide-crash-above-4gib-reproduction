#!/usr/bin/env python3
"""Patch freeldr.ini and amd64/unattend.inf in a ReactOS boot ISO in place.

The replacement text is padded with CRLF up to each original file's length, so
the ISO layout and all other files stay untouched.
"""
from __future__ import annotations

import pathlib
import sys

CRLF = b"\r\n"

LOADER_MENU = "\r\n".join(
    [
        "[FREELOADER]",
        "DefaultOS=Setup",
        "TimeOut=0",
        "",
        "[Display]",
        "TitleText=ReactOS",
        "MinimalUI=Yes",
        "",
        "[Operating Systems]",
        'Setup="Setup"',
        "",
        "[Setup]",
        "BootType=ReactOSSetup",
        "Options=/SIFOPTIONSOVERRIDE /NODEBUG /FASTDETECT /NOGUIBOOT",
        "",
    ]
)

UNATTEND_ANSWERS = "\r\n".join(
    [
        "[Unattend]",
        'Signature = "$ReactOS$"',
        "UnattendSetupEnabled = yes",
        "DestinationDiskNumber = 0",
        "DestinationPartitionNumber = 1",
        "InstallationDirectory=ReactOS",
        "BootLoaderLocation=2",
        'FullName="repro"',
        'ComputerName="ROSREPRO"',
        'AdminPassword="repro"',
        "TimeZoneIndex=85",
        "DisableAutoDaylightTimeSet = 1",
        "FormatPartition=1",
        "AutoPartition = 1",
        "FsType = 0",
        "RappsDownload = no",
        "LocaleID = 409",
        "InstallationType = 0",
        "",
        "[GuiRunOnce]",
        r"%SystemRoot%\system32\cmd.exe /c for %d in (D E F G H) do if exist %d:\ROSFIRST.CMD %d:\ROSFIRST.CMD",
        "",
        "[Shell]",
        "DefaultThemesOff = yes",
        "",
    ]
)


def padded(text: str, length: int, what: str) -> bytes:
    body = text.encode("ascii")
    if len(body) > length:
        raise SystemExit(
            f"{what}: replacement is {len(body)} bytes, longer than the {length} bytes the ISO gives it"
        )
    padding = length - len(body)
    return body + (CRLF * ((padding + 1) // 2))[:padding]


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: patch_iso.py ISO ORIGINALS_DIR")
    iso_path = pathlib.Path(sys.argv[1])
    originals = pathlib.Path(sys.argv[2])
    iso = bytearray(iso_path.read_bytes())

    for relative, text in (
        ("freeldr.ini", LOADER_MENU),
        ("amd64/unattend.inf", UNATTEND_ANSWERS),
    ):
        original = (originals / relative).read_bytes()
        count = iso.count(original)
        if count != 1:
            raise SystemExit(
                f"{relative}: original file occurs {count} times in the ISO, expected once"
            )
        offset = iso.find(original)
        replacement = padded(text, len(original), relative)
        iso[offset : offset + len(original)] = replacement
        print(f"patched {relative} at byte {offset} ({len(original)} bytes)")

    iso_path.write_bytes(iso)


if __name__ == "__main__":
    main()
