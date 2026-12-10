"""Linux x86-64 Landlock fixture runner. No inference entry point here."""

import ctypes
import errno
import os
from pathlib import Path
import platform
import subprocess
import sys
import sysconfig

# Filesystem access rights through ABI 3, in kernel bit order.
EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
TRUNCATE = 1 << 14
READ = READ_FILE | READ_DIR
FILE = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE
ALL = (1 << 15) - 1


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def restrict(readonly, writable, executable):
    if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() == 0:
        raise RuntimeError("unsupported unprivileged Landlock host")
    libc = ctypes.CDLL(None, use_errno=True)

    def checked(result):
        if result < 0:
            raise OSError(ctypes.get_errno(), "Landlock setup failed")
        return result

    if checked(libc.syscall(444, 0, 0, 1)) < 3:
        raise RuntimeError("Landlock ABI 3 required for truncate protection")
    fd = checked(libc.syscall(444, ctypes.byref(ctypes.c_uint64(ALL)), 8, 0))
    try:
        for paths, rights in ((readonly, READ), (writable, ALL & ~EXECUTE),
                              (executable, READ | EXECUTE)):
            for path in paths:
                target = os.open(path, os.O_PATH | os.O_CLOEXEC)
                try:
                    access = rights if Path(path).is_dir() else rights & FILE
                    rule = PathRule(access, target)
                    checked(libc.syscall(445, fd, 1, ctypes.byref(rule), 0))
                finally:
                    os.close(target)
        checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        checked(libc.syscall(446, fd, 0))
    finally:
        os.close(fd)


def assert_denied(action):
    try:
        action()
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EXDEV):
            return
        raise
    raise RuntimeError("a prohibited fixture operation succeeded")


def python_runtime_readonly():
    """Resolve the probe interpreter's stdlib and named shared libraries before Landlock."""
    # Resolve venv paths against the base installation so the probe needs no
    # third-party site-packages tree from the active environment.
    stdlib = {
        Path(sysconfig.get_path(name, vars={"base": sys.base_prefix, "platbase": sys.base_exec_prefix}))
        for name in ("stdlib", "platstdlib")
    }
    libraries = set()
    if sysconfig.get_config_var("Py_ENABLE_SHARED"):
        names = {
            name for key in ("LDLIBRARY", "INSTSONAME")
            if (name := sysconfig.get_config_var(key)) and Path(name).name == name
            and name.startswith("libpython") and ".so" in name
        }
        # Some relocatable distributions retain the build-time LIBDIR.
        candidates = {Path(sys.base_exec_prefix) / "lib", *(path.parent for path in stdlib)}
        libdir = sysconfig.get_config_var("LIBDIR")
        if libdir and Path(libdir).is_absolute():
            candidates.add(Path(libdir))
        for directory in candidates:
            for name in names:
                path = directory / name
                if path.is_file():
                    libraries.add(path.resolve())
    return sorted({path.resolve() for path in stdlib if path.is_dir()} | libraries)


def probe(fixture, scratch):
    sample = fixture / "sample"
    link = scratch / "sample-link"
    if sample.read_text() != "dummy\n" or link.read_text() != "dummy\n":
        raise RuntimeError("fixture could not be read")
    assert_denied(lambda: sample.write_text("changed"))
    assert_denied(lambda: (fixture / "new").touch())
    assert_denied(lambda: sample.unlink())
    assert_denied(lambda: sample.rename(fixture / "renamed"))
    assert_denied(lambda: sample.rename(scratch / "moved"))
    assert_denied(lambda: link.write_text("changed"))
    assert_denied(lambda: (fixture / "outside").read_text())
    subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c",
         "from pathlib import Path; import sys\n"
         "p = Path(sys.argv[1]); assert p.read_text() == 'dummy\\n'\n"
         "try: p.write_text('changed')\n"
         "except PermissionError: pass\n"
         "else: sys.exit(1)", str(sample)],
        check=True,
    )
    control = scratch / "write-control"
    control.write_text("writable")
    control.unlink()


def prepare(base):
    fixture = base / "fixture"
    scratch = base / "scratch"
    fixture.mkdir()
    scratch.mkdir()
    (fixture / "sample").write_text("dummy\n")
    (base / "outside").write_text("outside\n")
    (fixture / "outside").symlink_to(base / "outside")
    (scratch / "sample-link").symlink_to(fixture / "sample")
    return fixture, scratch
