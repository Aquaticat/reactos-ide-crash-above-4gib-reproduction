# ReactOS x64 nightly crashes on an IDE disk with more than 4 GiB of RAM

This repository reproduces the IDE disk assertion in
[ReactOS JIRA CORE-20869](https://jira.reactos.org/browse/CORE-20869)
and supports the additive comment prepared for that issue.

It downloads the pinned ReactOS nightly `0.4.17-dev-1443-ga9f9b6b`
(`x64-msvc-win-dbg`) and checks its SHA-256, patches the boot ISO's loader menu
and unattended answers, installs ReactOS on an IDE disk at 3 GiB, and then boots
that installed disk twice:

- The control boots with 3 GiB of RAM and expects the logon script to write a
  marker and shut the guest down.
- The high-memory boot uses 8 GiB of RAM and asserts the same behaviour. It
  fails because the guest stops on the 32-bit IDE PRD assertion instead of
  reaching the desktop.

A red run on the step that asserts the 8 GiB boot is the expected outcome.
