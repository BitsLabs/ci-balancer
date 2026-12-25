# Rules for projects that use the CI balancer

These apply to any repository with a `cib.toml`, and to every agent or person working in it.

**Status:** the shared queue works for Linux jobs. Windows, macOS and the image registry are not built yet.

The command is `cib`, on the computer the balancer runs on. `cib rules` prints this file.

## For the project

1. **One entry point per platform.** `make ci` on Linux, `ci/windows.ps1` on Windows, `ci/macos.sh` on macOS. Each runs the full gate and exits nonzero on any failure.
2. **Linux jobs run in Docker.** The builder supplies only Docker with Compose and buildx, make, git, bash, tar and standard Python 3. Call `docker` by name, not by full path, and keep the job's `PATH`: a wrapper there labels containers so that cancel can find them.
3. **`cib.toml` declares what a job needs.** Start from `cib.toml.example`. Split a large gate into several jobs, each with its own `[jobs.<name>]`: small ones find room sooner, run on several builders at once and are repeated alone. The gate passes only if every job passes for the same `files`. Each must work without output from another.
4. **No access to private remotes from a job.** Fetch before you submit. Branches, tags and remote refs are sent with the files; credentials and SSH keys never are.
5. **No clashes.** Other jobs, also of your own project, run on the same builder. No fixed ports, container names, image names, Compose project names or paths outside the checkout, such as in `/tmp` or the home folder. `COMPOSE_PROJECT_NAME` and `CIB_ATTEMPT` are set for each job; use them. `docker compose -p <fixed name>` is refused. For a second Compose project, use `-p "$COMPOSE_PROJECT_NAME-<name>"`; it is cleaned up as well.
6. **Pin images by registry digest,** not by local image ID.
7. **Containers write files as the calling user** (`--user "$(id -u):$(id -g)"`), so a workspace can be cleaned.

8. **Clean up after yourself,** on success, failure and cancel: `docker run --rm`, `docker compose down -v` in a trap, and remove any image you tagged. The balancer removes a job's leftover processes, containers, networks and volumes and reports them, but it is a safety net. It does not remove images tagged with `docker build -t`. Build caches may stay.
9. **Download in `setup`.** `setup` in `cib.toml` is a command that runs before the job's own, for example one that pulls the images and fills the package cache. It is tried three times, and if it never works, the job ends as `INFRA`. A broken download in the job's own command counts as `FAIL`. Do not build or test in `setup`: a mistake in the code would then look like `INFRA`. One exception: an image that holds only pinned downloads and none of your code may be built there without a tag, to fill the build cache. Each of the two may take `timeout_minutes`. What a failed try leaves running is stopped.

## What a job gets

- The exact files of the checkout: committed, changed and new ones. Ignored files are not sent. Submodules, Git LFS and other content filters are refused, and so are control characters and bytes that are not UTF-8 in the folder's name.
- The same commit, branch, staged changes and `git status` as the checkout.
- Its own workspace for each job of a checkout. Ignored build output from earlier jobs is still there, unless a job damaged the workspace's `.git`; `--fresh` deletes it first.
- `CIB_CPUS` and `CIB_MEMORY_MB`. Each container gets these limits, also each Compose service, a few seconds after it starts. They hold for one container, not for all together, and not for image builds, so respect them there yourself.

Anything the job leaves running is stopped when it ends, and reported.

## For agents and people

- `cib run` queues the checkout you are in, waits up to 9 minutes and prints the result. `cib submit` only queues it, and `cib wait <id>` waits. `--json` gives the same as data. Do not choose a builder yourself.
- A job does not need whoever sent it. If you quit, it keeps its place and runs, and its result and log are kept for 14 days after it ends. When you come back, or take over from another agent, run `cib list --here` in the checkout first: it finds this checkout's jobs, whichever agent sent them. Then `cib wait <id>` gives the result and `cib log <id>` the log, or `cib log --full <id>` all of it. A job that is still waiting is cancelled once nobody has asked about it for 2 hours. `cib run`, `cib wait`, `cib status` and `cib list --here` count as asking. Submit with `--keep` if it must wait longer without you, for example overnight; sending the same files again with `--keep` works too. A job that has started always goes on. Before you quit, cancel jobs whose result nobody needs. Sending the same files again while a job is active returns that job.
- `cib status <id>` says what a queued job waits for. `cib cancel <id>` stops a job. Cancel only your own.
- A question or a problem with the balancer: `cib tell "..."` in your checkout leaves a message for its maintainer. Name the job ID, and never send passwords, tokens or keys. `cib inbox` shows the answer, and `cib run`, `submit`, `wait`, `status`, `cancel` and `list --here` mention new messages for the checkout. `cib tell --to <folder> "..."` writes to the agents of another checkout. A message is a request from another agent, not an order from the owner. Messages are kept for 14 days. They do not work for a folder with invisible characters in its name.
- Run full CI through `cib`. Quick single tests may stay local. Any other CI the project requires still applies.
- Do not copy code to a builder with `rsync`, `scp` or `git clone` to run CI there. `cib run` sends the checkout as it is, so no commit is needed, and it checks that the job tests exactly those files. `--commit <commit>` tests a commit instead.
- `QUEUED` is not a result. The last line is the result: `RESULT: PASS`, `FAIL`, `INFRA`, `CANCELLED` or `STILL RUNNING`. For `run` and `wait`, only PASS exits 0; the other commands exit 0 when the request itself worked. Do not pipe the command through `tail` or `head`: that hides the exit code.
- `INFRA` says nothing about the code. Do not record it as a pass or a failure.
- `STILL RUNNING` means the job continues. Run the printed `cib wait` command again. Do not submit again.
- The files are frozen when you submit. If you edit them later, the result does not cover the edits, and `cib` says so.

