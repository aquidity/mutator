"""Run mutants in symlink overlays, the way clj-mutate runs its workers.

Each worker is a directory under target/mutation-workers. Project files are
linked in. The file under test is a private copy, so workers can mutate it at
the same time without touching the original tree. The overlay is removed when
the file's mutants finish.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import cache, partial
from pathlib import Path
from queue import Empty, Queue
from threading import Lock
from typing import Callable

from mutator.fork_server import ForkServer, write_source
from mutator.functions import form_spans
from mutator.model import Site
from mutator.runner import Command
from mutator.sites import apply_site

# Build output and the worker tree itself must not be shared. A link to
# ``target`` would point a worker at the directory that contains the worker.
SKIP_LINK = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".idea",
        ".venv",
        "venv",
        "target",
        "dist",
        "build",
        "out",
        "coverage",
        ".metrics",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".clj-kondo",
        ".gradle",
        ".dart_tool",
    }
)

CONFIGS = (
    "deps.edn",
    "bb.edn",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "go.mod",
    "go.sum",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tsconfig.json",
    "Cargo.toml",
    "Cargo.lock",
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "setup.py",
    "conftest.py",
    "requirements.txt",
    "Pipfile",
    "poetry.lock",
)


# Rails finds its root from the real path of config/application.rb, bin/rails and
# test_helper.rb, so a link to them loads the original tree and ignores the mutant.
RAILS_COPIES = ("config", "bin", "test", "Gemfile", "Gemfile.lock", "config.ru")


def _copy_rails(worker: Path, root: Path) -> None:
    for name in RAILS_COPIES:
        source = root / name
        if source.is_dir():
            shutil.copytree(source, worker / name, symlinks=True)
        elif source.is_file():
            shutil.copyfile(source, worker / name)


def _dart_package(root: Path, relative: str) -> Path:
    """The directory of the nearest pubspec.yaml above the source, relative to root."""

    directory = Path(relative).parent
    while directory != Path(".") and not (root / directory / "pubspec.yaml").is_file():
        directory = directory.parent
    return directory


# Flutter resolves the package from the real path of pubspec.yaml and .dart_tool,
# so a link to either would load the original tree and ignore the mutant.
def _copy_dart(worker: Path, root: Path, relative: str) -> None:
    package = _dart_package(root, relative)
    for name in ("pubspec.yaml", ".dart_tool"):
        source = root / package / name
        destination = worker / package / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, symlinks=True)
        elif source.is_file():
            shutil.copyfile(source, destination)


def worker_count(site_count: int, requested: int | None) -> int:
    """The smaller of the sites, the cores, and an explicit --max-workers."""

    processors = os.cpu_count() or 1
    limit = processors if requested is None else requested
    return max(1, min(site_count, processors, limit))


def new_run_dir(root: Path) -> Path:
    directory = root / "target" / "mutation-workers" / f"run-{uuid.uuid4()}"
    directory.mkdir(parents=True)
    return directory


def symlink(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(target.resolve())


def delete_tree(path: Path) -> None:
    """Remove a worker tree without following a link into the real project."""

    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    if path.is_dir():
        for child in list(path.iterdir()):
            delete_tree(child)
        path.rmdir()
        return
    path.unlink()


def _copy_configs(worker: Path, root: Path, relative: str) -> None:
    for name in CONFIGS:
        source = root / name
        if not source.is_file():
            continue
        if name == relative:
            continue
        (worker / name).write_bytes(source.read_bytes())


def _link_children(worker_dir: Path, real_dir: Path, skip: set[str]) -> None:
    if not real_dir.is_dir():
        return
    for child in real_dir.iterdir():
        if child.name in skip or child.name in SKIP_LINK:
            continue
        destination = worker_dir / child.name
        if destination.exists() or destination.is_symlink():
            continue
        symlink(destination, child)


# Node, and Vite in front of it, resolve a relative import from the real path
# of the module. A symlinked test therefore loads the original source.
_SPECIFIER = re.compile(
    r"""(?:from|import|require)\s*\(?\s*['"](\.[^'"]+)['"]""",
)
_EXTENSIONS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


def _specifiers(text: str) -> list[str]:
    found = []
    for match in _SPECIFIER.finditer(text):
        specifier = match.group(1).split("?", 1)[0].split("#", 1)[0]
        if specifier.startswith("."):
            found.append(specifier)
    return found


def _stem(base: Path) -> Path:
    if base.suffix in _EXTENSIONS:
        return Path(str(base)[: -len(base.suffix)])
    return base


def _candidates(directory: Path, specifier: str) -> list[Path]:
    base = directory / specifier
    stem = _stem(base)
    names = [base]
    for ext in _EXTENSIONS:
        names.append(Path(str(stem) + ext))
    for ext in _EXTENSIONS:
        names.append(stem / f"index{ext}")
    return names


def _inside(root: Path, path: Path) -> Path | None:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return root / relative


def _imported_files(importer: Path, root: Path) -> set[Path]:
    try:
        text = importer.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return set()
    found = set()
    for specifier in _specifiers(text):
        for candidate in _candidates(importer.parent, specifier):
            local = _inside(root, candidate)
            if local is not None and local.is_file():
                found.add(local.resolve())
    return found


def _keep_dir(name: str) -> bool:
    return name not in SKIP_LINK and name != "node_modules"


def _source_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if _keep_dir(name)]
        for name in filenames:
            if Path(name).suffix in _EXTENSIONS:
                yield Path(dirpath) / name


def importers_of(root: Path, relative: str) -> set[str]:
    """Modules that reach ``relative`` through a relative import.

    Those modules have to be real files in the worker. A symlink would send
    Node back to the original tree.
    """

    target = (root / relative).resolve()
    reverse: dict[Path, set[Path]] = {}
    for source in _source_files(root):
        for imported in _imported_files(source, root):
            reverse.setdefault(imported, set()).add(source.resolve())
    found: set[Path] = set()
    pending = [target]
    while pending:
        current = pending.pop()
        for importer in reverse.get(current, ()):
            if importer in found or importer == target:
                continue
            found.add(importer)
            pending.append(importer)
    root_resolved = root.resolve()
    return {path.relative_to(root_resolved).as_posix() for path in found}


def _expand_directory(link: Path, real_dir: Path) -> None:
    """Replace a linked directory so a copied module is not written through it."""

    if not real_dir.is_dir():
        return
    link.unlink()
    link.mkdir()
    for child in real_dir.iterdir():
        if child.name in SKIP_LINK:
            continue
        symlink(link / child.name, child)


def _copy_importer(worker: Path, root: Path, relative: str) -> None:
    real = root
    current = worker
    for segment in relative.split("/")[:-1]:
        real = real / segment
        current = current / segment
        if current.is_symlink():
            _expand_directory(current, real)
        elif not current.exists():
            current.mkdir(parents=True)
    destination = worker / relative
    if destination.is_symlink():
        destination.unlink()
    elif destination.exists():
        return
    destination.write_bytes((root / relative).read_bytes())


def _overlay(worker: Path, root: Path, relative: str, original: bytes) -> None:
    """Real directories along the source path. Every sibling is a link."""

    segments = tuple(relative.split("/"))
    for index, _segment in enumerate(segments[:-1]):
        rel_dir = Path(*segments[: index + 1])
        _link_children(worker / rel_dir, root / rel_dir, {segments[index + 1]})
    destination = worker.joinpath(*segments)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(original)


def create_workers(
    base: Path, root: Path, relative: str, original: bytes, count: int
) -> list[Path]:
    created = []
    first = relative.split("/", 1)[0]
    importers = importers_of(root, relative)
    for index in range(count):
        worker = base / f"worker-{index}"
        if relative.endswith(".rb"):
            # config/database.yml names the test database after the checkout directory.
            # The same directory name makes a worker use the project's own test database.
            worker = worker / root.name
        worker.mkdir(parents=True, exist_ok=True)
        if relative.endswith(".rb"):
            _copy_rails(worker, root)
        if relative.endswith(".dart"):
            _copy_dart(worker, root, relative)
        _copy_configs(worker, root, relative)
        _link_children(worker, root, {first})
        _overlay(worker, root, relative, original)
        for importer in importers:
            _copy_importer(worker, root, importer)
        created.append(worker)
    return created


def mapped_cwd(worker: Path, root: Path, cwd: Path) -> Path:
    try:
        relative = cwd.resolve().relative_to(root.resolve())
    except ValueError:
        return worker
    return (worker / relative).resolve()


def _execute(
    directory: Path,
    site: Site,
    root: Path,
    relative: str,
    original: bytes,
    runner,
    command: Command,
    cwd: Path,
    timeout: float,
    file_key: str,
) -> str:
    current = original[site.start : site.end].decode("utf-8")
    if current != site.original:
        print(
            f"Skipped {file_key}:{site.line} {site.description}; source bytes moved",
            file=sys.stderr,
        )
        return "survived"
    destination = directory / relative
    mutated = apply_site(original.decode("utf-8"), site.start, site.end, site.mutant)
    ruby = relative.endswith(".rb")
    write = write_source if ruby else Path.write_bytes
    write(destination, mutated.encode("utf-8"))
    try:
        result = runner.run(command, mapped_cwd(directory, root, cwd), timeout)
    finally:
        write(destination, original)
    if not result.timed_out and result.code == 0:
        return "survived"
    if ruby and _LOST_DATABASE.search(result.output):
        # Not a kill: a kill is carried forward and never run again.
        print(
            f"Counted {file_key}:{site.line} {site.description} as survived; the tests lost the database or disk space",
            file=sys.stderr,
        )
        return "survived"
    return "killed"


# A mutant cannot plausibly cause these, so they never count as a kill.
_LOST_DATABASE = re.compile(
    r"PG::(ConnectionBad|UnableToSend|AdminShutdown|CrashShutdown|TooManyConnections|DiskFull)|"
    r"too many clients|remaining connection slots|No space left on device|"
    r"ActiveRecord::(NoDatabaseError|ConnectionNotEstablished|DatabaseConnectionError|ConnectionFailed)"
)


# A forked child can run short of these where a fresh boot would not, so a normal run decides.
_SHORT = re.compile(r"Too many open files|Address already in use|EADDRINUSE|ActiveRecord::ConnectionTimeoutError")


def _forkable(source: Path, command: Command, cwd: Path) -> bool:
    """True for the tool's own `bin/rails test` of a Ruby file, where one booted process can be forked."""

    return (
        source.suffix == ".rb"
        and hasattr(os, "fork")
        and isinstance(command, list)
        and command[:3] == ["bin/rails", "test", "--fail-fast"]
        and (cwd / "config" / "boot.rb").is_file()
    )


def _fork_server(
    base: Path,
    directory: Path,
    root: Path,
    source: Path,
    original: bytes,
    command: Command,
    cwd: Path,
    file_key: str,
) -> ForkServer:
    forms = form_spans(original.decode("utf-8"), source, root)
    return ForkServer(
        base,
        mapped_cwd(directory, root, cwd),
        directory / source.resolve().relative_to(root.resolve()),
        source.resolve(),
        original,
        command[3:],
        {key: span[:2] for key, span in forms.items()},
        lambda printed: bool(_LOST_DATABASE.search(printed) or _SHORT.search(printed)),
        lambda reason: print(f"Booting Rails for each mutant of {file_key}: {reason}.", file=sys.stderr),
    )


def _drain(
    directory: Path,
    server: ForkServer | None,
    pending: Queue,
    lock: Lock,
    outcomes: dict[str, str],
    root: Path,
    relative: str,
    original: bytes,
    runner,
    command: Command,
    cwd: Path,
    limit: Callable[[], float],
    file_key: str,
) -> None:
    def booting(site: Site) -> str:
        return _execute(directory, site, root, relative, original, runner, command, cwd, limit(), file_key)

    forked: list[Site] = []  # the fork server's kills since the last survivor
    booted = total = 0
    while True:
        try:
            site = pending.get_nowait()
        except Empty:
            break
        if runner.verbose:
            with lock:
                _report(file_key, site)
        total += 1
        status = server.judge(site) if server else None
        if status is None:
            booted += 1
            status = booting(site)
        elif status == "survived":
            forked.clear()
        else:
            forked.append(site)
        with lock:
            outcomes[site.mutation_id] = status
    if server is None or not server.tests:
        return
    # A broken server kills everything. These are not proven until the tests still pass unchanged.
    if forked and not server.still_passes():
        print("Checking the fork server's kills again: the unchanged tests failed there.", file=sys.stderr)
        for site in forked:
            outcomes[site.mutation_id] = booting(site)
        booted += len(forked)
    if booted:
        print(f"{booted} of {total} mutants of {file_key} booted Rails themselves.", file=sys.stderr)


def _report(file_key: str, site: Site) -> None:
    print(f"{file_key}:{site.line} {site.description}", file=sys.stderr)


def _run_all(
    directories: list[Path],
    sites: list[Site],
    outcomes: dict[str, str],
    root: Path,
    relative: str,
    original: bytes,
    runner,
    command: Command,
    cwd: Path,
    limit: Callable[[], float],
    file_key: str,
    server: ForkServer | None = None,
) -> None:
    pending: Queue = Queue()
    for site in sites:
        pending.put(site)
    lock = Lock()
    rest = (pending, lock, outcomes, root, relative, original, runner, command, cwd, limit, file_key)
    if len(directories) == 1:
        # On this thread, so Ctrl-C and SIGTERM reach the running test and stop it.
        _drain(directories[0], server, *rest)
        return
    with ThreadPoolExecutor(max_workers=len(directories)) as pool:
        futures = [pool.submit(_drain, directory, None, *rest) for directory in directories]
        try:
            for future in futures:
                future.result()
        except BaseException:
            # Stopped: the mutants already running finish and no more start.
            with pending.mutex:
                pending.queue.clear()
            raise


class _BaselineFailed(Exception):
    pass


def _unchanged_limit(baseline) -> float:
    """The timeout from an ordinary run of the unchanged tests, which has to pass."""

    timeout = baseline(None)
    if timeout is None:
        raise _BaselineFailed
    return timeout


def run_mutants(
    root: Path,
    source: Path,
    original: bytes,
    sites: list[Site],
    max_workers: int | None,
    runner,
    command: Command,
    cwd: Path,
    timeout: float,
    file_key: str,
    outcomes: dict[str, str],
    baseline=None,
) -> bool:
    """Mutate ``sites`` in parallel overlays of ``root``. The source stays put.

    ``baseline(seconds)`` gives the timeout in place of ``timeout``, or None when
    the unchanged tests fail, which returns False. ``seconds`` is how long a fork
    server took to run them, or None to have the ordinary run made now.
    """

    if not sites:
        return True
    relative = source.resolve().relative_to(root.resolve()).as_posix()
    if max_workers is None and relative.endswith((".rb", ".dart")):
        max_workers = 1  # one Rails boot or Flutter tool state at a time
    count = worker_count(len(sites), max_workers)
    forkable = count == 1 and _forkable(source, command, cwd)
    if baseline and not forkable:
        timeout = baseline(None)
        if timeout is None:
            return False
    base = new_run_dir(root)
    server = None
    try:
        directories = create_workers(base, root, relative, original, count)
        if forkable:
            server = _fork_server(base, directories[0], root, source, original, command, cwd, file_key)
            if baseline:
                timeout = baseline(server.seconds if server.start() else None)
                if timeout is None:
                    return False
            server.timeout = timeout
        limit = lambda: timeout
        if baseline and server and server.tests:
            # The survey is not the ordinary command. Before that judges a mutant, run it once unchanged.
            limit = cache(partial(_unchanged_limit, baseline))
        _run_all(
            directories,
            sites,
            outcomes,
            root,
            relative,
            original,
            runner,
            command,
            cwd,
            limit,
            file_key,
            server,
        )
    except _BaselineFailed:
        return False
    finally:
        if server:
            server.close()
        delete_tree(base)
    return True
