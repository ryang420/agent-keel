# Name servers for a sandbox

Status: accepted for 0.9.0 (2026-12-14).

## Goal

A sandbox on a user-defined Docker network resolves names through Docker's embedded resolver at `127.0.0.11`.
That resolver is reached through NAT rules inside the container's network namespace, and gVisor's network stack
does not follow them ([gVisor issue 7469](https://github.com/google/gvisor/issues/7469)): in a `runsc` sandbox on
such a network every lookup times out, while connections by address work. `docker create --dns` does not help,
because on a user-defined network Docker still writes `127.0.0.11` into the container and only forwards to the
servers named.

A consumer that wants `runtime: "runsc"` therefore has to give the sandbox a resolver file of its own. It cannot
do that with a mount in the policy: a profile's mount list is fixed once it has mounts, and the file would have to
live in every profile's private directory.

A sandbox policy gets a list of name servers, and keel supplies the file.

## Policy

`sandbox.dns`: a list of 1 to 3 IP addresses (IPv4 or IPv6), no repeats. Anything else is 400 `invalid_input`.
Omitted or `null` leaves name resolution to Docker, as before.

- A policy with `dns` may not also mount over `/etc/resolv.conf`.
- `dns` is not a mount, so it can be added to, changed on or removed from a profile that already has mounts.
- It is part of the policy digest, so changing it replaces the profile's sandbox generation at its next run, like
  any other policy change. A policy without `dns` keeps the digest it had before this setting existed: upgrading
  keel does not replace any sandbox.
- It works with every runtime. With `runc` the effect is the same file, so names of other containers on the
  network stop resolving there too; a consumer reaches such a service by address.

## Deployment

`KEEL_SANDBOX_RESOLVER_DIR`: a host directory that keel can write, visible to keel at the same absolute path the
Docker daemon sees (the daemon resolves the mount source, as it does under `KEEL_SANDBOX_MOUNT_ROOT`). Unset by
default. A `PUT` of a policy with `dns` is refused without it, and so is creating a sandbox from a stored one.

The directory holds one small file per distinct server list. It must not be inside `KEEL_SANDBOX_MOUNT_ROOT`, so
no profile can mount it, and nothing else should write there.

## Behaviour

- When a generation container is created for a policy with `dns`, keel writes
  `<dir>/<first 16 hex of sha256(text)>.conf` if it is not there with that text, mode 0644, by a rename from a
  scratch file in the same directory, and adds `--mount type=bind,source=<file>,target=/etc/resolv.conf,readonly`.
- The text is one `nameserver` line per server and `options timeout:2 attempts:2`.
- A file is never changed after it is written (its name follows its text) and is shared by every sandbox that
  names the same servers. Files are not removed; there is one per server list ever used.
- If the file cannot be written, creating the sandbox fails as other sandbox failures do and the run ends
  `sandbox_unavailable`.

## Not done

- No per-host entries (`--add-host`). A consumer passes a service's address in the sandbox environment.
- No search domains or other resolver options.
- No cleanup of files for server lists no longer in use.
