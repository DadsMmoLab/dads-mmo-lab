"""Cloning and updating git sources (game-agnostic).

Promoted out of `yulon.apply`, which owned the only clone seam the project had.
The native install engine (roadmap 6.2/6.3) needs the same operation for much
bigger sources — AzerothCore itself, its module tree, the client-data repo — on
machines that may not have `git` at all, so the seam becomes a module with two
implementations:

- `RunnerGit` shells out to the host's `git`, and is what Linux uses today.
- `ContainerGit` runs git *inside a container*, so macOS and Windows do not
  need a host git before they can install anything. Docker is already a hard
  requirement on those platforms; a second one would not be.

Both are `Git`, so the engine never learns which it got.

Two traps are baked in here rather than left for each caller to remember:

- **`core.autocrlf`.** Git for Windows defaults it to `true`, which rewrites
  AzerothCore's entrypoint `.sh` files to CRLF on checkout. That does not fail
  the clone, or the configure, or the build — it fails at *runtime*, as
  `/bin/sh^M: bad interpreter`, after a three-hour compile. Every clone here
  pins `core.autocrlf=false` and `core.eol=lf`.
- **Depth.** A shallow clone is much faster, but AzerothCore's CMake derives
  its revision string from git metadata, so the core wants a full one. Depth is
  therefore a field on `CloneSpec` and not a constant: the caller that knows
  which source it is asks for what that source needs.
"""

from __future__ import annotations

import enum
import io
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import uuid
from collections import deque
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from yulon import container_end, platform, rmtree, runner
from yulon.after_stop import StopTookEffect
from yulon.log import get_logger
from yulon.ui import lines

logger = get_logger(__name__)

RunCmd = Callable[[list[str]], subprocess.CompletedProcess[str]]

# Applied to a running git process. `git -c k=v` is the *wrapper* form: it
# affects that invocation and writes nothing into the repository, so it must be
# repeated on every later command against the same clone.
_LINE_ENDING_ARGS = ["-c", "core.autocrlf=false", "-c", "core.eol=lf"]

# Written INTO the new repository, so later fetch/reset/checkout inherit it even
# when nobody remembers to pass the flags. `git clone --config` is the form that
# persists; `git -c` is not. Measured: after `git -c core.autocrlf=false clone`,
# the new .git/config contains no core.* keys at all, and the next
# `git reset --hard` re-checks-out the files it rewrites with CRLF on Windows —
# reintroducing the `/bin/sh^M: bad interpreter` failure this module exists to
# prevent, on the update path rather than the clone path.
_LINE_ENDING_CONFIG = [
    "--config",
    "core.autocrlf=false",
    "--config",
    "core.eol=lf",
]

# HTTP/1.1 for the transport, in both forms, for the same reason the line-ending
# settings are in both: the wrapper form covers this invocation, the persisted
# form covers every later fetch against the clone.
#
# Measured, not inherited: `git clone` of `azerothcore-wotlk` (224k objects) on
# real Windows died with `fetch-pack: invalid index-pack output` /
# `unexpected disconnect while reading sideband packet`, and the same clone over
# HTTP/1.1 succeeded (2026-08-22, `pyplan/checklist.md`). The Rust launcher hit
# the same wall from the other side — a 1.3 GB clone over HTTP/2 dying with
# `curl 92 CANCEL (err 8)`, presenting as `early EOF`, which killed a real
# install at 9% (`rust-prior-art.md` §4).
#
# It is applied to the containerized git too, even though the measurement was
# Git for Windows: the failure is in the HTTP/2 conversation and the container's
# curl speaks it as readily. One flag of insurance on a step that costs 2.4 GB
# to retry.
#
# **`http.postBuffer=524288000` is deliberately NOT here**, though it was in the
# measured fix. The two were changed together, so nothing separates which one
# worked, and a half-gigabyte buffer is a widely-copied setting with a real cost
# and no mechanism connecting it to this failure. If HTTP/1.1 alone proves
# insufficient at a gate, that is the moment to add it — with that evidence.
_HTTP_VERSION_ARGS = ["-c", "http.version=HTTP/1.1"]
_HTTP_VERSION_CONFIG = ["--config", "http.version=HTTP/1.1"]


# Docker flags for the two questions `_capture(writes=False)` asks. They exist
# because those questions are asked about a folder this app has NOT decided is
# its own — `remote_url()`'s whole purpose is to find out whose a checkout is —
# and because on an enforcing SELinux box that same container also runs
# `--security-opt label:disable`, which drops it from `container_t` to the
# invoking user's full authority. `label:disable`'s safety argument was written
# for `docker.bind_mount_ok()`'s probe: pinned digest, `:ro` mount, entrypoint
# `ls`. The git read satisfied only the first clause, because the mount string
# was `f"{dest}:/git"` with an EMPTY label — read-write, on a stranger's
# repository (adversarial review, 2026-08-31). These flags are the other two
# clauses, and then some.
#
# Measured against the pinned digest below, on this repo shape (2026-08-31);
# `remote get-url origin` and `status --porcelain -- docker-compose.yml` both
# answer correctly under every line of it, and a modified file still reports
# ` M`:
#
#     -v <repo>:/git      sh -c 'touch /git/PROOF'  -> WROTE (the file appeared)
#     -v <repo>:/git:ro   sh -c 'touch /git/PROOF'  -> touch: Read-only file system
#
# `--read-only` is the container's OWN root filesystem, not the mount, and it is
# here because it was measured rather than assumed: both questions answer with
# it. `--network none` costs nothing — neither question touches a network — and
# it is what makes "the repository chose the program" (see below) unable to
# reach anything. `--cap-drop ALL` and `no-new-privileges` are the two that
# `container_t` was providing for free until `label:disable` turned it off.
_READ_ONLY_CONTAINER_ARGS = [
    "--network",
    "none",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--read-only",
]

# The empty tree. Git resolves this object id in any repository, including one
# with no commits at all (measured: `git init` with nothing committed answers
# both questions with `--attr-source` pointed at it).
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

CLONE_MARKER = ".yulon-clone.json"
"""The bookkeeping file this app writes into every clone it makes.

Named here rather than only in `yulon.apply` (which re-exports it as
`CLAIM_FILE`, and is where every other use of it lives) because
`is_unmodified()` has to know it: `apply` imports `git`, so the constant cannot
travel the other way.
"""

_EXCLUDE_MARKER = f":(exclude,top){CLONE_MARKER}"
"""`git status` pathspec that hides the app's own marker; see `is_unmodified()`.

`top` anchors it at the repository root, so it hides the ONE file this app
writes and not a same-named file somewhere inside the module's own tree.
"""


GENERATED_INCLUDE = "include.sh"
"""The other file this engine writes into a clone, and the only one it can create EMPTY.

`Applier.install()` touches it for a C++ module whose upstream ships none,
because CMake's `CollectSourceFiles()` silently skips a module without one. See
`_without_the_generated_include()` for the one status line it is allowed to
account for, and for everything that line is not.
"""

_UNTRACKED_INCLUDE = f"?? {GENERATED_INCLUDE}"
"""The ONE `status --porcelain` line this app wrote itself.

`??` is git's code for "not tracked by this repository at all", which is the
whole of the distinction `_without_the_generated_include()` turns on: a file
the repository TRACKS produces ` M`, ` D`, `M ` or `A ` instead, and none of
those is this app's doing.
"""


def _without_the_generated_include(dest: Path, relative_path: str, porcelain: str) -> str:
    """`status --porcelain` output with the app's own untracked, empty `include.sh` dropped.

    T47, and it is a LINE filter rather than a pathspec exclusion on purpose.
    `install()` touches an `include.sh` into every C++ module whose upstream
    ships none, so `mod-ale`'s own clone answered `?? include.sh` for a checkout
    nobody had touched and both destructive paths refused it -- the same bug T66
    fixed for `CLONE_MARKER`, still live for the second file this engine writes.

    **`:(exclude,top)include.sh` would have hidden more than that, and hidden it
    silently** (review, round 1): a pathspec exclusion drops the path from the
    question entirely, so a repository that TRACKS a non-empty `include.sh`
    which the user then truncated to nothing produced ` M include.sh`, was
    answered "unmodified", and would have been `reset --hard` over without a
    word. Reading the line's own status code is what separates "this app
    touched a file into somebody's checkout" from "somebody changed a file the
    module ships": only `?? ` is ever the first, and it is the only code
    dropped here.

    Both conditions, and neither is enough alone. `?? ` says the repository does
    not track it; zero bytes says there is nothing in it anybody could lose.
    A file somebody has written in answers False whichever way it got there,
    which is the content check `apply._adoption_refusal()` asks for -- the
    strictest one there is, rather than a name allowlist.

    **Dropped when `include.sh` is the path being asked about**, for the reason
    `_status_pathspec()` drops the marker's exclusion in the same case: that is
    a different question, and a caller that asked it wants the file's own
    answer rather than this one.
    """
    if Path(relative_path).name == GENERATED_INCLUDE:
        return porcelain
    generated = dest / GENERATED_INCLUDE
    try:
        if not (generated.is_file() and generated.stat().st_size == 0):
            return porcelain
    except OSError as exc:  # unreadable is not empty: leave the line counted
        logger.debug(f"could not size {generated}: {exc}")
        return porcelain
    return "\n".join(line for line in porcelain.splitlines() if line != _UNTRACKED_INCLUDE)


def _status_pathspec(relative_path: str) -> list[str]:
    """`--` and the pathspec for a `git status` that ignores this app's marker.

    T66: every clone this app makes carries an untracked `CLONE_MARKER`, so
    `status --porcelain -- .` answered `?? .yulon-clone.json` for a checkout
    nobody had touched and `Applier._update_refusal()` told the user their
    clone had uncommitted changes in it. The Update button therefore did not
    work on any module the app had installed.

    Excluded rather than `--untracked-files=no`, which would also hide a file
    the USER left in the checkout -- a real signal, and one `reset --hard`
    destroys -- and rather than writing the name into `.git/info/exclude` at
    clone time, which would leave every clone made before that day still
    refused.

    **The exclusion is dropped when the marker is the path being asked about**,
    because that is a different question with a caller that depends on the
    answer: `Applier._require_own_clone()` reads a True for `CLONE_MARKER` as
    "the repository itself tracks a file at this name" and would otherwise
    treat this app's own claim as upstream content.

    The app's OTHER generated file is not handled here and must not be: an
    exclusion answers about a path rather than about a change, and
    `_without_the_generated_include()` carries what that cost.
    """
    if Path(relative_path).name == CLONE_MARKER:
        return ["--", relative_path]
    return ["--", relative_path, _EXCLUDE_MARKER]


def _shallow_roots(dest: Path) -> frozenset[str]:
    """The commits git grafted when it made this checkout shallow, from `.git/shallow`.

    Read from disk rather than asked of git: there is no plumbing command that
    lists the grafts, and both `Git` implementations already read `dest/.git`
    from the host (`is_dir()` guards every method here), so the containerized
    one needs no second answer.

    Empty for a full clone, and empty when the file is unreadable — a caller
    that gets nothing back falls through to the plain graph answer, which is
    the strict one.
    """
    path = dest / ".git" / "shallow"
    try:
        return frozenset(path.read_text(encoding="utf-8").split())
    except OSError:
        return frozenset()


def _only_grafts(ahead: str, dest: Path) -> bool:
    """Is every commit `rev-list FETCH_HEAD..HEAD` listed a shallow graft?

    T66's second layer. `no_local_commits()` counts `FETCH_HEAD..HEAD` and
    reads a non-zero count as "HEAD carries work of the user's own". In a
    depth-1 clone that is only true when the history is connected, and a
    fresh clone's `_pin()` -- `fetch --depth 1 <rev>` on a pin that was
    ALREADY behind the tip -- leaves the checkout holding the tip and the pin
    as two grafted roots with no edge between them. The pin then counts as one
    commit ahead, and the user is refused an update over a commit the remote
    handed them.

    Measured against git 2.43 before this was written: on that shape `git
    merge-base --is-ancestor HEAD FETCH_HEAD` answers no as well, so the
    obvious ancestry check does not fix it either -- the graft cuts the edge
    both questions walk. Deepening would fix it and costs an unbounded download
    inside a guard.

    What separates the two cases without the network is WHERE the commits came
    from: a graft is a commit git received from a remote with its parents
    truncated, so it is never work somebody committed here. A commit of the
    user's own is not in `.git/shallow`, which is why "HEAD, plus a commit of
    their own, on an old pin" still counts as local work and is still refused.
    """
    commits = ahead.split()
    if not commits:
        return True
    roots = _shallow_roots(dest)
    return bool(roots) and all(commit in roots for commit in commits)


# Git honours REPOSITORY configuration, and two of its keys name a program git
# then EXECUTES. The repository being asked is by construction one this app did
# not make, and after `label:disable` the container asking is unconfined — so
# "is this file unchanged?" could run repository-selected code with the user's
# authority. Measured inside the pinned image (2026-08-31), on a repo carrying
# `core.fsmonitor=/git/fsm.sh`, `.gitattributes` of `* filter=evil` and
# `filter.evil.clean=/git/clean.sh`, with a plain
# `git status --porcelain -- docker-compose.yml`:
#
#     no flags                      -> fsmonitor RAN, clean filter RAN
#     -c core.fsmonitor=false       -> fsmonitor did not run, clean filter RAN
#     + --attr-source=<empty tree>  -> neither ran
#
# `--attr-source` is the one that reaches the filters: a clean/smudge driver is
# selected by a `filter` ATTRIBUTE, so cutting off the selection is the only
# mechanism there is — git offers no "run no filters" switch, and the driver
# NAMES come from the repository's own config, so there is nothing to enumerate
# and override. It is safe to require here because this argv only ever runs
# inside the pinned digest below (git 2.49.1) and `--attr-source` needs 2.40;
# the host-git `RunnerGit` is deliberately not given it.
#
# `--attr-source` covers the WORKING TREE's `.gitattributes` and NOTHING ELSE.
# Review measured the other two attribute sources on git 2.51.2, with a
# `filter.evil.clean` that logs when it runs:
#
#     .git/info/attributes      + --attr-source  -> the filter RAN
#     core.attributesFile (repo config) + same   -> the filter RAN
#     ... and + -c core.attributesFile=/dev/null -> it did not
#
# so `core.attributesFile` is in the list below, and `$GIT_DIR/info/attributes`
# is NOT closable by any flag. Both files are repository content in exactly the
# sense `core.fsmonitor` is, so this list does not make a hostile repository
# safe — it removes the easy routes and leaves one open.
#
# `--no-optional-locks` stops `status` refreshing `.git/index`, which is both a
# write the `:ro` mount would refuse and the trigger for the `post-index-change`
# hook; `core.hooksPath=/dev/null` is the belt to that braces, since a directory
# of hooks is also repository content. `--ignore-submodules=all` does the same
# for a nested repository — a SECOND set of repository-chosen programs — but it
# is a `status` option rather than a top-level one, so it lives at
# `is_unmodified()`'s call site instead of in this list.
#
# What this does NOT cover, said plainly rather than left to be discovered: git
# has no switch that disables filter DRIVERS themselves, only the attributes
# that select them — and it cannot override `$GIT_DIR/info/attributes` at all,
# so a repository that puts its `filter` attribute THERE still selects a driver
# despite every flag in this list. A future caller that needs real attributes
# gets no protection either. Whatever does run is contained by
# `_READ_ONLY_CONTAINER_ARGS` above and by nothing else, which is why that list
# is not optional.
_UNTRUSTED_REPO_ARGS = [
    "--no-optional-locks",
    f"--attr-source={_EMPTY_TREE}",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
]


# Pinned by digest, not by tag. This image is handed a writable bind mount of
# the destination directory, so "whatever :latest resolves to today" is a
# third party with write access to a user's install. The tag is kept alongside
# for readability; the digest is what docker actually resolves.
# Resolved 2026-08-22 by pulling alpine/git:2.49.1 (git version 2.49.1) and
# reading back its RepoDigest; re-resolve the same way when bumping.
CONTAINER_GIT_IMAGE = (
    "alpine/git@sha256:c0280cf9572316299b08544065d3bf35db65043d5e3963982ec50647d2746e26"
)
"""Public because preflight's bind-mount probe has to run THIS reference.

A tag and a digest are two different image references to Docker. A probe that
asked for `alpine/git` pulled a second, unpinned image and bind-mounted the
user's chosen directory into whatever `:latest` resolved to that day, while the
clone stage that followed pulled the digest below (review, 2026-08-23).
Exporting the pinned value is what makes preflight's "the probe costs one pull
that was going to happen anyway" true rather than merely written.
"""

_CONTAINER_GIT_IMAGE = CONTAINER_GIT_IMAGE

MISSING_GIT_HELP = {
    "linux": (
        "Install git with your package manager and try again. On Debian or Ubuntu that is:\n"
        "sudo apt install git"
    ),
    "macos": (
        "Install Apple's Command Line Tools by running this in Terminal, then try again:\n"
        "xcode-select --install"
    ),
    "windows": "Install Git for Windows from https://git-scm.com/download/win and try again.",
}


class GitError(RuntimeError):
    """A git operation failed. The message carries git's own last words."""


class GitStopped(GitError, StopTookEffect):
    """A streamed git command was ended by a Stop, and did not fail on its own (T240).

    A `GitError`, so everything that stops on a failed clone stops on it too. Its
    own type because a failure is answered with another way to clone -- host git,
    when the containerized clone fails -- and a Stop must never be: the player
    asked for the clone to end, not to be tried again by other means.
    """


class GitContainerLeft(GitError):
    """A containerized git whose container could not be removed: it may still write (Codex).

    A failed containerized clone is answered with host git, and host git must not start
    in a folder a container may still be cloning into. So this is a `GitError` that
    `_falls_back()` refuses, and the log above it names the container and the command.
    """


_EXITED = re.compile(r" exited -?\d+: ")
"""Where a `GitError` that carries git's own words says so: `... exited <code>: <stderr>` (T793).

`_run_git()`, `_streamed_git()`, `RefreshGit._fetch_to_count()` and `ContainerGit._capture()`
write that sentence. The ones Yu'lon words itself (no Docker, a folder no distro can reach)
do not have it.
"""


_GIT_VERDICT_STARTS = ("fatal:", "error:")
"""How a line that gives git's own verdict starts (T793)."""


_DAEMON_VERDICT_STARTS = (
    "docker: Error response from daemon",
    "Error response from daemon",
)
"""How a line that gives the Docker daemon's refusal starts (T794).

A containerized git whose image could not be pulled writes
`Unable to find image '…' locally` above it, and that line says nothing.
"""


def _git_reason(exc: GitError) -> str | None:
    """The line git wrote that says why it refused, or None when it said nothing (T793).

    Only the stderr after `exited <code>: ` is git's. The command and the folder it ran in
    are not a reason, and a sentence Yu'lon wrote itself is not git's either, so neither
    gives one. Git's own verdict wins: the first line starting with `_GIT_VERDICT_STARTS`,
    above or below any daemon line. Else the first line starting with
    `_DAEMON_VERDICT_STARTS` (T794); a warning above either verdict is not the reason,
    and without one, the first line that is not blank.
    """
    text = str(exc)
    seam = _EXITED.search(text)
    if seam is None:
        return None
    said = [line.strip() for line in text[seam.end() :].splitlines() if line.strip()]
    if not said:
        return None
    for starts in (_GIT_VERDICT_STARTS, _DAEMON_VERDICT_STARTS):
        verdict = [line for line in said if line.startswith(starts)]
        if verdict:
            return verdict[0]
    return said[0]


