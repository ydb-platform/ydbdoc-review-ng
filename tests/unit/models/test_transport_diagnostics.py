from __future__ import annotations

import json
import socket
import ssl
import urllib.error

import pytest

from ydbdoc_review_ng.models import HttpRequest, TransportFailure, UrllibTransport


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("secret-canary"), "timeout"),
        (urllib.error.URLError(TimeoutError("secret-canary")), "timeout"),
        (ConnectionResetError("secret-canary"), "connection_reset"),
        (ConnectionRefusedError("secret-canary"), "connection_refused"),
        (socket.gaierror("secret-canary"), "dns"),
        (ssl.SSLError("secret-canary"), "tls"),
        (urllib.error.URLError("secret-canary"), "unknown"),
        (OSError("secret-canary"), "unknown"),
    ],
)
def test_transport_diagnostics_never_expose_request_or_exception(
    monkeypatch, capsys, error, expected
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("urllib.request.urlopen", fail)
    with pytest.raises(TransportFailure, match="model transport failed"):
        UrllibTransport()(HttpRequest(
            "https://example.test/secret-canary",
            {"Authorization": "secret-canary"},
            b"secret-canary",
            600.0,
        ))
    captured = capsys.readouterr()
    assert "secret-canary" not in captured.err + captured.out
    assert json.loads(captured.err.removeprefix("YDBDOC_TRACE ")) == {
        "component": "model", "operation": "transport", "status": "fail",
        "code": expected,
    }
