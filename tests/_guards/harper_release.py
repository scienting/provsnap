# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Harper's language server, at the release that the project pins.

The editor and the grammar gate run `harper-ls` from Harper's own releases on
GitHub, because the conda-forge recipe stopped at 2.0.0 while Harper went on
to 3.x (ADR 0050). `tests/_guards/harper.toml` pins one release: its version,
and for each platform that pixi supports, the SHA-256 digests of the
`harper-ls` archive and of the server inside it. On Linux that is the static
build, which runs on any distribution, NixOS included. The first run on a
machine downloads the archive, checks both digests, and keeps the server in
the user's cache, where later runs, other worktrees, and other clones find
it. Each run checks the cached server's digest again before it starts it, and
downloads the archive again if the server has changed.

Setting `HARPER_LS` to a `harper-ls` runs that one instead, to try a release
before it is pinned, with a warning when its version is not the pinned one.
`pixi run harper-update` pins the latest release, or the one that it names:
it checks each archive against the digest that GitHub publishes for it, and
records the digest of the server inside.
"""

import argparse
import contextlib
import hashlib
import http.client
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, override

PIN = Path(__file__).with_name("harper.toml")
"""The file that pins Harper's release."""

OVERRIDE = "HARPER_LS"
"""The environment variable that names a `harper-ls` to run instead."""

TARGETS = {
    ("Linux", "x86_64"): "x86_64-unknown-linux-musl",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Darwin", "arm64"): "aarch64-apple-darwin",
}
"""Harper's build for each system and machine that pixi supports.

The keys are what `platform.system` and `platform.machine` return on the
`linux-64`, `osx-64`, and `osx-arm64` platforms of `pixi.toml`.
"""

RELEASES = "https://github.com/Automattic/harper/releases"
"""Where Harper publishes its releases."""

API = "https://api.github.com/repos/Automattic/harper/releases"
"""Where GitHub describes Harper's releases, with their archives' digests."""

LIMIT = 64 * 1024 * 1024
"""The most bytes that one download may hold."""

Download = Callable[[str], bytes]
"""A function that returns the bytes at an HTTPS URL."""

_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_AGENT = "provsnap-grammar-gate"
_ARCHIVES = "archive-sha256"
_SERVERS = "server-sha256"
_HEADER = """\
# The release of Harper's language server that the editor and the grammar gate
# run (ADR 0050). For each platform that pixi supports, it gives the SHA-256
# digests of the release's archive and of the server inside it.
# `pixi run harper-update` writes this file.
"""


class HarperError(RuntimeError):
    """Harper's language server cannot be pinned, found, or downloaded."""


@dataclass(frozen=True)
class Pin:
    """A release of Harper, as `harper.toml` pins it.

    Attributes:
        version: The release's version, such as `3.3.0`.
        archives: The SHA-256 digest of each build's archive, in hex, by
            Harper's name for the build.
        servers: The SHA-256 digest of the `harper-ls` in each build's
            archive, in hex, by Harper's name for the build.
    """

    version: str
    archives: dict[str, str]
    servers: dict[str, str]


def _digests(table: object, name: str) -> dict[str, str]:
    # A table of digests for every build, or an error that names the table.
    builds = set(TARGETS.values())
    if (
        not isinstance(table, dict)
        or set(table) != builds
        or not all(isinstance(d, str) and _DIGEST.fullmatch(d) for d in table.values())
    ):
        names = ", ".join(sorted(builds))
        msg = f"{PIN.name} must give a SHA-256 digest in hex in {name} for {names}"
        raise HarperError(msg)
    return dict(table)


