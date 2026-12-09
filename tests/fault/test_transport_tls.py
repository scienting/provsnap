# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""Fault tests of the real transport's TLS trust, `provsnap._net.transport`.

The transport loads every store of trusted certificates itself, from the
environment mapping that it is given, and records which store is in force.
Each route of trust here admits the fault server's test authority on its
own and records its own source: the added CA bundle, `SSL_CERT_FILE`,
`SSL_CERT_DIR`, and both together. The platform's store does not hold the
test authority, so a transport with no route fails, and so does one whose
variable is set in the process alone. A certificate from an authority that
nothing trusts, and one for another name, each fail at once, on one
connection, with `net.tls_failed`.
"""

import os
import ssl
from collections.abc import Mapping
from pathlib import Path

import anyio
import pytest
import truststore
from exact_errors import raises_exactly

from fault.harness import HANG_GUARD, StartServer, eventually, origins_of
from fault.scenarios import Origin, Reply, Route, Scenario, Tls
from fault.server import Certificates, Closer, FaultServer, Handshake
from provsnap._net.errors import NetworkError, SettingUnusableError, TlsFailedError
from provsnap._net.events import TrustSource
from provsnap._net.transport import HttpTransport, ssl_context, trust_source
from provsnap._ports import Method, Request, ResponseClass

CANARY = "canary-tls-0e42"
QUERY = f"/x?api_key={CANARY}"
SHOWN = "/x?api_key=REDACTED"


def _scenario(tls: Tls = Tls.TRUSTED) -> Scenario:
    return Scenario(
        origins=(Origin("main", tls=tls),),
        routes=(Route("main", "GET", QUERY, (Reply(200, body=b"trusted"),)),),
    )


def _transport(
    server: FaultServer, environ: Mapping[str, str], ca_bundle: Path | None
) -> HttpTransport:
    return HttpTransport(
        list(origins_of(server.ports).values()), environ=environ, ca_bundle=ca_bundle
    )


async def _fetch(transport: HttpTransport, server: FaultServer) -> bytes:
    request = Request(
        method=Method.GET,
        url=server.url("main", QUERY),
        response_class=ResponseClass.FILE,
    )
    with anyio.fail_after(HANG_GUARD):
        async with transport, transport.send(request) as response:
            return b"".join([piece async for piece in response.body])


async def _refused(transport: HttpTransport, server: FaultServer) -> NetworkError:
    shown = server.url("main", SHOWN)
    origin = server.url("main", "")
    seen: list[NetworkError] = []
    with raises_exactly(
        TlsFailedError, f'the certificate of {origin} did not verify for "{shown}"'
    ):
        try:
            await _fetch(transport, server)
        except NetworkError as error:
            seen.append(error)
            raise
    (error,) = seen
    return error


async def _one_failed_handshake(server: FaultServer) -> None:
    # The server ends the connection before it logs the end.
    await eventually(
        lambda: (
            [(record.handshake, record.closed_by) for record in server.connections]
            == [(Handshake.FAILED, Closer.CLIENT)]
        )
    )
    assert server.arrivals == ()


# Each route of trust


@pytest.mark.anyio
async def test_the_added_bundle_adds_to_the_default_store(
    fault_server: StartServer, fault_certificates: Certificates
) -> None:
    """The fixtures' own route: the store of OpenSSL, with the test authority added."""
    server = fault_server(_scenario())
    transport = _transport(server, {}, fault_certificates.authority)
    assert await _fetch(transport, server) == b"trusted"
    assert transport.info.trust_source is TrustSource.OPENSSL_DEFAULT
    assert transport.info.ca_bundle_added is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("variables", "source"),
    [
        ({"SSL_CERT_FILE": "authority"}, TrustSource.SSL_CERT_FILE),
        ({"SSL_CERT_DIR": "authority_directory"}, TrustSource.SSL_CERT_DIR),
        (
            {
                "SSL_CERT_FILE": "untrusted_authority",
                "SSL_CERT_DIR": "authority_directory",
            },
            TrustSource.SSL_CERT_FILE_AND_DIR,
        ),
        (
            {"SSL_CERT_FILE": "authority", "SSL_CERT_DIR": "empty"},
            TrustSource.SSL_CERT_FILE_AND_DIR,
        ),
    ],
    ids=["file", "directory", "both-by-the-directory", "both-by-the-file"],
)
async def test_each_variable_in_the_mapping_admits_its_own_store(
    fault_server: StartServer,
    fault_certificates: Certificates,
    tmp_path: Path,
    variables: dict[str, str],
    source: TrustSource,
) -> None:
    """A variable alone trusts the test authority; with both set, both load."""
    paths = {
        "authority": fault_certificates.authority,
        "authority_directory": fault_certificates.authority_directory,
        "untrusted_authority": fault_certificates.untrusted_authority,
        "empty": tmp_path,
    }
    environ = {name: str(paths[value]) for name, value in variables.items()}
    server = fault_server(_scenario())
    transport = _transport(server, environ, None)
    assert await _fetch(transport, server) == b"trusted"
    assert transport.info.trust_source is source
    assert transport.info.ca_bundle_added is False


