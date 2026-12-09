# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Self-tests for the pinned Harper in `tests/_guards/harper_release.py`.

Nothing here reaches GitHub: each download is a fake that serves an archive
or a release built in the test, and the one real download goes to a closed
port on loopback.
"""

import hashlib
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest

from _guards import harper_release
from _guards.harper_release import (
    PIN,
    TARGETS,
    HarperError,
    HttpsOnly,
    Pin,
    Server,
    archive_url,
    cache_dir,
    digest_of,
    fetch,
    install,
    parse_pin,
    read_limited,
    read_pin,
    render_pin,
    resolve,
    target,
    update,
    version_of,
)
from fault.server import environment_with_paths, installs_the_guard

TESTS = Path(harper_release.__file__).resolve().parent.parent
"""The tests' directory, which holds `_guards`."""

_SERVER = b"#!/bin/sh\necho harper-ls 1.2.3\n"
_DIGEST = "ab" * 32
_OTHER = "cd" * 32
_BUILD = "x86_64-apple-darwin"


def _archive(members: dict[str, bytes | None]) -> bytes:
    # A gzipped tar archive; a member without bytes is a directory.
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pin(archive: bytes, version: str = "1.2.3", server: bytes = _SERVER) -> Pin:
    builds = TARGETS.values()
    return Pin(
        version,
        dict.fromkeys(builds, _sha256(archive)),
        dict.fromkeys(builds, _sha256(server)),
    )


def _flat(version: str = "3.3.0") -> Pin:
    builds = TARGETS.values()
    return Pin(version, dict.fromkeys(builds, _DIGEST), dict.fromkeys(builds, _OTHER))


def _serving(data: bytes, asked: list[str]) -> Callable[[str], bytes]:
    def download(url: str) -> bytes:
        asked.append(url)
        return data

    return download


def _refusing(url: str) -> bytes:
    msg = f"no download expected, but asked for {url}"
    raise AssertionError(msg)


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def test_the_committed_pin_is_what_harper_update_writes() -> None:
    """`harper.toml` pins one release, with both digests for each platform of pixi."""
    pin = read_pin()
    assert set(pin.archives) == set(pin.servers) == set(TARGETS.values())
    assert PIN.read_text(encoding="utf-8") == render_pin(pin)


def test_a_pin_round_trips_through_its_text() -> None:
    """What `render_pin` writes, `parse_pin` reads back."""
    assert parse_pin(render_pin(_flat("9.8.7"))) == _flat("9.8.7")


_GOOD = render_pin(_flat("1.2.3"))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("version = ", "is not TOML"),
        (_GOOD.replace('version = "1.2.3"', ""), "must hold a version"),
        (_GOOD.replace('"1.2.3"', '"1.2"'), "must hold a version"),
        (_GOOD.replace('"1.2.3"', "3"), "must hold a version"),
        ("other = 1\n" + _GOOD, "must hold a version"),
        (_GOOD.split("[server-sha256]")[0], "must hold a version"),
        (
            _GOOD.replace("x86_64-apple-darwin", "x86_64-pc-windows-msvc", 1),
            "in archive-sha256 for",
        ),
        (_GOOD.replace(_DIGEST, _DIGEST.upper(), 1), "in archive-sha256 for"),
        (_GOOD.replace(_OTHER, "cd", 1), "in server-sha256 for"),
        (
            _GOOD.split("[archive-sha256]")[0]
            + "archive-sha256 = 1\n[server-sha256]"
            + _GOOD.split("[server-sha256]")[1],
            "in archive-sha256 for",
        ),
    ],
)
def test_a_malformed_pin_is_refused(text: str, message: str) -> None:
    """Each version and digest must be well formed, and every build present."""
    with pytest.raises(HarperError, match=message):
        parse_pin(text)


def test_a_missing_pin_is_an_error(tmp_path: Path) -> None:
    """The message names the file that cannot be read."""
    with pytest.raises(HarperError, match="cannot read"):
        read_pin(tmp_path / "harper.toml")


@pytest.mark.parametrize(
    ("system", "machine", "build"),
    [
        ("Linux", "x86_64", "x86_64-unknown-linux-musl"),
        ("Darwin", "x86_64", "x86_64-apple-darwin"),
        ("Darwin", "arm64", "aarch64-apple-darwin"),
    ],
)
def test_each_platform_of_pixi_has_a_build(
    system: str, machine: str, build: str
) -> None:
    """Linux gets the static build, which runs on any distribution."""
    assert target(system, machine) == build


