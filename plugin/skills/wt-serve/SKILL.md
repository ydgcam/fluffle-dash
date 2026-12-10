---
name: wt-serve
description: Use when a git worktree of a docker-compose'd web app needs to be browsable in its own container next to the main checkout's container, e.g. "serve this worktree", "spin up the branch so I can click through it", "run PROJ-123 alongside main", or when tearing one down or listing what's being served.
---

# wt-serve

Serve a linked git worktree of a compose'd app in a second container from the
same image, routed by the reverse proxy to `http://<slug>.<domain>/`, without
touching the main compose services.

`"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve"` (call it by that full path) owns container naming, labels, nested-mount placeholders,
the readiness check and teardown. Per-service settings live in
`~/.config/tk/wt-serve/<service>.conf`. That file is machine-local and
untracked, so work hostnames, networks and images go there and nowhere else.

## Quick reference

| Task | Command |
|---|---|
| Serve a worktree | `"${CLAUDE_PLUGIN_ROOT}/bin/wt-serve" up <service> <worktree> [--slug <slug>]` |
| Is it up? | `wt-serve status <service> <worktree\|slug>` |
| Everything served | `wt-serve ls` |
| Stop and clean up | `wt-serve down <service> <worktree\|slug>` |
| Show a conf | `wt-serve conf <service>` |
| Run tests | `wt-serve test <service> [worktree\|slug] [-- args]` |

The default slug is the worktree dir name minus the main checkout's name
(`myapp-PROJ-12` → `proj-12`). `up` prints the URL and HTTP code. It exits 0
only on a 2xx/3xx/4xx, and is a no-op if that worktree is already served.

## Steps

1. **Worktree exists?** If not, create it with `git -C <main> worktree add
   <path> <branch>`. A branch can be checked out in only one worktree, so if
   main has it checked out, use a new branch or `--detach`.
2. **Conf exists?** Run `wt-serve conf <service>`. If it exits 3, write one
   first (next section). Never hand-roll `docker run` instead: containers the
   script didn't start carry no labels, so `ls`, `status` and `down` can't
   see them.
3. `wt-serve up <service> <worktree>`. On a non-zero exit, read
   `docker logs <name>` before changing anything.
4. Hand the user the URL. Also tell them that logging in on it doesn't log
   them out of main (separate cookie name), and that it uses the shared
   database (see Gotchas).
5. When they're done: `wt-serve down`, then `git worktree remove` if the
   worktree itself should go.

## Writing a conf for a new service

The conf is sourced bash. Build it from the service's block in the compose
file and the main checkout, never from memory:

```bash
# ~/.config/tk/wt-serve/myapp.conf
main=$HOME/src/stack/services/myapp     # main checkout (its git dir is the common dir)
image=myapp                             # compose `image:` of the service
network=stack_net                       # `docker inspect <main container>` → NetworkMode
domain=dev.example.localdev             # must sit under the local wildcard DNS
name_prefix=myapp-wt                    # container = <name_prefix>-<slug>
state_dirs=(sessions)                   # per-container dirs under {state}, 0700, removed on down

run_args=(
    # Every compose `environment:` entry except VIRTUAL_HOST (the script sets it) and
    # SSH vars. XDEBUG_MODE=off always, so two containers don't fight over the IDE port.
    -e XDEBUG_MODE=off
    # URL- and cookie-bearing env, overridden per slug (see below).
    -e "BASE_URL=http://{host}/"
    -e "SESSION_COOKIE=myapp_session_{slug}"
    # The worktree replaces the main checkout's code mount.
    -v "{wt}:/var/www/html"
    # Gitignored runtime files main has and the worktree lacks: read-only from main.
    -v "{main}/.env:/var/www/html/.env:ro"
    -v "{main}/public/vendor-assets:/var/www/html/public/vendor-assets:ro"
    # Data dirs: shared with main (existing uploads resolve) or per container.
    -v "{main}/upload:/var/www/html/upload"
    -v "{state}/sessions:/var/www/html/sessions"
    # Every compose `links:`/`external_links:` that isn't resolvable by service name.
    --link stack-auth-1:auth.dev.example.localdev
    # Every compose `extra_hosts:` entry, all of them.
    --add-host host.docker.internal:host-gateway
)
command=(apache2-foreground)            # compose `command:` minus ssh-agent/key setup
```

