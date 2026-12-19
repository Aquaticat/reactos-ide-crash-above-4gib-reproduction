# ReactOS x64 nightly crashes on an IDE disk with more than 4 GiB of RAM

This repository reproduces the IDE disk assertion in
[ReactOS JIRA CORE-20869](https://jira.reactos.org/browse/CORE-20869)
and supports the additive comment prepared for that issue.

It downloads the pinned ReactOS nightly `0.4.17-dev-1443-ga9f9b6b`
(`x64-msvc-win-dbg`) and checks its SHA-256, patches the boot ISO's loader menu
and unattended answers, installs ReactOS unattended on an IDE disk at 2 GiB,
replaces the installed disk's `C:\freeldr.ini` with a `/NODEBUG` menu, and then
boots that installed disk twice:

- The control boots with 3 GiB of RAM and asserts that the screenshot OCR shows
  the ReactOS desktop version watermark.
- The high-memory boot uses 8 GiB of RAM and asserts the same desktop. It fails
  because the guest stops on the 32-bit IDE PRD assertion instead of reaching
  the desktop.

The QEMU runs use QEMU 11.1.4 in an Arch Linux container with TCG, because KVM on the AMD EPYC GitHub runner nested under Hyper-V booted the packaged nightly into an unrelated `ntoskrnl.exe` assertion.

A red run on the step that asserts the 8 GiB boot is the expected outcome.

`reactos-hal-above-4gib.patch` is a minimal patch to ReactOS's HAL `dma.c`.
It makes `HalBuildScatterGatherList` refuse a scatter/gather request from a
32-bit bus master when any underlying page lies above the adapter's maximum
address, so the ATAPI path can fall back to PIO instead of reaching the PRD
assertion. The separate `patched-hal` workflow job fetches ReactOS at the same
commit, applies that patch, builds only the SMP HAL (`halmp.dll`) with RosBE,
replaces `C:\ReactOS\system32\hal.dll` in the installed disk through mtools,
and boots the disk at 8 GiB on the same IDE controller. That job is expected
to pass.
