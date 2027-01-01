# Failure Recovery Runbook

What recovers on its own, what does not, and what to do about the second
category. Read the triage section first; it tells you which scenario you are in.

Placeholders: `<komodo-domain>` is the Komodo hostname, `<db-host>` the external
PostgreSQL host, `<nas>` the NFS server. Real values are in the ignored
private inventory `group_vars`.

## The short answer

**A single manager failure needs no intervention.** Swarm keeps quorum on the
remaining two, Keepalived moves the VIP, Traefik keeps serving on the survivors,
and Komodo reschedules itself onto any healthy node.

**Losing two of three managers does need intervention**, and so do the four
shared dependencies listed under [What is not automatic](#what-is-not-automatic).

Komodo's automatic failover is recent. Until 2026-09-04 the control plane was
pinned to one node and a node failure meant an outage until a human moved it.
That is no longer true, and it was verified rather than assumed: Core ran on
`tpi-wrk-03`, `tpi-mgr-01` and `tpi-wrk-01` on 2026-09-04 and reported the same
public key each time, because its keypair lives on NFS rather than on a node.

## Triage

Run these three first. They place you in a scenario without guessing.

```sh
# 1. Is the Swarm healthy, and does it still have quorum?
ssh <any-manager> 'docker node ls'

# 2. Is the Komodo control plane scheduled and running?
ssh <any-manager> 'docker stack ps komodo --filter desired-state=running \
  --format "{{.Name}} | {{.Node}} | {{.CurrentState}} | {{.Error}}"'

# 3. Is the site actually serving?
curl -sk -o /dev/null -w '%{http_code}\n' https://<komodo-domain>/
```

Read them together:

| `docker node ls` | Komodo tasks | Scenario |
|---|---|---|
| one node `Down`, others `Ready` | `Running` | [1 — single node lost](#scenario-1-a-single-node-is-lost) (no action) |
| two managers `Down` or command hangs | any | [2 — quorum lost](#scenario-2-quorum-is-lost) |
| all `Ready` | `Pending` | [3 — cannot schedule](#scenario-3-komodo-cannot-schedule) |
| all `Ready` | prolonged `Preparing` | [Image preparation stalled](#image-preparation-stalled) |
| all `Ready` | restarting / `Failed` | [4 — Komodo crash loop](#scenario-4-komodo-is-crash-looping) |
| all `Ready` | FerretDB `Complete`, `0/1`, no replacement | [Power outage recovery](#power-outage-recovery) |
| a node returns after a failure | any | [5 — node rejoining](#scenario-5-a-failed-node-rejoins) |

A `docker node ls` that hangs rather than answers is itself the diagnosis: the
manager you asked has no quorum to answer from. Go to scenario 2.

## Power outage recovery

Check the external PostgreSQL host as well as the seven Swarm nodes. On
2026-09-25 all nodes and the Traefik VIP returned, but PostgreSQL was
unreachable from the nodes (`No route to host` to its port 5432). FerretDB's
last task exited with code 0 and the old `on-failure` restart policy left it
at `0/1` with no replacement. Core then failed to resolve `ferretdb` and the
Komodo URL returned HTTP 502.

After PostgreSQL returned, recovery was verified at approximately 16:31 AEST:
FerretDB became healthy, both Komodo services reached `1/1`, the Komodo URL
returned 200, and all seven Periphery agents logged back in without another
manual service restart.

Both persistent Komodo services now use `restart_policy.condition: any`,
with a 10-second delay and unlimited attempts. This also restarts clean
exits; `on-failure` only restarts non-zero exits (see the
[Docker restart policy reference](https://docs.docker.com/reference/compose-file/deploy/#restart_policy)).
For an existing deployment still using the old policy, apply the correction:

```sh
ssh <manager> 'docker service update --detach=true --restart-condition any komodo_ferretdb'
ssh <manager> 'docker service update --detach=true --restart-condition any komodo_komodo-core'
```

Restore the external database host and verify that port 5432 is reachable
from a cluster node. Retry policies cannot bring that host back. Then verify
both Komodo services remain `1/1`, the Komodo URL returns 200, and Periphery
agents reconnect. A healthy Swarm quorum does not require a forced cluster
rebuild or a backup restore for this failure.

## What is not automatic

Five things. The first is the serious one; the rest are shared dependencies
that the 2026-09-04 migration introduced or exposed.

1. **Quorum loss.** Two managers down out of three freezes the Swarm. Running
   services keep running, but nothing can be scheduled, changed, or recovered
   until quorum is restored by hand.
2. **The NAS.** Core's keypair (`/config`) and all backups live there. If the
   NAS is unreachable Core cannot start *on any node* — the failure moved from
   one node to one NAS. This is a deliberate trade: one shared dependency in
   exchange for free rescheduling.
3. **The external database.** If `<db-host>` is unreachable Core exits at
   startup and restarts forever. Nothing in the cluster can fix it.
4. **A rebuilt or reflashed node.** It comes back without the IPsec ESP firewall
   rules, and anything scheduled onto it that needs the encrypted overlay fails
   silently. See [scenario 5](#scenario-5-a-failed-node-rejoins).
5. **Core's identity.** If `/config/keys/core.key` is lost or shadowed, every
   Periphery agent refuses to log in. See
   [Core identity lost](#core-identity-lost).

## Scenario 1: a single node is lost

**No action required.** Confirm and move on.

```sh
ssh <surviving-manager> 'docker node ls; docker service ls'
curl -sk -o /dev/null -w '%{http_code}\n' https://<komodo-domain>/
```

Expected within a few minutes:

- `docker node ls` shows the node `Down`, quorum intact on the other two
  managers, one of which is `Leader`.
- Komodo `ferretdb` and `komodo-core` are `Running` on other nodes.
- The site returns `200`.
- Komodo shows the lost node as `NotOk` and the rest `Ok`. That is correct
  reporting, not a fault.

If the lost node was a **manager**, one expected degradation: Traefik is
constrained to `node.role == manager` with three replicas, so it drops to `2/3`
with one task `Pending` until a third manager returns. Two replicas serve fine.
Do not "fix" this by reducing replicas unless the manager is gone for good.

The VIP moves on its own. Keepalived runs `check-swarm-manager`, which requires
`Swarm.ControlAvailable = true`, so a node that is down or is no longer a
manager removes itself from VIP contention. Combined with `nopreempt`, a
returning manager does not steal the VIP back.

## Scenario 2: quorum is lost

Two of three managers are down. Symptoms: `docker node ls` hangs or reports
`rpc error ... context deadline exceeded`; no service can be updated.

Running containers keep running throughout. Resist the urge to reboot things.

**First, try to bring a manager back.** Restoring the third manager is always
preferable to forcing a new cluster, and usually faster.

```sh
ping <manager-ip>
ssh <manager> 'systemctl status docker; journalctl -u docker -n 50 --no-pager'
```

If a manager can be revived, quorum returns on its own and there is nothing
further to do.

**If it cannot**, force a new single-manager cluster from the survivor. This is
destructive to Raft membership and demotes the other managers:

```sh
ssh <surviving-manager> 'docker swarm init --force-new-cluster'
ssh <surviving-manager> 'docker node ls'
```

Then promote replacements back to three managers once they are rebuilt:

```sh
ssh <surviving-manager> 'docker node promote <node>'
```

**If Raft state itself is damaged**, use the guarded restore playbook rather
than hand-editing state. It validates the archive before stopping anything,
preserves the current state for rollback, and forces the new quorum for you:

```sh
uv run --frozen ansible-playbook 97-swarm-restore.yml \
  -e swarm_restore_archive=/srv/nfs/backups/swarm/swarm-TIMESTAMP.tar.gz.enc \
  -e swarm_restore_confirm='RESTORE-<expected-cluster-id>' \
  --ask-vault-pass
```

**Know what the restore costs you before running it.** Swarm backups are
operator-triggered, not scheduled, so the archive is usually old. Restoring
rolls service definitions back to the archive date — which can reinstate a
superseded stack. After any restore, re-run the service playbooks to bring
definitions back to the committed state:

```sh
uv run --frozen ansible-playbook 04-services.yml --ask-vault-pass
```

Take a fresh Swarm backup whenever the topology changes — after promoting,
demoting, or replacing a manager:

```sh
uv run --frozen ansible-playbook 98-swarm-backup.yml \
  -e swarm_backup_confirm=true --ask-vault-pass
```

## Scenario 3: Komodo cannot schedule

Nodes are `Ready` but tasks sit `Pending`. Read the error:

```sh
ssh <manager> 'docker service ps komodo_komodo-core --no-trunc \
  --format "{{.CurrentState}} | {{.Error}}"'
```

`no suitable node (scheduling constraints not satisfied ...)` means something
reintroduced a placement constraint. Neither Komodo service should have one:

```sh
ssh <manager> 'docker service inspect komodo_komodo-core \
  --format "{{json .Spec.TaskTemplate.Placement.Constraints}}"'   # expect: null
```

If it is not `null`, redeploy from the committed stack:

```sh
uv run --frozen ansible-playbook 04-services.yml --tags komodo --ask-vault-pass
```

`no suitable node (insufficient resources)` is different — the cluster is full.
These are 1 GB nodes; check memory before blaming the scheduler.

## Scenario 4: Komodo is crash looping

Tasks start and fail repeatedly. Get the reason:

```sh
ssh <manager> 'docker service logs komodo_komodo-core --tail 40 2>&1 | tail -15'
```

**`Failed to initialize database::Client ... Server selection timeout`** — Core
cannot reach FerretDB. Two distinct causes:

*The database host is unreachable.* Check first, since it is outside the
cluster:

```sh
ssh <manager> 'timeout 5 bash -c "cat </dev/null >/dev/tcp/<db-host>/5432" \
  && echo OPEN || echo UNREACHABLE'
```

*The encrypted overlay is broken between the two nodes.* This one is
deceptive — DNS keeps working while the data plane is dead, because DNS rides
the 7946 control plane and the data plane is IPsec ESP:

```sh
ssh <node-running-core> 'docker run --rm --network komodo_back busybox \
  sh -c "nslookup ferretdb; nc -z -w 8 ferretdb 27017 && echo OPEN || echo CLOSED"'
```

`ferretdb` resolving but the port `CLOSED` is the ESP signature. Fix:

```sh
ssh <node> 'sudo iptables -S ANSIBLE-INPUT | grep -c "p esp"'   # expect 6
uv run --frozen ansible-playbook 08-firewall.yml \
  -e firewall_confirm=true --ask-vault-pass
```

**`permission denied for table ...`** — a database-side grant regressed.
`komodo_db_user` must be a member of `documentdb_admin_role`; individual table
grants are never sufficient, because DocumentDB creates a table per collection
at runtime. This one belongs to whoever owns `<db-host>`.

## Scenario 5: a failed node rejoins

The riskiest routine event, because a returning node carries stale state that
silently overrides current configuration. Do this **before** letting workloads
schedule onto it.

```sh
# 1. Keep it out of the way while you work.
ssh <manager> 'docker node update --availability drain <node>'
```

```sh
# 2. Remove stale node-local volumes. Docker matches volumes by NAME, so a
#    leftover local volume shadows the NFS definition of the same name and Core
#    would boot from a stale /config with a retired identity.
ssh <node> 'sudo docker volume ls --format "{{.Name}}" | grep -i komodo'
ssh <node> 'sudo docker volume rm komodo_komodo_config komodo_komodo_pg_data'
```

If removal reports the volume is in use, an exited container from the original
failure is holding it. Remove the orphan, then the volume:

```sh
ssh <node> 'sudo docker ps -a --filter volume=komodo_komodo_config \
  --format "{{.ID}} {{.Names}} {{.Status}}"'
ssh <node> 'sudo docker rm <container-id>'
```

Keep `komodo_komodo_backups` — it is an NFS volume and matches the current
stack definition.

```sh
# 3. Firewall. A node that was down during a firewall run has no ESP rules, and
#    an unpatched node breaks anything using the encrypted overlay.
ssh <node> 'sudo iptables -S ANSIBLE-INPUT | grep -c "p esp"'         # live
ssh <node> 'sudo grep -c "p esp" /usr/local/sbin/ansible-swarm-firewall'  # persisted
uv run --frozen ansible-playbook 08-firewall.yml \
  -e firewall_confirm=true --ask-vault-pass
```

Check both numbers. Rules can be live but not persisted, in which case they
vanish on the next reboot.

```sh
# 4. Prove the encrypted overlay works from the node before trusting it.
ssh <manager> 'docker node update --availability active <node>'
ssh <node> 'sudo docker run --rm --network komodo_back busybox \
  sh -c "nc -z -w 8 ferretdb 27017 && echo OPEN || echo CLOSED"'
```

```sh
# 5. Promote it back, if it was a manager. This restores 3-manager quorum and
#    lets Traefik reach 3/3 again.
ssh <manager> 'docker node promote <node>'
```

```sh
# 6. Re-enroll its Periphery agent. A node that was down during a Core identity
#    change still pins the retired key. See below.
```

Finally, take a fresh Swarm backup — the topology changed.

## Core identity lost

Symptom: every agent reports `NotOk`, and their logs say:

```text
Periphery failed to validate Core public key: ... is invalid
```

Core generates a fresh keypair whenever `/config/keys/core.key` is missing, and
Periphery **pins** the first Core key it sees. After a Core identity change no
agent will log in.

The mismatch is usually **mutual**, and fixing one direction is not enough:
agents rotate their own keys on a schedule, so a database restored from a backup
older than the last rotation also holds stale Periphery keys.

Per affected node:

```sh
ssh <node> 'sudo systemctl stop periphery && sudo rm -rf /etc/komodo/keys \
  && sudo systemctl start periphery'
```

The agent then generates a new keypair, learns the current Core key, and offers
itself for approval. Core records the offer as `attempted_public_key` and
refuses the login until an admin approves it.

**Verify the offered key against the agent's disk before approving.** Do not
trust the database value alone — that check is the whole security of the step:

```sh
ssh <node> 'sudo cat /etc/komodo/keys/periphery.pub'   # compare to attempted_public_key
```

Approve in the UI, or via the API with `UpdateServerPublicKey`. Agents return to
`Ok` within about 20 seconds.

## Agents drop out after a backup or restore

Both the Swarm backup and restore plays stop Docker — the backup on the primary
manager, the restore on **every** manager. The Periphery agent follows Docker
down, which is correct, and must come back up with it.

The agent unit uses `PartOf=docker.service` paired with a `Wants=` drop-in in
`docker.service.d`, so it follows Docker in both directions. If a node ever
shows `NotOk` after one of these plays, check the pairing is present — an older
node may still carry `Requires=`, which propagates the stop but never the start
and leaves the agent down indefinitely:

```sh
ssh <node> 'systemctl is-active periphery'
ssh <node> 'sudo systemctl cat periphery.service | grep -E "^(Requires|PartOf)="'
ssh <node> 'ls /etc/systemd/system/docker.service.d/30-komodo-periphery.conf'
```

`Requires=` or a missing drop-in means the node predates the fix. Start the
agent and reconverge:

```sh
ssh <node> 'sudo systemctl start periphery'
uv run --frozen ansible-playbook 04-services.yml --tags periphery --ask-vault-pass
```

Note the symptom in Komodo is a websocket error, which reads like a network
fault rather than a stopped service:

```text
WebSocket protocol error: Connection reset without closing handshake
```

Always check `systemctl is-active periphery` before investigating the network.

## NAS unreachable

Core cannot start anywhere: `/config` (its keypair) and `/backups` are both NFS.

```sh
ssh <manager> 'timeout 5 bash -c "cat </dev/null >/dev/tcp/<nas>/2049" \
  && echo OPEN || echo UNREACHABLE'
```

Restore the NAS. Do **not** work around it by recreating `/config` locally: that
gives Core a fresh identity and locks out every agent, converting an outage into
a re-enrollment. FerretDB is unaffected — it is stateless and talks only to the
external database.

## Image preparation stalled

On 2026-09-25, a power outage exposed two independent failures. Core initially
could not mount its NAS-backed `/config` (`no route to host`, observed at
02:18 Brisbane time). FerretDB then remained on `tpi-wrk-04` without a container:
Docker repeatedly logged image-pull DNS errors against the router between
04:14 and 06:50. That node had only the router in `/etc/resolv.conf`. Core kept
restarting because FerretDB was unavailable even after the NAS returned. A
forced FerretDB update replaced the task and recovery followed around 06:50.
The logs establish a DNS failure, but not why the router's resolver failed.

An unlimited application restart policy does not impose a deadline on image
preparation. Container health checks also cannot help before a container exists.
First identify the service and node with the stalled task:

```sh
ssh <manager> 'docker service ps komodo_ferretdb --no-trunc'
ssh <affected-node> 'cat /etc/resolv.conf; timeout 15 getent ahosts ghcr.io'
ssh <affected-node> 'sudo journalctl -u docker --since "30 minutes ago" --no-pager'
```

Look for `pulling image failed` and `lookup ghcr.io ... server misbehaving` or
timeouts. `Preparing` can also mean storage or network setup; check the actual
daemon error before treating it as DNS.

Repair DNS and prepare both image caches on all nodes:

```sh
uv run --frozen ansible-playbook 04-services.yml --tags images
```

Add `--ask-vault-pass` if the inventory contains an encrypted Vault file;
Ansible still loads it even though preparation uses no Vault values.

This requires registry connectivity only for missing images, although DNS
resolution is always checked. It changes no service definitions and does not
restart Docker. If the task still fails to progress after its dependency is
healthy, replace **only the affected service's task**, once:

```sh
ssh <manager> 'docker service update --force komodo_ferretdb'
```

Check `docker service ps` and daemon logs again before repeating an action.
A forced update may pick the same node. Do not force Core repeatedly while
FerretDB or the NAS is unavailable, and never replace its NFS identity with
an empty local directory to bypass an outage.

The `images` preparation runs during normal Komodo/database convergence too.
It validates distinct resolver IPs and caches the configured immutable images
on every eligible node. All resolvers still share the gateway/WAN, and image
pruning can remove unused caches. Neither this preparation nor the existing
restart policies guarantee a deadline for recovery.

Monitor HTTPS availability, desired/running service counts, and tasks stuck in
`Preparing` from outside Komodo. A practical initial alert threshold is five
minutes, adjusted to measured startup times. No automatic force-update watchdog
is installed: a dependency outage must not produce a competing restart loop.

## Proving power-outage recovery

Run this in a maintenance window with current backups and console access.
Configuration validation and check mode do not prove boot recovery.

1. Run `04-services.yml --tags images` twice. The second run should report no
   changes. Verify each node has both configured image digests.
2. Reboot one worker and verify its DNS configuration and image caches persist.
3. Exercise temporary registry/DNS unavailability with the images already
   cached. Verify replacement tasks can start; include `tpi-wrk-04`.
4. Test a cluster restart with NAS and external PostgreSQL restoration delayed,
   then restore each dependency. Require Core and FerretDB to recover without
   a forced update within an agreed interval (start with ten minutes after all
   dependencies are healthy).
5. Follow [Verifying a recovery](#verifying-a-recovery), including Periphery
   connections and a database backup. Record elapsed times and any task that
   stays in `Preparing` for later investigation.

## TLS certificate expired or untrusted

The daily timer on the controller warns before this happens. If it fires, or a
client reports an untrusted certificate:

```sh
# What is actually on the wire, which is the only thing that matters.
echo | openssl s_client -connect <vip>:443 -servername <komodo-domain> 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates
```

`CN = TRAEFIK DEFAULT CERT` means Traefik fell back to its self-signed
certificate: the Swarm secret is missing or unreadable, not that the
certificate expired. Check the service carries both secrets:

```sh
ssh <manager> 'docker service inspect traefik_traefik \
  --format "{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{.File.Name}} {{end}}"'
```

A real expiry, or a missing secret, is fixed the same way -- re-run issuance:

```sh
uv run --frozen ansible-playbook 06-tls.yml --ask-vault-pass
```

Two failure modes worth separating, because they look identical from a browser:

- **`lego` renewed but the Swarm did not update.** The certificate on the
  controller is fresh while the wire is stale. The timer catches this precisely
  because it checks the wire rather than the file.
- **`lego` could not renew.** Usually the Cloudflare token expired or lost its
  scope, or the controller could not reach the ACME or Cloudflare API. The
  playbook fails loudly with the lego error.

While iterating, set `traefik_cert_staging: true`. Production allows only five
duplicate certificates per week for an identical set of names, and a debugging
loop exhausts that quickly -- after which you wait, with no way to shorten it.

## Upgrading Traefik

The role pins the official multi-platform Traefik image. Before replacing an
image, record the service's image reference and each running replica's version,
and confirm that both HTTPS routes work through every manager and the VIP.
Keep the previous image available on the managers until validation is complete.

Use the Traefik tag in the services playbook to reconcile the tracked stack:

```sh
uv run --frozen ansible-playbook 04-services.yml --tags traefik --ask-vault-pass
```

The stack replaces one replica at a time, stopping its old task first because
the ports are published in host mode. Swarm rolls back on task failure during
its monitor window. Watch `docker service ps --no-trunc traefik_traefik` and
check Komodo and `/ping` directly on each manager as its replacement starts.
Use `curl --resolve` as shown below so TLS validates the real hostname and
sends the correct SNI. Check that every manager serves the expected certificate
and that all three running tasks use the pinned image.

If the application or certificate checks fail, confirm `PreviousSpec` contains
the recorded pre-upgrade image before rolling back from a manager:

```sh
docker service inspect traefik_traefik \
  --format '{{.PreviousSpec.TaskTemplate.ContainerSpec.Image}}'
docker service rollback traefik_traefik
```

Verify the restored routes and replicas. Keep the Swarm certificate secrets
available throughout the upgrade and rollback. If a later reconciliation
would reapply a failed image, restore the known-good pin before running it.

For the v3.5 to v3.8.0 upgrade, the file provider uses exact `Host` rules,
standard HTTP forwarding to Komodo, and the file-backed default TLS store.
The role configures no Traefik authentication or compression middleware,
client-certificate TLS options, or affected provider credentials. Review
custom configurations against the [minor migration guide](https://doc.traefik.io/traefik/v3.8/migrate/v3/),
especially changes to request handling and TLS options. Certificate issuance
and secret delivery continue through [the existing renewal procedure](#tls-certificate-expired-or-untrusted).

Treat a TLS 1.3 minimum as a separate rollout. Verify clients on both routes,
including Periphery, and record any client or route that requires TLS 1.2.
Verify the negotiated key exchange with a client restricted to `X25519MLKEM768`
and a trusted certificate. A successful TLS 1.3 handshake alone only confirms
the protocol version. See the [Traefik TLS options reference](https://doc.traefik.io/traefik/reference/routing-configuration/http/tls/tls-options/).

## Verifying a recovery

Do not stop at "the site loads". Check all four:

```sh
# Swarm: all nodes Ready, three managers, one Leader
ssh <manager> 'docker node ls'

# Services: ferretdb 1/1, komodo-core 1/1, traefik 3/3
ssh <manager> 'docker service ls'

# Every Traefik replica proxies to Core, not just the one behind the VIP
for m in <manager-ips>; do
  curl --fail --silent --show-error --resolve "<komodo-domain>:443:$m" \
    -o /dev/null -w "$m Komodo -> %{http_code}\n" 'https://<komodo-domain>/'
  curl --fail --silent --show-error --resolve "<traefik-domain>:443:$m" \
    -o /dev/null -w "$m ping -> %{http_code}\n" 'https://<traefik-domain>/ping'
done

# Agents: all servers Ok in Komodo
```

The strongest single check is triggering the **Backup Core Database** procedure
and confirming a new dated folder appears on the NAS. It exercises Core, the
external database, and NFS in one action.

Backup folder names are **UTC**; the NAS shows local mtimes. A "missing" 01:00
backup is usually just a timezone confusion — check the current UTC time before
raising an alarm.

## Known gaps

- **Swarm backups are operator-triggered, not scheduled.** The newest archive is
  typically weeks old and predates recent topology changes. Run
  `98-swarm-backup.yml` after any manager promotion, demotion or replacement.
- **Two managers tolerate zero failures.** Three tolerate one. If a manager is
  demoted or removed, restoring the third is a priority, not housekeeping.
- **The NAS and the external database are both single points of failure** for
  Komodo Core. Neither is redundant. This is an accepted trade for removing the
  node-pinning that caused the 2026-09-04 outage, but it should be a conscious
  one.
- **Root cause of the 2026-09-04 node failure is unknown.** The node stayed on
  the network while every disk read failed. Its eMMC reported healthy
  afterwards, so it may recur. Node logs are forwarded to the NAS syslog
  receiver; local journald is volatile and keeps nothing across a reboot.