@pytest.mark.anyio
async def test_the_default_store_does_not_hold_the_test_authority(
    fault_server: StartServer,
) -> None:
    """With no route of its own, the fault server's certificate fails at once."""
    server = fault_server(_scenario())
    transport = _transport(server, {}, None)
    error = await _refused(transport, server)
    assert error.library_error == "ConnectError"
    assert transport.info.trust_source is TrustSource.OPENSSL_DEFAULT
    await _one_failed_handshake(server)


@pytest.mark.anyio
async def test_a_variable_set_in_the_process_alone_changes_nothing(
    fault_server: StartServer,
    fault_certificates: Certificates,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mapping decides: the context never lets OpenSSL read the process."""
    monkeypatch.setenv("SSL_CERT_FILE", str(fault_certificates.authority))
    monkeypatch.setenv("SSL_CERT_DIR", str(fault_certificates.authority_directory))
    server = fault_server(_scenario())
    transport = _transport(server, {}, None)
    assert transport.info.trust_source is TrustSource.OPENSSL_DEFAULT
    await _refused(transport, server)
    await _one_failed_handshake(server)


@pytest.mark.anyio
@pytest.mark.parametrize("tls", [Tls.UNTRUSTED, Tls.WRONG_NAME])
async def test_a_certificate_that_does_not_verify_fails_at_once(
    fault_server: StartServer, fault_certificates: Certificates, tls: Tls
) -> None:
    """An untrusted authority, and a name the certificate lacks: one connection."""
    server = fault_server(_scenario(tls))
    transport = _transport(server, {}, fault_certificates.authority)
    error = await _refused(transport, server)
    assert (error.attempts_used, error.library_error) == (0, "ConnectError")
    assert error.__cause__ is None
    assert error.__context__ is None
    await _one_failed_handshake(server)


# Which store is in force


@pytest.mark.parametrize(
    ("environ", "platform", "source"),
    [
        ({}, "linux", TrustSource.OPENSSL_DEFAULT),
        ({}, "darwin", TrustSource.TRUSTSTORE),
        ({"SSL_CERT_FILE": "/a"}, "darwin", TrustSource.SSL_CERT_FILE),
        ({"SSL_CERT_DIR": "/d"}, "linux", TrustSource.SSL_CERT_DIR),
        (
            {"SSL_CERT_FILE": "/a", "SSL_CERT_DIR": "/d"},
            "darwin",
            TrustSource.SSL_CERT_FILE_AND_DIR,
        ),
        (
            {"SSL_CERT_FILE": "", "SSL_CERT_DIR": ""},
            "linux",
            TrustSource.OPENSSL_DEFAULT,
        ),
        ({"SSL_CERT_FILE": ""}, "darwin", TrustSource.TRUSTSTORE),
        ({"ssl_cert_file": "/a"}, "linux", TrustSource.OPENSSL_DEFAULT),
    ],
)
def test_the_trust_source_is_the_store_in_force(
    environ: dict[str, str], platform: str, source: TrustSource
) -> None:
    """A variable that is set replaces the platform's store; an empty one is unset."""
    assert trust_source(environ, platform=platform) is source


def test_on_macos_the_platform_store_is_read_through_truststore(
    fault_certificates: Certificates,
) -> None:
    """With no variable, the context is the one of `truststore`, and the bundle adds."""
    context, source = ssl_context({}, fault_certificates.authority, platform="darwin")
    assert isinstance(context, truststore.SSLContext)
    assert source is TrustSource.TRUSTSTORE
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, True)


@pytest.mark.parametrize(
    "environ",
    [{}, {"SSL_CERT_FILE": "authority"}, {"SSL_CERT_DIR": "authority_directory"}],
    ids=["default", "file", "directory"],
)
def test_verification_is_never_switched_off(
    fault_certificates: Certificates, environ: dict[str, str]
) -> None:
    """Every route verifies the certificate and the hostname, from TLS 1.2."""
    paths = {
        "authority": fault_certificates.authority,
        "authority_directory": fault_certificates.authority_directory,
    }
    resolved = {name: str(paths[value]) for name, value in environ.items()}
    context, _ = ssl_context(resolved, fault_certificates.authority, platform="linux")
    assert (context.verify_mode, context.check_hostname) == (ssl.CERT_REQUIRED, True)
    assert context.minimum_version is ssl.TLSVersion.TLSv1_2


# Settings that cannot be loaded


