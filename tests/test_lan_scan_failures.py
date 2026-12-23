"""A LAN scan that cannot be sent is reported, target by target."""

import logging
import socket
from unittest.mock import MagicMock

import pytest

from app.lan_api.client import LanClient


def test_a_scan_that_cannot_be_sent_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sock = MagicMock(spec=socket.socket)
    sock.sendto.side_effect = OSError("Network is unreachable")
    lan = LanClient(broadcast_global=True)
    lan._sender_sock = sock
    with caplog.at_level(logging.WARNING, logger="app.lan_api.client"):
        lan._send_scan()
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2  # the multicast group and the global broadcast
    assert "255.255.255.255" in messages[1]
    assert "Network is unreachable" in messages[1]
