FROM ghcr.io/archlinux/archlinux:latest

# pacman 7 needs Landlock; GitHub's runner kernel does not expose it.
RUN if ! grep -qw landlock /sys/kernel/security/lsm 2>/dev/null; then \
      printf '#!/bin/sh\nexec /usr/bin/pacman --disable-sandbox "$@"\n' > /usr/local/bin/pacman; \
      chmod 0755 /usr/local/bin/pacman; \
    fi

RUN pacman -Syu --noconfirm --needed \
      qemu-system-x86 qemu-img python mtools dosfstools \
      tesseract tesseract-data-eng