@dataclass(frozen=True)
class CloneSpec:
    """One source to materialize at `dest`.

    Attributes:
        url: The repository to clone.
        dest: Where the working tree should end up.
        branch: Branch or tag to check out; None means the remote's default.
        sparse_path: Check out only this subdirectory (used for the guide/keg
            repos, where one directory out of a large tree is wanted).
        depth: Shallow-clone depth, or None for a full clone. Defaults to 1
            because most sources are content-only; AzerothCore's core repo must
            pass None, since its CMake reads the revision out of git metadata
            and a shallow clone gives it the wrong answer.
        rev: Full commit SHA to check out after the clone (and after every
            update), or None for the tip of `branch`. A pin for cores whose
            upstream moves under a gate — Tortoise is pinned the day 7.6 passes.
        sparse_exclude: Folders inside the repository the checkout leaves out,
            everything else checked out (T179: Centurion's never-compiled
            `playerbot reference/` and its `centurion/launcher/`). The clone is
            then blob-less (`--filter=blob:none --no-checkout`), so what is
            left out is neither downloaded nor written. Plain paths: the
            catalog refuses git pattern syntax in them. Not with
            `sparse_path`, which keeps one folder and drops the rest.
    """

    url: str
    dest: Path
    branch: str | None = None
    sparse_path: str | None = None
    depth: int | None = 1
    rev: str | None = None
    sparse_exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.sparse_exclude and self.sparse_path is not None:
            raise ValueError(
                "a clone keeps one folder (sparse_path) or leaves folders out (sparse_exclude), "
                "not both"
            )


def sparse_exclude_patterns(paths: Sequence[str]) -> list[str]:
    """The `--no-cone` sparse-checkout patterns that keep everything but `paths` (T179).

    `/*` keeps every top-level entry and all beneath it; each `!/<path>/` then
    drops one folder. Anchored with a leading `/` so `centurion/launcher` cannot
    also match a `launcher` folder somewhere else, and ended with `/` so it names
    the folder and not a file of that name. Non-cone because cone mode takes
    folders to KEEP and cannot express "all but"; `ContainerGit` passes
    `--no-cone` for `sparse_path` for the same reason of agreeing on one tree.
    """
    return ["/*", *(f"!/{path.strip('/')}/" for path in paths)]


def _excluding_clone_args(spec: CloneSpec, *, progress: bool) -> list[str]:
    """`git clone` for a `sparse_exclude` spec: blob-less and with no checkout (T179).

    `--filter=blob:none` fetches commits and trees only, so the files of a left-out
    folder are never downloaded; `--no-checkout` leaves the work tree empty until
    the sparse patterns are set, so they are never written either. The checkout
    that follows fetches exactly the blobs the patterns keep. A server that does
    not know the filter answers with a full clone and a warning, which costs
    bandwidth and changes nothing about the tree.
    """
    argv = [
        "clone",
        *(["--progress"] if progress else []),
        *_LINE_ENDING_CONFIG,
        *_HTTP_VERSION_CONFIG,
        *_depth_args(spec.depth),
        "--filter=blob:none",
        "--no-checkout",
    ]
    if spec.branch:
        argv += ["--branch", spec.branch]
    return argv


def _sparse_exclude_set_args(spec: CloneSpec) -> list[str]:
    """`sparse-checkout set --no-cone` with `sparse_exclude_patterns()`, as git arguments."""
    return ["sparse-checkout", "set", "--no-cone", *sparse_exclude_patterns(spec.sparse_exclude)]


class Git(Protocol):
    """Clone/update seam. Implementations raise `GitError` on failure."""

    def clone(self, spec: CloneSpec) -> None: ...

    def clone_lines(self, spec: CloneSpec, *, stage: str = "clone") -> Iterator[str]:
        """`clone()`, saying what it is doing while it does it (T35)."""
        ...


_PERCENT = re.compile(
    r"(Receiving objects|Resolving deltas|Compressing objects|Updating files):\s+(\d+)%"
)
"""The four phases git reports a percentage for, and the only ones it does.

Anything else it prints — `Cloning into '.'...`, `remote: Enumerating objects:
26865, done.`, a fatal — carries no number and is relayed as tool output.
Measured against the recording in `tests/fixtures/git-clone-progress.stderr`:
209 of its 216 fragments match this, and the 7 that do not are sentences.
"""


def clone_lines(
    clone: Callable[[CloneSpec], None], spec: CloneSpec, *, stage: str = "clone"
) -> Iterator[str]:
    """Stream `clone`'s progress if the seam behind it can produce any; run it if not.

    **The fallback is what let T35 land without touching a single test.** The
    install engine's clone seam is one callable of a `CloneSpec`
    (`native.Seams.clone`), and dozens of tests hand it a plain function or a
    recorder's `append`. Those cannot stream and must not have to: against such
    a seam this does exactly what the engine did before — clone, yield nothing —
    so every existing fake stays valid unedited, and the same widening that
    `git.py` has refused four times over for its read-only questions is refused
    again here (see the comment under `Git` about `remote_url()`).

    The seam is a BOUND METHOD in production, so the object that knows how to
    stream is the one it is bound to: `ContainerGit().clone.__self__`. Asked of
    the object rather than declared on the seam's type, because the seam's type
    is a callable and a `Callable` cannot carry a second capability.
    """
    owner = getattr(clone, "__self__", None)
    streamer = getattr(owner, "clone_lines", None)
    if streamer is None:
        clone(spec)
        return
    yield from streamer(spec, stage=stage)


def progress_line(fragment: str, stage: str) -> str:
    """One fragment of git's output as a line for the log panel.

    A `PROGRESS` line where git gave a percentage, so the header strip can move;
    a `TOOL` line otherwise, so the panel dims it and keeps it.
    """
    found = _PERCENT.search(fragment)
    if found is None:
        return lines.TOOL + fragment
    return lines.PROGRESS + f"{stage} {found.group(2)} {fragment}"


# `remote_url()` is still deliberately NOT on that Protocol: widening `Git`
# breaks every fake that implements it for a capability the fake's caller does
# not use. `apply.py` DID start asking the question — a clone into
# `modules/<id>` has to know whose repository is already sitting there — so the
# question got its own one-method Protocol below rather than a wider `Git`.


@runtime_checkable
class RemoteReader(Protocol):
    """ "What is this checkout a checkout of?" — the seam the ownership guards ask.

    Both concrete implementations here satisfy it, so a caller handed a real
    `Git` can narrow to it with `isinstance()` and get the SAME transport its
    clones use (host git, or the containerized one on a machine with no git).
    A fake that only clones does not satisfy it, which is the point: the caller
    then falls back to a default it names itself instead of crashing.
    """

    def remote_url(self, dest: Path) -> str | None: ...


@runtime_checkable
class TreeReader(Protocol):
    """ "Is this path exactly what HEAD committed?" — the second read-only question.

    Its own Protocol rather than a method on `RemoteReader`, for the reason that
    one is not on `Git`: a fake satisfies a Protocol by having the methods, so
    adding this to `RemoteReader` would silently stop every existing fake from
    narrowing and send the question to the host CLI instead. Both concrete
    implementations here have both methods, so a real `Git` narrows to both.
    """

    def is_unmodified(self, dest: Path, relative_path: str) -> bool | None: ...


@runtime_checkable
class HistoryReader(Protocol):
    """ "Does HEAD carry anything the update would not?" — the third read-only question.

    `TreeReader` answers about the working tree and the index. This one answers
    about COMMITS, and the two are genuinely different facts: a checkout in
    which somebody committed their own work is perfectly clean by `status`.
    Anything that reads "clean" as "there is nothing of the user's here" is
    reading a question with more states than the answer it is holding.

    A third one-method Protocol rather than a method on `TreeReader`, for the
    reason `TreeReader` is not a method on `RemoteReader`: a fake satisfies a
    Protocol by having the methods, so widening an existing one silently stops
    every existing fake from narrowing and sends the question to the host CLI
    instead. Both concrete implementations here have all three methods, so a
    real `Git` narrows to all three.
    """

    def no_local_commits(self, dest: Path, branch: str | None) -> bool | None: ...


class Behind(enum.Enum):
    """ "Behind, and this checkout cannot say by how many": the third answer (T147).

    A shallow checkout lies about the distance in both directions, and the
    number is read by a person on a chip and in a report. Measured on
    mod-playerbots, depth 1 at `b949b50b` and one `git fetch origin master`:
    `rev-list --count HEAD..FETCH_HEAD` said **2775** for a distance GitHub
    and a full clone both put at **50**. The fetch hands the history of every
    branch merged since, down to the root, while the commits under HEAD's
    graft never arrive to exclude it. The same checkout with the tip already
    fetched at depth 1 -- `_pin()`'s shape -- said **1**, because that tip is a
    graft too and the walk from it stops at once.

    A member of its own and not a number, so it cannot be added, compared or
    formatted as a count by anybody who has not first asked what it is; and not
    `None`, which is "could not ask" and carries no chip at all. The one thing
    it does say is true: the fetched commit is not one this checkout can show
    it already has.

    **Three more answers, for a release only (T150).** A module that follows
    its releases (T126) is counted against the newest release's commit, and
    its update resets the clone to that commit -- so a checkout NEWER than the
    release, or on another line, was offered an update that is a downgrade.
    Each of the three is "not behind" (`is_behind()` says no, so no chip), and
    each is its own sentence on the row, because each is a different thing to
    know; the members say which.
    """

    UNCOUNTED = "uncounted"
    AHEAD_OF_RELEASE = "ahead-of-release"
    """HEAD descends from the release: it already has it, and commits past it."""
    OFF_RELEASE = "off-release"
    """A FULL checkout on another line: HEAD and the release each lack commits the other has."""
    NOT_IN_RELEASE = "not-in-release"
    """A SHALLOW checkout the release does not contain, newer or on another line.

    The release's history arrived whole with its fetch and HEAD is not in it:
    that much is proved. Which of the two it is, the graft under HEAD hides --
    and neither is an update.
    """
    UNPLACED = "unplaced"
    """A SHALLOW checkout a graft keeps from being placed against its release at all.

    The ordinary shape of a release this app installed, and still offered as an
    update (`is_behind()` says yes, like `UNCOUNTED`): the tip cloned at install
    stays behind as a graft, and a newer release is walked down to it and no
    further. It is NOT `UNCOUNTED`, which is proved under the release, because
    a checkout newer than its release can look exactly like this -- so
    `Applier.update()` asks GitHub before it resets anything (T150).
    """


BehindCount = int | Behind | None
"""What `commits_behind()` answers: a count, `Behind.UNCOUNTED`, or `None` for "could not ask"."""


_OFFERED = frozenset({Behind.UNCOUNTED, Behind.UNPLACED})
"""The two `Behind` members that are an update to offer (T147, T150)."""


def is_behind(count: BehindCount) -> bool:
    """Is there anything to update to? `Behind.UNCOUNTED` is; `0` and `None` are not (T147).

    Spelled once because every reader of the figure has to make the same
    three-way decision, and `(behind or 0) > 0` -- what they each wrote before
    the uncounted answer existed -- is a type error on it rather than a silent
    "no". T150's three release answers are "no" by this same line: each says
    the checkout is not under its release, and an update there goes backwards.
    `Behind.UNPLACED` is "yes", and the update that follows proves it first.
    """
    return count in _OFFERED or (isinstance(count, int) and count > 0)


@runtime_checkable
class BehindReader(Protocol):
    """ "How many commits would an update bring in?" — the fourth read-only question.

    The same `git rev-list --count` as `HistoryReader`, with the range the other
    way round, and the two are not interchangeable. `no_local_commits()` counts
    `FETCH_HEAD..HEAD` and its answer is a GUARD's input, so it fails closed:
    "could not ask" refuses. This one counts `HEAD..FETCH_HEAD` and its answer
    is a NUMBER a user reads, so "could not ask" has to stay distinguishable
    from "nothing to bring in" — `None` and `0` are different sentences on
    screen, and collapsing them is the same defect this file has already
    recorded twice (`native.read_claim()`, `read_clone_claim()`). A third
    answer, `Behind.UNCOUNTED`, is "behind, by a number a shallow checkout
    cannot prove" (T147), and it is neither of those two either.

    A fourth one-method Protocol rather than a method on `HistoryReader`, for
    the reason `HistoryReader` is not a method on `TreeReader`: a fake satisfies
    a Protocol by having the methods, so widening an existing one silently stops
    every existing fake from narrowing and sends the question to the host CLI
    instead.
    """

    def commits_behind(
        self, dest: Path, branch: str | None, *, release: bool = False
    ) -> BehindCount: ...


@runtime_checkable
class HeadReader(Protocol):
    """ "Which commit is this checkout on?" -- the full id, read locally (T150).

    A one-method Protocol for `BehindReader`'s reason. `Applier.update()` hands
    it to GitHub's compare when the checkout's own graph cannot place HEAD
    against a release.
    """

    def head_sha(self, dest: Path) -> str | None: ...


@dataclass(frozen=True)
class ReflogEntry:
    """One line of HEAD's reflog: the commit HEAD was moved ONTO, and git's own words for how."""

    sha: str
    subject: str


REFLOG_ARGS = ["reflog", "show", "--format=%H%x09%gs", "-n", "20", "HEAD"]
"""HEAD's last twenty moves, newest first, one `<sha>` TAB `<subject>` line each (T557).

Twenty and not all: the walk that reads it (`apply.reflog_update()`) stops at
the first entry that is not an update, and an update is one or two entries.
"""


def parse_reflog(raw: str) -> tuple[ReflogEntry, ...]:
    """`REFLOG_ARGS`' output as entries, newest first. A line with no TAB is dropped."""
    entries = []
    for line in raw.splitlines():
        sha, tab, subject = line.partition("\t")
        if tab and sha:
            entries.append(ReflogEntry(sha=sha.strip(), subject=subject.strip()))
    return tuple(entries)


@runtime_checkable
class ReflogReader(Protocol):
    """ "How did HEAD get here?" -- the last moves of HEAD, read locally (T557).

    A one-method Protocol for `BehindReader`'s reason. `Applier.last_update()`
    reads it to find the commit a module's clone was on before an update that
    Yu'lon made no record of (one made before T557). `None` = could not ask.
    """

    def reflog(self, dest: Path) -> tuple[ReflogEntry, ...] | None: ...


@runtime_checkable
class RevRestorer(Protocol):
    """ "Put this checkout back on that commit, with no fetch" (T64's `restore_rev()`; T557).

    A one-method Protocol so `Applier.put_back()` reaches the same seam a
    module's Update went through: `ContainerGit` on a machine with no git.
    """

    def restore_rev(self, dest: Path, rev: str) -> None: ...


@dataclass(frozen=True)
class Counted:
    """`commits_behind()`'s answer with the two commits it is an answer ABOUT (T148).

    `head` and `fetched` are read in the same `git rev-parse` that starts the
    count, and the count's ranges name `fetched` by its id rather than as
    `FETCH_HEAD` -- so the figure, and the question the Modules tab hands
    GitHub when the figure is `Behind.UNCOUNTED`, are about exactly these two
    commits, whatever fetches into the checkout later. Both `None` when git
    could not be asked.
    """

    behind: BehindCount
    head: str | None = None
    fetched: str | None = None
    why: str | None = None
    """Git's first meaningful line when git refused the fetch or the count (T793), else None.

    A figure, an answer git gave that did not parse, and a folder that is not a checkout
    have none. See `_git_reason()`.
    """


@runtime_checkable
class CountedReader(Protocol):
    """ "How far behind, and between which two commits?" -- `commits_behind()`, whole (T148).

    A one-method Protocol for `BehindReader`'s reason: the fakes that answer
    only the figure keep narrowing to `BehindReader` and are never asked this.
    """

    def counted_behind(
        self, dest: Path, branch: str | None, *, release: bool = False
    ) -> Counted: ...


class VersionReader(Protocol):
    """ "What is this checkout AT?" — the fifth read-only question, and the cheapest.

    A fifth one-method Protocol for `BehindReader`'s reason: a fake satisfies a
    Protocol by having the methods, so folding this onto an existing one would
    silently stop every existing fake from narrowing.

    It is the only one of the five that touches no network at all. The other
    four fetch, which is why they live behind a button; this reads the
    checkout's own `.git` and is affordable per row -- once, and then cached by
    the caller (T44 item 1).
    """

    def head_version(self, dest: Path) -> str | None: ...


def parse_status(raw: str) -> tuple[str, ...]:
    """The paths in a `git status --porcelain` answer, in the order git printed them.

    `XY path` with a two-character status field and one space, except for a
    rename or a copy, which git spells `R  old -> new`; the NEW name is what a
    caller can compare against a path it knows, so that is what is kept.

    A shared helper rather than a comprehension inside the two `local_edits()`
    below, because the two implementations must answer identically: a caller
    reads a refusal off this list, and a parser that agreed only for the simple
    shapes would make the guard mean something different on a machine with no
    host git (the same argument `no_local_commits()` makes about its two bodies).
    """
    paths: list[str] = []
    for line in raw.splitlines():
        if len(line) < 4:
            continue
        said = line[3:].strip()
        if " -> " in said:
            said = said.split(" -> ", 1)[1]
        paths.append(said.strip('"'))
    return tuple(paths)


_STATUS_ARGS = [
    "-c",
    "core.fileMode=false",
    "status",
    "--porcelain",
    "--untracked-files=no",
    "--ignore-submodules=all",
]
"""What both `local_edits()` bodies ask, spelled once so they cannot drift.

`core.fileMode=false` is the file-mode half of T797. A Windows bind mount does
not carry Unix permissions, so a checkout made there can show every script as
`644 -> 755` with the content untouched; `status` lists each one as modified,
and a user with no edits of their own was refused "Return to the tested pin"
over a 9 MB SQL file whose only change was its mode. A mode flip is not work
`reset --hard` would lose in any way the user could mind, so it is not counted.
A content change in the same file is still reported.

`--untracked-files=no` is the load-bearing flag and it is not a tidy. The
question this feeds is "would `reset --hard` destroy anything of yours?", and
`reset --hard` does not touch an untracked file: it is still there afterwards,
byte for byte. Counting untracked files as edits would refuse every update on
every install this app has ever made -- a CMaNGOS core checkout has its
playerbots module cloned INSIDE it (`src/mangos-tbc/src/modules/Bots`), which
`status` reports as untracked -- for files that were never at risk.

`--ignore-submodules=all` is `is_unmodified()`'s, for its reason: without it
`status` descends into a nested repository, which is a second set of
repository-chosen programs.
"""

VERSION_FORMAT = "%h %cs"
"""`git log -1`'s format for the version line: the SHORT sha and the commit date.

`%h` and not `%H`, because the line is read on a row and a 40-character sha
would push everything beside it off the card; `%cs` and not `%cd`, because
`%cs` is the ISO short date (`2026-09-01`) in every locale and `%cd` is git's
long default in whatever the machine's is.
"""

VERSION_SEPARATOR = " · "


def _parse_count(raw: str) -> int | None:
    """`git rev-list --count`'s stdout as a number, or `None` if it is not one.

    Never a guess and never a zero. The figure this parses is shown to a user
    beside the words "commits behind", and 8.7a's definition of done is that it
    equals the same range run by hand — so a git that answered something
    unexpected has to come back as "could not ask", not as "up to date".
    """
    try:
        return int(raw.strip())
    except ValueError:
        logger.debug(f"git rev-list --count did not answer with a number: {raw!r}")
        return None


_DIFF_ARGS = ["diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color"]
"""What both diff questions ask, spelled once so the two `Git` bodies cannot drift (T179).

`--no-renames` because a rename is then a removal and an addition, which is what
the update route needs to hear -- a table file renamed is a table that moved --
and because rename detection reads blobs, which a blob-less checkout may not
hold. `--no-ext-diff`/`--no-textconv`: no program a repository names is run.
"""