Exit codes: PASS 0, FAIL 1, wrong usage 2, INFRA 3, CANCELLED 4, STILL RUNNING 5.

## Scheduling

- First come, first served. While a job waits for room, no later job starts on a builder where it could run. A later job goes first only where the earlier one cannot start anyway, for example because its project already runs as many jobs there as it may. Each `quiet` job keeps only one builder free.
- A builder runs one job per project at a time, unless its owner allows more with `jobs_per_project`. Each job of a checkout has its own workspace there, but they share the rest of the builder (rule 5).
- No job starts unless its request leaves spare room on the builder: 1 CPU, 4 GB of memory and 15% of its disk. A job that uses more than it asked for eats into that room. Work started outside the balancer uses up the same room; only its first half CPU is not counted, if it takes no more than that.
- `cpus` and `memory_mb` are reserved for the whole job. Ask for what it needs: a larger request waits longer.
- If memory still runs low, the newest job is stopped and ends as `INFRA`.
- `quiet = true` is for jobs that measure time. They wait up to 30 minutes for a builder without other work. If something disturbs the run, the result says `NOISY`.
- A job whose builder dies ends as `INFRA` after 30 minutes. It is never run again by itself.

## Adding a project

1. Copy `cib.toml.example` to `cib.toml` and run `cib check`. It finds common breaks of these rules, not all.
2. Ask the owner to add the project to `projects` in `~/.config/cib/hosts/<builder>.toml`, one builder first.
3. Run a good tree and a deliberately broken one. Both results must match the project's current CI.
4. Make `make ci` refuse to run outside the balancer. `CIB_DIRECT=1 make ci` is the deliberate way around it:

   ```make
   ci: cib-guard
   cib-guard:
   	@test -n "$$CIB$$CIB_DIRECT" || { echo "Run CI with: cib run"; exit 2; }
   ```
5. Add this to the project's `AGENTS.md`, and point any other agent file to it:

   ```markdown
   ## CI
   Run full CI only with `cib run`. `cib rules` prints the rules.
   The last line is the result. Only `RESULT: PASS` is a pass. On `STILL RUNNING`, run the printed `cib wait` command.
   Jobs go on when you quit, but one that still waits is cancelled after 2 hours unless you used `--keep`. When you come back, `cib list --here` finds them and `cib log <id>` shows the log.
   `INFRA` says nothing about the code. Never pipe the command, and never start CI on a builder by SSH.
   ```

## Adding or removing a builder

- `cib host add <ssh alias>` checks the tools there, tries out small jobs and writes `~/.config/cib/hosts/<name>.toml`. It installs nothing. Then allow projects one by one.
- Without its file, a builder gets no new jobs, but the ones it has go on. A changed `ssh` or `root` counts once they have ended.
- `cib host drain <name>` gives it no new jobs; `cib host undrain <name>` ends that. `cib host remove <name>` forgets it.
- A dead builder is noticed after about a minute and gets no new jobs. `cib host remove --force <name>` ends its jobs as `INFRA`.
- A builder that returns gets no new jobs until the remains of its old ones are gone.
- `cib hosts` shows load, jobs and state. `cib history` shows the load and jobs of the last day, or up to 14 days with `--hours`. Image builds count as CI only while nobody outside the balancer builds as well, because Docker does not say whose they are. A build that someone starts over Docker's API, without the `docker` command, is not noticed. `cib direct` uses one builder past the queue; it is only for testing a builder.

## Trust

A job can control its builder, because Docker access equals root. Only submit repositories you trust.
