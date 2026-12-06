"""Runs at the start of every Python process in the server image (the
Dockerfile puts it in site-packages).

OpenBLAS, inside numpy, picks its kernels from the CPU's feature list. A
Linux VM on a recent Apple Silicon Mac (Docker Desktop, Parallels) lists
SME; OpenBLAS picks an SME kernel the VM can't run, and numpy dies with
"Illegal instruction" the moment it is imported, so the server crash-loops
(2026-12-05, Ubuntu ARM in Parallels on an M-series Mac). There, use the
ordinary ARMv8.2 kernels. Real ARM boards (a Raspberry Pi 5) don't list SME
and are unaffected; an OPENBLAS_CORETYPE the owner sets always wins.
"""
import os
import platform


def _avoid_sme_kernels():
    if platform.machine() not in ("aarch64", "arm64") or "OPENBLAS_CORETYPE" in os.environ:
        return
    try:
        with open("/proc/cpuinfo", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.lower().startswith("features") and "sme" in line.split(":", 1)[-1].split():
                    os.environ["OPENBLAS_CORETYPE"] = "NEOVERSEN1"
                    return
    except OSError:
        pass


_avoid_sme_kernels()
