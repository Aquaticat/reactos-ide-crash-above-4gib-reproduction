#!/usr/bin/env python3
"""Drive an unattended ReactOS install and boot it on an IDE disk under QEMU/KVM.

install: create an empty IDE disk and a first-logon CD, install ReactOS
         unattended at 3 GiB, and verify the first-logon command ran.
boot:    boot a fresh overlay of that installed disk at the requested memory
         size and assert that the logon script writes a marker to a second FAT
         disk and shuts the guest down.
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


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def make_marker_disk(path: pathlib.Path) -> None:
    path.unlink(missing_ok=True)
    run(["truncate", "-s", "16M", str(path)])
    run(["mkfs.vfat", "-F", "16", str(path)], stdout=subprocess.DEVNULL)


def read_fat_text(image: pathlib.Path, name: str) -> str | None:
    result = subprocess.run(
        ["mcopy", "-i", str(image), f"::/{name}", "-"],
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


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
) -> tuple[str, int | None]:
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
        next_scan = started + 10
        while True:
            code = proc.poll()
            if code is not None:
                return "exited", code
            now = time.monotonic()
            if now >= deadline:
                break
            if now >= next_scan:
                next_scan = now + 10
                if screendump(qmp_host, qmp_port, screen_path):
                    text = ocr(screen_path)
                    if "STOP:" in text or "shut down to prevent" in text:
                        print(
                            f"{guest_name}: guest stopped on a crash screen after {int(now - started)} s",
                            flush=True,
                        )
                        print(f"{guest_name}: screen text:", flush=True)
                        print(text, flush=True)
                        stop_guest(proc)
                        log.flush()
                        print(f"{guest_name}: QEMU log:", flush=True)
                        print(log_path.read_text(encoding="utf-8", errors="replace"), flush=True)
                        return "crashed", None
                    if text:
                        snippet = " | ".join(
                            line.strip() for line in text.splitlines() if line.strip()
                        )[:240]
                        print(
                            f"{guest_name}: t={int(now - started)}s screen: {snippet}",
                            flush=True,
                        )
            time.sleep(1)

        print(
            f"{guest_name}: QEMU still running after {timeout} s; capturing the guest screen",
            flush=True,
        )
        if screendump(qmp_host, qmp_port, screen_path):
            print(f"{guest_name}: screen saved to {screen_path}", flush=True)
            text = ocr(screen_path)
            if text:
                print(f"{guest_name}: screen text:", flush=True)
                print(text, flush=True)
        stop_guest(proc)
        log.flush()
        print(f"{guest_name}: QEMU log:", flush=True)
        print(log_path.read_text(encoding="utf-8", errors="replace"), flush=True)
        return "timeout", proc.returncode


def base_qemu_args(memory_mib: int) -> list[str]:
    return [
        "qemu-system-x86_64",
        "-nodefaults",
        "-machine",
        "pc,accel=kvm",
        "-cpu",
        "host,migratable=on",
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
        *(
            []
            if args.first_logon_iso is None
            else [
                "-drive",
                f"file={pathlib.Path(args.first_logon_iso).resolve()},media=cdrom,readonly=on,if=ide,index=3",
            ]
        ),
        "-boot",
        "order=c,once=d",
        "-no-reboot",
        "-qmp",
        f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
    ]

    status, code = run_qemu(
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
            f"install: guest did not shut down after unattended setup ({status})",
            file=sys.stderr,
        )
        return 1
    if code != 0:
        print(f"install: QEMU exited with status {code}", file=sys.stderr)
        return 2
    print("install: unattended setup completed and shut the guest down", flush=True)
    return 0


def command_first_logon(args: argparse.Namespace) -> int:
    work = pathlib.Path(args.work).resolve()
    installed = (work / "installed.qcow2").resolve()
    if not installed.exists():
        print(f"first-logon: {installed} is missing", file=sys.stderr)
        return 2
    qmp_port = pick_qmp_port()
    screen_path = work / "first-logon-screen.ppm"
    log_path = work / "first-logon-qemu.log"

    qemu_args = base_qemu_args(2048) + [
        "-drive",
        f"file={installed},format=qcow2,if=ide,index=0",
        "-drive",
        f"file={pathlib.Path(args.first_logon_iso).resolve()},media=cdrom,readonly=on,if=ide,index=3",
        "-boot",
        "order=c",
        "-no-reboot",
        "-qmp",
        f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
    ]

    status, code = run_qemu(
        qemu_args,
        work_dir=work,
        qmp_host="127.0.0.1",
        qmp_port=qmp_port,
        screen_path=screen_path,
        log_path=log_path,
        timeout=args.timeout,
        guest_name="first-logon",
    )
    if status != "exited" or code != 0:
        print(
            f"first-logon: guest did not complete its first logon and shut down "
            f"(status={status}, qemu exit={code})",
            file=sys.stderr,
        )
        return 1
    print("first-logon: guest completed its first logon and shut itself down", flush=True)
    return 0


def command_boot(args: argparse.Namespace) -> int:
    work = pathlib.Path(args.work).resolve()
    installed = (work / "installed.qcow2").resolve()
    if not installed.exists():
        print(f"boot: {installed} is missing", file=sys.stderr)
        return 2
    overlay = work / f"{args.name}.qcow2"
    marker = work / f"{args.name}-marker.img"
    qmp_port = pick_qmp_port()
    screen_path = work / f"{args.name}-screen.ppm"
    log_path = work / f"{args.name}-qemu.log"

    overlay.unlink(missing_ok=True)
    make_marker_disk(marker)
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
        "-drive",
        f"file={marker},format=raw,if=ide,index=1",
        "-boot",
        "order=c",
        "-qmp",
        f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
    ]

    status, code = run_qemu(
        qemu_args,
        work_dir=work,
        qmp_host="127.0.0.1",
        qmp_port=qmp_port,
        screen_path=screen_path,
        log_path=log_path,
        timeout=args.timeout,
        guest_name=args.name,
    )
    value = read_fat_text(marker, "REACHED.TXT")
    if status != "exited" or code != 0 or value is None or "reached-desktop" not in value:
        print(
            f"{args.name}: ASSERTION FAILED: ReactOS with {args.memory_mib} MiB of RAM "
            f"and an IDE disk did not reach the desktop logon script "
            f"(status={status}, qemu exit={code}, marker={value!r})",
            file=sys.stderr,
        )
        return 1
    print(
        f"{args.name}: desktop logon script ran with {args.memory_mib} MiB of RAM: {value.strip()!r}",
        flush=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    install = sub.add_parser("install")
    install.add_argument("--work", required=True)
    install.add_argument("--boot-iso", required=True)
    install.add_argument("--first-logon-iso")
    install.add_argument("--timeout", type=int, default=900)
    install.set_defaults(func=command_install)

    first_logon = sub.add_parser("first-logon")
    first_logon.add_argument("--work", required=True)
    first_logon.add_argument("--first-logon-iso", required=True)
    first_logon.add_argument("--timeout", type=int, default=300)
    first_logon.set_defaults(func=command_first_logon)

    boot = sub.add_parser("boot")
    boot.add_argument("--work", required=True)
    boot.add_argument("--memory-mib", type=int, required=True)
    boot.add_argument("--name", required=True)
    boot.add_argument("--timeout", type=int, default=300)
    boot.set_defaults(func=command_boot)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