Placeholders `{slug} {host} {main} {wt} {state}` are filled in `run_args` and
`command`. Fill each line from evidence:

- **Runtime files:** run `git -C <main> status --ignored --short` and compare
  it with the worktree. Each `!!` path the app needs to boot or render
  (`.env`, built or bower assets, compiled CSS) becomes a `:ro` mount from
  `{main}`. Skip logs, caches and editor dirs. Prefer `:ro` mounts to copies:
  nothing gets written into the worktree, so `git worktree remove` stays clean.
- **Env overrides:** any env var holding the app's own URL (`BASE_URL`,
  `APP_URL`) gets `http://{host}/`. The session cookie name gets a `{slug}`
  suffix: the cookie domain is shared across subdomains, so an identical name
  overwrites the main site's login. Before relying on `-e` over `.env`, check
  that the dotenv loader doesn't overwrite existing vars (e.g. phpdotenv
  `load()` keeps them, `overload()` doesn't). If it does overwrite, the
  override has to go in a worktree-local `.env` instead.
- **Cross-app URLs:** env vars pointing at sibling apps or an auth/SSO service
  stay on main's hosts. Any flow that redirects back (login callbacks,
  cross-app links) can land on main instead of `{host}`. Check one login on the
  served URL and tell the user if it bounces.
- **Data dirs:** for each compose volume, decide whether it is shared or per
  container. Uploads and attachments: mount `{main}`'s copy, because an empty
  dir makes existing records' files 404. File sessions, caches: `{state}`.
- **Drop:** `~/.ssh` mounts and ssh-agent/`ssh-add` commands, published ports
  (the proxy routes by `VIRTUAL_HOST`), and `depends_on`.

After writing it, `wt-serve up` against a throwaway `--detach` worktree, then
check: the HTTP code, the `Set-Cookie` name from `curl -sD - -o /dev/null`, a
static asset URL, and that the main site still answers. Then `down` it.

## Running tests

Every checkout of a service may build the same test database, so concurrent
runs from main and its worktrees collide, and a run that dies mid-setup can
leave that DB behind for the next one. `wt-serve test` runs `test_cmd` in the
right container (the main checkout's `main_container` when no worktree is
given) under a per-service lock, after running `test_reset` on the host.
Arguments after `--` go to `test_cmd`. It exits with the test command's code.

```bash
main_container=stack-myapp-1       # compose container name of the main checkout
test_cmd=(env XDEBUG_MODE=off vendor/bin/phpunit)
# Optional, runs on the host while the lock is held: clear what a dead run left.
test_reset=(docker exec stack-mysql-1 sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" -e "DROP DATABASE IF EXISTS myapp_test" 2>/dev/null')
```

Always run a service's tests through `wt-serve test` once its conf sets
`test_cmd`. A bare `docker exec … phpunit` skips the lock and the reset.

## Gotchas

- **Shared database.** The served worktree talks to the same DB as main. Its
  writes hit everyone's data. Never run migrations or seeders from it unless
  the user asks.
- **Never `docker compose up` / `-p` against the main compose file** to start
  a worktree. That recreates the main services and the proxy.
- **No git inside the container.** The worktree's `.git` file points at a host
  path. Run git on the host.
- **Image is main's.** If the branch changes the Dockerfile or the PHP or
  system dependencies, build a separately tagged image and set `image=` in a
  copy of the conf. Never retag the main image.
- **Nested mounts need placeholders.** Docker Desktop can't create a
  mountpoint inside a bind-mounted worktree, so `up` creates empty stubs.
  Files must be gitignored, and `up` refuses otherwise. `down` removes the
  stubs again.
- **Compose labels are blanked.** Compose-built images carry
  `com.docker.compose.*` labels that every container inherits, which tags a
  plain `docker run` as part of the compose project. `up` blanks them. A
  container started by hand from the same image keeps them, so check with
  `docker ps -a --filter label=com.docker.compose.project=<project>`, not
  `docker compose ps` (it hides containers that lack compose's other labels).
- **`down` only touches labelled containers.** A container started by hand
  under a similar name is invisible to it. Remove that one yourself, and only
  if the user says it's yours to remove.
