# -*- coding: utf-8 -*-
import os
import socket
import threading
from functools import partialmethod

import paramiko
import pytest

from ssh_wrapper import ServerData

PASSWORD = 'secret'


class _Handle(paramiko.SFTPHandle):
    def stat(self):
        return paramiko.SFTPAttributes.from_stat(os.fstat((self.readfile or self.writefile).fileno()))


class _SftpRoot(paramiko.SFTPServerInterface):
    """Serves the directory `root` as the root of the remote file system. `links` maps remote symlinks to targets."""

    def __init__(self, server, *args, root, links, unreadable, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.root, self.links, self.unreadable = root, links, unreadable

    def _local(self, path):
        for link, target in self.links.items():
            if path == link or path.startswith(link + '/'):
                path = target + path[len(link):]
        return self.root / path.lstrip('/')

    def _attributes(self, local, name=None):
        return paramiko.SFTPAttributes.from_stat(os.stat(local), name)

    def stat(self, path):
        try:
            return self._attributes(self._local(path))
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def lstat(self, path):
        if path in self.links:
            attributes = paramiko.SFTPAttributes()
            attributes.st_mode = 0o120777
            return attributes
        return self.stat(path)

    def list_folder(self, path):
        local = self._local(path)
        entries = [self._attributes(local / name, name) for name in sorted(os.listdir(local))]
        for link in self.links:
            if os.path.dirname(link) == path.rstrip('/'):
                attributes = self.lstat(link)
                attributes.filename = os.path.basename(link)
                entries.append(attributes)
        return entries

    def open(self, path, flags, attr):
        if path in self.unreadable:
            return paramiko.SFTP_PERMISSION_DENIED
        handle = _Handle(flags)
        try:
            if flags & (os.O_WRONLY | os.O_RDWR):
                handle.writefile = open(self._local(path), 'wb')
            else:
                handle.readfile = open(self._local(path), 'rb')
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)
        return handle


class _Session(paramiko.ServerInterface):
    def __init__(self, server):
        self.server = server

    def check_auth_password(self, username, password):
        if self.server.reject_logins > 0:
            self.server.reject_logins -= 1
            return paramiko.AUTH_FAILED
        return paramiko.AUTH_SUCCESSFUL if password == PASSWORD else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return 'password'

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_shell_request(self, channel):
        return self._start(self.server.shell, channel)

    def check_channel_exec_request(self, channel, command):
        return self._start(self.server.run, channel, command.decode())

    @staticmethod
    def _start(target, *args):
        # The reply to the request leaves after this method returns, the process must not outrun it
        threading.Timer(0.05, target, args).start()
        return True


class SshServer:
    """
    An SSH server inside the test process, on a free port of 127.0.0.1.

    commands: command -> function(channel) that plays the remote process, or (stdout, stderr, exit code)
    breakers: functions(socket) that take the next incoming connections instead of the SSH handshake
    reject_logins: how many next logins to refuse
    """

    def __init__(self, root):
        self.root = root
        self.links = {}
        self.unreadable = set()
        self.commands = {}
        self.breakers = []
        self.reject_logins = 0
        self.transports = []
        self.shell = lambda channel: None
        self.host_key = paramiko.ECDSAKey.generate()
        self.sock = socket.create_server(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            if self.breakers:
                self.breakers.pop(0)(client)
                continue
            self.run_session(client)

    def run_session(self, client):
        transport = paramiko.Transport(client)
        transport.add_server_key(self.host_key)
        transport.set_subsystem_handler(
            'sftp', paramiko.SFTPServer, _SftpRoot, root=self.root, links=self.links, unreadable=self.unreadable
        )
        self.transports.append(transport)
        transport.start_server(event=threading.Event(), server=_Session(self))

    def run(self, channel, command):
        result = self.commands[command]
        if callable(result):
            return result(channel)
        stdout, stderr, exit_code = result
        channel.sendall(stdout)
        channel.sendall_stderr(stderr)
        channel.send_exit_status(exit_code)
        channel.close()

    def drop(self):
        """Cut every connection the way a crashed machine does: without closing the channels first."""
        for transport in self.transports:
            transport.sock.close()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)  # Linux: a blocked accept() keeps a closed socket listening
        except OSError:  # Windows: refused for a listening socket, close() is enough
            pass
        self.sock.close()
        for transport in self.transports:
            transport.close()


@pytest.fixture
def server(tmp_path, monkeypatch):
    home, root = tmp_path / 'home', tmp_path / 'remote'
    home.mkdir()
    root.mkdir()
    for name in ('HOME', 'USERPROFILE'):  # the user's own keys and known_hosts stay out of the tests
        monkeypatch.setenv(name, str(home))
    server = SshServer(root)
    connect = partialmethod(paramiko.SSHClient.connect, port=server.port, allow_agent=False)
    monkeypatch.setattr(paramiko.SSHClient, 'connect', connect)
    yield server
    server.close()


@pytest.fixture
def server_data():
    return ServerData(ip='127.0.0.1', username='user', password=PASSWORD, custom_name='test', connection_timeout=10)


@pytest.fixture
def fast_retry(monkeypatch):
    """No pause between connection attempts."""
    monkeypatch.setattr('ssh_wrapper.connection.time.sleep', lambda seconds: None)