@pytest.mark.parametrize(
    ("system", "machine"), [("Linux", "aarch64"), ("Windows", "AMD64")]
)
def test_another_platform_is_told_to_name_its_own_harper(
    system: str, machine: str
) -> None:
    """Without a pinned build, the message points to `HARPER_LS`."""
    with pytest.raises(
        HarperError, match=f"no build for {system} on {machine}.*HARPER_LS"
    ):
        target(system, machine)


def test_the_cache_follows_each_system_s_convention(tmp_path: Path) -> None:
    """Linux honors an absolute `XDG_CACHE_HOME`; macOS uses `Library/Caches`."""
    home = {"HOME": str(tmp_path)}
    xdg = tmp_path / "xdg"
    assert cache_dir({**home, "XDG_CACHE_HOME": str(xdg)}, "Linux") == (
        xdg / "provsnap/harper-ls"
    )
    expected = tmp_path / ".cache/provsnap/harper-ls"
    assert cache_dir(home, "Linux") == expected
    assert cache_dir({**home, "XDG_CACHE_HOME": "relative"}, "Linux") == expected
    assert cache_dir(home, "Darwin") == tmp_path / "Library/Caches/provsnap/harper-ls"


def test_without_home_the_cache_is_under_the_user_s_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An environment that names no home falls back to this process's."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cache_dir({}, "Linux") == tmp_path / ".cache/provsnap/harper-ls"


def test_an_archive_url_names_the_release_and_the_build() -> None:
    """The URL is the one on Harper's releases page."""
    assert archive_url("3.3.0", "x86_64-apple-darwin") == (
        "https://github.com/Automattic/harper/releases/download/"
        "v3.3.0/harper-ls-x86_64-apple-darwin.tar.gz"
    )


def test_install_downloads_once_and_keeps_an_executable(tmp_path: Path) -> None:
    """The first call downloads and checks the archive; later calls use the cache."""
    archive = _archive({"harper-ls": _SERVER})
    pin = _pin(archive)
    asked: list[str] = []
    server = install(pin, _BUILD, tmp_path, _serving(archive, asked))
    assert asked == [archive_url("1.2.3", _BUILD)]
    assert server.read_bytes() == _SERVER
    assert server.stat().st_mode & stat.S_IXUSR
    assert server.parent.name == f"1.2.3-{_BUILD}-{pin.servers[_BUILD][:16]}"
    assert install(pin, _BUILD, tmp_path, _refusing) == server
    assert sorted(p.name for p in server.parent.iterdir()) == ["harper-ls"]