def parse_pin(text: str) -> Pin:
    """Read the text of `harper.toml`.

    Args:
        text: The text.

    Returns:
        The release that it pins.

    Raises:
        HarperError: If it does not pin one release with both digests for
            each build in `TARGETS`.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        msg = f"{PIN.name} is not TOML: {error}"
        raise HarperError(msg) from error
    version = data.get("version")
    if (
        set(data) != {"version", _ARCHIVES, _SERVERS}
        or not isinstance(version, str)
        or not _VERSION.fullmatch(version)
    ):
        msg = (
            f"{PIN.name} must hold a version, such as 3.3.0, "
            f"and the tables {_ARCHIVES} and {_SERVERS}"
        )
        raise HarperError(msg)
    archives = _digests(data[_ARCHIVES], _ARCHIVES)
    return Pin(version, archives, _digests(data[_SERVERS], _SERVERS))


def render_pin(pin: Pin) -> str:
    """Write the text of `harper.toml`.

    Args:
        pin: The release to pin.

    Returns:
        The text, which `parse_pin` reads back as the same release.
    """
    lines = [_HEADER, f'version = "{pin.version}"']
    for name, table in ((_ARCHIVES, pin.archives), (_SERVERS, pin.servers)):
        lines += ["", f"[{name}]"]
        lines += [f'{build} = "{table[build]}"' for build in TARGETS.values()]
    return "\n".join(lines) + "\n"


def read_pin(path: Path | None = None) -> Pin:
    """Read the pinned release.

    Args:
        path: The pin file; by default, `PIN`.

    Returns:
        The release that it pins.

    Raises:
        HarperError: If the file cannot be read or does not pin a release.
    """
    path = path or PIN
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        msg = f"cannot read {path}: {error}"
        raise HarperError(msg) from error
    return parse_pin(text)


def target(system: str | None = None, machine: str | None = None) -> str:
    """Return Harper's name for the build that runs here.

    Args:
        system: The operating system; by default, this one.
        machine: The processor; by default, this one.

    Returns:
        The build's name, such as `x86_64-unknown-linux-musl`.

    Raises:
        HarperError: If the project pins no build for this platform.
    """
    system = system or platform.system()
    machine = machine or platform.machine()
    try:
        return TARGETS[system, machine]
    except KeyError:
        msg = (
            f"the pinned Harper has no build for {system} on {machine}; "
            f"set {OVERRIDE} to a harper-ls"
        )
        raise HarperError(msg) from None


def cache_dir(environ: Mapping[str, str], system: str | None = None) -> Path:
    """Return the directory that keeps the downloaded servers.

    Args:
        environ: The environment, whose `HOME` names the home directory and
            whose `XDG_CACHE_HOME`, if absolute, names the cache on Linux.
        system: The operating system; by default, this one.

    Returns:
        A directory in the user's cache.
    """
    named = environ.get("HOME", "")
    home = Path(named) if named else Path.home()
    if (system or platform.system()) == "Darwin":
        base = home / "Library" / "Caches"
    else:
        # The base directory specification ignores a relative `XDG_CACHE_HOME`.
        chosen = Path(environ.get("XDG_CACHE_HOME") or ".")
        base = chosen if chosen.is_absolute() else home / ".cache"
    return base / "provsnap" / "harper-ls"


def archive_url(version: str, build: str) -> str:
    """Return where a release publishes a build of `harper-ls`.

    Args:
        version: The release's version.
        build: Harper's name for the build.

    Returns:
        The URL of its archive.
    """
    return f"{RELEASES}/download/v{version}/harper-ls-{build}.tar.gz"


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to another HTTPS URL."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Refuse a redirect away from HTTPS.

        Args:
            req: The request that was redirected.
            fp: The response.
            code: Its status.
            msg: Its reason.
            headers: Its headers.
            newurl: Where it redirects.

        Returns:
            The request to the new URL.

        Raises:
            HarperError: If the new URL is not HTTPS.
        """
        if not newurl.startswith("https://"):
            message = f"{req.full_url} redirects to {newurl}, which is not HTTPS"
            raise HarperError(message)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def opener() -> urllib.request.OpenerDirector:
    """Build the opener that downloads, which follows only HTTPS redirects.

    Returns:
        An opener with `HttpsOnly` in place of the default redirect handler.
    """
    return urllib.request.build_opener(HttpsOnly)