def changed_files_args(old: str, new: str, paths: Sequence[str]) -> list[str]:
    """`git diff --name-status -z <old> <new> -- <paths>`: which files differ, and how (T179)."""
    return [*_DIFF_ARGS, "--name-status", "-z", old, new, "--", *paths]


def parse_changed_files(raw: str) -> tuple[tuple[str, str], ...] | None:
    """`(status letter, path)` pairs from a `--name-status -z` answer; None when malformed.

    `-z` prints `M\\0path\\0A\\0path\\0`, unquoted. With `--no-renames` there is no
    three-field record, so an odd count of fields is an answer this cannot read --
    and "could not read" is not "nothing changed", for `_parse_count()`'s reason.
    """
    fields = raw.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2:
        logger.debug(f"git diff --name-status gave an answer this cannot read: {raw!r}")
        return None
    pairs = tuple((fields[i][:1], fields[i + 1]) for i in range(0, len(fields), 2))
    if any(not status or not path for status, path in pairs):
        return None
    return pairs


def blob_id_args(rev: str, path: str) -> list[str]:
    """`git ls-tree <rev> -- <path>`: the blob one file is at one commit (T862)."""
    return ["ls-tree", rev, "--", path]


def parse_blob_id(raw: str) -> str:
    """The blob id of the first line of a `blob_id_args()` answer; `""` when none (T862).

    Empty, or a non-blob (a tree, a commit, a submodule): the commit has no such file.
    """
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "blob":
            return fields[2]
        return ""
    return ""


def tree_files_args(rev: str, paths: Sequence[str]) -> list[str]:
    """`git ls-tree -r -z --name-only <rev> -- <paths>`: the files one commit tracks (T630)."""
    return ["ls-tree", "-r", "-z", "--name-only", rev, "--", *paths]


def parse_tree_files(raw: str) -> tuple[str, ...]:
    """The paths of a `ls-tree -z --name-only` answer, unquoted, in git's order."""
    return tuple(path for path in raw.split("\0") if path)


ANCESTRY_COMMITS_ARGS = [
    "cat-file",
    "--batch-all-objects",
    "--batch-check=%(objecttype) %(objectname)",
]
"""Every object this checkout holds, as `<type> <id>`; the commits are the ones read next."""

ANCESTRY_READ_ARGS = ["cat-file", "--batch"]
"""Prints each commit id on stdin as a header and the raw object: no traversal, any git."""

ANCESTRY_LIMIT = 20000
"""How many commit objects one ancestry question reads at most."""


def commit_ids(listing: str, *, limit: int = ANCESTRY_LIMIT) -> list[str]:
    """The ids of the commits in a `--batch-check=%(objecttype) %(objectname)` listing."""
    ids: list[str] = []
    for line in listing.splitlines():
        kind, _, sha = line.partition(" ")
        if kind == "commit" and sha:
            ids.append(sha.strip())
            if len(ids) >= limit:
                break
    return ids


def parse_commit_parents(raw: bytes) -> dict[str, tuple[str, ...]] | None:
    """`{commit id: its parent ids}` from `git cat-file --batch` output, or None if it is cut.

    Each object is `<id> <type> <size>\\n`, exactly `size` bytes, `\\n`; an id git does not
    have is `<id> missing\\n`. The sizes are bytes, so this reads bytes (a commit message
    in UTF-8 would throw a text read off by its multibyte characters), and a message that
    looks like a header is skipped by its size and never read as one. The parent ids are
    the real ones written in the object: a graft (`.git/shallow`) is applied by git's
    traversal, not by reading the object.
    """
    found: dict[str, tuple[str, ...]] = {}
    at = 0
    while at < len(raw):
        end = raw.find(b"\n", at)
        if end < 0:
            return None
        header = raw[at:end].split()
        at = end + 1
        if len(header) == 2 and header[1] == b"missing":
            continue
        if len(header) != 3 or not header[2].isdigit():
            return None
        size = int(header[2])
        body = raw[at : at + size]
        if len(body) != size or raw[at + size : at + size + 1] != b"\n":
            return None
        at += size + 1
        if header[1] != b"commit":
            continue
        top = body.split(b"\n\n", 1)[0]
        found[header[0].decode("ascii", "replace")] = tuple(
            line[7:].decode("ascii", "replace")
            for line in top.split(b"\n")
            if line.startswith(b"parent ")
        )
    return found


def reaches(parents: Mapping[str, Sequence[str]], new: str, old: str) -> bool:
    """Is `old` `new`, or named as a parent on any path from `new` through `parents`?

    A parent that is not itself in `parents` (a graft's cut-off parent, an object this
    checkout never fetched) still counts when it IS `old`: its id is written in the commit
    that names it. Breadth first, each id once, so a malformed cycle ends.
    """
    seen = {new}
    queue = deque([new])
    while queue:
        sha = queue.popleft()
        if sha == old:
            return True
        for parent in parents.get(sha, ()):
            if parent not in seen:
                seen.add(parent)
                queue.append(parent)
    return False


def ancestry(
    dest: Path,
    old: str,
    new: str,
    merge_base: Callable[[str, str], int | None],
    history: Callable[[], Mapping[str, Sequence[str]] | None],
) -> bool | None:
    """Is `old` an ancestor of a commit? True / False / None (cannot tell). Read-only (T632).

    `merge-base --is-ancestor` is the answer unless the checkout is SHALLOW. Every source
    but AzerothCore's core is a depth-1 clone: the tip and the pin are grafts in
    `.git/shallow` and later fetches connect new commits back only to what is held, so the
    command answers 1 for a REAL forward move through a graft (never 0 for a false one),
    so on a shallow checkout the answer 1 is followed by the reverse question: `new`
    already in `old`'s history proves a move BACK. The parent ids written in
    the commit objects survive grafting, so `history()` reads the commit objects
    themselves (`cat-file`, which traverses nothing: `rev-list` with the grafts off stops
    at a graft on git 2.34) and `reaches()` looks for `old` among every id they name, held
    or not. Not found there is no proof of anything: None, and
    the caller asks GitHub. Never `fetch --unshallow` or `--deepen` (see `_pin()`).
    """
    said = merge_base(old, new)
    if said == 0:
        return True
    if said == 1:
        if not (dest / ".git" / "shallow").is_file():
            return False
        # A graft only removes parents, so the REVERSE answer 0 cannot lie: `new` is in
        # `old`'s history, and this is a move back.
        if old != new and merge_base(new, old) == 0:
            return False
    parents = history()
    if parents is not None and reaches(parents, new, old):
        return True
    return None


def tree_bytes_args(rev: str, path: str) -> list[str]:
    """`git archive --format=tar <rev> -- <path>`: a file or folder at a commit, as bytes (T632)."""
    return ["archive", "--format=tar", rev, "--", path]


def parse_tree_bytes(raw: bytes) -> dict[str, bytes] | None:
    """`{repository path: exact bytes}` of every regular file in a `git archive` tar, or None.

    Bytes and not text: Tortoise's AutoUpdater hashes each migration file's exact bytes,
    and a text read would turn CRLF into LF. A tar that does not read is "could not ask".
    """
    found: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for member in archive:
                if not member.isreg():
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    return None
                found[member.name] = handle.read()
    except (tarfile.TarError, OSError, EOFError):
        return None
    return found


def folder_is_absent(listing: str) -> bool:
    """`git ls-tree -z --name-only` printed nothing: the path is not in that commit."""
    return not listing.strip("\0")


_LOGGED_ARGV_CHARS = 1000
"""How much of a containerized git command line one log line shows (T630 re-review)."""


def _logged(argv: Sequence[str]) -> str:
    """`argv` joined for a log line, cut at `_LOGGED_ARGV_CHARS` with how much was left out."""
    said = " ".join(argv)
    if len(said) <= _LOGGED_ARGV_CHARS:
        return said
    return f"{said[:_LOGGED_ARGV_CHARS]} … ({len(said) - _LOGGED_ARGV_CHARS} more characters)"


def file_lines_args(rev: str, paths: Sequence[str]) -> list[str]:
    """`git grep -z -I --no-color -e ^ <rev> -- <folders>`: every line of the files, one run (T630).

    The FOLDERS of `paths` are the pathspecs, not the files: an install months behind
    moves past thousands of update files, and a command line naming each one passes
    Windows' 32,767-character limit (docker.exe and wsl.exe alike). `parse_file_lines()`
    keeps the files asked. `-e ^` matches every line, empty ones too, and is a
    non-empty argument, which an empty pattern handed through wsl.exe might not stay.
    `-z` puts a NUL after each `<rev>:<path>`, so an answer splits cleanly whatever a
    line holds. `-I` leaves binary files out; `--no-color`, and no pager.
    """
    folders = sorted({posixpath.dirname(path) or "." for path in paths})
    return ["grep", "-z", "-I", "--no-color", "-e", "^", rev, "--", *folders]


def parse_file_lines(
    raw: str, rev: str, paths: Sequence[str] | None = None
) -> dict[str, tuple[str, ...]]:
    """`{path: lines}` from a `file_lines_args()` answer, only `paths` when given.

    A file with no lines is absent. The answer covers the whole folders asked, so the
    files that were not named are dropped here.
    """
    wanted = set(paths) if paths is not None else None
    found: dict[str, list[str]] = {}
    lead = f"{rev}:"
    for record in raw.split("\n"):
        name, sep, line = record.partition("\0")
        if not sep:
            continue
        path = name.removeprefix(lead)
        if wanted is not None and path not in wanted:
            continue
        found.setdefault(path, []).append(line)
    return {path: tuple(lines) for path, lines in found.items()}


def changed_lines_args(old: str, new: str, path: str) -> list[str]:
    """`git diff -U0 <old> <new> -- <path>`: one file's added and removed lines (T179)."""
    return [*_DIFF_ARGS, "-U0", old, new, "--", path]


def parse_changed_lines(raw: str) -> tuple[str, ...]:
    """The `+`/`-` lines inside the hunks of a `-U0` diff, sign kept, in order.

    Only lines AFTER a hunk header count: before the first `@@`, the `--- a/` and
    `+++ b/` headers begin with the same characters as a removed SQL comment
    (`--- a comment`) and an added line, and a parser going by the first
    character alone would read a header as a change. A binary change has no hunk
    and answers empty, which a caller must not read as "only harmless lines".
    """
    lines: list[str] = []
    inside = False
    for line in raw.splitlines():
        if line.startswith("diff --git "):
            inside = False
        elif line.startswith("@@"):
            inside = True
        elif inside and line[:1] in ("+", "-"):
            lines.append(line)
    return tuple(lines)


_SHALLOW_HEAD_AND_FETCHED = ["rev-parse", "--is-shallow-repository", "HEAD", "FETCH_HEAD"]
"""One question, three answers: is this checkout shallow, HEAD, and what the fetch brought.

Shallow and HEAD since T147. The fetched commit since T148, in the SAME
command, so the count below can name it by its id: a fetch into the checkout
after this line -- another ref, another program -- moves `FETCH_HEAD` and no
longer changes what the answer is about (Codex, T148 round 3). A fetch that
failed removes `FETCH_HEAD`, and this then fails as a whole (measured,
2026-09-28).
"""

_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _behind_count(fetched: str) -> list[str]:
    """The figure for a FULL checkout, where the range is the truth as it stands."""
    return ["rev-list", "--count", f"HEAD..{fetched}"]


def _release_sides(fetched: str) -> list[str]:
    """What HEAD has that the release does not, and the other way round: for a release (T150).

    On a shallow checkout a zero on either side is still proof: a graft only ever
    CUTS an edge, so what the walk from one end reaches is really below it. It is a
    count that is not zero that a graft can make up.
    """
    return ["rev-list", "--left-right", "--count", f"HEAD...{fetched}"]


def _behind_walk(fetched: str) -> list[str]:
    """The same range for a SHALLOW checkout, listed so the count can be proved first (T147).

    Each counted commit on a line with its parents -- none shown for a root or a
    graft -- and, prefixed `-`, every commit the walk stopped at.
    """
    return ["rev-list", "--parents", "--boundary", f"HEAD..{fetched}"]


def _behind_after_fetch(ask: Callable[[list[str]], str], *, release: bool = False) -> Counted:
    """`counted_behind()` once its fetch has landed: `ask` runs one read-only git argv.

    The two commits come first, in one question (`_SHALLOW_HEAD_AND_FETCHED`),
    and every range after it names the fetched one by its id (T148).

    One body for both implementations, because a caller narrowing to
    `BehindReader` never learns which it got and the figure is read by a person
    (the argument `parse_status()` makes for `local_edits()`). `ask` raises
    `GitError` for a git that refused, which is "could not ask".

    **A full checkout is counted as it always was.** Every commit is here with
    its real parents, so `HEAD..FETCH_HEAD` is the distance.

    **A shallow one is counted only when the count can be proved (T147).** Its
    grafts cut edges, and a cut edge lies in both directions: a commit whose
    history was cut from the FETCHED side hides everything under it (the "1"),
    and one cut from HEAD's side leaves HEAD's own past to be counted as new
    (the "2775"). Two things together rule both out, and both are read off the
    walk itself:

    1. **No counted commit is parentless.** A graft or a root inside the range
       is where history the count needs has been cut off, or where HEAD's
       unfetched past has been handed in by a merged branch and walked to the
       root. Every undercount goes through one, and so does the measured 2775.
    2. **The walk stopped at HEAD and nowhere else.** If a counted commit were
       really one of HEAD's ancestors, walking down from it inside the range
       would end at a commit whose parents are all outside it; by (1) it has
       parents, by (2) the only one outside is HEAD -- and HEAD cannot be an
       ancestor of its own ancestor. A branch forked under the graft and merged
       later breaks exactly this rule while keeping the first (the fixtures in
       `tests/test_git.py` hold one of each).

    What passes is every range laid straight on top of HEAD -- the ordinary
    shape of a module that squash-merges -- and a checkout already up to date,
    which is 0 on any shape. What does not is `Behind.UNCOUNTED`, never a
    guess. Nothing is fetched to decide it: deepening would change the shape of
    a clone this app promised to leave the shape it was made (`_update()`).

    **`release` asks first whether HEAD is under the fetched commit at all
    (T150).** A branch's tip is where an update goes and HEAD past it is
    commits of somebody's own, which the update's own guard
    (`no_local_commits()`) refuses; so a branch row is counted exactly as
    above. A release is a fixed commit, the update resets to it and that guard
    asks against the BRANCH -- so a HEAD past the release, which the guard
    lets through, would be reset back to it. `_release_sides()` answers it: no
    commit of HEAD's missing from the release is "under it", and counted as
    above; none of the release's missing from HEAD is `AHEAD_OF_RELEASE`;
    both, on a full checkout, is `OFF_RELEASE`. On a shallow one "both" can be
    a graft's doing, and `_release_lacks_head()` decides it.
    """
    said = ask(_SHALLOW_HEAD_AND_FETCHED).split()
    if (
        len(said) != 3
        or said[0] not in ("true", "false")
        or not all(_COMMIT_ID.fullmatch(sha) for sha in said[1:])
    ):
        logger.debug(f"git rev-parse did not say shallow, HEAD and the fetched commit: {said}")
        return Counted(None)
    shallow, head, fetched = said[0] == "true", said[1], said[2]
    return Counted(_behind(ask, shallow, head, fetched, release=release), head, fetched)


def _behind(
    ask: Callable[[list[str]], str], shallow: bool, head: str, fetched: str, *, release: bool
) -> BehindCount:
    """`_behind_after_fetch()`'s figure, from `HEAD` to `fetched`, by the rules above."""
    mine = 0
    if release:
        sides = [_parse_count(side) for side in ask(_release_sides(fetched)).split()]
        counts = [side for side in sides if side is not None]
        if len(sides) != 2 or len(counts) != 2:
            logger.debug(f"git rev-list --left-right did not answer with two counts: {sides}")
            return None
        mine, theirs = counts
        if mine and not theirs:
            return Behind.AHEAD_OF_RELEASE
        if mine and not shallow:
            return Behind.OFF_RELEASE
        if not mine and not shallow:
            return theirs
    if not shallow:
        return _parse_count(ask(_behind_count(fetched)))
    counted = 0
    parentless: list[str] = []
    stopped_elsewhere = False
    for line in ask(_behind_walk(fetched)).splitlines():
        ids = line.split()
        if not ids:
            continue
        if ids[0].startswith("-"):
            if ids[0][1:] != head:
                logger.debug(f"the walk from FETCH_HEAD stopped at {ids[0][1:]}, not at HEAD")
                stopped_elsewhere = True
            continue
        if len(ids) == 1:
            logger.debug(f"{ids[0]} has no parent in this shallow checkout; not counting")
            parentless.append(ids[0])
            continue
        counted += 1
    if mine:
        return _release_lacks_head(ask, parentless)
    if parentless or stopped_elsewhere:
        return Behind.UNCOUNTED
    return counted


def _release_lacks_head(ask: Callable[[list[str]], str], parentless: list[str]) -> BehindCount:
    """A SHALLOW checkout whose HEAD the walk from the release did not reach (T150).

    That walk is `HEAD..FETCH_HEAD`: everything under the release that is not
    under HEAD as far as this checkout can see. HEAD was not in it -- and a
    graft is the one thing that could have hidden it there, so the answer turns
    on the commits the walk found with no parent:

    - **None of them is a graft** -- each is a real root, or there were none --
      so the release's whole history is here and HEAD is not in it. The
      release does not contain HEAD: `NOT_IN_RELEASE`. Whether HEAD is newer
      or on another line, the graft under HEAD hides, and neither is an update.
      Measured: a depth-1 clone of a tip asked about an older release on the
      same line gets that release's history down to the root.
    - **One of them is a graft** -- the commit git says has no parent has a
      `parent` line in its own object -- so history under the release is cut
      and HEAD could be below the cut. That is `_pin()`'s own shape, the
      ordinary T126 update: the tip cloned at install stays behind as a graft,
      and a newer release built on it is walked down to it and no further.
      That is `UNPLACED`, still offered, because taking the chip off it would
      take it off every release update this app installed. A checkout NEWER
      than its release with such a graft in the way gets the same answer -- the
      proof cannot reach it without deepening, which this does not do
      (`_behind_after_fetch()`) -- so `Applier.update()` asks GitHub which way
      the release lies before it resets anything, and refuses the step back.

    `git cat-file commit` and not `.git/shallow`, because it is the object's own
    word, read through `ask` like every other question here, and a checkout
    whose `shallow` file could not be read would otherwise count every graft as
    a root and take the chip off the ordinary update.
    """
    for commit in parentless:
        body = ask(["cat-file", "commit", commit])
        header = body.split("\n\n", 1)[0]
        if any(line.startswith("parent ") for line in header.splitlines()):
            logger.debug(f"{commit} is a graft; the release's history under it is not here")
            return Behind.UNPLACED
    return Behind.NOT_IN_RELEASE


def _fetch_ref(branch: str | None) -> str:
    """What both update paths name on the `git fetch` command line.

    The manifest's branch, or the literal `HEAD` when it names none — which is
    every module in the `wow-wotlk` catalog. One spelling, in one place, so the
    question `no_local_commits()` asks cannot drift from the update it is
    predicting.
    """
    return branch or "HEAD"


def same_repo(existing: str, wanted: str) -> bool:
    """Do two clone URLs name the same repository?

    Compared loosely on purpose: `https://github.com/x/y.git`,
    `https://github.com/x/y` and `git@github.com:x/y.git` are one repository,
    and refusing an install because git wrote the URL back with a `.git` on it
    would be a refusal about punctuation.

    Lives here rather than in either engine because both of them refuse on the
    answer: `catalog/native.py` for a server source, `apply.py` for a module
    clone (roadmap 2.3).
    """
    return _repo_key(existing) == _repo_key(wanted)


