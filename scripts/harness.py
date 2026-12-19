#!/usr/bin/env python3
r"""Install ReactOS unattended on an IDE disk, then check desktop boots at 3 and 8 GiB.

install: boot the pinned ReactOS boot CD at 2 GiB with -no-reboot, wait for
         setup to finish and request its reboot, then replace C:\freeldr.ini
         with a /NODEBUG menu through mtools. With --patched-hal, also replace
         C:\ReactOS\system32\hal.dll with the built HAL.
boot:    boot a fresh overlay of that installed disk at the requested memory
         size, take one screenshot after the settle time, and assert that the
         OCR text contains the ReactOS desktop version watermark.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import socket
import subprocess
import sys
import time

CRLF = "\r\n"

INSTALLED_LOADER_MENU = CRLF.join(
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
        "Options=/FASTDETECT /NODEBUG",
        "",
    ]
)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def recv_line(sock: socket.socket, pending: bytearray) -> bytes:
    while True:
        newline = pending.find(b"\n")
        if newline >= 0:
            line = bytes(pending[: newline + 1])
            del pending[: newline + 1]
            return line
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("QMP socket closed")
        pending.extend(chunk)


def pick_qmp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def qmp_command(host: str, port: int, command: dict) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        deadline = time.monotonic() + 15
        while True:
            try:
                sock.connect((host, port))
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        pending = bytearray()
        recv_line(sock, pending)  # greeting
        sock.sendall(b'{"execute":"qmp_capabilities"}\r\n')
        while True:
            reply = json.loads(recv_line(sock, pending))
            if "return" in reply or "error" in reply:
                break
        sock.sendall((json.dumps(command) + "\r\n").encode("ascii"))
        while True:
            reply = json.loads(recv_line(sock, pending))
            if "error" in reply:
                raise RuntimeError(f"QMP error: {reply['error']}")
            if "return" in reply:
                return


def screendump(host: str, port: int, out_path: pathlib.Path) -> bool:
    try:
        qmp_command(
            host,
            port,
            {"execute": "screendump", "arguments": {"filename": str(out_path)}},
        )
        return True
    except Exception as exc:  # noqa: BLE001 - diagnostic path
        print(f"screendump failed: {exc}", file=sys.stderr)
        return False


def ocr(path: pathlib.Path) -> str:
    if not path.exists() or shutil.which("tesseract") is None:
        return ""
    result = subprocess.run(
        ["tesseract", str(path), "stdout"],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def stop_guest(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_qemu(
    args: list[str],
    *,
    work_dir: pathlib.Path,
    qmp_host: str,
    qmp_port: int,
    screen_path: pathlib.Path,
    log_path: pathlib.Path,
    timeout: int,
    guest_name: str,
) -> tuple[str, int | None, str]:
    screen_path.unlink(missing_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            args,
            cwd=str(work_dir),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        started = time.monotonic()
        deadline = started + timeout
        while True:
            code = proc.poll()
            if code is not None:
                return "exited", code, ""
            if time.monotonic() >= deadline:
                break
            time.sleep(1)

        print(
            f"{guest_name}: QEMU still running after {timeout} s; capturing the guest screen",
            flush=True,
        )
        screen_text = ""
        if screendump(qmp_host, qmp_port, screen_path):
            print(f"{guest_name}: screen saved to {screen_path}", flush=True)
            screen_text = ocr(screen_path)
            if screen_text:
                print(f"{guest_name}: screen text:", flush=True)
                print(screen_text, flush=True)
        stop_guest(proc)
        log.flush()
        print(f"{guest_name}: QEMU log:", flush=True)
        print(log_path.read_text(encoding="utf-8", errors="replace"), flush=True)
        return "timeout", proc.returncode, screen_text


def base_qemu_args(memory_mib: int) -> list[str]:
    return [
        "qemu-system-x86_64",
        "-nodefaults",
        "-machine",
        "pc,accel=tcg",
        "-cpu",
        "Nehalem",
        "-smp",
        "1",
        "-m",
        str(memory_mib),
        "-serial",
        "none",
        "-nic",
        "user,model=virtio-net-pci",
        "-vga",
        "std",
        "-display",
        "none",
    ]


def patch_installed_loader(
    work: pathlib.Path,
    installed: pathlib.Path,
    patched_hal: pathlib.Path | None = None,
) -> None:
    raw = work / "installed.raw"
    fixed = work / "installed-fixed.qcow2"
    menu = work / "installed-loader-menu.ini"
    for path in (raw, fixed):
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
            print(
                f"install: partition {index} starts at byte {partition_offset} ({sectors} sectors)",
                flush=True,
            )
            break
    if partition_offset is None:
        raise RuntimeError("installed disk has no partition in its MBR")

    menu.write_bytes(INSTALLED_LOADER_MENU.encode("ascii"))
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
    print("install: C:\\freeldr.ini after patch:", flush=True)
    print(check.stdout, flush=True)
    if "/NODEBUG" not in check.stdout:
        raise RuntimeError("mtype did not read back the /NODEBUG menu after mcopy")
    if patched_hal is not None:
        subprocess.run(
            [
                "mattrib",
                "-i",
                target,
                "-r",
                "-h",
                "-s",
                "::/ReactOS/system32/hal.dll",
            ],
            check=False,
            text=True,
        )
        run(
            [
                "mcopy",
                "-o",
                "-i",
                target,
                str(patched_hal),
                "::/ReactOS/system32/hal.dll",
            ]
        )
        hal_check = subprocess.run(
            [
                "mtype",
                "-i",
                target,
                "::/ReactOS/system32/hal.dll",
            ],
            capture_output=True,
            check=False,
        )
        if hal_check.returncode != 0 or hal_check.stdout != patched_hal.read_bytes():
            raise RuntimeError("mtype did not read back the patched HAL after mcopy")
        print(
            "install: replaced C:\\ReactOS\\system32\\hal.dll with the patched HAL",
            flush=True,
        )
    run(
        [
            "qemu-img",
            "convert",
            "-f",
            "raw",
            "-O",
            "qcow2",
            str(raw),
            str(fixed),
        ]
    )
    fixed.replace(installed)
    raw.unlink(missing_ok=True)
    menu.unlink(missing_ok=True)
    print("install: replaced C:\\freeldr.ini with the /NODEBUG menu", flush=True)


def command_install(args: argparse.Namespace) -> int:
    work = pathlib.Path(args.work).resolve()
    installed = work / "installed.qcow2"
    qmp_port = pick_qmp_port()
    screen_path = work / "install-screen.ppm"
    log_path = work / "install-qemu.log"

    installed.unlink(missing_ok=True)
    run(["qemu-img", "create", "-f", "qcow2", str(installed), "20G"])

    qemu_args = base_qemu_args(2048) + [
        "-drive",
        f"file={installed},format=qcow2,if=ide,index=0",
        "-drive",
        f"file={pathlib.Path(args.boot_iso).resolve()},media=cdrom,readonly=on,if=ide,index=2",
        "-boot",
        "order=c,once=d",
        "-no-reboot",
        "-qmp",
        f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
    ]

    status, code, _ = run_qemu(
        qemu_args,
        work_dir=work,
        qmp_host="127.0.0.1",
        qmp_port=qmp_port,
        screen_path=screen_path,
        log_path=log_path,
        timeout=args.timeout,
        guest_name="install",
    )
    if status != "exited":
        print(
            f"install: guest did not finish unattended setup ({status})",
            file=sys.stderr,
        )
        return 1
    if code != 0:
        print(f"install: QEMU exited with status {code}", file=sys.stderr)
        return 2
    patched_hal = pathlib.Path(args.patched_hal).resolve() if args.patched_hal else None
    patch_installed_loader(work, installed, patched_hal)
    print("install: unattended setup completed", flush=True)
    return 0


def command_boot(args: argparse.Namespace) -> int:
    work = pathlib.Path(args.work).resolve()
    installed = (work / "installed.qcow2").resolve()
    if not installed.exists():
        print(f"boot: {installed} is missing", file=sys.stderr)
        return 2
    overlay = work / f"{args.name}.qcow2"
    qmp_port = pick_qmp_port()
    screen_path = work / f"{args.name}-screen.ppm"
    log_path = work / f"{args.name}-qemu.log"

    overlay.unlink(missing_ok=True)
    run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-b",
            str(installed),
            "-F",
            "qcow2",
            str(overlay),
            "20G",
        ]
    )

    qemu_args = base_qemu_args(args.memory_mib) + [
        "-drive",
        f"file={overlay},format=qcow2,if=ide,index=0",
        "-boot",
        "order=c",
        "-qmp",
        f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
    ]

    status, code, text = run_qemu(
        qemu_args,
        work_dir=work,
        qmp_host="127.0.0.1",
        qmp_port=qmp_port,
        screen_path=screen_path,
        log_path=log_path,
        timeout=args.timeout,
        guest_name=args.name,
    )
    desktop_reached = ("0.4.17" in text) or ("Reporting NT" in text)
    if status != "timeout" or not desktop_reached:
        snippet = " | ".join(
            line.strip() for line in text.splitlines() if line.strip()
        )[:300]
        print(
            f"{args.name}: ASSERTION FAILED: ReactOS with {args.memory_mib} MiB of RAM "
            f"and an IDE disk did not show its desktop (status={status}, qemu exit={code}, "
            f"screen text: {snippet!r})",
            file=sys.stderr,
        )
        if "ntoskrnl" in text.lower():
            try:
                from capture_serial import capture

                capture(work, installed, args.memory_mib, args.name, "Nehalem", 180)
            except Exception as exc:  # noqa: BLE001 - diagnostic path
                print(f"{args.name}: serial capture failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"{args.name}: desktop reached with {args.memory_mib} MiB of RAM and an IDE disk",
        flush=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    install = sub.add_parser("install")
    install.add_argument("--work", required=True)
    install.add_argument("--boot-iso", required=True)
    install.add_argument("--timeout", type=int, default=300)
    install.add_argument("--patched-hal")
    install.set_defaults(func=command_install)

    boot = sub.add_parser("boot")
    boot.add_argument("--work", required=True)
    boot.add_argument("--memory-mib", type=int, required=True)
    boot.add_argument("--name", required=True)
    boot.add_argument("--timeout", type=int, default=90)
    boot.set_defaults(func=command_boot)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
