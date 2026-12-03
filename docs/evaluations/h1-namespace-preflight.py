"""Probe namespace creation in a disposable Linux container, without running a job."""

import ctypes
import errno
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time


def read(path):
    return Path(path).read_text().strip()


print(f'platform={os.uname().sysname} {os.uname().release} {os.uname().machine}')
print(f'uid={os.getuid()} gid={os.getgid()} env_keys={sorted(os.environ)}')
for line in read('/proc/self/status').splitlines():
    if line.split(':', 1)[0] in {'CapEff', 'CapBnd', 'NoNewPrivs', 'Seccomp'}:
        print(line)
for key in ('memory.max', 'memory.swap.max', 'cpu.max', 'pids.max'):
    print(f'{key}={read("/sys/fs/cgroup/" + key)}')
for key in ('/proc/sys/user/max_user_namespaces', '/proc/sys/kernel/unprivileged_userns_clone'):
    path = Path(key)
    print(f'{key}={read(key) if path.exists() else "[not exposed]"}')
print(f'bwrap={shutil.which("bwrap")} unshare={shutil.which("unshare")} '
      f'docker_socket={Path("/var/run/docker.sock").exists()}')


def command(label, args):
    start = time.perf_counter()
    child = subprocess.run(args, capture_output=True, text=True, timeout=5)
    elapsed = (time.perf_counter() - start) * 1000
    print(f'{label}: exit={child.returncode}, elapsed_ms={elapsed:.3f}, stderr={child.stderr.strip()!r}')


command('plain child control', ['/bin/true'])
command('unshare user', ['unshare', '--user', '--map-current-user', '/bin/true'])
command('unshare user+mount+PID+network',
        ['unshare', '--user', '--map-current-user', '--mount', '--pid', '--net', '--fork', '/bin/true'])

libc = ctypes.CDLL(None, use_errno=True)
entry_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
entry = entry_type(lambda _: os._exit(0))
libc.clone.argtypes = (entry_type, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
libc.clone.restype = ctypes.c_int
stack = ctypes.create_string_buffer(1024 * 1024)
top = (ctypes.addressof(stack) + len(stack)) & ~15
CLONE_NEWUSER = 0x10000000
CLONE_NEWNS = 0x00020000
CLONE_NEWPID = 0x20000000
CLONE_NEWNET = 0x40000000
for label, flags in (
    ('plain clone control', 0),
    ('clone user', CLONE_NEWUSER),
    ('clone user+mount+PID+network', CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWNET),
):
    start = time.perf_counter()
    child = libc.clone(entry, top, flags | signal.SIGCHLD, None)
    if child < 0:
        value = ctypes.get_errno()
        print(f'{label}: {errno.errorcode.get(value, value)}, elapsed_ms={(time.perf_counter() - start) * 1000:.3f}')
    else:
        _, status = os.waitpid(child, 0)
        print(f'{label}: exit={os.waitstatus_to_exitcode(status)}, elapsed_ms={(time.perf_counter() - start) * 1000:.3f}')