def fetch(url: str) -> bytes:
    """Download a file over HTTPS.

    Args:
        url: Its URL.

    Returns:
        Its bytes.

    Raises:
        HarperError: If the URL, or one it redirects to, is not HTTPS, the
            download fails, or the file is larger than `LIMIT`.
    """
    if not url.startswith("https://"):
        msg = f"{url} is not an HTTPS URL"
        raise HarperError(msg)
    request = urllib.request.Request(url, headers={"User-Agent": _AGENT})  # noqa: S310 - the scheme is checked above, and HttpsOnly checks each redirect's
    try:
        with opener().open(request, timeout=60) as response:
            return read_limited(response, url)
    except (OSError, http.client.HTTPException) as error:
        msg = f"cannot download {url}: {error}"
        raise HarperError(msg) from error


def read_limited(stream: IO[bytes], url: str) -> bytes:
    """Read a download, refusing one larger than `LIMIT`.

    Args:
        stream: The download.
        url: Where it comes from, for the message.

    Returns:
        Its bytes.

    Raises:
        HarperError: If it holds more than `LIMIT` bytes.
    """
    data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        msg = f"{url} holds more than {LIMIT} bytes"
        raise HarperError(msg)
    return data


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(path: Path) -> str | None:
    """Return the SHA-256 digest of a file.

    Args:
        path: The file.

    Returns:
        Its digest in hex, or None if it cannot be read as a file.
    """
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None


