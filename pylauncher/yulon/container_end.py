"""Ending a container this app started under a name of its own, after a Stop (T240, T303).

On Docker Desktop a Stop that ends the docker CLI does not end the container it
was attached to: a clone's container went on cloning as an orphan (T240), and an
extraction tool's went on writing into the server's `data/` (T303). So both
name their containers and end them here by that name: `docker rm -f -v`, which
kills and removes in one command and takes the container's own anonymous
volumes with it (T846: `-v` never touches a named volume).

The clone (`git.py`) and the extraction tools (`docker.run_container()`) share
this rather than each spelling it, because the second look below is the part a
copy would lose.

**Created first, then started (T321).** Both make their container with
`create()` -- `docker create --rm --name <name>`, synchronous, which no Stop
ends -- and then attach to it with a streamed `docker start -a <name>`, whose
exit code is the container's. So by the time anything can be stopped, the name
exists: a Stop during the create is seen once the create returns, and one
during the start ends a container known to be there, where "gone" means gone.
Until T321 one `docker run` both created and started it, and a Stop that ended
that CLI mid-create left the daemon free to create the container a moment
after `rm -f -v` had found nothing; the second look below is kept now only for a
create that did not answer in time and was ended by its timeout.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from yulon import runner
from yulon.log import get_logger

logger = get_logger(__name__)


def on_docker_desktop() -> bool:
    """Is the player's Docker the one with a Containers list to remove a container in?

    Windows and macOS run Docker Desktop (or OrbStack on macOS). On Linux the engine is
    most often a distribution's own (docker.io, Docker CE) with no window at all: measured on
    yulon-ubuntu2 2026-10-07, where the sentences below sent the player to a Docker
    Desktop list that was not there. There the command is the way.
    """
    return sys.platform in ("win32", "darwin")


def remove_it() -> str:
    """How a log line says to remove a container this app could not; the command follows.

    Only the words: each caller spells `docker rm -f -v` itself, on the line after, so the
    rule that a command the player has to type stands on its own line is read where the
    line is made (T296).
    """
    from yulon import engine as engine_seam

    if sys.platform == "darwin" and engine_seam.is_orbstack():
        return "Remove it in OrbStack's Containers list, or run this:"
    if on_docker_desktop():
        return "Remove it in Docker Desktop's Containers list, or run this:"
    return "Remove it by running this:"


REMOVED = "removed"
GONE = "gone"

LATE_CREATE_SETTLE = 1.0
"""How long a stopped run waits before asking a second time for a container that was gone.

A create request the daemon received before the Stop killed its CLI finishes
in milliseconds; a second has room for a slow daemon and costs the player one
second on a Stop that has already been answered. Not a guarantee, and said as
a bounded guess rather than a proof.
"""

CREATE_TIMEOUT = 120.0
"""How long `docker create` may take before it is given up (T321): a deadlock breaker.

A create of an image Docker already holds answers in well under a second, and
both callers' images are there before they run (the extraction image is built
by the install, and preflight pulls the clone's). A create that has to pull
first takes as long as the pull, and a Stop waits for it -- the price of a
create no Stop interrupts. Two minutes: room for a pull neither caller expects
to need, and the longest a Stop can go unanswered on a daemon that has hung.
"""

END_CONTAINER_TIMEOUT = 60.0
"""How long `docker rm -f -v` of a stopped run's container may take before it is given up.