def _repo_key(url: str) -> str:
    text = url.strip().rstrip("/")
    if text.endswith(".git"):
        text = text[: -len(".git")]
    for prefix in ("https://", "http://", "ssh://", "git@"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    return text.replace(":", "/").lower()


def _depth_args(depth: int | None) -> list[str]:
    return [] if depth is None else ["--depth", str(depth)]


def git_available(run: RunCmd | None = None) -> bool:
    """True if the host has a `git` that can actually run, without prompting.

    The probe is deliberately not "is git on PATH". On a Mac with no Command
    Line Tools, `/usr/bin/git` exists as a stub whose only behaviour is to pop a
    modal GUI installer and block until someone clicks it — from a launcher that
    is a hang, not an error. `xcode-select -p` answers the same question by
    exiting non-zero, and never opens a window.
    """
    do = run if run is not None else runner.run
    if shutil.which("git") is None:
        return False
    if sys.platform == "darwin":
        try:
            if do(["xcode-select", "-p"]).returncode != 0:
                logger.info("git_available(): git is the Command Line Tools stub, not a real git")
                return False
        except OSError:
            return False
    try:
        return do(["git", "--version"]).returncode == 0
    except OSError:
        return False


def _no_prompt_env() -> dict[str, str]:
    """The environment git runs in: never interactive, whatever the host thinks.

    A repository that answers 401 — renamed, deleted, or made private — makes
    git ask for a username. On Windows that request goes to Git Credential
    Manager, which opens a *graphical* dialog; from a launcher with no console
    that is an invisible modal and an install that hangs forever with no output.
    `GIT_TERMINAL_PROMPT=0` and an empty `GIT_ASKPASS`/`SSH_ASKPASS` turn it into
    an immediate, readable failure instead.
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    env["SSH_ASKPASS"] = ""
    env["GCM_INTERACTIVE"] = "never"
    # git translates its `fatal:` / `error:` prefixes on a non-English system, and
    # the refusal reasons are read by those prefixes: pin the C locale so they are English.
    env["LC_ALL"] = "C"
    env["LANGUAGE"] = "C"
    return env


def _run_git(argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    proc = runner.run(argv, cwd=cwd, env=_no_prompt_env())
    if proc.returncode != 0:
        raise GitError(f"{' '.join(argv)} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc


def _streamed_git(
    argv: list[str],
    *,
    stage: str,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Generator[str, None, None]:
    """One long git command, yielding its output as log-panel lines; `GitError` if it fails.

    `_run_git()`'s contract for a command worth watching, INCLUDING its
    environment. `_no_prompt_env()` is not optional here and the argument that
    it was is wrong: this function's whole purpose is the command that takes
    minutes, and a credential helper that opens a prompt against a pipe makes
    that command take forever. A headless harness has no Stop button and no
    terminal to type into, so the wait has no end — which is the exact failure
    `_run_git()` has passed this environment to prevent since the beginning
    (review, 2026-09-12).

    The last fragments are kept for the refusal, because the sentence that says
    why a clone failed is the last thing git wrote.
    """
    tail: deque[str] = deque(maxlen=_KEEP_FRAGMENTS)
    stream_env = env if env is not None else _no_prompt_env()
    try:
        with closing(runner.stream_progress(argv, cwd=cwd, env=stream_env)) as fragments:
            for fragment in fragments:
                tail.append(fragment)
                yield progress_line(fragment, stage)
    except runner.StreamEnded as exc:
        raise GitStopped(f"{' '.join(argv)} was stopped.") from exc
    except subprocess.CalledProcessError as exc:
        raise GitError(f"{' '.join(argv)} exited {exc.returncode}: {' / '.join(tail)}") from exc
    except OSError as exc:
        raise GitError(f"{argv[0]} could not be started: {exc}") from exc


def _falls_back(exc: GitError) -> bool:
    """May a failed containerized git be answered with host git? Never after a Stop (T240),
    and never over a container that could not be removed (`GitContainerLeft`)."""
    return not isinstance(exc, (GitStopped, GitContainerLeft))


def container_left_line(name: str, dest: Path, reason: str, *, stopped: bool = True) -> str:
    """The log line for a clone whose container could not be removed (T240).

    `stopped` False for a clone that failed on its own (a create that timed out, a
    start Docker refused): nobody pressed Stop, so the line does not say so (cold review).
    """
    after = " after Stop" if stopped else ""
    return (
        f"The clone's container {name} could not be removed{after} ({reason}), so it may "
        f"still be writing into {dest}. {container_end.remove_it()}\ndocker rm -f -v {name}"
    )


_KEEP_FRAGMENTS = 5
"""How many of git's last fragments go into a `GitError`.

`_run_git()` puts the whole of `stderr` in its message because it has it in one
string. Here the progress is the output, and a refusal quoting two hundred
`Receiving objects` readings would bury the one line that explains it.
"""


class RunnerGit:
    """`Git` over the host's `git` CLI, through `yulon.runner`."""

    def remote_url(self, dest: Path) -> str | None:
        """What `origin` points at in the checkout at `dest`, or None if it cannot be read.

        The disk evidence behind the install engine's clone stages: a state
        file claiming the clone is done is a hint, and this is the thing that
        can contradict it. `None` means "not a checkout, or git would not say"
        — never "no remote", because the caller's next move on a `None` is to
        clone, and doing that over somebody else's checkout is what the check
        exists to prevent.
        """
        try:
            proc = _run_git(["git", "remote", "get-url", "origin"], cwd=dest)
        except GitError as exc:
            logger.debug(f"could not read origin in {dest}: {exc}")
            return None
        return proc.stdout.strip() or None

    def is_unmodified(self, dest: Path, relative_path: str) -> bool | None:
        """Is `relative_path` exactly what this checkout's HEAD committed? None = cannot ask.

        Two of this app's own files do not count as a change to the tree: the
        `CLONE_MARKER` it writes into every clone (`_status_pathspec()`), and an
        untracked, empty `include.sh` it touched into a C++ module that ships
        none (`_without_the_generated_include()`). Each carries why, and why
        only in the one case it names.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(
                ["git", "status", "--porcelain", *_status_pathspec(relative_path)], cwd=dest
            )
        except GitError as exc:
            logger.debug(f"could not ask git about {relative_path} in {dest}: {exc}")
            return None
        return not _without_the_generated_include(dest, relative_path, proc.stdout).strip()

    def no_local_commits(self, dest: Path, branch: str | None) -> bool | None:
        """Is every commit on HEAD already on what the update would reset to? None = cannot ask.

        The question `is_unmodified()` cannot answer. `git status --porcelain`
        compares the working tree and the index against HEAD, so a checkout in
        which the user COMMITTED their work is clean by that test and stays
        clean no matter how much of their work is in it. `reset --hard
        FETCH_HEAD` then moves HEAD, and those commits are only reachable
        through the reflog.

        `rev-list <target>..HEAD` is most of the answer: it lists the commits
        reachable from HEAD and not from the target, so an empty list means
        moving HEAD onto it discards no history. The rest is `_only_grafts()`,
        which is what makes the list right in a SHALLOW checkout — see it for
        the measurement and for why the obvious `merge-base --is-ancestor`
        does not answer this either.

        **The target is `FETCH_HEAD`, after this method does the fetch itself,
        and NOT a remote-tracking ref.** The obvious-looking
        `refs/remotes/origin/<branch>` — what this asked until 2026-09-01 —
        holds only for a branch the update NAMES. Measured against real git,
        `file://` remote, depth 1:

            $ git fetch origin HEAD          # what every branchless update runs
            * branch  HEAD -> FETCH_HEAD
            $ git rev-parse FETCH_HEAD                    -> 02fbb2a
            $ git rev-parse refs/remotes/origin/HEAD      -> e7a89c7   (stale)
            $ git rev-parse refs/remotes/origin/main      -> e7a89c7   (stale)

        A refspec given on the command line replaces the remote's configured
        one, so `fetch origin HEAD` opportunistically updates NOTHING:
        `refs/remotes/origin/HEAD` is written once at clone time and never
        again by this code, and the default branch's own tracking ref is just
        as stale. So after ONE legitimate app-driven update, the old question
        answered "1 commit ahead" for a checkout the user had never touched,
        and the guard refused adoption for every module in the catalog — all 21
        `wow-wotlk` manifests omit `source.branch`, which is precisely the
        population this fact exists to let through. Resolving the remote's real
        default branch (`ls-remote --symref origin HEAD`) does not fix that: the
        measurement above shows `origin/main` stale too, so it would still need
        this fetch, and would then be a second network call answering a question
        `FETCH_HEAD` has already answered.

        `FETCH_HEAD` is also the *literal* thing `_update()` resets to, so the
        comparison stops predicting the update and simply reads it.

        **The cost is a network round trip inside an adoption check**, and it is
        paid knowingly. `_adoption_refusal()` asks this fact last, only once the
        claim file and the clean tree have both said yes, and the update is
        about to fetch the same refs a moment later. Nothing is written outside
        `.git` and no working tree is touched. When the network is down the
        fetch fails, this returns `None`, and `_adoption_refusal()` refuses —
        the same direction as every other `None` here, and an install that could
        not have fetched anyway. The refusal says which of the two it is: an
        offline user is told the remote could not be reached, and never that
        they have commits of their own, because this answer establishes nothing
        about that.

        Depth is deliberately not passed, for `_update()`'s reason: `git fetch
        --depth=1` truncates a full clone in place. Verified on a depth-1 clone
        that the shallow boundary survives this fetch and the count is still
        right.

        `None` when git could not be asked at all — no `.git`, a fetch that
        failed, or a `rev-list` that would not answer. "We could not check" is
        not "there is nothing to lose", and every caller fails closed on `None`.
        """
        if not (dest / ".git").is_dir():
            return None
        ref = _fetch_ref(branch)
        try:
            # The same argv `_update()` fetches with, minus nothing: the flags
            # are repeated because `git -c` did not persist into a repository
            # cloned by an older build of this launcher.
            _run_git(
                ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, "fetch", "origin", ref],
                cwd=dest,
            )
        except GitError as exc:
            logger.debug(f"could not fetch origin {ref} in {dest} to compare HEAD against: {exc}")
            return None
        try:
            proc = _run_git(["git", "rev-list", "FETCH_HEAD..HEAD"], cwd=dest)
        except GitError as exc:
            logger.debug(f"could not ask git what {dest} has that the update would not: {exc}")
            return None
        return _only_grafts(proc.stdout, dest)

    def head_version(self, dest: Path) -> str | None:
        """What this checkout is at, as `7c02b1d · 2026-09-01`. `None` = cannot say.

        One LOCAL `git log -1`. It fetches nothing, writes nothing, and asks no
        remote anything -- which is the whole reason it can be afforded per
        installed row where `commits_behind()` cannot (T44 item 1).

        It never guesses and it never raises. A folder with no `.git`, a git
        that refuses, a `git` that is not on PATH at all, and any output that
        is not a sha and a date all answer `None`, and a row with `None` simply
        shows nothing where the version goes. Two reasons, and both matter: a
        sha is the one string on that row somebody may paste into an issue, so
        an invented one is worse than a blank; and this is called from a
        reload, where an exception would take the whole tab down over a
        decoration.

        `OSError` is caught HERE and not at the caller because "there is no git
        on this machine" is one of this question's ordinary answers, not an
        error in somebody else's code: `_run_git()` raises `GitError` for a git
        that ran and refused, and `runner.run()` raises `OSError` for one that
        could not be started.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", "log", "-1", f"--format={VERSION_FORMAT}"], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read what {dest} is at: {exc}")
            return None
        parts = proc.stdout.strip().split()
        if len(parts) != 2:
            logger.debug(
                f"git log -1 in {dest} did not answer with a sha and a date: {proc.stdout!r}"
            )
            return None
        return VERSION_SEPARATOR.join(parts)

    def head_sha(self, dest: Path) -> str | None:
        """The full commit id this checkout is on, or `None` if it cannot be read.

        FULL and not `%h`: this is the string T64's update route remembers so it
        can put a checkout BACK, and an abbreviation is a prefix whose
        uniqueness is a property of the object store at the moment it was
        printed. The store grows during the very fetch this route runs, so an
        abbreviation taken before it can become ambiguous after it. `head_version()`
        is the short one and is the one a user reads; this one is the one a
        `checkout` is given.

        Local, like `head_version()`: no remote is asked anything.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", "rev-parse", "HEAD"], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read what {dest} is on: {exc}")
            return None
        said = proc.stdout.strip()
        return said or None

    def reflog(self, dest: Path) -> tuple[ReflogEntry, ...] | None:
        """HEAD's last moves in this checkout, newest first, or `None` if git will not say (T557).

        Local: the reflog is a file in `.git/logs`, and no remote is asked.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", *REFLOG_ARGS], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read how {dest} got where it is: {exc}")
            return None
        return parse_reflog(proc.stdout)

    def local_edits(self, dest: Path, ignoring: Sequence[str] = ()) -> tuple[str, ...] | None:
        """Tracked files in `dest` that differ from HEAD, minus `ignoring`. None = cannot ask.

        `is_unmodified()` asked about ONE path and answered yes or no. This asks
        about the whole checkout and answers with the NAMES, and both halves of
        that are needed by the one caller: a refusal that cannot list the files
        it is refusing over sends a user to look for something with no idea what
        (`native.StagedInstaller.update_to_latest()`).

        **`ignoring` is why this exists at all.** This app PATCHES two of the
        four shipped source trees itself: `patch-sources` writes
        `catalog/installers/*.patch` into the CMaNGOS checkouts on every install,
        so `git status` in `src/mangos-classic` is dirty on every healthy Vanilla
        install there has ever been. A guard that read that as "the user has
        changes here" would refuse the update on exactly the installs the feature
        is for, and the fix is not to loosen the guard but to tell it which
        paths are the app's own -- those paths are then resolved again, against
        the NEW code, by the patch dry-run the route runs before it builds.

        Paths are POSIX-spelled, as git prints them, and compared to `ignoring`
        by exact string. `None` is "could not ask", which every caller fails
        closed on: not being able to see somebody's work is not evidence that
        there is none.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", *_STATUS_ARGS], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not ask git what is changed in {dest}: {exc}")
            return None
        skip = set(ignoring)
        return tuple(path for path in parse_status(proc.stdout) if path not in skip)

    def commits_since(self, dest: Path, rev: str) -> int | None:
        """How many commits HEAD carries that `rev` does not. None = cannot ask.

        The figure in the version line -- "N commits past the tested pin" --
        and a LOCAL count, unlike `commits_behind()`: both ends are commits this
        checkout already has, so nothing is fetched and nothing is asked of a
        remote. It is affordable on a tab reload for that reason.

        **A SHALLOW clone is refused outright, and that is what makes the number
        trustworthy at all.** Ten of the eleven sources this app ships are
        `depth: 1` (`Source.depth` defaults to 1, and only AzerothCore's core
        overrides it), and a checkout whose HEAD is a graft -- `_pin()`'s
        depth-1 fetch makes one, and `ContainerGit.clone()` made one on every
        update until T149 -- has HEAD's parents cut. The old pin's object is
        still in the store, because the checkout was sitting on it a moment
        ago, so `rev-list --count <pin>..HEAD` walks HEAD, finds no parent, and
        answers **1** whatever the real distance is. A HEAD whose history IS
        connected is no safer: a branch merged from under the graft is handed
        in down to the root and counted, and `_behind_after_fetch()` (T147)
        records why a count across a graft lies in both directions.
        A version line reading "1 commit past the tested pin" after a year of
        upstream history is a figure with nothing behind it (cold review,
        2026-09-16), and it is exactly the class this file has already recorded
        twice: `None` and a number are different sentences.

        `None` and `0` stay different for the same reason.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            shallow = _run_git(["git", "rev-parse", "--is-shallow-repository"], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not ask whether {dest} is a shallow clone: {exc}")
            return None
        if shallow.stdout.strip() != "false":
            logger.debug(f"{dest} is a shallow clone; the distance from {rev} cannot be counted")
            return None
        try:
            proc = _run_git(["git", "rev-list", "--count", f"{rev}..HEAD"], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not count what {dest} carries past {rev}: {exc}")
            return None
        return _parse_count(proc.stdout)

    def changed_files(
        self, dest: Path, old: str, new: str, paths: Sequence[str]
    ) -> tuple[tuple[str, str], ...] | None:
        """Which files under `paths` differ between two commits, and how. None = cannot ask.

        Read-only and local: both commits are in this checkout's store -- T179's
        update route asks right after a move, about the commit it moved from and
        the one it landed on. Trees only, so a blob-less checkout answers too.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", *changed_files_args(old, new, paths)], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read what changed in {dest} from {old} to {new}: {exc}")
            return None
        return parse_changed_files(proc.stdout)

    def file_lines(
        self, dest: Path, rev: str, paths: Sequence[str]
    ) -> dict[str, tuple[str, ...]] | None:
        """Each of `paths`' lines at commit `rev`, in one run. None = cannot ask (T630).

        `git grep` exits 1 when nothing matched -- only files with no lines at all --
        which is an answer (no lines), not a failure.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = runner.run(["git", *file_lines_args(rev, paths)], cwd=dest, env=_no_prompt_env())
        except OSError as exc:
            logger.debug(f"could not read the files {rev} has in {dest}: {exc}")
            return None
        if proc.returncode not in (0, 1):
            logger.debug(f"could not read the files {rev} has in {dest}: {proc.stderr.strip()}")
            return None
        return parse_file_lines(proc.stdout, rev, paths)

    def is_ancestor(self, dest: Path, old: str, new: str) -> bool | None:
        """Is `old` in `new`'s history, so a move from it to `new` goes FORWARD? (T632)

        True / False are answers; None is "git could not tell", which a caller must not
        read as either. Read-only: nothing is fetched and the checkout is never deepened.
        `ancestry()` carries the reasoning (a shallow checkout's grafts).
        """
        if not (dest / ".git").is_dir():
            return None

        def merge_base(first: str, second: str) -> int | None:
            try:
                return runner.run(
                    ["git", "merge-base", "--is-ancestor", first, second],
                    cwd=dest,
                    env=_no_prompt_env(),
                ).returncode
            except OSError:
                return None

        def history() -> dict[str, tuple[str, ...]] | None:
            try:
                listing = runner.run(
                    ["git", *ANCESTRY_COMMITS_ARGS], cwd=dest, env=_no_prompt_env()
                )
                if listing.returncode != 0:
                    return None
                ids = commit_ids(listing.stdout)
                with tempfile.TemporaryFile() as stdin:
                    stdin.write("".join(f"{sha}\n" for sha in ids).encode("ascii"))
                    stdin.seek(0)
                    proc = runner.run_bytes(
                        ["git", *ANCESTRY_READ_ARGS], cwd=dest, env=_no_prompt_env(), stdin=stdin
                    )
            except OSError:
                return None
            return parse_commit_parents(proc.stdout) if proc.returncode == 0 else None

        return ancestry(dest, old, new, merge_base, history)

    def tree_files(self, dest: Path, rev: str, paths: Sequence[str]) -> tuple[str, ...] | None:
        """The files commit `rev` tracks under `paths`, from its tree. None = cannot ask (T630).

        The commit's own list, not the disk's: an untracked file, or one a sparse
        checkout leaves out, is not something the commit ships.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", *tree_files_args(rev, paths)], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not list the files {rev} tracks in {dest}: {exc}")
            return None
        return parse_tree_files(proc.stdout)

    def blob_id(self, dest: Path, rev: str, path: str) -> str | None:
        """The blob `path` is at `rev`: the file's bytes, named without reading them (T862).

        From the commit's own tree, never from disk. `""` is a commit with no such
        file; None is git that could not say (`tree_files`' rules).
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", *blob_id_args(rev, path)], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read the blob of {path} at {rev} in {dest}: {exc}")
            return None
        return parse_blob_id(proc.stdout)

    def tree_bytes(self, dest: Path, rev: str, path: str) -> dict[str, bytes] | None:
        """`{repository path: bytes}` of the files under `path` (a file or folder) at `rev` (T632).

        From the commit's own tree, never from the working tree: an untracked or edited
        copy on disk is not what that commit ships. A path the commit does not have is
        a real answer, `{}`; git that cannot say is None.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = runner.run_bytes(
                ["git", *tree_bytes_args(rev, path)], cwd=dest, env=_no_prompt_env()
            )
            if proc.returncode == 0:
                return parse_tree_bytes(proc.stdout)
            tree = _run_git(["git", "ls-tree", "-z", "--name-only", rev, "--", path], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read {path} at {rev} in {dest}: {exc}")
            return None
        return {} if folder_is_absent(tree.stdout) else None

    def changed_lines(self, dest: Path, old: str, new: str, path: str) -> tuple[str, ...] | None:
        """One file's added (`+`) and removed (`-`) lines between two commits. None = cannot ask."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = _run_git(["git", *changed_lines_args(old, new, path)], cwd=dest)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read how {path} changed in {dest}: {exc}")
            return None
        return parse_changed_lines(proc.stdout)

    def restore_rev(self, dest: Path, rev: str) -> None:
        """Put this checkout back on `rev`, detached, discarding what is in the way.

        **No fetch, and that is the whole difference from `_pin()`.** This is the
        undo half of T64's update route: `rev` is a commit the checkout was
        sitting on a moment ago, so the object is in the store already, and
        asking the remote for it again would make the restore depend on a
        network that has just been shown to be the reason we are restoring.
        `_pin()` fetches because ITS `rev` may be one this clone has never had.

        **`--force`, and it is the difference between a restore that works and
        one that fails on the family it matters most for.** Without it `git
        checkout --detach` refuses whenever a tracked file differs in the
        working tree AND between the two commits ("Your local changes would be
        overwritten"), and on AzerothCore there is always such a file: the
        server directory IS the checkout, that repository tracks its own
        `docker-compose.yml`, and this app overwrites it. So the plain form
        would refuse exactly the restore whose failure leaves a folder and a
        running image disagreeing.

        What `--force` can discard is bounded by WHERE this is called from, and
        only there: `native._refuse_unless_updatable()` has already refused
        unless the only modified tracked files are ones this app wrote
        (`app_written_paths()`), and the caller writes those again immediately
        afterwards. It is not a general-purpose checkout, and a caller must make
        its own check first. There are three. T64's route has the one above.
        `Applier.put_back()` (T557) refuses unless the clone is clean apart from
        this app's own files (`_reset_cost(history=False)`) and its HEAD is still
        the update's `to`, re-read from the record or from a reflog that shows no
        hand commit (`last_update()`). (`_pin_args()`'s update
        checkout is `--force` too, since T166, and is no second caller of this:
        it replaces a `reset --hard` that discarded the same things.)
        `native.folders_put_back_refusal()` (T766, "Put the folders back") is the third: it
        refuses a folder with changes of the player's own, or one git cannot be asked about,
        and asks every folder before any of them is checked out.

        It does not swallow a failure. A restore that did not happen leaves the
        source tree ahead of the image that was built from it, and the caller's
        sentence has to be able to say so.
        """
        _run_git(["git", *_LINE_ENDING_ARGS, "checkout", "--detach", "--force", rev], cwd=dest)

    def commits_behind(
        self, dest: Path, branch: str | None, *, release: bool = False
    ) -> BehindCount:
        """How many commits an update would bring into `dest`. None = cannot ask.

        `no_local_commits()`'s fetch and `no_local_commits()`'s target, with the
        rev-list range reversed — see `BehindReader` for why that reversal is
        the whole difference, and `no_local_commits()` for why the target is
        `FETCH_HEAD` after this method's own fetch rather than
        `refs/remotes/origin/<branch>`, which a branchless `fetch origin HEAD`
        never refreshes.

        The prior art counted `HEAD..origin/{branch}`
        (`crates/dml-wow/src/maint.rs:443`, read 2026-09-08) and that was right
        THERE: it fetched with `git fetch --quiet origin` and no refspec, which
        does update the remote-tracking refs. This app's fetch names a ref, so
        the same spelling would read a ref nothing had written since clone time
        — the measured 2026-09-01 defect in `no_local_commits()`. Same figure,
        different tree, and it had to be asked rather than inherited.

        **On a shallow checkout the range is proved before it is counted**
        (T147), and `Behind.UNCOUNTED` is the answer when it cannot be: every
        module clone is depth 1, and there the plain range said 2775 for a
        real 50. `_behind_after_fetch()` holds the rule, for both bodies. The
        fetch still carries no depth, for `no_local_commits()`'s reason, and
        nothing is deepened to make a count provable.

        **`release` says `branch` is a release's commit, not a branch (T150)**,
        and adds the three answers that are not behind it -- ahead of it, off
        its line, or not contained in it -- because an update to a release
        resets to it and would otherwise be offered as a downgrade.
        `_behind_after_fetch()` carries why a branch is not asked the same.

        Read-only in the sense that matters: nothing outside `.git` is touched
        and no working tree is changed. It does cost a network round trip, so it
        belongs behind a control the user pressed and not on a timer.
        """
        return self.counted_behind(dest, branch, release=release).behind

    def counted_behind(self, dest: Path, branch: str | None, *, release: bool = False) -> Counted:
        """`commits_behind()` with the two commits it counted between (T148, `Counted`)."""
        if not (dest / ".git").is_dir():
            return Counted(None)
        ref = _fetch_ref(branch)
        try:
            self._fetch_to_count(dest, ref)
        except GitError as exc:
            logger.info(f"could not fetch origin {ref} in {dest} to count what it is behind: {exc}")
            return Counted(None, why=_git_reason(exc))
        try:
            return _behind_after_fetch(
                lambda argv: _run_git(["git", *argv], cwd=dest).stdout, release=release
            )
        except GitError as exc:
            logger.info(f"could not ask git how far behind {dest} is: {exc}")
            return Counted(None, why=_git_reason(exc))

    def _fetch_to_count(self, dest: Path, ref: str) -> None:
        """The fetch `counted_behind()` counts against; `GitError` if it fails.

        Unbounded here, as it has always been: the person pressed Check for updates and is
        looking at it. `RefreshGit` is the same fetch with a leash, for the one caller that
        runs without anybody waiting.
        """
        _run_git(
            ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, "fetch", "origin", ref],
            cwd=dest,
        )

    def clone(self, spec: CloneSpec, *, clear_only: bool = False) -> None:
        """Clone or update `spec`. With `clear_only`, stop once the destination is ready.

        **The flag has one caller and one reason, and the reason is bookkeeping
        rather than design.** `shutil.rmtree` at a clone destination is a WRITE:
        `pyplan/write-ledger.md` lists it, and the walk that keeps that list
        honest (`tests/write_sites.py`) keys a write by the function it sits in.
        A copy of it in `clone_lines()` would therefore be a SECOND destructive
        code path at the same destination — exactly the thing the ledger exists
        to make visible — so the streamed path asks this one to clear the
        destination and then runs the clone itself.

        It stops in two places, because "ready" means two different things: a
        checkout that is already there needs nothing done to it at all, and one
        that is not needs the leftover gone and the parent made.
        """
        if (spec.dest / ".git").is_dir():
            if clear_only:
                return
            self._update(spec)
            self._pin(spec, in_place=True)
            return
        if spec.dest.exists():
            # T49: read-only git objects stop a bare rmtree on Windows, and a
            # half-deleted destination is then cloned into.
            rmtree.remove_tree(spec.dest)  # a non-git leftover; wow-manage.sh does the same
        spec.dest.parent.mkdir(parents=True, exist_ok=True)
        if clear_only:
            return
        if spec.sparse_exclude:
            _run_git(
                [
                    "git",
                    *_LINE_ENDING_ARGS,
                    *_HTTP_VERSION_ARGS,
                    *_excluding_clone_args(spec, progress=False),
                    spec.url,
                    str(spec.dest),
                ]
            )
            self._fill_excluding(spec)
            return
        if spec.sparse_path is None:
            argv = [
                "git",
                *_LINE_ENDING_ARGS,
                *_HTTP_VERSION_ARGS,
                "clone",
                *_LINE_ENDING_CONFIG,
                *_HTTP_VERSION_CONFIG,
                *_depth_args(spec.depth),
            ]
            if spec.branch:
                argv += ["--branch", spec.branch]
            _run_git([*argv, spec.url, str(spec.dest)])
        else:
            self._sparse_clone(spec)
        self._pin(spec, in_place=False)

    def clone_lines(self, spec: CloneSpec, *, stage: str = "clone") -> Iterator[str]:
        """`clone()`, yielding git's own progress as it arrives (T35).

        The same three decisions `clone()` makes — update an existing checkout,
        remove a leftover that is not one, pin afterwards — with the ONE command
        that takes minutes run through `runner.stream_progress()` instead of
        `runner.run()`. What the user gets out of it is the clone stage saying
        `Receiving objects: 42%` while it happens: `git.py`'s own measurement of
        the T30 install is that this stage printed one sentence and then nothing
        for the length of a large repository.

        `--progress` is not optional. Git suppresses progress output when stderr
        is not a terminal, and a pipe never is — without the flag there is
        nothing to stream, only `Cloning into '.'...`.

        **The sparse path is not streamed and does not need to be.** It builds
        its repository out of eight short git calls (`_sparse_clone()`), and the
        repositories it serves — the guide and keg trees — are seconds rather
        than minutes.

        The pin and the leftover removal stay on `_run_git()`: a `fetch` by hash
        at depth 1 and a `checkout --detach` are single-object operations with
        no percentage to report.
        """
        if (spec.dest / ".git").is_dir():
            yield from self._update_lines(spec, stage)
            yield from self._pin_lines(spec, stage)
            return
        if spec.sparse_path is not None:
            self.clone(spec)
            return
        self.clone(spec, clear_only=True)
        if spec.sparse_exclude:
            # Streamed in both of its long halves: the clone (commits and trees)
            # and the checkout, which is where the kept files' blobs arrive.
            yield from _streamed_git(
                [
                    "git",
                    *_LINE_ENDING_ARGS,
                    *_HTTP_VERSION_ARGS,
                    *_excluding_clone_args(spec, progress=True),
                    spec.url,
                    str(spec.dest),
                ],
                stage=stage,
            )
            yield from self._fill_excluding_lines(spec, stage)
            return
        argv = [
            "git",
            *_LINE_ENDING_ARGS,
            *_HTTP_VERSION_ARGS,
            "clone",
            "--progress",
            *_LINE_ENDING_CONFIG,
            *_HTTP_VERSION_CONFIG,
            *_depth_args(spec.depth),
        ]
        if spec.branch:
            argv += ["--branch", spec.branch]
        yield from _streamed_git([*argv, spec.url, str(spec.dest)], stage=stage)
        self._pin(spec, in_place=False)

    def _update_lines(self, spec: CloneSpec, stage: str) -> Iterator[str]:
        """`_update()`'s fetch, streamed; the reset that follows has nothing to report.

        Depth is deliberately not passed here, for the reason `_update()` gives
        in full: `git fetch --depth=1` truncates a full clone in place. No reset
        when the spec pins, for `_update()`'s T166 reason.
        """
        ref = _fetch_ref(spec.branch)
        yield from _streamed_git(
            ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, "fetch", "--progress", "origin", ref],
            cwd=spec.dest,
            stage=stage,
        )
        if _resets_to_the_tip(spec):
            _run_git(["git", *_LINE_ENDING_ARGS, "reset", "--hard", "FETCH_HEAD"], cwd=spec.dest)

    def _fill_excluding(self, spec: CloneSpec) -> None:
        """Set the `sparse_exclude` patterns, then check the tree out: the tip, or the pin.

        After a `--no-checkout` clone the work tree is empty and HEAD names the
        branch; a plain `git checkout` writes the branch's tree through the
        patterns. A pinned spec skips it and lets `_pin()` check out the pin
        instead, so the blobs of a tip that is not the pin are never fetched.
        """
        _run_git(["git", *_LINE_ENDING_ARGS, *_sparse_exclude_set_args(spec)], cwd=spec.dest)
        if spec.rev is None:
            _run_git(["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, "checkout"], cwd=spec.dest)
            return
        self._pin(spec, in_place=False)

    def _fill_excluding_lines(self, spec: CloneSpec, stage: str) -> Iterator[str]:
        """`_fill_excluding()`, its fetch and checkout streamed: the checkout fetches the blobs."""
        _run_git(["git", *_LINE_ENDING_ARGS, *_sparse_exclude_set_args(spec)], cwd=spec.dest)
        if spec.rev is None:
            yield from _streamed_git(
                ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, "checkout", "--progress"],
                cwd=spec.dest,
                stage=stage,
            )
            return
        fetch, checkout = _pin_args(spec, in_place=False)
        yield from _streamed_git(
            ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, *_with_progress(fetch)],
            cwd=spec.dest,
            stage=stage,
        )
        yield from _streamed_git(
            ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, *_checkout_with_progress(checkout)],
            cwd=spec.dest,
            stage=stage,
        )

    def _sparse_clone(self, spec: CloneSpec) -> None:
        assert spec.sparse_path is not None
        dest = spec.dest
        dest.mkdir(parents=True, exist_ok=True)
        _run_git(["git", "init", "-q"], cwd=dest)
        _run_git(["git", "remote", "add", "origin", spec.url], cwd=dest)
        _run_git(["git", "config", "core.sparseCheckout", "true"], cwd=dest)
        _run_git(["git", "config", "core.autocrlf", "false"], cwd=dest)
        _run_git(["git", "config", "core.eol", "lf"], cwd=dest)
        # The transport policy, persisted here for the same reason the two
        # above are: this path builds its repository by hand, so it inherits
        # nothing from `clone --config`. It was missed when the HTTP/1.1 flag
        # landed — this function persisted the line-ending policy and not the
        # transport one, so a sparse clone kept exactly the HTTP/2 failure the
        # flag exists to prevent (adversarial review, 2026-08-24).
        _run_git(["git", "config", "http.version", "HTTP/1.1"], cwd=dest)
        (dest / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (dest / ".git" / "info" / "sparse-checkout").write_text(
            spec.sparse_path.rstrip("/") + "/\n", encoding="utf-8", newline="\n"
        )
        pull = [
            "git",
            *_HTTP_VERSION_ARGS,
            "pull",
            *_pull_depth_args(spec.depth),
            "origin",
            spec.branch or "HEAD",
        ]
        _run_git(pull, cwd=dest)

    def _update(self, spec: CloneSpec) -> None:
        """Fetch and reset an existing clone, without changing its depth.

        Depth is deliberately NOT passed here. `git fetch --depth=1` against a
        full clone *truncates* it in place — measured: a repository with five
        commits becomes shallow with one — and a shallow clone fetched without
        `--unshallow` stays shallow forever. Either way the depth the caller
        asked for on the spec would be silently overridden by whatever the last
        update happened to do, and for AzerothCore that means CMake reading the
        wrong revision into a three-hour build. Leaving depth alone keeps each
        clone the shape it was created with.

        The line-ending flags are repeated because `git -c` did not persist into
        this repository if it was cloned by an older build of this launcher.

        **A spec that pins is fetched and NOT reset** (T166). The pin is where
        it ends up, and `_pin()` moves it there in one checkout; a reset onto
        the branch tip first was a stop on the way, and when the checkout after
        it failed the clone was left on the tip -- past the release a
        release-following module is on, where T150's guard refuses every later
        Update as "ahead of the newest release". The fetch stays: it is the
        same fetch `ContainerGit.clone()` asks "can the container run git at
        all?" with, and after the update guard's own fetch it costs nothing.
        """
        ref = _fetch_ref(spec.branch)
        _run_git(
            ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, "fetch", "origin", ref],
            cwd=spec.dest,
        )
        if _resets_to_the_tip(spec):
            _run_git(["git", *_LINE_ENDING_ARGS, "reset", "--hard", "FETCH_HEAD"], cwd=spec.dest)

    def _pin(self, spec: CloneSpec, *, in_place: bool) -> None:
        """Move the checkout to `spec.rev` when the source pins one; a no-op otherwise.

        Fetched BY HASH first, because a shallow clone holds only the tip: `git
        checkout <sha>` on a `--depth 1` clone answers "reference is not a tree"
        for every commit but one. `--detach` because a pin is not a branch:
        there is nothing to pull, and an attached HEAD would let the next `reset
        --hard FETCH_HEAD` drag the checkout back to the tip — which is why
        `clone()` re-applies the pin after every update as well as after the
        first clone.

        `in_place` is an UPDATE of a checkout that was already there, and
        `_pin_args()` carries what changes with it and why (T149, T166). It has
        no default so that no call site can forget which of the two it is.
        """
        if spec.rev is None:
            return
        fetch, checkout = _pin_args(spec, in_place=in_place)
        if not (in_place and self._has_commit(spec.dest, spec.rev)):
            _run_git(["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, *fetch], cwd=spec.dest)
        _run_git(["git", *_LINE_ENDING_ARGS, *checkout], cwd=spec.dest)

    def _pin_lines(self, spec: CloneSpec, stage: str) -> Iterator[str]:
        """`_pin(in_place=True)` for `clone_lines()`, its fetch streamed like the branch's.

        The one fetch here that can be long is a pin the checkout does not have
        -- one older than the commit the clone was made at brings its history
        down to the root (`_pin_args()`) -- and run silently after a streamed
        branch fetch it looked like a hang. So it streams, and says so as it
        goes (T149).
        """
        if spec.rev is None:
            return
        fetch, checkout = _pin_args(spec, in_place=True)
        if not self._has_commit(spec.dest, spec.rev):
            yield from _streamed_git(
                ["git", *_LINE_ENDING_ARGS, *_HTTP_VERSION_ARGS, *_with_progress(fetch)],
                cwd=spec.dest,
                stage=stage,
            )
        _run_git(["git", *_LINE_ENDING_ARGS, *checkout], cwd=spec.dest)

    def _has_commit(self, dest: Path, rev: str) -> bool:
        """Is `rev` a commit this checkout already holds? False when git will not say.

        `False` on any refusal, because what it decides is whether to fetch: a
        fetch that was not needed costs a round trip, and a skipped one that
        was needed fails the checkout.
        """
        try:
            _run_git(["git", *_has_commit_args(rev)], cwd=dest)
        except GitError:
            return False
        return True


def _pull_depth_args(depth: int | None) -> list[str]:
    """`git pull`/`git fetch` spell depth as one token, unlike `git clone`."""
    return [] if depth is None else [f"--depth={depth}"]


def _has_commit_args(rev: str) -> list[str]:
    """`cat-file -e <rev>^{commit}`: exit 0 only when the commit object is in the store."""
    return ["cat-file", "-e", f"{rev}^{{commit}}"]


def _with_progress(fetch: list[str]) -> list[str]:
    """A `fetch` argv with `--progress`, which git needs to report into a pipe at all."""
    assert fetch[0] == "fetch"
    return ["fetch", "--progress", *fetch[1:]]


def _checkout_with_progress(checkout: list[str]) -> list[str]:
    """A `checkout` argv with `--progress`: on a blob-less clone it is the long download."""
    assert checkout[0] == "checkout"
    return ["checkout", "--progress", *checkout[1:]]


def _resets_to_the_tip(spec: CloneSpec) -> bool:
    """Does updating this existing checkout reset it onto the fetched tip? Only unpinned (T166).

    A pinned spec is moved by `_pin_args()`'s one checkout instead, so that a
    failure leaves it where it was rather than on the tip; `RunnerGit._update()`
    carries the measurement.
    """
    return spec.rev is None


def _pin_args(spec: CloneSpec, *, in_place: bool) -> tuple[list[str], list[str]]:
    """The pin's fetch and its checkout, as git arguments, for both bodies (T149, T166).

    **A fresh clone** fetches the pin at the clone's own depth: the clone
    holds one commit, and a pin fetched without a depth would bring its whole
    history down to the root. It checks out plainly, because nothing is in
    the way of a tree that was cloned a moment ago.

    **An update in place** differs in both halves, and each is a measured
    trap:

    - **No depth on the fetch.** At a depth it writes the pin into
      `.git/shallow`, and a pin OFF the branch can lie above a HEAD that is
      not a graft -- a release tagged on a release branch, or a pin left on no
      branch at all. If the checkout then fails, that graft stays above HEAD,
      and once the branch moves through the pin `no_local_commits()` reads
      HEAD's own history as the user's commits: T149's stranded shape, made by
      the pin. Without a depth nothing in `.git/shallow` changes, as in
      `_update()`. A pin the store already holds is not fetched at all
      (`_has_commit()`): measured, Return to the tested pin after Update to
      latest is always that, because the pin is the commit the install
      grafted. Measured on a 210-commit `file://` fixture after the guard's own
      fetch, a pin under the branch tip brought 0 objects (it came with the
      tip's history) and one on a release branch above the tip 3; T150's guard
      has already fetched a module's release by its id without a depth before
      this runs. The one pin that costs is one OLDER than the commit the clone
      was made at: it brings its own history to the root (150 of the
      fixture's 633 objects), which a catalog pin moved backwards or a release
      older than the install would be -- accepted, and streamed by
      `clone_lines()` so it is seen to move (T149 round 3). Putting the old
      `.git/shallow` back after a depth-1 fetch instead is not an option: it
      leaves a commit whose parent the store does not have (measured: `fsck`
      "broken link", `gc` errors).
    - **`--force` on the checkout, because the reset is gone** (T166,
      `_resets_to_the_tip()`). `reset --hard FETCH_HEAD` used to throw away
      what was in the way before this checkout ran; without it a plain
      checkout refuses whenever a file this app writes into a checkout (a
      carried patch, a compose file) differs between the two commits.
      Measured to leave the same tree as the `reset --hard` it replaces,
      tracked changes and untracked files in the way included, so it
      discards nothing that reset did not, on every road that reached it --
      the update guards (`Applier._reset_cost()`,
      `native._refuse_unless_updatable()`) ran before either.
    """
    assert spec.rev is not None
    if not in_place:
        return (
            ["fetch", *_pull_depth_args(spec.depth), "origin", spec.rev],
            ["checkout", "--detach", spec.rev],
        )
    return ["fetch", "origin", spec.rev], ["checkout", "--detach", "--force", spec.rev]


def _is_fresh_mount_race(message: str) -> bool:
    """True only for the exact "clone started, then ENOENT under /git" shape.

    Both substrings, not either alone: "No such file or directory" on its own
    also fires on a genuinely missing parent path, and "Cloning into" alone
    fires on ordinary successful output baked into a different error. Together
    they are git's own words for "I started, and the bind mount was not there
    yet" - see `ContainerGit._clone_with_mount_race_retry()`.
    """
    return "Cloning into" in message and "No such file or directory" in message


_OWNER = re.compile(r"^[0-9]+:[0-9]+$")


def distro_owner(distro: str, inside: str) -> str | None:
    """`uid:gid` of `inside` in `distro`, by `stat`; None if it could not be read (T125).

    `--exec` so no login shell sits between wsl.exe and `stat`; the answer must
    look like two numbers, because it becomes a `--user` argument.
    """
    launcher = platform._which(platform.WSL_PROGRAM)
    if launcher is None:
        return None
    try:
        proc = runner.run(
            [launcher, "-d", distro, "--exec", "stat", "-c", "%u:%g", inside], timeout=60
        )
    except OSError as exc:
        logger.debug(f"could not ask {distro} who owns {inside}: {exc}")
        return None
    said = proc.stdout.strip()
    if proc.returncode != 0 or not _OWNER.match(said):
        logger.debug(f"{distro} did not say who owns {inside}: rc={proc.returncode} {said!r}")
        return None
    return said


FETCH_TIMEOUT_SECONDS = 90
"""How long the background refresh lets one `git fetch` run before it ends it (T621).

A depth-1 fetch of an add-on or module is kilobytes to a few megabytes; a minute and a half
covers a slow line and still ends a dead proxy or a stalled server.
"""

FETCH_LOW_SPEED_LIMIT = 1000
"""Bytes a second below which git counts a transfer as stalled (`http.lowSpeedLimit`)."""

FETCH_LOW_SPEED_SECONDS = 20
"""How long it may stay below `FETCH_LOW_SPEED_LIMIT` before git gives up (`http.lowSpeedTime`)."""

_BOUNDED_FETCH_ARGS = [
    "-c",
    f"http.lowSpeedLimit={FETCH_LOW_SPEED_LIMIT}",
    "-c",
    f"http.lowSpeedTime={FETCH_LOW_SPEED_SECONDS}",
]


class RefreshGit(RunnerGit):
    """`RunnerGit` for the background update refresh: a fetch that cannot hang, and can be ended.

    T621. Nobody is waiting on this fetch, so nobody would notice one that never returns:
    it carries git's own low-speed limits (a transfer that stalls gives up), a process timeout
    (a connection that never opens is ended too) and the `cancel` event of the run it belongs
    to (a Quit or a press that starts ends it within a fifth of a second). Every answer to
    "could not fetch" is the same `Counted` the Check press gives, reason and all (T793), and
    the caller keeps the count it had.
    """

    def __init__(
        self,
        cancel: threading.Event | None = None,
        timeout: float = FETCH_TIMEOUT_SECONDS,
    ) -> None:
        self._cancel = cancel if cancel is not None else threading.Event()
        self._timeout = timeout

    def counted_behind(self, dest: Path, branch: str | None, *, release: bool = False) -> Counted:
        if self._cancel.is_set():
            return Counted(None)
        return super().counted_behind(dest, branch, release=release)

    def _fetch_to_count(self, dest: Path, ref: str) -> None:
        argv = [
            "git",
            *_LINE_ENDING_ARGS,
            *_HTTP_VERSION_ARGS,
            *_BOUNDED_FETCH_ARGS,
            "fetch",
            "origin",
            ref,
        ]
        try:
            proc = runner.run_cancellable(
                argv, cwd=dest, env=_no_prompt_env(), timeout=self._timeout, cancel=self._cancel
            )
        except OSError as exc:
            raise GitError(f"{argv[0]} could not be started: {exc}") from exc
        if proc.returncode != 0:
            raise GitError(f"{' '.join(argv)} exited {proc.returncode}: {proc.stderr.strip()}")


@dataclass(frozen=True)
class ContainerGit:
    """`Git` that runs git inside a container, for hosts without one.

    macOS and Windows both require Docker Desktop already, so cloning through a
    container removes the *second* prerequisite instead of adding one — no
    "install Git for Windows first, then come back". The destination directory
    is bind-mounted, so the working tree lands on the host exactly as a native
    clone would leave it.

    On Linux the container's root would own every cloned file, so the current
    uid/gid is passed through; on Docker Desktop the file-sharing layer already
    maps ownership to the logged-in user, so no `--user` is passed and one must
    not be — it overrides the mapping this relies on.

    That second half read "and `os.getuid` does not exist, which is the same
    condition" until 2026-08-27, and `_user_args()` implemented it that way.
    `os.getuid` does not exist on Windows; it exists on macOS. So every Mac got
    a `--user` the rule excludes, and the container saw the bind mount as
    `root:root`.

    **That was a real defect and it was not the macOS clone failure**, though
    it was recorded here as its cause. Measured 2026-08-29 against this exact
    pinned image: a root-owned mount plus `--user <uid>:<gid>` makes git print
    `/git/.git: Permission denied`. The tester reported
    `/git/.git: No such file or directory` — EACCES against ENOENT, which is
    not the same failure and not the same investigation. ENOENT there means
    the container's `/git` had no directory behind it at `mkdir` time, and
    what a Mac's file-sharing layer does to a bind mount is the one thing
    nobody on this project can run. The macOS failure is still open.
    """

    image: str = _CONTAINER_GIT_IMAGE

    # The SELinux seams: `None` by default, and `_capture()` resolves `None`
    # against `platform` at call time (`_ask_selinux()`, `_ask_filesystem()`),
    # the shape `docker.bind_mount_ok()` took on 2026-09-04. A test states the
    # machine's answer by passing both; production passes neither — `native.py`
    # constructs `ContainerGit()` bare in `_git_file_unmodified()`
    # (`.is_unmodified`), in the `Seams.clone` `default_factory`, and in
    # `_git_remote_url()` (`.remote_url`).
    #
    # No count is written here and that list is not narrative:
    # `test_the_production_container_gits_are_bare_and_there_are_no_others`
    # owns it. It drives all three routes, asserts each construction carried no
    # seam, and re-derives the set from `native.py`'s syntax tree so a FOURTH
    # site fails it — the half a written number cannot do. The number it
    # replaced was a dated `grep -n 'ContainerGit(' native.py` count, and this
    # same comment block had already gone stale once in the direction that
    # reads as verified, giving the line numbers as "593, 616 and 2364" while
    # the file read 593, 616 and 2370.
    # Both seams, because `platform.bind_label()` needs both — see `_capture()`.
    #
    # Until 2026-09-04 these two lines read `= platform.selinux_enforcing` and
    # `= platform.filesystem_type`, and a comment above them said they were "in
    # the shape `docker.bind_mount_ok()` already uses" — which had been true
    # until that function was changed earlier the same day, and was then the
    # opposite of true. Asked of the interpreter on m910q before this change:
    #
    #     {f.name: f.default is getattr(platform, f.name)
    #      for f in fields(ContainerGit) if f.name != "image"}
    #     -> {'selinux_enforcing': True, 'filesystem_type': True}
    #
    # `test_a_bare_container_git_asks_the_selinux_seams_the_module_holds_at_call_time`
    # failed against that file (`asked == []`) and pins the late lookup now.
    selinux_enforcing: Callable[[], bool | None] | None = None
    filesystem_type: Callable[[Path], str | None] | None = None

    wsl_distro: str | None = None
    """The distro whose Docker runs this git, for a server that lives inside one (T125).

    None is the local daemon, as before. Set, it changes the TRANSPORT and
    nothing else -- `_argv()` alone reads it: the docker comes from
    `platform.docker_prefix(distro)` (never the local CLI, wsl-resident-servers
    §1), the bind mount is the distro's own spelling of the folder (Docker
    Desktop refuses a `\\\\wsl.localhost\\...` bind outright), and the container
    runs as the user who owns the checkout, because a distro's Docker Engine
    does no ownership mapping and a root git would leave root-owned files in
    somebody's server. Every git subcommand, the pin logic among them, is the
    same argv either way; `test_the_wsl_route_keeps_the_pin_logic_only_the_transport_differs`
    holds that.
    """
    owner: Callable[[str, str], str | None] | None = None
    """`uid:gid` of a path inside the distro; None = `distro_owner()`, which asks by `stat`."""

    def _ask_selinux(self) -> bool | None:
        if self.wsl_distro is not None:
            # The WSL kernel runs no SELinux, so the label is "" -- which is also
            # what the Linux Yu'lon that built the checkout rendered there.
            return False
        ask = self.selinux_enforcing
        return (ask if ask is not None else platform.selinux_enforcing)()

    def _launcher(self) -> list[str]:
        """The argv that reaches the docker this git runs on, or `GitError` if there is none."""
        if self.wsl_distro is None:
            program = platform.docker_program()
            if program is None:
                raise GitError(platform.DOCKER_CLI_MISSING_HELP)
            return [program]
        prefix = platform.docker_prefix(self.wsl_distro)
        if prefix is None:
            raise GitError(platform.DOCKER_CLI_MISSING_HELP)
        return list(prefix)

    def _in_distro(self, dest: Path) -> str:
        """`dest` as the distro spells it; `GitError` for a folder the distro cannot name."""
        try:
            inside = platform.wsl_linux_path_in(dest, self.wsl_distro or "")
        except platform.WslDistroMismatch as exc:
            raise GitError(str(exc)) from exc
        if inside is None:
            raise GitError(
                f"{dest} is not inside the WSL distro {self.wsl_distro}, so its git cannot run "
                "there. Nothing was run."
            )
        return inside

    def _user_args_for(self, dest: Path) -> list[str]:
        """`--user` for this checkout: the local policy, or the checkout owner's inside a distro."""
        if self.wsl_distro is None:
            return self._user_args()
        inside = self._in_distro(dest)
        ask = self.owner if self.owner is not None else distro_owner
        found = ask(self.wsl_distro, inside)
        if found is None:
            raise GitError(
                f"Yu'lon could not read who owns {inside} in {self.wsl_distro}, and will not run "
                "git there as root: every file it wrote would then belong to root. Nothing was run."
            )
        return ["--user", found]

    def _host_git_may_redo(self, exc: GitError) -> bool:
        """May host git do what the container failed to? Not without a docker or a git, and
        never inside a distro (T772).

        Host git is the fallback for "containerised git cannot run here", and inside a
        distro it cannot run either: Git for Windows refused the `\\\\wsl.localhost`
        checkout as "dubious ownership" (yulon-win11, 2026-10-12), so handing it a failed
        fetch there showed the player that refusal instead of the failure that happened.
        """
        return (
            self.wsl_distro is None
            and platform.DOCKER_CLI_MISSING_HELP not in str(exc)
            and git_available()
        )

    def _ask_filesystem(self, path: Path) -> str | None:
        ask = self.filesystem_type
        return (ask if ask is not None else platform.filesystem_type)(path)

    def _docker_git_env(self) -> dict[str, str]:
        """`_no_prompt_env()` routed through the active container target (or `wsl_env`)."""
        base = _no_prompt_env()
        return platform.docker_env(base, wsl_distro=self.wsl_distro) or base

    def remote_url(self, dest: Path) -> str | None:
        """`git remote get-url origin` in the checkout at `dest`; see `RunnerGit.remote_url()`.

        Containerized like every other git call here, for the same reason: the
        machine this class exists for may have no git at all, and a question
        that needs one would put the second prerequisite straight back.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, ["remote", "get-url", "origin"], writes=False)
        except GitError as exc:
            logger.debug(f"could not read origin in {dest}: {exc}")
            return None
        return proc.stdout.strip() or None

    def is_unmodified(self, dest: Path, relative_path: str) -> bool | None:
        """Is `relative_path` exactly what this checkout's HEAD committed? None = cannot ask.

        One question, `git status --porcelain -- <path>`, and the three answers
        it distinguishes are the three that matter: no output means the path is
        tracked and matches the index and working tree; `?? path` means it is
        untracked; ` M path` (or any other code) means it was changed. So an
        empty answer — and only an empty answer — proves that replacing the file
        destroys nothing, because `git checkout -- <path>` restores it byte for
        byte.

        `None` when git could not be asked at all, which callers must fail
        closed on: "we could not check" is not "it is safe to overwrite".

        `--ignore-submodules=all` is a `status` option rather than one of
        `_UNTRUSTED_REPO_ARGS`, so it lives here: without it `status` descends
        into a nested repository, and a nested repository is a SECOND set of
        repository-chosen programs. It cannot change this method's answer for a
        `relative_path` that is an ordinary file.

        Deliberately NOT on the `Git` Protocol, for the same reason
        `remote_url()` is not — see the comment there.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(
                dest,
                [
                    "status",
                    "--ignore-submodules=all",
                    "--porcelain",
                    *_status_pathspec(relative_path),
                ],
                writes=False,
            )
        except GitError as exc:
            logger.debug(f"could not ask git about {relative_path} in {dest}: {exc}")
            return None
        return not _without_the_generated_include(dest, relative_path, proc.stdout).strip()

    def head_version(self, dest: Path) -> str | None:
        """`RunnerGit.head_version()`, containerised: what this checkout is at, or None.

        T44 wired the modules panel to `RunnerGit.head_version` directly and
        this class had no such method, which was right there -- that panel reads
        clones the APP made on a machine that has already run host git. T64 asks
        the same question about a SERVER source, from an engine whose every
        other git call goes through this class, and a question answered by a
        different transport from the write beside it is the split §27 of the bug
        checklist is about. So it is answered here too, and `RunnerGit`'s
        docstring holds the reasoning for the format and for never guessing.

        `writes=False`: one local `git log -1`, no remote, no working tree.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, ["log", "-1", f"--format={VERSION_FORMAT}"], writes=False)
        except GitError as exc:
            logger.debug(f"could not read what {dest} is at: {exc}")
            return None
        parts = proc.stdout.strip().split()
        if len(parts) != 2:
            logger.debug(f"git log -1 in {dest} did not answer with a sha and a date: {parts!r}")
            return None
        return VERSION_SEPARATOR.join(parts)

    def head_sha(self, dest: Path) -> str | None:
        """`git rev-parse HEAD`, containerised; see `RunnerGit.head_sha()` for why it is full."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, ["rev-parse", "HEAD"], writes=False)
        except GitError as exc:
            logger.debug(f"could not read what {dest} is on: {exc}")
            return None
        said = proc.stdout.strip()
        return said or None

    def reflog(self, dest: Path) -> tuple[ReflogEntry, ...] | None:
        """`RunnerGit.reflog()`, containerised: a read, so the read-only container."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, list(REFLOG_ARGS), writes=False)
        except GitError as exc:
            logger.debug(f"could not read how {dest} got where it is: {exc}")
            return None
        return parse_reflog(proc.stdout)

    def local_edits(self, dest: Path, ignoring: Sequence[str] = ()) -> tuple[str, ...] | None:
        """`RunnerGit.local_edits()`, containerised. Both must answer identically.

        A caller narrowing to neither class never learns which it got, and this
        is a guard's input: a disagreement would be a refusal that means one
        thing on a machine with host git and another on a Mac without Xcode's
        command line tools. The flags and the parse are therefore shared
        constants (`_STATUS_ARGS`, `parse_status()`) rather than two spellings.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, _STATUS_ARGS, writes=False)
        except GitError as exc:
            logger.debug(f"could not ask git what is changed in {dest}: {exc}")
            return None
        skip = set(ignoring)
        return tuple(path for path in parse_status(proc.stdout) if path not in skip)

    def commits_since(self, dest: Path, rev: str) -> int | None:
        """`RunnerGit.commits_since()`, containerised. `writes=False`: nothing is fetched.

        The shallow refusal is asked here too, and this is the transport it was
        MEASURED against: `clone()` above passed `_pull_depth_args(spec.depth)`
        on its update fetch until T149, so a `depth: 1` source stayed grafted
        and the count would answer 1 for any distance. `RunnerGit`'s docstring
        carries why a shallow HEAD that is not a graft is refused as well. Both
        bodies must answer identically -- a caller never learns which it got,
        and the figure is read by a person.
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            shallow = self._capture(dest, ["rev-parse", "--is-shallow-repository"], writes=False)
        except GitError as exc:
            logger.debug(f"could not ask whether {dest} is a shallow clone: {exc}")
            return None
        if shallow.stdout.strip() != "false":
            logger.debug(f"{dest} is a shallow clone; the distance from {rev} cannot be counted")
            return None
        try:
            proc = self._capture(dest, ["rev-list", "--count", f"{rev}..HEAD"], writes=False)
        except GitError as exc:
            logger.debug(f"could not count what {dest} carries past {rev}: {exc}")
            return None
        return _parse_count(proc.stdout)

    def changed_files(
        self, dest: Path, old: str, new: str, paths: Sequence[str]
    ) -> tuple[tuple[str, str], ...] | None:
        """`RunnerGit.changed_files()`, containerised; `writes=False`, nothing is fetched.

        The read-only container has no network, so a diff that needed an object
        this checkout does not hold fails, and answers None: "could not ask".
        """
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, changed_files_args(old, new, paths), writes=False)
        except GitError as exc:
            logger.debug(f"could not read what changed in {dest} from {old} to {new}: {exc}")
            return None
        return parse_changed_files(proc.stdout)

    def file_lines(
        self, dest: Path, rev: str, paths: Sequence[str]
    ) -> dict[str, tuple[str, ...]] | None:
        """`RunnerGit.file_lines()`, containerised; `writes=False`, nothing is fetched (T630)."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, file_lines_args(rev, paths), writes=False)
        except GitError as exc:
            # `git grep` exits 1 with nothing on stderr when no line matched at all.
            if str(exc).rstrip().endswith("exited 1:"):
                return {}
            logger.debug(f"could not read the files {rev} has in {dest}: {exc}")
            return None
        return parse_file_lines(proc.stdout, rev, paths)

    def is_ancestor(self, dest: Path, old: str, new: str) -> bool | None:
        """`RunnerGit.is_ancestor()`, containerised; `writes=False`, nothing is fetched (T632)."""
        if not (dest / ".git").is_dir():
            return None

        def merge_base(first: str, second: str) -> int | None:
            try:
                self._capture(dest, ["merge-base", "--is-ancestor", first, second], writes=False)
            except GitError as exc:
                # `_capture()` words a non-zero exit as "exited <n>:".
                return 1 if " exited 1:" in str(exc) else None
            return 0

        def history() -> dict[str, tuple[str, ...]] | None:
            try:
                listing = self._capture(dest, ANCESTRY_COMMITS_ARGS, writes=False)
                ids = commit_ids(listing.stdout)
                argv = self._argv(
                    self._launcher(), dest, ANCESTRY_READ_ARGS, writes=False, interactive=True
                )
                with tempfile.TemporaryFile() as stdin:
                    stdin.write("".join(f"{sha}\n" for sha in ids).encode("ascii"))
                    stdin.seek(0)
                    proc = runner.run_bytes(argv, env=self._docker_git_env(), stdin=stdin)
            except (GitError, OSError):
                return None
            return parse_commit_parents(proc.stdout) if proc.returncode == 0 else None

        return ancestry(dest, old, new, merge_base, history)

    def tree_files(self, dest: Path, rev: str, paths: Sequence[str]) -> tuple[str, ...] | None:
        """`RunnerGit.tree_files()`, containerised; `writes=False`, nothing is fetched (T630)."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, tree_files_args(rev, paths), writes=False)
        except GitError as exc:
            logger.debug(f"could not list the files {rev} tracks in {dest}: {exc}")
            return None
        return parse_tree_files(proc.stdout)

    def blob_id(self, dest: Path, rev: str, path: str) -> str | None:
        """`RunnerGit.blob_id()`, containerised; `writes=False`, nothing is fetched (T862)."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, blob_id_args(rev, path), writes=False)
        except (GitError, OSError) as exc:
            logger.debug(f"could not read the blob of {path} at {rev} in {dest}: {exc}")
            return None
        return parse_blob_id(proc.stdout)

    def tree_bytes(self, dest: Path, rev: str, path: str) -> dict[str, bytes] | None:
        """`RunnerGit.tree_bytes()`, containerised: the read-only container, no network (T632)."""
        if not (dest / ".git").is_dir():
            return None
        try:
            argv = self._argv(self._launcher(), dest, tree_bytes_args(rev, path), writes=False)
            proc = runner.run_bytes(argv, env=self._docker_git_env())
            if proc.returncode == 0:
                return parse_tree_bytes(proc.stdout)
            tree = self._capture(
                dest, ["ls-tree", "-z", "--name-only", rev, "--", path], writes=False
            )
        except (GitError, OSError) as exc:
            logger.debug(f"could not read {path} at {rev} in {dest}: {exc}")
            return None
        return {} if folder_is_absent(tree.stdout) else None

    def changed_lines(self, dest: Path, old: str, new: str, path: str) -> tuple[str, ...] | None:
        """`RunnerGit.changed_lines()`, containerised; `writes=False`, nothing is fetched."""
        if not (dest / ".git").is_dir():
            return None
        try:
            proc = self._capture(dest, changed_lines_args(old, new, path), writes=False)
        except GitError as exc:
            logger.debug(f"could not read how {path} changed in {dest}: {exc}")
            return None
        return parse_changed_lines(proc.stdout)

    def restore_rev(self, dest: Path, rev: str) -> None:
        """`RunnerGit.restore_rev()`, containerised: a checkout is a write, and no fetch.

        `--force` for its reason there, which is a fact about git and not about
        the transport: without it the checkout refuses whenever a tracked file
        differs in the working tree and between the two commits, which on
        AzerothCore is always true of `docker-compose.yml`.
        """
        self._capture(dest, ["checkout", "--detach", "--force", rev], writes=True)

    def no_local_commits(self, dest: Path, branch: str | None) -> bool | None:
        """Is every commit on HEAD already on what the update would reset to? None = cannot ask.

        Containerized like the other two questions, and for the same reason:
        this class exists for a machine that may have no git, so a question
        answered on the host would put the second prerequisite back.

        `RunnerGit.no_local_commits()` carries the reasoning — why the target is
        `FETCH_HEAD` after this method's own fetch and not a remote-tracking ref
        that a branchless `fetch origin HEAD` never refreshes, and what the
        network round trip buys. Both implementations must answer identically:
        a caller narrowing to `HistoryReader` never learns which one it got, and
        this is a guard's input, so a disagreement would be a guard that means
        something different on Windows than on Linux.

        **The fetch is `writes=True` and it has to be.** It writes `FETCH_HEAD`
        and new objects into `.git`, and — decisive — `_READ_ONLY_CONTAINER_ARGS`
        carries `--network none`, so a reader container cannot reach a remote at
        all. That brings the read-write mount and, on an enforcing SELinux box,
        the recursive `:z` relabel of `dest`. Safe only because of WHERE this is
        asked: `_adoption_refusal()` reaches fact 4 only after
        `server_dir_claim()` has said this app created the server directory, so
        the folder relabelled is one this app owns and is about to `fetch` into
        anyway — through the very same writer container `clone()`'s
        existing-checkout branch uses (`_run()` → `_capture(..., writes=True)`).
        This line named `_update()` until 2026-09-02, which is `RunnerGit`'s
        method and runs HOST git: no container, and not this class's update path
        at all. A future caller that
        asked this about a FOREIGN checkout would be relabelling somebody else's
        repository in order to decide whether to leave it alone; do not add one.

        The `rev-list` that follows stays `writes=False`: it answers from the
        objects the fetch just landed, needs no network, and there is no reason
        to hand a second unconfined container to a question that only counts.
        """
        if not (dest / ".git").is_dir():
            return None
        ref = _fetch_ref(branch)
        try:
            self._capture(dest, ["fetch", "origin", ref], writes=True)
        except GitError as exc:
            logger.debug(f"could not fetch origin {ref} in {dest} to compare HEAD against: {exc}")
            return None
        try:
            proc = self._capture(dest, ["rev-list", "FETCH_HEAD..HEAD"], writes=False)
        except GitError as exc:
            logger.debug(f"could not ask git what {dest} has that the update would not: {exc}")
            return None
        return _only_grafts(proc.stdout, dest)

    def commits_behind(
        self, dest: Path, branch: str | None, *, release: bool = False
    ) -> BehindCount:
        """How many commits an update would bring into `dest`. None = cannot ask.

        `RunnerGit.commits_behind()` carries the reasoning; both implementations
        must answer identically, because a caller narrowing to `BehindReader`
        never learns which one it got and the figure is compared against `git
        rev-list` run by hand.

        The split of containers is `no_local_commits()`'s and for its measured
        reason: the fetch is `writes=True` because `_READ_ONLY_CONTAINER_ARGS`
        begins `--network none` and a reader container cannot reach a remote at
        all, and the questions that follow stay `writes=False` because they
        answer from the objects that fetch just landed -- since T147 two of them
        (is it shallow, then the count or the walk), each its own reader.
        """
        return self.counted_behind(dest, branch, release=release).behind

    def counted_behind(self, dest: Path, branch: str | None, *, release: bool = False) -> Counted:
        """`RunnerGit.counted_behind()`, containerised: the same answer, the same two commits."""
        if not (dest / ".git").is_dir():
            return Counted(None)
        ref = _fetch_ref(branch)
        try:
            self._capture(dest, ["fetch", "origin", ref], writes=True)
        except GitError as exc:
            logger.info(f"could not fetch origin {ref} in {dest} to count what it is behind: {exc}")
            return Counted(None, why=_git_reason(exc))
        try:
            return _behind_after_fetch(
                lambda argv: self._capture(dest, argv, writes=False).stdout, release=release
            )
        except GitError as exc:
            logger.info(f"could not ask git how far behind {dest} is: {exc}")
            return Counted(None, why=_git_reason(exc))

    def clone(self, spec: CloneSpec, *, clear_only: bool = False) -> None:
        """See `RunnerGit.clone()` for what `clear_only` is and why it exists."""
        if (spec.dest / ".git").is_dir():
            if clear_only:
                return
            try:
                # No depth, for `RunnerGit._update()`'s reason and one of this
                # body's own (T149). At a depth the fetch writes the tip into
                # `.git/shallow` BEFORE the reset, so a reset that then failed
                # left a graft above HEAD, and on a HEAD that is not a graft
                # itself `no_local_commits()` reads everything under it as the
                # user's commits: every later Update refused, over nothing.
                # Without one the fetch leaves `.git/shallow` as it was, and a
                # failed update leaves the checkout exactly as the next one
                # found it. On an Update it downloads nothing the guard's own
                # fetch has not just downloaded: `update()`, `install()` over a
                # checkout and "Update to latest" all ask `no_local_commits()`
                # first, and that fetch has never carried a depth. The one other
                # road here, an install finishing a clone a previous run left
                # part-way, brings a clone minutes old up to date.
                self._run(spec, ["fetch", "origin", _fetch_ref(spec.branch)])
                if _resets_to_the_tip(spec):
                    self._run(spec, ["reset", "--hard", "FETCH_HEAD"])
            except GitError as exc:
                if self._host_git_may_redo(exc):
                    logger.warning(
                        f"containerized git update failed in {spec.dest} ({exc}); "
                        "falling back to host git"
                    )
                    # Which updates AND pins, through host git — so the pin is
                    # not skipped here, and must not be applied a second time.
                    RunnerGit().clone(spec)
                    return
                raise
            # Outside the try, and only on the path that did not fall back. The
            # try exists for one question — "can containerised git work on this
            # host at all?" — and a pin that does not exist is not an answer to
            # it. Inside, a bad SHA reached the user as "containerized git
            # update failed (...); falling back to host git", ran the whole
            # fetch again through host git, and only then admitted to
            # `upload-pack: not our ref`. The fresh-clone path below has always
            # pinned outside its own fallback; this is that same rule.
            self._pin(spec, in_place=True)
            return
        if spec.dest.exists():
            rmtree.remove_tree(spec.dest)  # T49
        spec.dest.mkdir(parents=True, exist_ok=True)
        if clear_only:
            return
        if spec.sparse_exclude:
            try:
                self._clone_with_mount_race_retry(
                    spec, [*_excluding_clone_args(spec, progress=False), spec.url, "."]
                )
            except GitError as exc:
                if self._host_git_may_redo(exc):
                    logger.warning(
                        f"containerized git clone failed in {spec.dest} ({exc}); "
                        "falling back to host git"
                    )
                    RunnerGit().clone(spec)
                    return
                raise
            # Outside the fallback's try, as the pin below always has been: a
            # pattern or a pin git refuses is not "containerised git cannot run".
            self._run(spec, _sparse_exclude_set_args(spec))
            if spec.rev is None:
                self._run(spec, ["checkout"])
            else:
                self._pin(spec, in_place=False)
            return
        argv = [
            "clone",
            *_LINE_ENDING_CONFIG,
            *_HTTP_VERSION_CONFIG,
            *_depth_args(spec.depth),
        ]
        if spec.branch:
            argv += ["--branch", spec.branch]
        if spec.sparse_path is not None:
            argv += ["--filter=blob:none", "--sparse"]
        # The clone target is `.` because the mount point *is* the destination.
        try:
            self._clone_with_mount_race_retry(spec, [*argv, spec.url, "."])
        except GitError as exc:
            if self._host_git_may_redo(exc):
                logger.warning(
                    f"containerized git clone failed in {spec.dest} ({exc}); "
                    "falling back to host git"
                )
                RunnerGit().clone(spec)
                return
            raise
        if spec.sparse_path is not None:
            # --no-cone, or this checks out a DIFFERENT tree than RunnerGit.
            # `clone --sparse` turns cone mode on, and cone mode materializes
            # every file at the repo root and directly inside each parent
            # directory of the requested path. Measured on a repo with
            # ROOT.md, entrypoint.sh, guides/GUIDE.md and guides/x/a.txt,
            # sparse_path="guides/x": RunnerGit yields exactly guides/x/a.txt,
            # cone mode yields all four. Two implementations of one Protocol
            # must not disagree about what they produce.
            self._run(spec, ["sparse-checkout", "set", "--no-cone", spec.sparse_path.rstrip("/")])
        self._pin(spec, in_place=False)

    def _pin(self, spec: CloneSpec, *, in_place: bool) -> None:
        """`RunnerGit._pin()`, containerised: fetch by hash, then detach (`_pin_args()`)."""
        if spec.rev is None:
            return
        fetch, checkout = _pin_args(spec, in_place=in_place)
        if not (in_place and self._has_commit(spec.dest, spec.rev)):
            self._run(spec, fetch)
        self._run(spec, checkout)

    def _pin_lines(self, spec: CloneSpec, stage: str) -> Iterator[str]:
        """`RunnerGit._pin_lines()`, containerised: the fetch through `_streamed_capture()`."""
        if spec.rev is None:
            return
        fetch, checkout = _pin_args(spec, in_place=True)
        if not self._has_commit(spec.dest, spec.rev):
            yield from self._streamed_capture(spec.dest, _with_progress(fetch), stage=stage)
        self._run(spec, checkout)

    def _has_commit(self, dest: Path, rev: str) -> bool:
        """`RunnerGit._has_commit()`, in a reader container: it only looks in the store."""
        try:
            self._capture(dest, _has_commit_args(rev), writes=False)
        except GitError:
            return False
        return True

    def _run(self, spec: CloneSpec, git_args: list[str]) -> None:
        """One containerized `git` invocation against this spec's destination."""
        self._capture(spec.dest, git_args, writes=True)

    def _clone_with_mount_race_retry(self, spec: CloneSpec, git_args: list[str]) -> None:
        """The initial clone, retried once against the exact bind-mount race in the class docstring.

        Reproduced live on macOS/Docker Desktop 2026-08-29: git starts (`Cloning
        into '.'...`) against a directory that was `mkdir`'d immediately before
        the `docker run`, then fails `/git/.git: No such file or directory` —
        the container's view of a brand-new bind mount had not caught up with
        the host's. Twelve immediate repeats of the identical command, on the
        identical machine, all succeeded; the failure did not recur once. That
        is the signature of a mount-propagation race, not a real clone failure,
        so one immediate retry is tried before falling back to host git — a
        fallback this class exists specifically to let a Mac without Xcode's
        Command Line Tools avoid needing.

        Deliberately narrow: only the exact "started, then ENOENT under /git"
        shape retries. Anything else (auth, network, a bad branch) raises on
        the first attempt exactly as before.
        """
        try:
            self._capture(spec.dest, git_args, writes=True)
        except GitError as exc:
            if not _is_fresh_mount_race(str(exc)):
                raise
            logger.warning(
                f"containerized git clone hit the fresh-mount race in {spec.dest} ({exc}); "
                "retrying once before falling back to host git"
            )
            self._capture(spec.dest, git_args, writes=True)

    def _capture(
        self,
        dest: Path,
        git_args: list[str],
        *,
        writes: bool,
    ) -> subprocess.CompletedProcess[str]:
        """One containerized `git` invocation, or `GitError` if it fails.

        `writes` says whether this invocation puts anything into `dest`, and it
        is keyword-only and mandatory so a new caller has to answer it rather
        than inherit an answer. It picks between two different containers. A
        writer gets a read-write mount, `:z` where SELinux is enforcing, and
        stays confined. A reader gets a `:ro` mount, `_READ_ONLY_CONTAINER_ARGS`,
        `_UNTRUSTED_REPO_ARGS`, and — where SELinux is enforcing, and only there
        — `--security-opt label:disable`. Never both labels, never neither; see
        the SELinux comment below.

        argv[0] comes from `platform.docker_program()` for the reason spelled
        out there: this class exists *because* Windows and macOS already have
        Docker Desktop, so it is by definition the git that runs on the machine
        whose PATH does not yet mention docker — the first clone of a first
        install, minutes after `ensure_docker()` put it there.

        Both ways of having no docker end at the same sentence. `None` is "it
        was never found"; the `OSError` is the case the resolution cache cannot
        follow — a hit is remembered for the life of the process, so Docker
        uninstalled or self-updated while the launcher is open leaves that
        pinned path aimed at a file that is gone. Only the first was guarded
        when this moved off the literal `docker`, so the second still reached
        the user as `[WinError 2] The system cannot find the file specified`
        (review, 2026-08-23) — the exact failure the change was made to end.

        `_LINE_ENDING_ARGS` and `_HTTP_VERSION_ARGS` are applied to EVERY
        invocation this method makes, including the two that touch no network
        and no working tree — `remote get-url origin` and `is_unmodified()`'s
        `status --porcelain`. That is deliberate: one argv shape means there is
        no second spelling for a future command to be added to and forget, and
        the HTTP pin is simply inert without a network call.

        The line-ending half is not inert, and a review seat was right to say
        so. Forcing `core.autocrlf=false core.eol=lf` at `status` time is
        correct for a checkout THIS code cloned, because those are the same
        flags it was cloned under. Against a FOREIGN checkout — one the user
        already had, cloned with `autocrlf=true` so its files sit on disk with
        CRLF — the same flags make git compare unconverted bytes and report
        every such file as modified. `is_unmodified()` then answers False and
        `generate-compose` REFUSES, which is the safe direction (too strict,
        never overwriting), and it is unreachable today because every checkout
        the app asks about is one it made. It stops being unreachable the day
        an existing install can be attached, and that is the day to give the
        local calls their own argv.
        """
        program = self._launcher()
        # `:z` on an enforcing SELinux box, and the SAME decision the generated
        # compose binds make: `platform.bind_label()` is the one place that
        # answers it, so the clone mount and the `{{BIND_LABEL}}` mounts can
        # never disagree about whether this machine labels. Reusing it also
        # brings the filesystem rule along for free — `bind_label()` consults
        # `selinux_labels_supported()`, so a server folder on exFAT, NTFS or a
        # network share gets no label rather than a mount the daemon refuses —
        # and it keeps the three answers three: `selinux_enforcing()` returns
        # `None` for "could not ask", and only `True` labels.
        #
        # Measured on a clean Fedora 44 box with SELinux Enforcing (2026-08-30),
        # with the preflight probe already fixed so the install could get this
        # far:
        #
        #     $ ls -Zd ~/labtest
        #     unconfined_u:object_r:user_home_t:s0 /home/user/labtest
        #     $ docker run --rm -v /home/user/labtest:/git ... -c "touch /git/x"
        #     touch: /git/x: Permission denied
        #     $ docker run --rm -v /home/user/labtest:/git:z ... -c "touch /git/y"
        #     (succeeded, and the folder is now container_file_t)
        #
        # **`:z` for a write, `--security-opt label:disable` for a read, and the
        # difference is the mount source.** The preflight probe
        # deliberately mounts an ANCESTOR of the chosen folder — routinely the
        # user's whole home directory — so a `:z` there would recursively
        # relabel `$HOME` to `container_file_t` and break the desktop session.
        # This mount is the server directory itself, the folder the app just
        # created and owns; relabelling THAT is exactly what the install wants,
        # it is what `platform.relabel_for_containers()` does to it a few stages
        # later anyway, and every compose bind the engine generates for it
        # already carries the same `:z`.
        #
        # **Only for the calls that WRITE into `dest`.** `_capture()` is shared
        # with `remote_url()` and `is_unmodified()`, which ask a question and
        # change nothing — and a `:z` relabels the mount source recursively, so
        # asking would have rewritten the labels of the very folder the answer
        # is used to decide NOT to touch. That is not hypothetical: the first
        # press against a user's OWN checkout of the same repository is refused
        # by `native.refuse_unowned_checkout()`, and the evidence it refuses on
        # is `_remote_of()` -> `_git_remote_url()` -> `remote_url()` -> here.
        # The refusal's own words are "nothing was touched", and a relabel of
        # the user's git checkout would have made them false.
        #
        # **A read must still be able to SEE the folder, and unlabelled it
        # cannot.** Dropping the `:z` from the two questions was only half the
        # answer, and the half that was left out was measured the same day on
        # Fedora 44, Enforcing, against a user's own unlabelled checkout
        # (`unconfined_u:object_r:user_home_t:s0`):
        #
        #     $ docker run --rm -v /home/user/ownco:/git ... remote get-url origin
        #     fatal: not a git repository (or any parent up to mount point /)
        #     $ docker run --rm --security-opt label:disable -v ... get-url origin
        #     https://github.com/mod-playerbots/azerothcore-wotlk.git
        #
        # and the folder's label is byte-identical afterwards, which is the
        # whole point. Note the SHAPE of the denial: the container cannot see
        # `.git` at all, so git does not report a permission error, it reports
        # that the directory is not a repository — so the failure arrives here
        # as an ordinary `GitError` and leaves as `None`, indistinguishable from
        # "there is no checkout here". Every enforcing box therefore answered
        # `None` for every foreign checkout it was asked about. That direction
        # is not free even where a guard catches it: `_clone_core()` refuses on
        # `has_git and existing is None` with "git would not say what it is a
        # checkout of ... Pick an empty folder", which is a true sentence about
        # a machine that could have answered perfectly well, told to a user
        # whose remedy is to delete a checkout.
        #
        # `platform.label_disable_args()` is the same function
        # `docker.bind_mount_ok()`'s probe asks — one decision about running a
        # container unconfined, in one place — and it keeps the three answers
        # three: `None` adds neither the label nor the flag.
        #
        # `filesystem_type()` is asked only when the answer can matter.
        # `bind_label()` is still the one place that decides — `enforcing is
        # True` is not re-implemented here, it is the precondition for the
        # `stat` being worth spawning at all. Off SELinux the label is `""`
        # whatever the filesystem says, so the subprocess was pure waste on
        # every Ubuntu and Arch box, on every containerized git call.
        #
        # **A read mounts `:ro` and runs with everything else it does not need
        # taken away** — `_READ_ONLY_CONTAINER_ARGS` — and asks git in a way that
        # denies the repository the choice of what runs —
        # `_UNTRUSTED_REPO_ARGS`. Both are above, with the measurements. The
        # short version: the mount string here used to be `f"{dest}:/git"` with
        # an empty label on the read path, so `label:disable` was granting an
        # unconfined container a READ-WRITE mount of a folder this app had just
        # decided was not its own, on a justification (`:ro`, entrypoint `ls`,
        # pinned digest) that belonged to `docker.bind_mount_ok()`'s probe.
        argv = self._argv(program, dest, git_args, writes=writes)
        # At INFO, and the mount is the point. A Mac tester's clone failed with
        # `/git/.git: No such file or directory` (2026-08-26) and the one fact
        # needed to diagnose it — which host directory was mounted at `/git` —
        # was in neither the error nor the log: `git_args` name the destination
        # `.`, and `runner.run()` logs the argv at DEBUG while the app runs at
        # INFO. Three rounds of asking over Discord went into recovering a
        # string this process already held. Same shape as
        # `docker.build_staged()`, and safe to print: these URLs come from the
        # manifest allow-list and carry no credentials.
        logger.info(f"containerized git: `{_logged(argv[1:])}` into {dest}")
        try:
            proc = runner.run(argv, env=self._docker_git_env(), stdin=subprocess.DEVNULL)
        except OSError as exc:
            # Logged with the real errno first, the way `docker._docker()` does, so a
            # docker.exe blocked by an ACL or by AV leaves evidence instead of being
            # reported to the user as "install Docker Desktop" with nothing in the log
            # to contradict it (review finding, 2026-08-23).
            logger.warning(f"{argv[0]} could not be started: {exc}")
            raise GitError(platform.DOCKER_CLI_MISSING_HELP) from exc
        if proc.returncode != 0:
            raise GitError(
                # The exit code, which `_run_git()` has always reported and this
                # path never did. The Mac clone (2026-08-27) died in under a
                # second with git's stderr ending at `Cloning into '.'...` and
                # nothing after it — and a process that was killed looks exactly
                # like one that failed when the only evidence is the words it
                # got out first. 137 and 128 are different investigations.
                # One sentence, and the comma-less concatenation of the two
                # spellings that shipped in v0.6.57 is what the extra assertion
                # in `test_a_containerized_failure_is_reported_once` guards:
                # every macOS failure reached the tester printed twice, run
                # together with no separator.
                f"containerized git {' '.join(git_args)} in {dest} exited "
                f"{proc.returncode}: {proc.stderr.strip()}"
            )
        return proc

    def _argv(
        self,
        program: str | Sequence[str],
        dest: Path,
        git_args: list[str],
        *,
        writes: bool,
        name: str | None = None,
        interactive: bool = False,
    ) -> list[str]:
        """The one docker argv every containerized git call here runs.

        Its own method since T35, because the streamed clone
        (`_streamed_capture()`) must run the SAME container as the buffered one:
        the mount, the label, the hardening and the untrusted-repo flags are the
        decisions `_capture()`'s docstring spends two hundred lines justifying,
        and a second spelling of them is a second security posture nobody
        reviewed.
        """
        label = ""
        hardening: list[str] = []
        untrusted: list[str] = []
        if writes:
            enforcing = self._ask_selinux()
            label = platform.bind_label(
                enforcing=enforcing,
                fs_type=self._ask_filesystem(dest) if enforcing is True else None,
            )
        else:
            label = ":ro"
            hardening = [
                *platform.label_disable_args(enforcing=self._ask_selinux()),
                *_READ_ONLY_CONTAINER_ARGS,
            ]
            untrusted = _UNTRUSTED_REPO_ARGS
        launcher = [program] if isinstance(program, str) else list(program)
        mount = dest if self.wsl_distro is None else self._in_distro(dest)
        return [
            *launcher,
            "run",
            "--rm",
            *(["-i"] if interactive else []),
            *(["--name", name] if name is not None else []),
            *hardening,
            "-v",
            f"{mount}:/git{label}",
            # State the working directory rather than inheriting the image's.
            # `image` is a public field, so an override would otherwise clone
            # into the wrong place — silently, since `.` would resolve
            # somewhere inside the container instead of the bind mount.
            "-w",
            "/git",
            *self._user_args_for(dest),
            self.image,
            *untrusted,
            *_LINE_ENDING_ARGS,
            *_HTTP_VERSION_ARGS,
            *git_args,
        ]

    def clone_lines(self, spec: CloneSpec, *, stage: str = "clone") -> Iterator[str]:
        """`clone()`, streamed — and `run_attached()` was not what could carry it.

        **`docker run` passes the container's stderr straight through to the
        client's**, so the streaming question here is the same one `RunnerGit`
        answers: read the client's two pipes live and split on carriage returns.
        `docker.run_attached()` cannot do it — it is `runner.stream()`
        underneath, which withholds stderr until the child exits, and its
        `merge_stderr` puts both pipes in one without cutting at `\r`. So this
        goes through `runner.stream_progress()` with the argv `_capture()`
        builds, rather than through `docker.py`: the container is identical, and
        `docker.py` would have had to learn about git's carriage returns to
        change nothing else.

        The env `_capture()` passes is not passed here and is not missed:
        `_no_prompt_env()` configures the DOCKER CLIENT's environment, and
        `docker run` forwards nothing of it into the container without `-e`, so
        the git that might have prompted never saw those variables on this path
        either.

        Every refusal `clone()` makes is made here in the same order, including
        the two fallbacks to host git and the fresh-mount retry — see
        `_clone_with_mount_race_retry()` for the measurement behind that retry.
        A fallback that has already yielded some fragments keeps them: what the
        panel shows is the container's attempt, then the host clone's progress,
        which is what happened.
        """
        if (spec.dest / ".git").is_dir():
            try:
                # No depth, for `clone()`'s T149 reason: a depth writes a graft
                # before the reset, and a failed reset then strands the clone.
                yield from self._streamed_capture(
                    spec.dest,
                    ["fetch", "--progress", "origin", _fetch_ref(spec.branch)],
                    stage=stage,
                )
                if _resets_to_the_tip(spec):
                    self._run(spec, ["reset", "--hard", "FETCH_HEAD"])
            except GitError as exc:
                if _falls_back(exc) and self._host_git_may_redo(exc):
                    logger.warning(
                        f"containerized git update failed in {spec.dest} ({exc}); "
                        "falling back to host git"
                    )
                    yield from RunnerGit().clone_lines(spec, stage=stage)
                    return
                raise
            yield from self._pin_lines(spec, stage)
            return
        self.clone(spec, clear_only=True)
        if spec.sparse_exclude:
            try:
                yield from self._streamed_clone_with_mount_race_retry(
                    spec, [*_excluding_clone_args(spec, progress=True), spec.url, "."], stage=stage
                )
            except GitError as exc:
                if _falls_back(exc) and self._host_git_may_redo(exc):
                    logger.warning(
                        f"containerized git clone failed in {spec.dest} ({exc}); "
                        "falling back to host git"
                    )
                    yield from RunnerGit().clone_lines(spec, stage=stage)
                    return
                raise
            self._run(spec, _sparse_exclude_set_args(spec))
            if spec.rev is None:
                yield from self._streamed_capture(
                    spec.dest, ["checkout", "--progress"], stage=stage
                )
                return
            fetch, checkout = _pin_args(spec, in_place=False)
            yield from self._streamed_capture(spec.dest, _with_progress(fetch), stage=stage)
            yield from self._streamed_capture(
                spec.dest, _checkout_with_progress(checkout), stage=stage
            )
            return
        argv = [
            "clone",
            "--progress",
            *_LINE_ENDING_CONFIG,
            *_HTTP_VERSION_CONFIG,
            *_depth_args(spec.depth),
        ]
        if spec.branch:
            argv += ["--branch", spec.branch]
        if spec.sparse_path is not None:
            argv += ["--filter=blob:none", "--sparse"]
        try:
            yield from self._streamed_clone_with_mount_race_retry(
                spec, [*argv, spec.url, "."], stage=stage
            )
        except GitError as exc:
            if _falls_back(exc) and self._host_git_may_redo(exc):
                logger.warning(
                    f"containerized git clone failed in {spec.dest} ({exc}); "
                    "falling back to host git"
                )
                yield from RunnerGit().clone_lines(spec, stage=stage)
                return
            raise
        if spec.sparse_path is not None:
            # --no-cone, for the measured reason `clone()` gives: cone mode
            # materialises a different tree than `RunnerGit` produces.
            self._run(spec, ["sparse-checkout", "set", "--no-cone", spec.sparse_path.rstrip("/")])
        self._pin(spec, in_place=False)

    def _streamed_clone_with_mount_race_retry(
        self, spec: CloneSpec, git_args: list[str], *, stage: str
    ) -> Iterator[str]:
        """`_clone_with_mount_race_retry()` for the streamed clone; same narrow shape."""
        try:
            yield from self._streamed_capture(spec.dest, git_args, stage=stage)
        except GitError as exc:
            # Never again over a container that could not be removed (Codex review).
            if isinstance(exc, GitContainerLeft) or not _is_fresh_mount_race(str(exc)):
                raise
            logger.warning(
                f"containerized git clone hit the fresh-mount race in {spec.dest} ({exc}); "
                "retrying once before falling back to host git"
            )
            yield from self._streamed_capture(spec.dest, git_args, stage=stage)

    def _streamed_capture(self, dest: Path, git_args: list[str], *, stage: str) -> Iterator[str]:
        """One containerized `git` invocation, read live. `_capture()`'s writer container.

        **Named, so a Stop can end the container and not only the CLI (T240).**
        A Stop ends the docker CLI this thread started (`runner.end_streams_started_on()`),
        and on Docker Desktop nothing passes that on: the container went on
        cloning as an orphan for minutes after the run had moved on (yulon-win11,
        2026-10-04). So when the stream was stopped, or abandoned, the container
        is killed and removed by its name (`_end_container()`).

        **Created, then started (T321)**, as `docker.run_container()` does and for
        its reason (`container_end`'s module docstring): `docker create` runs to its
        end before anything can be stopped, then `docker start -a <name>` is the
        stream a Stop ends. A Stop pressed during the create finds no stream to
        end; the log panel, which reads its Stop between lines, closes this on
        the start's first line (git says "Cloning into" at once), and the
        container it ends is one known to exist.
        """
        launcher = self._launcher()
        name = f"yulon-git-{uuid.uuid4().hex[:12]}"
        argv = self._argv(launcher, dest, git_args, writes=True, name=name)
        create = ["create", *argv[len(launcher) + 1 :]]
        logger.info(
            f"containerized git (streamed): `{' '.join(create)}`, then `start -a {name}`, "
            f"into {dest}"
        )
        ident = threading.get_ident()
        stops = runner.stops_sent_to(ident)
        try:
            made, refused_late = container_end.create(launcher, create, name, what="clone")
        except OSError as exc:
            # The docker CLI gone from under the cached path: `_capture()`'s sentence.
            raise GitError(platform.DOCKER_CLI_MISSING_HELP) from exc
        except BaseException:
            # Taken away mid-create: the CLI was ended, so the daemon may still make it.
            container_end.end_container(launcher, name, what="clone")
            raise
        if runner.stops_sent_to(ident) != stops:
            # The panel's Stop came during the create and found no stream to end.
            # In an install the panel drains instead of closing this, and nothing
            # here reads the install's cancel, so the clone would run to its end --
            # or, had the create failed, fall back to host git (cold review).
            # A create that timed out was already ended by `create()`, and what it
            # could not remove comes back as `refused_late` (Codex review).
            refused = self._end_container(launcher, name) if made.returncode == 0 else refused_late
            if refused is not None:
                yield container_left_line(name, dest, refused)
            raise GitStopped(f"the clone into {dest} was stopped before it started.")
        if made.returncode != 0:
            # Nothing was started. A create that timed out had its late container
            # looked for and removed by `create()`; one it could not remove may
            # still clone into `dest`, so it is said, and host git is not started.
            said = (made.stderr or made.stdout).strip() or "no answer"
            if refused_late is not None:
                yield container_left_line(name, dest, refused_late, stopped=False)
                # Only a create that timed out hands back a refusal: a daemon that
                # hangs, which hung the `rm -f` too (cold review), so it says what helps.
                raise GitContainerLeft(
                    f"docker create exited {made.returncode}: {said}; its container {name} "
                    "could not be removed. Docker did not answer in time: restart Docker, "
                    "then try again."
                )
            raise GitError(f"docker create exited {made.returncode}: {said}")
        try:
            with closing(
                _streamed_git(
                    [*launcher, "start", "-a", name], stage=stage, env=self._docker_git_env()
                )
            ) as lines:
                for line in lines:
                    if runner.stops_sent_to(ident) != stops:
                        # A Stop sent after the check above but before `start -a`
                        # had a process ended nothing; it is heard here instead.
                        raise GitStopped(f"the clone into {dest} was stopped.")
                    yield line
        except GitStopped:
            refused = self._end_container(launcher, name)
            if refused is not None:
                # The run still ends as a Stop, but not as a clean one: the
                # container may still be writing into the folder, and this line
                # is the only place the player can learn its name (Codex
                # adversarial review).
                yield container_left_line(name, dest, refused)
            raise
        except GeneratorExit:
            # Nothing may be yielded on the way out of a closed generator.
            self._end_container(launcher, name)
            raise
        except GitError as exc:
            # Codex review round 3: `--rm` acts on a container that ran, and one the
            # daemon would not start stays created. It is removed before anything
            # answers this failure with host git; one that ran and failed is gone.
            refused = self._end_container(launcher, name)
            if refused is not None:
                yield container_left_line(name, dest, refused, stopped=False)
                raise GitContainerLeft(f"{exc}; its container {name} could not be removed") from exc
            # The docker CLI's own absence, arriving from `Popen` rather than
            # from `docker_program()`: the resolution cache pins a hit for the
            # life of the process, so Docker uninstalled or self-updated while
            # the launcher is open leaves that path aimed at a file that is
            # gone. `_capture()` has the same two roads to one sentence.
            if "could not be started" in str(exc):
                raise GitError(platform.DOCKER_CLI_MISSING_HELP) from exc
            raise

    @staticmethod
    def _end_container(launcher: Sequence[str], name: str) -> str | None:
        """Kill the clone container `name` and remove it (T240): `container_end.end_container()`.

        Never raises; None once it is gone, or why it could not be removed. The
        recipe is shared with the extraction tools' containers (T303); the
        container was created before it started (T321), so "gone" is final.
        """
        return container_end.end_container(launcher, name, what="clone", created=True)

    @staticmethod
    def _user_args() -> list[str]:
        """`platform.container_user_args()` — the policy lives there, not here.

        The rule is the class docstring's, and the line that used to be here
        did not obey it. `hasattr(os, "getuid")` is a test for WINDOWS wearing
        the name of a test for Docker Desktop: macOS has `os.getuid`, so every
        Mac was handed a `--user` — and a `--user` overrides the very
        file-sharing mapping the docstring relies on to make the flag
        unnecessary there. The tester's container saw the bind mount as
        `root:root` (2026-08-27), so git running as 501 could not create
        `.git`.

        `docker.run_container()` (7.3) needs the same three lines, so they now
        live once, in `platform`, and this asks rather than decides.

        `platform.detect` is handed over explicitly even though it is also the
        parameter's default: a default is bound when `platform` is imported, so
        the seam would be dead — a test replacing `platform.detect` would keep
        getting the real host's answer, and `test_docker_desktop_never_gets_a_user_flag`
        would silently stop exercising macOS on a Windows dev box. That is the
        same shape of blind spot the `hasattr` had.
        """
        return platform.container_user_args(platform_id=platform.detect)
