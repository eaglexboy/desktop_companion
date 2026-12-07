"""The system-call filter every sandboxed run gets, so that the file and program
audit (brain/skills/trace.py) cannot be sidestepped. It refuses:

  * io_uring, which opens files without the system calls the tracer watches;
  * a seccomp "listener", which would let a program answer its own system calls
    before the tracer sees them;
  * starting a child that asks not to be traced.

Everything else is allowed: this is not a general hardening filter.
"""

from __future__ import annotations

import errno
import struct

# classic BPF, as seccomp takes it
_LOAD = 0x20  # BPF_LD | BPF_W | BPF_ABS
_AND = 0x54
_JEQ, _JGE, _JSET = 0x15, 0x35, 0x45
_RET = 0x06

ALLOW = 0x7FFF0000
KILL = 0x80000000  # the whole process
_ERRNO = 0x00050000

_NR, _ARCH, _ARG0, _ARG1 = 0, 4, 16, 24  # offsets in struct seccomp_data
_X32_BIT = 0x40000000
IO_URING = (425, 427)  # setup .. register; the same numbers everywhere
CLONE_UNTRACED = 0x00800000
NEW_LISTENER = 1 << 3  # SECCOMP_FILTER_FLAG_NEW_LISTENER
# audit architecture -> (clone, seccomp). Any other architecture is not allowed.
ARCHITECTURES = {
    0xC000003E: (56, 317),  # x86_64, and x32
    0x40000003: (120, 354),  # i386
    0xC00000B7: (220, 277),  # aarch64
    0x40000028: (120, 383),  # arm
}


def _op(code: int, k: int, jt: int = 0, jf: int = 0) -> bytes:
    return struct.pack("HBBI", code, jt, jf, k)


def _checks(clone: int, seccomp: int) -> list[bytes]:
    unavailable = _op(_RET, _ERRNO | errno.ENOSYS)
    refused = _op(_RET, _ERRNO | errno.EPERM)
    return [
        _op(_LOAD, _NR),
        _op(_AND, 0xFFFFFFFF & ~_X32_BIT),
        _op(_JGE, IO_URING[0], jf=2),
        _op(_JGE, IO_URING[1] + 1, jt=1),
        unavailable,
        _op(_JEQ, clone, jf=3),
        _op(_LOAD, _ARG0),
        _op(_JSET, CLONE_UNTRACED, jf=5),
        refused,
        _op(_JEQ, seccomp, jf=3),
        _op(_LOAD, _ARG1),
        _op(_JSET, NEW_LISTENER, jf=1),
        refused,
        _op(_RET, ALLOW),
    ]


def build_filter() -> bytes:
    """The program for `bwrap --seccomp`."""
    program = [_op(_LOAD, _ARCH)]
    for arch, numbers in ARCHITECTURES.items():
        block = _checks(*numbers)
        program.append(_op(_JEQ, arch, jf=len(block)))
        program += block
    program.append(_op(_RET, KILL))
    return b"".join(program)
