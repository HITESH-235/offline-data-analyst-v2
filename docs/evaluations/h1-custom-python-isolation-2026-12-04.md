# H1 custom Python isolation preflight

**Release recommendation: disable COMPLEX Python.** The supported Docker Compose setup on the tested Docker Desktop runtime denied creation of the unprivileged user namespace required for the proposed worker. The H1 stopping rule applies. This was a compatibility gate and no Python analysis job ran.

## Baseline and existing boundary

- V2 `main` started clean at `7bf631cd436736924937a95be422065f5b26ee8f`, aligned with the local `origin/main` ref. No unexpected checkout state.
- The documented runtime starts V2 with Docker Compose. The probe used Docker Desktop context `desktop-linux`, Docker server `29.9.2`, Linux `7.0.14-linuxkit` on `x86_64`, cgroup v2, and the built-in seccomp profile. The local backend image was `sha256:3258f5bc1f66eb8f4c73bf5b17714414c5561f992a3e4af468d10af85ee65cd0`.
- The current `SandboxRunner` checks AST rules and verifies the requested single source before staging the input. It then runs Python as a child of the backend, copies `os.environ` to that child, and uses the backend filesystem and network namespaces. It attempts a 2,048 MiB address-space limit and a wall-clock timeout of at most 10 seconds or the remaining request time. The cancellation callback kills the direct child. The code does not establish complete descendant cleanup or a job-specific CPU, process-count, or output budget. The current result and chart validators are separate safeguards and remain unchanged.

## Exact preflight command

From the V2 root:

```sh
docker run --rm --pull=never --interactive --network none --user 65534:65534 \
  --cap-drop ALL --security-opt no-new-privileges --read-only \
  --memory 256m --memory-swap 256m --cpus 1 --pids-limit 16 \
  --entrypoint /usr/bin/env offline-data-analyst-backend:latest \
  -i PATH=/usr/local/bin:/usr/bin:/bin /usr/local/bin/python -I -B -u - \
  < docs/evaluations/h1-namespace-preflight.py
```

The preflight used stdin for its synthetic probe, with no host bind mounts, Docker socket, privileged flags, additional capabilities, or published ports. It reported UID/GID 65534, `CapEff=0`, `CapBnd=0`, `NoNewPrivs=1`, `Seccomp=2`, and only `PATH` and Python's `LC_CTYPE` in the process environment. Read-back confirmed `memory.max=268435456`, `memory.swap.max=0`, `cpu.max=100000 100000`, and `pids.max=16`. The `unshare` subprocess probes had a five-second harness timeout. These settings bound the preflight container and do not establish per-job limits in a worker. Bubblewrap was absent from this image. The checks exercised both namespace creation entry points without installing it or modifying policy.

| Operation | Outcome | Observed time |
|---|---|---:|
| Plain child `/bin/true` | Exit 0 | 3.184 ms |
| `unshare` user namespace | Exit 1, `Operation not permitted` | 1.902 ms |
| `unshare` user, mount, PID, and network namespaces | Exit 1, `Operation not permitted` | 0.832 ms |
| Plain `clone` control | Exit 0 | 0.899 ms |
| `clone` with `CLONE_NEWUSER` | `EPERM` | 0.019 ms |
| `clone` with user, mount, PID, and network namespace flags | `EPERM` | 0.002 ms |

The namespace controls reported `user.max_user_namespaces=30418` and `kernel.unprivileged_userns_clone=1`, but the operations still failed inside the container. The probe establishes denial under the effective container policy and does not attribute the denial to a specific policy layer or other supported installations. The timings measure the plain launch and namespace probes. Worker startup and legitimate analysis overhead were not measurable because no worker or job was launched.

## Stopping point

No job sandbox was created. As directed, the legitimate analysis and chart comparison, job sentinel reads and writes, listener denial, resource-limit enforcement under load, timeout and cancellation cleanup, and sequential and concurrent job separation were not attempted. In particular, a container-level network restriction or the existing AST rules would not establish per-job isolation. A future successful gate would still need to prove each of these checks, the separation of the worker channel and job, and independent verification before publication.

**Proposed release message**

> This request requires custom Python execution, which is unavailable in this release. You can still ask for a supported table calculation, summary, or chart.

Production execution, prompts, model settings, host settings, and Docker policy were unchanged. No inference, full regression suite, package installation, Git synchronization, or push ran. This report and the preflight probe are the only H1 assets. Independent review is required before any production change.