def _setting(tmp_path: Path, certificates: Certificates, shape: str) -> Path:
    # A file or directory of the given shape, each under a directory named
    # with the canary, so that a message that showed a path would show it.
    place = tmp_path / CANARY
    place.mkdir()
    not_pem = place / "not-a-certificate.pem"
    not_pem.write_text(f"not a certificate {CANARY}\n", encoding="utf-8")
    shapes = {
        "missing": place / "missing.pem",
        "not-pem": not_pem,
        "a-file": certificates.authority,
        "hashed": place,
    }
    if shape == "hashed":
        (place / "0123abcd.0").write_text("not a certificate\n", encoding="utf-8")
    if shape == "dangling":
        (place / "0123abcd.0").symlink_to(place / "gone.pem")
        return place
    return shapes[shape]


_NO_FILE = "it names no file that can be read"
_NO_CERTIFICATE = "it holds no certificate that loads"
_NO_DIRECTORY = "it names no directory that can be read"
_BAD_ENTRY = "a certificate file in it does not load"


@pytest.mark.parametrize(
    ("setting", "shape", "reason"),
    [
        ("SSL_CERT_FILE", "missing", _NO_FILE),
        ("SSL_CERT_FILE", "not-pem", _NO_CERTIFICATE),
        ("SSL_CERT_DIR", "missing", _NO_DIRECTORY),
        ("SSL_CERT_DIR", "a-file", _NO_DIRECTORY),
        ("SSL_CERT_DIR", "hashed", _BAD_ENTRY),
        ("SSL_CERT_DIR", "dangling", _BAD_ENTRY),
        ("bundle", "missing", _NO_FILE),
        ("bundle", "not-pem", _NO_CERTIFICATE),
    ],
)
def test_a_certificate_setting_that_cannot_be_loaded_fails_when_built(
    tmp_path: Path,
    fault_certificates: Certificates,
    setting: str,
    shape: str,
    reason: str,
) -> None:
    """The error names the setting, and nothing of its value or contents."""
    path = _setting(tmp_path, fault_certificates, shape)
    environ = {} if setting == "bundle" else {setting: str(path)}
    bundle = path if setting == "bundle" else None
    source = "the added CA bundle" if setting == "bundle" else setting
    seen: list[SettingUnusableError] = []
    with raises_exactly(
        SettingUnusableError, f"the certificates in {source} cannot be used: {reason}"
    ):
        try:
            HttpTransport([], environ=environ, ca_bundle=bundle)
        except SettingUnusableError as error:
            seen.append(error)
            raise
    (error,) = seen
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.anyio
@pytest.mark.parametrize("order", ["authority-first", "empty-first", "empty-entries"])
async def test_ssl_cert_dir_may_list_directories_as_openssl_reads_it(
    fault_server: StartServer,
    fault_certificates: Certificates,
    tmp_path: Path,
    order: str,
) -> None:
    """Directories separated as in `PATH`, in any order, with empty entries skipped."""
    authority = str(fault_certificates.authority_directory)
    empty = str(tmp_path)
    listed = {
        "authority-first": [authority, empty],
        "empty-first": [empty, authority],
        "empty-entries": ["", authority, "", empty, ""],
    }[order]
    environ = {"SSL_CERT_DIR": os.pathsep.join(listed)}
    server = fault_server(_scenario())
    transport = _transport(server, environ, None)
    assert await _fetch(transport, server) == b"trusted"
    assert transport.info.trust_source is TrustSource.SSL_CERT_DIR


def test_a_list_that_names_a_missing_directory_cannot_be_used(
    tmp_path: Path, fault_certificates: Certificates
) -> None:
    """One directory that cannot be read refuses the whole setting."""
    listed = [str(fault_certificates.authority_directory), str(tmp_path / CANARY)]
    with raises_exactly(
        SettingUnusableError,
        f"the certificates in SSL_CERT_DIR cannot be used: {_NO_DIRECTORY}",
    ):
        HttpTransport([], environ={"SSL_CERT_DIR": os.pathsep.join(listed)})


def test_a_directory_s_other_files_are_not_read(
    tmp_path: Path, fault_certificates: Certificates
) -> None:
    """Only the files that OpenSSL looks up by hash must load, as it reads no other."""
    directory = tmp_path / "certificates"
    directory.mkdir()
    for entry in fault_certificates.authority_directory.iterdir():
        (directory / entry.name).write_bytes(entry.read_bytes())
    (directory / "README").write_text("not a certificate\n", encoding="utf-8")
    (directory / "0123abcd.pem").write_text("not a certificate\n", encoding="utf-8")
    _, source = ssl_context({"SSL_CERT_DIR": str(directory)}, None, platform="linux")
    assert source is TrustSource.SSL_CERT_DIR
