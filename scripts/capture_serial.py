#!/usr/bin/env python3
"""Boot a copy of the installed disk with a COM1 debug menu and capture its serial debug log.

The debug build uses the KD protocol on COM1. This script answers KD packets like a
minimal debugger so the boot advances, then records every DbgPrint message until an
assertion message appears or the timeout expires.
"""
from __future__ import annotations

import argparse
import pathlib
import socket
import struct
import subprocess
import sys
import time

CRLF = "\r\n"

DEBUG_LOADER_MENU = CRLF.join(
    [
        "[FREELOADER]",
        "DefaultOS=ReactOS",
        "TimeOut=0",
        "",
        "[Display]",
        "TitleText=ReactOS",
        "MinimalUI=Yes",
        "",
        "[Operating Systems]",
        'ReactOS="ReactOS"',
        "",
        "[ReactOS]",
        "BootType=Windows2003",
        "SystemPath=multi(0)disk(0)rdisk(0)partition(1)\\ReactOS",
        "Options=/DEBUG /DEBUGPORT=COM1 /KDSERIAL /FASTDETECT",
        "",
    ]
)


def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, check=True, text=True, **kwargs)  # type: ignore[arg-type]


def pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def prepare_debug_disk(work: pathlib.Path, installed: pathlib.Path, name: str) -> pathlib.Path:
    debug_installed = work / f"{name}-debug-installed.qcow2"
    raw = work / f"{name}-debug-installed.raw"
    menu = work / f"{name}-debug-menu.ini"
    for path in (raw, debug_installed):
        path.unlink(missing_ok=True)
    run(
        [
            "qemu-img",
            "convert",
            "-f",
            "qcow2",
            "-O",
            "raw",
            "-S",
            "4k",
            str(installed),
            str(raw),
        ]
    )
    with raw.open("rb") as handle:
        mbr = handle.read(512)
    if len(mbr) != 512 or mbr[510:512] != b"\x55\xaa":
        raise RuntimeError("installed disk has no MBR signature")
    partition_offset = None
    for index in range(4):
        entry = 446 + index * 16
        partition_type = mbr[entry + 4]
        start_lba = int.from_bytes(mbr[entry + 8 : entry + 12], "little")
        sectors = int.from_bytes(mbr[entry + 12 : entry + 16], "little")
        if partition_type != 0 and start_lba > 0 and sectors > 0:
            partition_offset = start_lba * 512
            break
    if partition_offset is None:
        raise RuntimeError("installed disk has no partition in its MBR")
    menu.write_bytes(DEBUG_LOADER_MENU.encode("ascii"))
    target = f"{raw}@@{partition_offset}"
    subprocess.run(
        ["mattrib", "-i", target, "-r", "-h", "-s", "::/FREELDR.INI"],
        check=False,
        text=True,
    )
    run(["mcopy", "-o", "-i", target, str(menu), "::/FREELDR.INI"])
    check = subprocess.run(
        ["mtype", "-i", target, "::/FREELDR.INI"],
        capture_output=True,
        text=True,
        check=False,
    )
    if "/DEBUG" not in check.stdout:
        raise RuntimeError("mtype did not read back the debug menu after mcopy")
    run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", str(raw), str(debug_installed)])
    raw.unlink(missing_ok=True)
    menu.unlink(missing_ok=True)
    return debug_installed


def capture(
    work: pathlib.Path,
    installed: pathlib.Path,
    memory_mib: int,
    name: str,
    cpu: str,
    seconds: int,
) -> pathlib.Path:
    debug_disk = prepare_debug_disk(work, installed, name)
    overlay = work / f"{name}-debug-run.qcow2"
    overlay.unlink(missing_ok=True)
    run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-b",
            str(debug_disk),
            "-F",
            "qcow2",
            str(overlay),
            "20G",
        ]
    )
    serial_port = pick_port()
    qemu_args = [
        "qemu-system-x86_64",
        "-nodefaults",
        "-machine",
        "pc,accel=tcg",
        "-cpu",
        cpu,
        "-smp",
        "1",
        "-m",
        str(memory_mib),
        "-serial",
        f"tcp:127.0.0.1:{serial_port},server=on,wait=off",
        "-nic",
        "user,model=virtio-net-pci",
        "-vga",
        "std",
        "-display",
        "none",
        "-drive",
        f"file={overlay},format=qcow2,if=ide,index=0",
        "-boot",
        "order=c",
    ]
    out_path = work / f"{name}-debug-serial.txt"
    qemu_log = work / f"{name}-debug-qemu.log"
    lines: list[str] = []
    deadline = time.monotonic() + seconds
    with qemu_log.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(qemu_args, cwd=str(work), stdout=log, stderr=subprocess.STDOUT)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            while True:
                try:
                    sock.connect(("127.0.0.1", serial_port))
                    break
                except OSError:
                    if time.monotonic() >= deadline or proc.poll() is not None:
                        raise RuntimeError("could not connect to QEMU serial port")
                    time.sleep(0.1)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(0.5)
            buf = bytearray()
            remote_id = 0x80800000
            stopped = False

            def send_packet(ptype: int, payload: bytes, pid: int) -> None:
                csum = sum(payload) & 0xFFFFFFFF
                header = struct.pack("<IHHII", 0x30303030, ptype, len(payload), pid, csum)
                sock.sendall(header + payload + bytes([0xAA]))

            def continue_guest() -> None:
                nonlocal remote_id
                payload = struct.pack("<IHHII", 0x3136, 0, 0, 0, 0) + bytes(48)
                send_packet(2, payload, remote_id)
                remote_id ^= 1

            while time.monotonic() < deadline and proc.poll() is None and not stopped:
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    start = -1
                    leader = 0
                    for i in range(max(0, len(buf) - 3)):
                        word = struct.unpack_from("<I", buf, i)[0]
                        if word in (0x30303030, 0x69696969, 0x62626262):
                            start = i
                            leader = word
                            break
                    if start < 0:
                        if len(buf) > 4:
                            del buf[:-4]
                        break
                    if start > 0:
                        del buf[:start]
                    if leader == 0x62626262:
                        del buf[:4]
                        continue
                    if len(buf) < 16:
                        break
                    _, ptype, bytecount, pid, _checksum = struct.unpack_from("<IHHII", buf, 0)
                    if leader == 0x69696969:
                        del buf[:16]
                        continue
                    if len(buf) < 16 + bytecount + 1:
                        break
                    payload = bytes(buf[16 : 16 + bytecount])
                    del buf[: 16 + bytecount + 1]
                    sock.sendall(struct.pack("<IHHII", 0x69696969, 4, 0, pid & ~0x800, 0))
                    if ptype in (1, 7):
                        continue_guest()
                    if ptype == 3 and len(payload) > 16:
                        text = payload[16:].decode("latin-1", errors="replace")
                        for line in text.splitlines():
                            lines.append(line)
                            print(line, flush=True)
                            if "Pageable code called" in line or "Assertion failed" in line:
                                stopped = True
                                break
        finally:
            sock.close()
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"serial debug log saved to {out_path}", flush=True)
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True)
    parser.add_argument("--name", default="diagnostic")
    parser.add_argument("--memory-mib", type=int, default=3072)
    parser.add_argument("--cpu", default="Nehalem")
    parser.add_argument("--seconds", type=int, default=75)
    args = parser.parse_args()
    work = pathlib.Path(args.work).resolve()
    installed = work / "installed.qcow2"
    if not installed.exists():
        print(f"installed disk {installed} is missing", file=sys.stderr)
        return 1
    capture(work, installed, args.memory_mib, args.name, args.cpu, args.seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
