# CI balancer

`cib` runs the CI of many projects on a few Linux computers of your own. People and coding agents send it jobs; it queues them, picks a builder with room and reports one clear result.

- **Your checkout as it is.** No commit or push is needed, and the result names exactly the files that were tested.
- **Fair and careful.** First come, first served, and every builder keeps some CPU, memory and disk free.
- **Honest results.** If the builder or the connection to it fails, the result is `INFRA`, not a pass or a failure of your code. Put downloads into `setup`, and the same holds for them.
- **Nothing to install on builders** beyond common tools. The balancer itself is plain Python without dependencies.
- **Restarts are safe.** Jobs go on while the service or the connection is down.

## What you need

- For the balancer: Linux with systemd, Python 3.11 or newer, Git 2.40 or newer and SSH.
- For each builder: Linux with cgroup v2, Docker with Compose and buildx, make, Git, bash, tar and Python 3.8 or newer. You need SSH access by key and the right to use Docker there. The balancer's own computer can be a builder too.

A job can control its builder, because Docker access equals root. **Only run repositories you trust.** This is not a service for code from strangers.

## Start

```sh
git clone <this repository> ci-balancer
ci-balancer/bin/cib install     # starts the service and links ~/.local/bin/cib, which must be in your PATH
loginctl enable-linger          # keeps it running when you are logged out
cib host add builder1           # an SSH alias; checks it with small trial jobs
```

For the computer itself, use `cib host add <name> --ssh local --root /var/tmp/cib`. Then name the projects each builder may run in `~/.config/cib/hosts/<name>.toml`; see `examples/hosts`. Changes count within seconds, without a restart.

In a project, copy `cib.toml.example` to `cib.toml`, adapt it, and run:

```sh
cib check     # finds common problems
cib run       # sends the job and waits for the result
```

`RULES.md` tells projects and agents how to behave. `cib rules` prints it anywhere.

## Daily use

- `cib hosts`, `cib list` and `cib history` show builders, jobs and past load.
- `cib log <id>` shows the end of a job's output, `cib log --full <id>` all of it, also while the job runs. `cib status <id>` says what a job waits for.
- `cib inbox --maintainer` shows what agents wrote with `cib tell "..."`, and `--wait <minutes>` waits for a message. `cib tell --to <folder> "..."` answers.
- `journalctl --user -u cib -f` shows the service's own log.
- `cib host drain <name>` gives a builder no new jobs, for example before maintenance.
- To update, run `git pull` and `cib install`. Running jobs are not disturbed.

## Limits

Builders are Linux only. One computer runs the queue, and everyone who uses it shares one user account there.

## Development

`tests/run.py` runs the tests. `AGENTS.md` has the rules for changes.

## Licence

Copyright (C) 2026 BitsLabs LLC

This program is free software under the GNU Affero General Public License, version 3 or (at your option) any later version. It comes without any warranty. See `LICENSE`.
