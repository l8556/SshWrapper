# -*- coding: utf-8 -*-
import socket
import threading
import time

import paramiko
import pytest
from paramiko import ECDSAKey

from ssh_wrapper import ServerData, Sftp, Ssh, SshException
from ssh_wrapper.connection import Connection


def test_connects_and_closes(server, server_data):
    with Ssh(server_data) as ssh:
        assert ssh.connection.connection_check()
        assert ssh.connection.client.get_transport().is_active()
    assert not ssh.connection.connection_check()


def test_failed_attempts_do_not_leave_connections_open(server, server_data, fast_retry):
    server.reject_logins = 5
    with Ssh(server_data) as ssh:
        assert ssh.connection.connection_check()
        for transport in server.transports[:-1]:
            transport.join(5)
        assert [transport.is_active() for transport in server.transports] == [False] * 5 + [True]


def _close_after_banner(client: socket.socket):
    client.sendall(b'SSH-2.0-OpenSSH_9.6\r\n')
    client.shutdown(socket.SHUT_WR)


def test_retries_when_the_server_hangs_up_during_the_handshake(server, server_data, fast_retry):
    server.breakers = [_close_after_banner, lambda client: client.close()]
    with Ssh(server_data) as ssh:
        assert ssh.connection.connection_check()


@pytest.mark.parametrize('error', [OSError(113, 'No route to host'), TimeoutError('timed out'), EOFError()])
def test_retries_after_any_network_error(server, server_data, fast_retry, monkeypatch, error):
    connection = Connection(server_data)
    connect, errors = connection.client.connect, [error]

    def fail_once(*args, **kwargs):
        if errors:
            raise errors.pop()
        connect(*args, **kwargs)

    monkeypatch.setattr(connection.client, 'connect', fail_once)
    connection.create()
    assert connection.connection_check()
    connection.delete()


@pytest.mark.parametrize('client', [Ssh, Sftp])
def test_raises_when_the_server_is_unreachable(server, server_data, client):
    server.close()
    server_data.connection_timeout = 1
    start = time.monotonic()
    with pytest.raises(SshException, match='127.0.0.1'):
        client(server_data).connect()
    assert time.monotonic() - start < 8


def test_error_names_the_reason_when_the_server_hangs_up(server, server_data):
    server.breakers = [_close_after_banner]
    server_data.connection_timeout = 0
    with pytest.raises(SshException, match='the server closed the connection'):
        Ssh(server_data).connect()


class _FrozenTransport(paramiko.Transport):
    def _parse_kex_init(self, m):
        time.sleep(5)


def test_machine_frozen_during_the_handshake(server, server_data, monkeypatch):
    def freeze(client):
        transport = _FrozenTransport(client)
        transport.add_server_key(server.host_key)
        transport.start_server(event=threading.Event())

    server.breakers = [freeze]
    monkeypatch.setattr(Connection, 'attempt_timeout', 1)
    start = time.monotonic()
    with Ssh(server_data) as ssh:
        assert ssh.connection.connection_check()
    assert time.monotonic() - start < 5


def test_changed_host_key_fails_at_once(server, server_data, tmp_path):
    known_hosts = tmp_path / 'home' / '.ssh' / 'known_hosts'
    known_hosts.parent.mkdir()
    key = ECDSAKey.generate()
    known_hosts.write_text(f'[127.0.0.1]:{server.port} {key.get_name()} {key.get_base64()}\n')
    start = time.monotonic()
    with pytest.raises(SshException, match='[Hh]ost key'):
        Ssh(server_data).connect()
    assert time.monotonic() - start < 5


def test_host_key_replaced_between_attempts(server, server_data, fast_retry, monkeypatch):
    server.reject_logins = 1
    serve = server.run_session

    def replace_key(client):
        serve(client)
        server.host_key = ECDSAKey.generate()

    monkeypatch.setattr(server, 'run_session', replace_key)
    with Ssh(server_data) as ssh:
        assert ssh.connection.connection_check()


def test_broken_known_hosts_does_not_prevent_connecting(server, server_data, tmp_path):
    known_hosts = tmp_path / 'home' / '.ssh' / 'known_hosts'
    known_hosts.parent.mkdir()
    known_hosts.write_text('10.0.0.1 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI\n')  # cut by a concurrent rewrite
    with Ssh(server_data) as ssh:
        assert ssh.connection.connection_check()


def test_notices_a_dropped_link_and_reconnects(server, server_data):
    ssh = Ssh(server_data)
    ssh.connect()
    server.commands['ok'] = (b'ok', b'', 0)
    server.drop()
    ssh.connection.client.get_transport().join(5)
    assert not ssh.connection.connection_check()
    with pytest.raises(SshException):
        ssh.exec_command('ok')
    ssh.connect()
    assert ssh.exec_command('ok').stdout == 'ok'
    ssh.close()


def test_keepalive_is_on(server, server_data):
    with Ssh(server_data) as ssh:
        assert ssh.connection.client.get_transport().packetizer._Packetizer__keepalive_interval > 0


def test_exception_text():
    error = SshException('text')
    assert (str(error), error.message) == ('text', 'text')


def test_server_data_defaults():
    data = ServerData('1.1.1.1', 'root')
    assert (data.password, data.custom_name, data.connection_timeout) == (None, '', 300)
