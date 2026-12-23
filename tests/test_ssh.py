# -*- coding: utf-8 -*-
import time
from unittest.mock import Mock

import paramiko
import pytest

from ssh_wrapper import Ssh, SshException


# Tags, an emoji code, backslashes: rich changes all of them in a markup string
TEXT = r'[/usr/bin] [red]text[/red] file.js:100:5 \[0-9] C:\dir' + '\\'


@pytest.fixture
def ssh(server, server_data):
    with Ssh(server_data) as ssh:
        yield ssh


def test_exec_command(server, ssh, capsys):
    server.commands['cmd'] = (b' out \n', b' err \n', 3)
    output = ssh.exec_command('cmd')
    assert (output.stdout, output.stderr, output.exit_code) == ('out', 'err', 3)
    assert capsys.readouterr().out == 'out\nerr\n'
    ssh.exec_command('cmd', stdout=False, stderr=False)
    assert capsys.readouterr().out == ''


def test_large_stderr_does_not_block(server, ssh):
    size = 5 * 1024 * 1024
    server.commands['cmd'] = (b'out', b'e' * size, 0)

    def errors_first(channel):
        channel.sendall_stderr(b'e' * size)
        channel.sendall(b'o' * size)
        channel.send_exit_status(0)
        channel.close()

    server.commands['cmd'] = errors_first
    output = ssh.exec_command('cmd', stdout=False, stderr=False)
    assert (len(output.stdout), len(output.stderr), output.exit_code) == (size, size, 0)


def test_output_is_printed_as_is(server, ssh, capsys):
    server.commands['cmd'] = (TEXT.encode(), TEXT.encode(), 0)
    ssh.exec_command('cmd')
    assert capsys.readouterr().out == f'{TEXT}\n' * 2


def test_undecodable_output(server, ssh):
    server.commands['cmd'] = (b'ok \xff\xfe', b'\xd0', 0)
    output = ssh.exec_command('cmd', stdout=False, stderr=False)
    assert (output.stdout, output.stderr) == ('ok \\xff\\xfe', '\\xd0')


@pytest.mark.parametrize('before_the_crash', [
    lambda channel: channel.sendall(b'started'),
    lambda channel: channel.shutdown_write(),  # `cmd > log 2>&1`: the streams end long before the command
    lambda channel: channel.send_exit_status(0),  # the rest of the output is lost
])
def test_link_lost_during_a_command(server, ssh, before_the_crash):
    def crash(channel):
        before_the_crash(channel)
        time.sleep(0.2)
        server.drop()

    server.commands['cmd'] = crash
    with pytest.raises(SshException, match='cmd'):
        ssh.exec_command('cmd')


def test_command_killed_by_a_signal(server, ssh):
    server.commands['cmd'] = lambda channel: channel.close()  # no exit status, the link is alive
    assert ssh.exec_command('cmd').exit_code == -1


@pytest.mark.parametrize('error', [EOFError(), paramiko.SSHException('SSH session not active')])
def test_command_is_not_started(ssh, monkeypatch, error):
    monkeypatch.setattr(ssh.connection.client, 'exec_command', Mock(side_effect=error))
    with pytest.raises(SshException, match=f'ls.*{type(error).__name__}'):
        ssh.exec_command('ls')


def test_exec_command_without_connection(server_data):
    with pytest.raises(SshException):
        Ssh(server_data).exec_command('ls')


def _service(server, states, log=TEXT.encode()):
    states = iter(states)
    server.commands['systemctl is-active my.service'] = lambda channel: server.run(channel, next(states))
    server.commands.update(active=(b'active\n', b'', 0), inactive=(b'inactive\n', b'', 3))
    for lines in (20, 1000):
        server.commands[f'journalctl -n {lines} -u my.service'] = (log, b'', 0)


@pytest.mark.parametrize('status_bar', [True, False])
def test_wait_execute_service(server, ssh, capsys, monkeypatch, status_bar):
    updates = []
    monkeypatch.setattr('rich.status.Status.update', lambda _, text: updates.append(str(text)))
    _service(server, ['active', 'active', 'inactive'])
    ssh.wait_execute_service('my.service', status_bar=status_bar, interval=0.01)
    assert TEXT in capsys.readouterr().out
    assert [TEXT in update for update in updates] == [True, True] * status_bar


@pytest.mark.parametrize('timeout', [1, 0.2])
def test_wait_execute_service_timeout(server, ssh, timeout):
    _service(server, ['active'] * 200)
    with pytest.raises(SshException, match='my.service'):
        ssh.wait_execute_service('my.service', timeout=timeout, status_bar=False, interval=0.05)


def test_wait_execute_service_when_systemctl_fails(server, ssh):
    _service(server, ['active', 'broken'])
    server.commands['broken'] = (b'', b'Failed to retrieve unit state: Connection timed out\n', 1)
    with pytest.raises(SshException, match='Connection timed out'):
        ssh.wait_execute_service('my.service', status_bar=False, interval=0.01)


def test_wait_execute_service_names_the_lost_link(server, ssh):
    server.commands['systemctl is-active my.service'] = lambda channel: server.drop()
    with pytest.raises(SshException, match='Connection lost'):
        ssh.wait_execute_service('my.service', status_bar=False)


def test_channel_opens_again_after_a_reconnect(server, ssh, capsys):
    server.shell = lambda channel: channel.sendall(b'hello')
    for _ in range(2):
        ssh.channel.open()
        ssh.channel.exec_command('ls', stdout=True)
        assert 'hello' in capsys.readouterr().out
        ssh.close()
        ssh.connect()


def test_channel(server, ssh, capsys):
    def shell(channel):
        command = channel.recv(100)
        channel.sendall('ответ на '.encode() + command)

    server.shell = shell
    ssh.channel.open()
    ssh.channel.exec_command('ls', stdout=True)
    assert 'ответ на ls' in capsys.readouterr().out
    ssh.channel.close()
    with pytest.raises(SshException):
        ssh.channel.exec_command('ls')


def test_channel_open_is_repeated_until_the_timeout(server, ssh, monkeypatch, fast_retry):
    invoke_shell, errors = ssh.connection.client.invoke_shell, [paramiko.SSHException('[/busy]')]

    def busy():
        if errors:
            raise errors.pop()
        return invoke_shell()

    monkeypatch.setattr(ssh.connection.client, 'invoke_shell', busy)
    with ssh.channel as channel:
        assert not channel.closed
    assert channel.closed

    errors.append(paramiko.SSHException('busy'))
    ssh.channel.server.connection_timeout = 0
    with pytest.raises(SshException, match='busy'):
        ssh.channel.open()


def test_channel_closed_by_the_server(server, ssh):
    server.shell = lambda channel: channel.close()
    ssh.channel.open()
    with pytest.raises((SshException, OSError)):
        ssh.channel.exec_command('ls')


def test_channel_without_connection(server_data):
    channel = Ssh(server_data).channel
    channel.close()
    with pytest.raises(SshException):
        channel.open()
