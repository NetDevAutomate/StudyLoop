# Hub deployment

The PostgreSQL hub behind `session-sync hub ...` is optional. This page is the
runbook for the deployment the repository ships in
`docker/hub/docker-compose.yml`.

Two rules shape it:

- **The hub is published on `127.0.0.1` only.** It holds session history and
  the connection to it is not encrypted, so nothing on the network can reach
  the port. Another machine uses an SSH local port-forward.
- **The client refuses an unencrypted connection to another machine.** A hub
  URL whose host is not loopback must carry `sslmode=require`, `verify-ca` or
  `verify-full`. Otherwise every `session-sync hub` command exits 1 with a
  message naming the two remedies, and the push after `session-export` is
  skipped (the export itself still succeeds).

## Start and stop

On the machine that hosts the hub, from the repository root:

```bash
cd docker/hub
umask 077
printf 'STUDYLOOP_HUB_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env   # new deployment only
chmod 600 .env
docker compose up -d --wait
docker compose port hub 5432        # must print 127.0.0.1:5436
```

`.env` is read from the directory of the compose file and is gitignored. Compose
refuses to start when `STUDYLOOP_HUB_PASSWORD` is not set. Optional settings in
the same file: `STUDYLOOP_HUB_PORT` (default 5436), `STUDYLOOP_HUB_USER` and
`STUDYLOOP_HUB_DB` (default `studyloop`).

PostgreSQL reads the user, database and password **only when it initialises an
empty volume**. On a volume that already holds a database they change nothing:
the roles and passwords stored in the database stay in force.

Stop with `docker compose down`. Never use `down -v`: it deletes the data
volume.

## Client configuration

The hub URL carries no password:

```yaml
# ~/.config/studyloop/config.yaml
database:
  hub_url: postgresql://studyloop@127.0.0.1:5436/studyloop
```

Give the client the password through libpq, not the URL: a `~/.pgpass` line
(`127.0.0.1:5436:studyloop:studyloop:<password>`, file mode 600) or the
`PGPASSWORD` environment variable. Then:

```bash
session-sync hub init
session-sync hub status
```

## Scope: what each machine sends and reads

Every hub command except `init` acts only on sessions whose scope is listed in
`database.hub_allowed_scopes` (default `["personal"]`; `work` and
`unclassified` are the other values) and on the rows that belong to them. The
scope comes from the machine's own scope policy, so each machine that uses the
hub needs:

1. a project of an allowed scope under `memory.projects` in its `config.yaml`,
   with the same project id on every machine that shares the hub;
2. the policy applied to its database: `session-context policy apply`;
3. its database at the current schema (any `session-export` migrates it).

Until then `push`, `pull`, `sync`, `status`, `search` and `prune` print
`Nothing sent to or read from the hub.` with the reason and exit 1, and the
push after `session-export` prints `Hub auto-sync skipped` with the same
reason. Rows pushed before this rule existed stay on the hub; the rule hides
them and does not remove them.

## From another machine: SSH local port-forward

On the client machine, forward a loopback port to the hub host's loopback port
and leave the hub URL pointing at `127.0.0.1`:

```bash
ssh -N -L 127.0.0.1:5436:127.0.0.1:5436 <user>@<hub-host>
```

The forward is the encrypted channel, and the client configuration is the same
as on the hub host, including the `~/.pgpass` line. While the forward is down,
hub commands fail to connect and the push after `session-export` prints
`Hub auto-sync skipped` and moves on; nothing is lost, the next push catches
up.

If the hub server itself has TLS configured, the alternative is a URL that
names the host and ends in `?sslmode=verify-full`, with the server's
certificate authority in `sslrootcert`. `sslmode=require` is accepted by the
client but only encrypts: it does not check which server answered, so use it
only on a network you trust. The shipped deployment does not configure server
TLS.

A push watermark belongs to one hub URL. After the URL on a machine changes,
for example to `127.0.0.1` for the forward, that machine's next push is a full
push.

## Moving an existing deployment onto this file

For a hub that was started from another compose file in the `studyloop-hub`
project, typically one that published the port on every interface. The data
lives in the named volume `studyloop-hub_studyloop_pg_hub_data`; these steps
replace the container and keep the volume.

1. Take a dump first, and check it is not empty:

   ```bash
   docker exec <old-container> pg_dump -U <hub-user> -Fc <hub-db> > studyloop-hub.dump
   ls -l studyloop-hub.dump
   ```

2. Confirm the volume name. It must list `studyloop-hub_studyloop_pg_hub_data`:

   ```bash
   docker volume ls --filter name=studyloop-hub
   ```

3. Put the existing password in `docker/hub/.env` (mode 600) as
   `STUDYLOOP_HUB_PASSWORD`, plus `STUDYLOOP_HUB_USER` and `STUDYLOOP_HUB_DB`
   if they are not `studyloop`. The database keeps its stored roles whatever
   this file says; the values only keep the file truthful.

4. Replace the container. `--remove-orphans` removes the old one, whose service
   has another name; the volume is not touched:

   ```bash
   docker compose -p studyloop-hub -f docker/hub/docker-compose.yml up -d --wait --remove-orphans
   ```

5. Check the publish address and the data:

   ```bash
   docker compose -p studyloop-hub -f docker/hub/docker-compose.yml port hub 5432   # 127.0.0.1:5436
   session-sync hub status                                                        # on the hub host
   ```

6. On every other machine, change the hub URL host to `127.0.0.1` and start the
   SSH forward above. Until then those machines' hub commands are refused, and
   their pushes after export are skipped, not failed.

Never run `docker compose down -v` or `docker volume rm` during the move. To go
back, start the old compose file again with the same project name; the volume
is unchanged by either file.