@pytest.mark.parametrize("cached", [b"", b"#!/bin/sh\necho planted\n"])
def test_a_cached_server_that_has_changed_is_replaced(
    tmp_path: Path, cached: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    """A damaged or planted server never runs: the archive is downloaded again."""
    archive = _archive({"harper-ls": _SERVER})
    pin = _pin(archive)
    first = install(pin, _BUILD, tmp_path, _serving(archive, []))
    first.write_bytes(cached)
    asked: list[str] = []
    assert install(pin, _BUILD, tmp_path, _serving(archive, asked)) == first
    assert asked == [archive_url("1.2.3", _BUILD)]
    assert first.read_bytes() == _SERVER
    assert capsys.readouterr().err == (
        f"harper: replacing {first}, whose SHA-256 digest is not the pinned one\n"
    )


def test_a_cached_server_that_lost_its_execute_bit_gets_it_back(
    tmp_path: Path,
) -> None:
    """A server with the pinned digest is kept, and made executable again."""
    archive = _archive({"harper-ls": _SERVER})
    pin = _pin(archive)
    server = install(pin, _BUILD, tmp_path, _serving(archive, []))
    server.chmod(0o644)
    assert install(pin, _BUILD, tmp_path, _refusing) == server
    assert os.access(server, os.X_OK)


def test_an_archive_with_another_digest_is_refused(tmp_path: Path) -> None:
    """A changed or corrupted archive is never unpacked or kept."""
    archive = _archive({"harper-ls": _SERVER})
    pin = _pin(_archive({"harper-ls": b"other"}))
    with pytest.raises(HarperError, match=r"\.tar\.gz has the SHA-256.*not the pinned"):
        install(pin, _BUILD, tmp_path / "cache", _serving(archive, []))
    assert not (tmp_path / "cache").exists()


def test_a_server_with_another_digest_is_refused(tmp_path: Path) -> None:
    """The server inside a matching archive must match its own pinned digest."""
    archive = _archive({"harper-ls": _SERVER})
    pin = _pin(archive, server=b"another server")
    with pytest.raises(HarperError, match=r"the harper-ls in .* not the pinned"):
        install(pin, _BUILD, tmp_path / "cache", _serving(archive, []))
    assert not (tmp_path / "cache").exists()


@pytest.mark.parametrize(
    ("archive", "message"),
    [
        (_archive({"README.md": b"x"}), "holds no harper-ls"),
        (_archive({"harper-ls": None}), "holds no harper-ls"),
        (b"not an archive", "is not a gzipped tar archive"),
    ],
)
def test_an_archive_without_a_server_is_refused(
    tmp_path: Path, archive: bytes, message: str
) -> None:
    """Only a regular file named `harper-ls` is taken from the archive."""
    with pytest.raises(HarperError, match=message):
        install(_pin(archive), _BUILD, tmp_path, _serving(archive, []))


def test_a_server_found_in_a_subdirectory_is_taken(tmp_path: Path) -> None:
    """A release that nests its server in a directory still works."""
    archive = _archive({"harper": None, "harper/harper-ls": _SERVER})
    server = install(_pin(archive), _BUILD, tmp_path, _serving(archive, []))
    assert server.read_bytes() == _SERVER


def test_a_cache_that_cannot_be_written_is_an_error(tmp_path: Path) -> None:
    """The message names the cache, and no partial file is left behind."""
    archive = _archive({"harper-ls": _SERVER})
    pin = _pin(archive)
    blocked = tmp_path / "file"
    blocked.write_text("x")
    with pytest.raises(HarperError, match="cannot keep harper-ls in"):
        install(pin, _BUILD, blocked, _serving(archive, []))
    occupied = tmp_path / "cache" / f"1.2.3-{_BUILD}-{pin.servers[_BUILD][:16]}"
    (occupied / "harper-ls").mkdir(parents=True)
    with pytest.raises(HarperError, match="cannot keep harper-ls in"):
        install(pin, _BUILD, tmp_path / "cache", _serving(archive, []))
    assert sorted(p.name for p in occupied.iterdir()) == ["harper-ls"]


def test_digest_of_reads_files_only(tmp_path: Path) -> None:
    """A missing file or a directory has no digest."""
    file = tmp_path / "f"
    file.write_bytes(b"abc")
    assert digest_of(file) == _sha256(b"abc")
    assert digest_of(tmp_path / "missing") is None
    assert digest_of(tmp_path) is None


def test_version_of_reads_what_harper_ls_reports(tmp_path: Path) -> None:
    """Anything but `harper-ls VERSION` is no known version."""
    assert version_of(str(_script(tmp_path / "a", "echo harper-ls 3.4.0"))) == "3.4.0"
    assert version_of(str(_script(tmp_path / "b", "echo something else"))) is None
    assert version_of(str(tmp_path / "missing")) is None


def _environment() -> dict[str, str]:
    # This process's environment, with the tests first on the path.
    return environment_with_paths(TESTS)


def test_version_of_gives_the_server_none_of_its_own_input(tmp_path: Path) -> None:
    """A server that reads its input on `--version` cannot take the editor's."""
    reader = _script(
        tmp_path / "reader",
        'if read line; then echo "harper-ls took-$line"; else echo harper-ls 1.0.0; fi',
    )
    code = (
        "from _guards.harper_release import version_of\n"
        f"print(version_of({str(reader)!r}))\n"
        "print(input())\n"
    )
    # This interpreter, whose input holds a line as the editor's would.
    done = subprocess.run(  # noqa: S603 - see the comment above
        [sys.executable, "-c", code],
        input="initialize\n",
        capture_output=True,
        text=True,
        env=_environment(),
        timeout=60,
        check=True,
    )
    assert done.stdout.splitlines() == ["1.0.0", "initialize"]


def test_the_child_keeps_the_network_guard() -> None:
    """The child that reads a version keeps the session's path, with the guard."""
    assert installs_the_guard(_environment())


def test_harper_ls_names_a_server_to_run_instead(tmp_path: Path) -> None:
    """The pinned release runs quietly; another one runs with a warning."""
    pin = _flat("3.3.0")
    same = _script(tmp_path / "same", "echo harper-ls 3.3.0")
    newer = _script(tmp_path / "newer", "echo harper-ls 3.4.0")
    odd = _script(tmp_path / "odd", "echo Harper")
    found = resolve({"HARPER_LS": str(same)}, pin=pin, download=_refusing)
    assert found == Server(str(same))
    found = resolve({"HARPER_LS": str(newer)}, pin=pin, download=_refusing)
    assert found.executable == str(newer)
    assert found.warning == (
        "HARPER_LS names harper-ls 3.4.0, not the pinned 3.3.0, "
        "so its lints may differ from the gate's on other machines"
    )
    found = resolve({"HARPER_LS": str(odd)}, pin=pin, download=_refusing)
    assert found.warning is not None
    assert found.warning.startswith("HARPER_LS names a harper-ls of no known version")


def test_harper_ls_may_name_a_command_on_the_path(tmp_path: Path) -> None:
    """A bare name is looked up on the environment's own PATH."""
    server = _script(tmp_path / "harper-ls", "echo harper-ls 3.3.0")
    environ = {"HARPER_LS": "harper-ls", "PATH": str(tmp_path)}
    assert resolve(environ, pin=_flat(), download=_refusing).executable == str(server)


def test_a_relative_harper_ls_is_made_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate starts its proxies elsewhere, so the path must not depend on here."""
    server = _script(tmp_path / "bin" / "harper-ls", "echo harper-ls 3.3.0")
    monkeypatch.chdir(tmp_path)
    environ = {"HARPER_LS": "bin/harper-ls", "PATH": ""}
    assert resolve(environ, pin=_flat(), download=_refusing).executable == str(server)


def test_harper_ls_that_names_no_executable_is_an_error(tmp_path: Path) -> None:
    """The message repeats what the variable names."""
    missing = tmp_path / "missing"
    with pytest.raises(HarperError, match=f"HARPER_LS names {missing}, which is not"):
        resolve({"HARPER_LS": str(missing)}, pin=_flat(), download=_refusing)


@pytest.mark.parametrize("override", [None, ""])
def test_without_harper_ls_the_pinned_server_runs(
    tmp_path: Path, override: str | None
) -> None:
    """An unset or empty `HARPER_LS` runs the pinned build, from the user's cache."""
    archive = _archive({"harper-ls": _SERVER})
    environ = {"HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "x")}
    if override is not None:
        environ["HARPER_LS"] = override
    found = resolve(environ, pin=_pin(archive), download=_serving(archive, []))
    assert found.warning is None
    assert Path(found.executable).is_relative_to(cache_dir(environ))
    assert Path(found.executable).read_bytes() == _SERVER


def test_fetch_refuses_anything_but_https() -> None:
    """A plain HTTP or file URL is never opened."""
    for url in ("http://example.invalid/x", "file:///etc/passwd"):
        with pytest.raises(HarperError, match="is not an HTTPS URL"):
            fetch(url)


def test_downloads_follow_only_https_redirects() -> None:
    """`fetch` opens with `HttpsOnly`, and with no other redirect handler."""
    redirects = [
        handler
        # `handlers` is not in the typed API, so it is read through `vars`.
        for handler in vars(harper_release.opener())["handlers"]
        if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    assert [type(handler) for handler in redirects] == [HttpsOnly]


def test_a_redirect_must_stay_on_https() -> None:
    """A redirect to plain HTTP is refused; one to HTTPS is followed."""
    handler = HttpsOnly()
    request = urllib.request.Request("https://github.com/a")
    headers = http.client.HTTPMessage()
    with pytest.raises(HarperError, match="redirects to http://b/, which is not HTTPS"):
        handler.redirect_request(
            request, io.BytesIO(), 302, "Found", headers, "http://b/"
        )
    followed = handler.redirect_request(
        request, io.BytesIO(), 302, "Found", headers, "https://c/"
    )
    assert followed is not None
    assert followed.full_url == "https://c/"


def test_a_download_that_fails_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused connection, here to a closed port on loopback, is reported."""
    for proxy in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(proxy, raising=False)
    with pytest.raises(HarperError, match=r"cannot download https://127\.0\.0\.1:9/"):
        fetch("https://127.0.0.1:9/harper-ls.tar.gz")


def test_a_download_larger_than_the_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At most `LIMIT` bytes are read, and more is an error."""
    monkeypatch.setattr(harper_release, "LIMIT", 4)
    assert read_limited(io.BytesIO(b"1234"), "u") == b"1234"
    with pytest.raises(HarperError, match="u holds more than 4 bytes"):
        read_limited(io.BytesIO(b"12345"), "u")


_LATEST = "https://api.github.com/repos/Automattic/harper/releases/latest"


def _github(
    archive: bytes,
    tag: str = "v3.4.0",
    asked: list[str] | None = None,
    changes: dict[str, object] | None = None,
) -> Callable[[str], bytes]:
    # GitHub as `update` sees it: a release whose archives all hold `archive`.
    assets: list[object] = [
        {"name": f"harper-ls-{build}.tar.gz", "digest": f"sha256:{_sha256(archive)}"}
        for build in TARGETS.values()
    ]
    assets.append({"name": "harper-cli-x86_64-unknown-linux-musl.tar.gz"})
    release = json.dumps({"tag_name": tag, "assets": assets, **(changes or {})})

    def download(url: str) -> bytes:
        if asked is not None:
            asked.append(url)
        return archive if url.endswith(".tar.gz") else release.encode()

    return download


def test_update_pins_the_latest_release(tmp_path: Path) -> None:
    """The pin takes the archives' digests from GitHub, and the servers' own."""
    path = tmp_path / "harper.toml"
    path.write_text(render_pin(_flat("3.3.0")))
    archive = _archive({"harper-ls": _SERVER})
    asked: list[str] = []
    message = update(path=path, download=_github(archive, asked=asked))
    assert message == "pinned Harper 3.4.0, in place of 3.3.0"
    assert asked == [_LATEST, *(archive_url("3.4.0", b) for b in TARGETS.values())]
    assert read_pin(path) == _pin(archive, "3.4.0")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["harper.toml"]
    asked.clear()
    assert update(path=path, download=_github(archive, asked=asked)) == (
        "Harper 3.4.0 is pinned already"
    )
    assert asked == [_LATEST]


def test_update_pins_a_named_release(tmp_path: Path) -> None:
    """A version on the command line picks that release, even an older one."""
    path = tmp_path / "harper.toml"
    asked: list[str] = []
    archive = _archive({"harper-ls": _SERVER})
    message = update("3.2.0", path=path, download=_github(archive, "v3.2.0", asked))
    assert message == "pinned Harper 3.2.0"
    assert asked[0] == (
        "https://api.github.com/repos/Automattic/harper/releases/tags/v3.2.0"
    )


def test_update_refuses_an_archive_that_github_s_digest_does_not_match(
    tmp_path: Path,
) -> None:
    """An archive is checked against GitHub's digest before its server is read."""
    github = _github(_archive({"harper-ls": _SERVER}))

    def download(url: str) -> bytes:
        return b"tampered" if url.endswith(".tar.gz") else github(url)

    path = tmp_path / "harper.toml"
    with pytest.raises(HarperError, match=r"not the .* that GitHub publishes"):
        update(path=path, download=download)
    assert not path.exists()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"tag_name": "nightly"}, "names no release"),
        ({"assets": []}, "publishes no harper-ls-"),
        ({"assets": "x"}, "publishes no harper-ls-"),
        (
            {"assets": [{"name": f"harper-ls-{b}.tar.gz"} for b in TARGETS.values()]},
            "publishes no harper-ls-.* with a SHA-256 digest",
        ),
    ],
)
def test_update_refuses_a_release_it_cannot_pin(
    tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    """Nothing is written unless every build has an archive and its digest."""
    path = tmp_path / "harper.toml"
    archive = _archive({"harper-ls": _SERVER})
    with pytest.raises(HarperError, match=message):
        update(path=path, download=_github(archive, changes=changes))
    assert not path.exists()


@pytest.mark.parametrize(
    ("answer", "message"),
    [(b"<html>", "did not return JSON"), (b"[]", "names no release")],
)
def test_update_refuses_an_answer_that_is_not_a_release(
    tmp_path: Path, answer: bytes, message: str
) -> None:
    """GitHub must answer with a release object."""
    with pytest.raises(HarperError, match=message):
        update(path=tmp_path / "harper.toml", download=_serving(answer, []))


def test_update_refuses_a_malformed_version(tmp_path: Path) -> None:
    """A version that is not `X.Y.Z` is refused before GitHub is asked."""
    with pytest.raises(HarperError, match="is not a version such as"):
        update("latest", path=tmp_path / "harper.toml", download=_refusing)


def test_main_pins_a_release_and_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`pixi run harper-update` prints what changed, or why it could not."""
    monkeypatch.setattr(harper_release, "PIN", tmp_path / "harper.toml")
    monkeypatch.setattr(
        harper_release, "fetch", _github(_archive({"harper-ls": _SERVER}))
    )
    assert harper_release.main([]) == 0
    assert capsys.readouterr().out == "harper: pinned Harper 3.4.0\n"
    assert harper_release.main(["3.4"]) == 1
    assert capsys.readouterr().err == "harper: 3.4 is not a version such as 3.3.0\n"