def server_in(archive: bytes, url: str) -> bytes:
    """Take the `harper-ls` out of a release's archive.

    Args:
        archive: The archive, a gzipped tar file.
        url: Where it comes from, for the message.

    Returns:
        The bytes of the first regular file named `harper-ls` in it.

    Raises:
        HarperError: If the archive is not a gzipped tar file or holds no
            such file.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            for member in tar:
                if member.isfile() and PurePosixPath(member.name).name == "harper-ls":
                    stream = tar.extractfile(member)
                    # A regular file always has a stream.
                    assert stream is not None
                    return stream.read()
    except (tarfile.TarError, OSError, EOFError) as error:
        msg = f"{url} is not a gzipped tar archive: {error}"
        raise HarperError(msg) from error
    msg = f"{url} holds no harper-ls"
    raise HarperError(msg)


def _write(path: Path, content: bytes, mode: int) -> None:
    # Write a file whole or not at all, through a temporary file beside it
    # that is on disk before it takes the file's name.
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    written = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as part:
            part.write(content)
            part.flush()
            os.fsync(part.fileno())
        written.chmod(mode)
        written.replace(path)
    except BaseException:
        written.unlink(missing_ok=True)
        raise


def install(
    pin: Pin, build: str, cache: Path, download: Download | None = None
) -> Path:
    """Return the pinned server for a build, downloading it if need be.

    A server in the cache is used only if its digest is the pinned one; a
    missing, changed, or damaged one is replaced, with a line on standard
    error for one that was there. A downloaded archive's
    digest, and that of the server inside it, are checked before anything
    is written. The server appears in the cache whole or not at all, so runs
    that download it at once do not see each other's half-written file.

    Args:
        pin: The pinned release.
        build: Harper's name for the build.
        cache: The directory that keeps the downloaded servers.
        download: The function that downloads the archive; by default,
            `fetch`.

    Returns:
        The path of the server.

    Raises:
        HarperError: If the archive cannot be downloaded, its digest or that
            of its server is not the pinned one, it holds no server, or the
            cache cannot be written or cannot hold a program that runs.
    """
    expected = pin.servers[build]
    server = cache / f"{pin.version}-{build}-{expected[:16]}" / "harper-ls"
    cached = digest_of(server)
    if cached == expected:
        return _runnable(server)
    if cached is not None:
        sys.stderr.write(
            f"harper: replacing {server}, whose SHA-256 digest is not the pinned one\n"
        )
    url = archive_url(pin.version, build)
    archive = (download or fetch)(url)
    found = _sha256(archive)
    if found != pin.archives[build]:
        pinned = pin.archives[build]
        msg = f"{url} has the SHA-256 digest {found}, not the pinned {pinned}"
        raise HarperError(msg)
    content = server_in(archive, url)
    found = _sha256(content)
    if found != expected:
        msg = (
            f"the harper-ls in {url} has the SHA-256 digest {found}, "
            f"not the pinned {expected}"
        )
        raise HarperError(msg)
    try:
        server.parent.mkdir(parents=True, exist_ok=True)
        _write(server, content, 0o755)
    except OSError as error:
        msg = f"cannot keep harper-ls in {cache}: {error}"
        raise HarperError(msg) from error
    return _runnable(server)


def _runnable(server: Path) -> Path:
    # The server, executable: a lost execute bit is put back, and a cache
    # that cannot hold a program that runs, such as one mounted `noexec`, is
    # an error that says what to do.
    if not os.access(server, os.X_OK):
        with contextlib.suppress(OSError):
            server.chmod(0o755)
    if not os.access(server, os.X_OK):
        msg = (
            f"{server} cannot be run; set XDG_CACHE_HOME to a folder that can "
            f"hold programs, or {OVERRIDE} to a harper-ls"
        )
        raise HarperError(msg)
    return server


def version_of(server: str) -> str | None:
    """Ask a `harper-ls` for its version.

    Args:
        server: Its path.

    Returns:
        The version that it reports, or None if it reports none.
    """
    try:
        # The contributor's own `harper-ls`, which they named in `HARPER_LS`.
        # It gets no input: the proxy's input is the editor's, which a server
        # that ignored `--version` would otherwise read.
        done = subprocess.run(  # noqa: S603 - see the comment above
            [server, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.fullmatch(r"harper-ls (\S+)\s*", done.stdout)
    return None if match is None else str(match.group(1))


@dataclass(frozen=True)
class Server:
    """The `harper-ls` to run.

    Attributes:
        executable: Its absolute path.
        warning: Why its lints may differ from the pinned release's, if they
            may.
    """

    executable: str
    warning: str | None = None


def resolve(
    environ: Mapping[str, str] | None = None,
    *,
    pin: Pin | None = None,
    cache: Path | None = None,
    download: Download | None = None,
) -> Server:
    """Find the `harper-ls` to run: the one in `HARPER_LS`, or the pinned one.

    Args:
        environ: The environment; by default, this process's.
        pin: The pinned release; by default, the one in `harper.toml`.
        cache: The directory that keeps the downloaded servers; by default,
            one in the user's cache.
        download: The function that downloads the pinned archive; by
            default, `fetch`.

    Returns:
        The server, with a warning if `HARPER_LS` names one whose version is
        not the pinned one.

    Raises:
        HarperError: If `HARPER_LS` names no executable, or the pinned server
            cannot be had.
    """
    environ = os.environ if environ is None else environ
    pin = pin or read_pin()
    # An empty `HARPER_LS`, like an unset one, names nothing.
    if chosen := environ.get(OVERRIDE, ""):
        found = shutil.which(chosen, path=environ.get("PATH"))
        if found is None:
            msg = f"{OVERRIDE} names {chosen}, which is not an executable"
            raise HarperError(msg)
        # Absolute, since the gate starts each proxy in the repository root.
        executable = str(Path(found).absolute())
        version = version_of(executable)
        if version == pin.version:
            return Server(executable)
        named = (
            f"harper-ls {version}"
            if version is not None
            else "a harper-ls of no known version"
        )
        warning = (
            f"{OVERRIDE} names {named}, not the pinned {pin.version}, "
            "so its lints may differ from the gate's on other machines"
        )
        return Server(executable, warning)
    server = install(pin, target(), cache or cache_dir(environ), download)
    return Server(str(server))


def _release(version: str | None, download: Download) -> tuple[str, dict[str, str]]:
    # The version of a release that GitHub describes, and the digest that it
    # publishes for each build's archive.
    url = f"{API}/latest" if version is None else f"{API}/tags/v{version}"
    try:
        release = json.loads(download(url))
    except ValueError as error:
        msg = f"{url} did not return JSON: {error}"
        raise HarperError(msg) from error
    tag = release.get("tag_name") if isinstance(release, dict) else None
    named = re.fullmatch(r"v([0-9]+\.[0-9]+\.[0-9]+)", tag or "")
    if not isinstance(tag, str) or named is None:
        msg = f"{url} names no release such as v3.3.0"
        raise HarperError(msg)
    assets = release.get("assets")
    published = {
        asset.get("name"): asset.get("digest")
        for asset in (assets if isinstance(assets, list) else [])
        if isinstance(asset, dict)
    }
    digests: dict[str, str] = {}
    for build in TARGETS.values():
        name = f"harper-ls-{build}.tar.gz"
        digest = published.get(name)
        found = re.fullmatch(r"sha256:([0-9a-f]{64})", digest or "")
        if not isinstance(digest, str) or found is None:
            msg = f"Harper {tag} publishes no {name} with a SHA-256 digest"
            raise HarperError(msg)
        digests[build] = found.group(1)
    return str(named.group(1)), digests


def update(
    version: str | None = None,
    *,
    path: Path | None = None,
    download: Download | None = None,
) -> str:
    """Pin the latest release of Harper, or the one named.

    Each build's archive is downloaded and checked against the digest that
    GitHub publishes for it, and the digest of the server inside is
    recorded with it. Nothing is downloaded when the pin already holds the
    release's version and archive digests.

    Args:
        version: The release to pin, such as `3.3.0`; by default, the latest.
        path: The pin file; by default, `PIN`.
        download: The function that downloads from GitHub; by default,
            `fetch`.

    Returns:
        What changed, in a sentence for the terminal.

    Raises:
        HarperError: If the version is malformed, GitHub does not describe
            the release, or the release lacks an archive, its digest, or a
            server for a build in `TARGETS`.
    """
    if version is not None and not _VERSION.fullmatch(version):
        msg = f"{version} is not a version such as 3.3.0"
        raise HarperError(msg)
    path = path or PIN
    download = download or fetch
    pinned, archives = _release(version, download)
    try:
        old = read_pin(path)
    except HarperError:
        old = None
    if old is not None and (old.version, old.archives) == (pinned, archives):
        return f"Harper {pinned} is pinned already"
    servers: dict[str, str] = {}
    for build, digest in archives.items():
        url = archive_url(pinned, build)
        archive = download(url)
        found = _sha256(archive)
        if found != digest:
            msg = (
                f"{url} has the SHA-256 digest {found}, "
                f"not the {digest} that GitHub publishes"
            )
            raise HarperError(msg)
        servers[build] = _sha256(server_in(archive, url))
    pin = Pin(pinned, archives, servers)
    _write(path, render_pin(pin).encode(), 0o644)
    if old is None:
        return f"pinned Harper {pin.version}"
    return f"pinned Harper {pin.version}, in place of {old.version}"


def main(argv: Sequence[str] | None = None) -> int:
    """Pin a release of Harper from the command line.

    Args:
        argv: The command-line arguments, without the program name.

    Returns:
        The exit status: 0 if the release is pinned, 1 otherwise.
    """
    parser = argparse.ArgumentParser(
        prog="pixi run harper-update",
        description="Pin the latest release of Harper's language server, or VERSION.",
    )
    parser.add_argument("version", nargs="?", metavar="VERSION")
    version = parser.parse_args(argv).version
    try:
        sys.stdout.write(f"harper: {update(version)}\n")
    except HarperError as error:
        sys.stderr.write(f"harper: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
