# -*- coding: utf-8 -*-
import time

import paramiko
from paramiko.client import SSHClient, AutoAddPolicy
from rich.markup import escape

from .data import ServerData
from .exceptions import SshException
from .logger import log_out


class Connection:
    keepalive_interval: int = 15
    attempt_timeout: int = 30

    def __init__(self, server_data: ServerData):
        self.server = server_data
        self.client = self._create_client()

    def create(self):
        """
        Connects to the server, repeating the attempts while it boots. Does nothing if the connection is alive.

        :raises SshException: If the server has not accepted the connection within `connection_timeout` seconds,
            or its host key differs from the one in known_hosts.
        """
        start_time = time.time()
        while not self.connection_check():
            # AutoAddPolicy keeps the key of a failed attempt, a machine on its first boot can still replace it
            self.client.get_host_keys().clear()
            try:
                self.client.connect(
                    self.server.ip,
                    username=self.server.username,
                    password=self.server.password,
                    timeout=self.attempt_timeout  # paramiko waits forever for a machine that froze during the handshake
                )
                # Without it a command waits forever for the output of a machine that crashed or lost the network
                self.client.get_transport().set_keepalive(self.keepalive_interval)
                return

            except paramiko.BadHostKeyException as e:
                self.client.close()
                raise SshException(
                    f'|{self.server.custom_name}|{self.server.ip}| Host key does not match known_hosts: {e}'
                ) from e

            except paramiko.AuthenticationException as e:
                error, message = e, 'Authentication failed'

            except paramiko.SSHException as e:
                error, message = e, f'SSH error: {e}'

            except TimeoutError as e:
                error, message = e, 'Network error: Server response time exceeded'

            except (OSError, EOFError) as e:
                error, message = e, f'Network error: {str(e) or "the server closed the connection"}'

            # paramiko leaves the link of a failed attempt open, sshd counts it towards MaxStartups
            self.client.close()

            if time.time() - start_time >= self.server.connection_timeout:
                raise SshException(
                    f'|{self.server.custom_name}|{self.server.ip}| '
                    f'Not connected in {self.server.connection_timeout} seconds. {message}'
                ) from error

            log_out(f'{escape(message)}\nWaiting and retrying...', self.server, log_type='error')
            time.sleep(1)

    def connection_check(self) -> bool:
        transport = self.client.get_transport()
        return transport is not None and transport.is_authenticated()

    def delete(self):
        self.client.close()

    def _create_client(self) -> SSHClient:
        _client = SSHClient()
        _client.set_missing_host_key_policy(AutoAddPolicy())
        try:
            _client.load_system_host_keys()
        except Exception as e:  # a broken line, e.g. another process is rewriting the file right now
            log_out(f'known_hosts is read partially: {escape(repr(e))}', self.server, log_type='warning')
        return _client