A deadlock breaker: the kill and the removal take a second or two on a healthy
daemon, and a daemon that does not answer must not hold a Stop's run open.
"""


def _launcher_env(launcher: Sequence[str]) -> dict[str, str] | None:
    """Target env for a local `docker` launcher; None for a `wsl` prefix or default target."""
    if not launcher or Path(launcher[0]).stem.lower() == "wsl":
        return None
    from yulon import platform

    return platform.docker_env()


def remove_once(launcher: Sequence[str], name: str) -> str:
    """One `docker rm -f -v name`: `REMOVED`, `GONE`, or the refusal in words (T240).

    `GONE` is "No such container", an exit 0 that named nothing (a CLI whose
    `-f` ignores a missing name), and Moby's "removal of container ... is already
    in progress", which is `--rm` getting there first: the container is going.

    `-v` (T846) takes only this container's OWN anonymous volumes, never a
    named one: the AzerothCore images declare VOLUME paths of their own, and
    `--rm`'s removal is what a crash never gave them.
    """
    target_env = _launcher_env(launcher)
    try:
        done = (
            runner.run(
                [*launcher, "rm", "-f", "-v", name],
                timeout=END_CONTAINER_TIMEOUT,
                env=target_env,
            )
            if target_env is not None
            else runner.run([*launcher, "rm", "-f", "-v", name], timeout=END_CONTAINER_TIMEOUT)
        )
    except OSError as exc:
        return str(exc)
    said = done.stderr.lower()
    if done.returncode == 0:
        return REMOVED if done.stdout.strip() else GONE
    if "no such container" in said or "already in progress" in said:
        return GONE
    return done.stderr.strip() or f"docker rm exited {done.returncode}"


def create(
    launcher: Sequence[str], argv: Sequence[str], name: str, *, what: str
) -> tuple[subprocess.CompletedProcess[str], str | None]:
    """`docker <argv>` -- a `create --rm --name <name> ...` -- run to its end (T321).

    Returns what the create answered, and, for a create that timed out, why its
    container could not be removed (None when it was, or never appeared).
    Synchronous on purpose: no Stop ends it (`runner.run()` is not a stream the
    panel's Stop reaches), so its answer is always heard, and a container it made
    is one the caller knows exists.

    A create that does not answer within `CREATE_TIMEOUT` is ended by
    `runner.run()`, and that is the one case left in which the daemon can still
    make the container afterwards: so it is ended the old way, with the second
    look (`end_container(created=False)`).

    Raises:
        OSError: the docker CLI could not be started.
    """
    target_env = _launcher_env(launcher)
    made = (
        runner.run([*launcher, *argv], timeout=CREATE_TIMEOUT, env=target_env)
        if target_env is not None
        else runner.run([*launcher, *argv], timeout=CREATE_TIMEOUT)
    )
    if not runner.timed_out(made):
        return made, None
    logger.warning(f"docker create of the {what} container {name} did not answer in time")
    return made, end_container(launcher, name, what=what)


def end_container(
    launcher: Sequence[str], name: str, *, what: str, created: bool = False
) -> str | None:
    """Kill the container `name` and remove it: `docker rm -f -v`. Never raises.

    `what` names the run in the log ("clone", "extraction tool"). Returns None
    once it is gone, or why it could not be removed; a refusal is logged and
    returned rather than raised, because the Stop it serves has already happened
    and the run must still end.

    `created` says the caller saw `create()` make it (T321). "Gone" is then the
    end of it: `--rm` removed a container whose program exited, or Moby is
    already removing it, and nothing is asked again.

    **Otherwise "gone" is asked twice (T240 cold review).** It is also the
    answer while the daemon is still creating a container whose CLI was killed
    mid-request: the name is not there yet, and a never-started container
    appears a moment later. So a "gone" is asked again once,
    `LATE_CREATE_SETTLE` later, and the log says what it saw. A container that
    appears later than that is not caught, and the log does not claim it was
    ruled out.
    """
    first = remove_once(launcher, name)
    if first is REMOVED:
        logger.info(f"the {what} container {name} was ended and removed")
        return None
    if first is not GONE:
        logger.warning(f"could not remove the {what} container {name}: {first}")
        return first
    if created:
        logger.info(f"the {what} container {name} was already gone")
        return None
    time.sleep(LATE_CREATE_SETTLE)
    second = remove_once(launcher, name)
    if second is REMOVED:
        logger.info(f"the {what} container {name} was created after the Stop and was removed")
        return None
    if second is not GONE:
        logger.warning(f"could not remove the {what} container {name}: {second}")
        return second
    # Not "gone": a container the daemon creates later than the second look
    # is not ruled out, and the line says only what was seen.
    logger.info(
        f"the {what} container {name} was not there when Yu'lon looked, after the Stop "
        f"and again {LATE_CREATE_SETTLE:g} s later"
    )
    return None
