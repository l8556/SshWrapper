# -*- coding: utf-8 -*-
import time

import paramiko
from rich.console import Console
from rich import print
from rich.text import Text
from functools import wraps
from threading import Thread

from .channel import Channel
from ..connection import Connection
from ..data import ServerData, CommandOutput
from ..exceptions import SshException


def connected_ssh_client_only(func):
    """
    Decorator to ensure that the SSH connection is established before executing a method.

    :param func: The function to decorate.
    :return: The decorated function.
    """
    @wraps(func)
    def _check(self, *args, **kwargs):
        if not self.connection.connection_check():
            raise SshException("Connection is not created")

        return func(self, *args, **kwargs)

    return _check

class Ssh:
    """
    A class for interacting with a remote server via SSH.
    This class provides methods to execute commands on a remote server.
    """

    def __init__(self, server_data: ServerData):
        """
        Initializes an Ssh object.
        :param server_data: The server data containing information about the remote server.
        """
        self.connection = Connection(server_data=server_data)
        self.server = server_data
        self.channel = Channel(client=self.connection.client, server_data=self.server)
        self.console = Console()

    def __enter__(self):
        """
        Method invoked when entering a context block using `with` statement.
        Establishes the SSH connection.
        :return: The SSH object.
        """
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """
        Method invoked when exiting a context block using `with` statement.
        Closes the SSH connection.
        """
        self.close()

    def connect(self):
        """
        Establishes the SSH connection.
        """
        self.connection.create()

    def close(self):
        """
        Closes the SSH connection.
        """
        self.connection.delete()

    @connected_ssh_client_only
    def exec_command(self, command, encoding='utf-8', stdout=True, stderr=True) -> CommandOutput:
        """
        Executes a command on the remote server.

        :param command: The command to execute.
        :param encoding: The character encoding to decode the command output. Defaults to 'utf-8'.
        :param stdout: Whether to print the standard output. Defaults to True.
        :param stderr: Whether to print the standard error. Defaults to True.
        :return: A CommandOutput object containing the command output, standard output, standard error, and exit status.
        :raises SshException: If the command was not started or the connection was lost before it ended.
        """
        try:
            _stdin, _stdout, _stderr = self.connection.client.exec_command(command)
        except (paramiko.SSHException, OSError, EOFError) as e:
            raise SshException(
                f'|{self.server.custom_name}|{self.server.ip}| Command is not started: {command}. {e!r}'
            ) from e

        # Both streams share one window: reading them in turn hangs when the other one fills it (2 MB)
        errors = []
        reader = Thread(target=lambda: errors.append(_stderr.read()), daemon=True)
        reader.start()
        out = _stdout.read()
        reader.join()

        output = CommandOutput(
            stdout=out.decode(encoding, errors='backslashreplace').strip(),
            stderr=b''.join(errors).decode(encoding, errors='backslashreplace').strip(),
            exit_code=_stdout.channel.recv_exit_status()
        )

        # paramiko answers the CLOSE of a live server with EOF, a dead link closes the channel without it.
        # The exit code alone does not tell: a process killed by a signal has none either
        channel = _stdout.channel
        link_lost = channel.closed and not channel.eof_sent
        if link_lost and (output.exit_code == -1 or not channel.eof_received):
            raise SshException(
                f'|{self.server.custom_name}|{self.server.ip}| Connection lost while executing: {command}'
            )

        self.console.print(output.stdout, markup=False, emoji=False) if stdout and output.stdout else None
        self.console.print(output.stderr, markup=False, emoji=False) if stderr and output.stderr else None
        return output

    def wait_execute_service(
            self,
            service_name: str,
            timeout: int | float = None,
            stdout=True,
            status_bar=True,
            interval: int | float = 0.5
    ):
        """
        Wait for the specified service to execute, periodically checking its status and outputting logs. Only for Linux.

        :param service_name: Name of the service to monitor.
        :param timeout: Maximum time to wait for the service to execute. If None, wait indefinitely.
        :param stdout: Whether to print the service logs to standard output. Defaults to True.
        :param status_bar: Whether to show a status bar while waiting. Defaults to True.
        :param interval: Interval in seconds between status checks. Defaults to 0.5 seconds.
        :raises SshException: If the waiting time exceeds the specified timeout or systemctl itself fails.
        """
        msg = f"[cyan]|INFO| Waiting for execute {service_name}"

        status = self.console.status(msg)
        status.start() if status_bar else print(msg)

        start_time = time.time()
        try:
            while self._service_state(service_name) == 'active':
                if status_bar:
                    log = self.get_service_log(service_name)
                    status.update(Text.from_markup(msg).append(f"\n{log}", style='cyan'))
                time.sleep(interval)

                if timeout is not None and (time.time() - start_time) >= timeout:
                    raise SshException(f'The service {service_name} waiting time has expired.')

        finally:
            if status_bar:
                status.stop()

            self.console.print(
                f"{'-' * 90}\n|INFO| Service {service_name} log:\n"
                f"{'-' * 90}\n\n{self.get_service_log(service_name, 1000)}\n{'-' * 90}",
                style='blue', markup=False, emoji=False
            ) if stdout and self.connection.connection_check() else None

    def _service_state(self, service_name: str) -> str:
        output = self.exec_command(f'systemctl is-active {service_name}', stdout=False, stderr=False)
        if not output.stdout:  # an overloaded machine: the state is unknown, it does not mean that the service ended
            raise SshException(f'The state of the service {service_name} is unknown: {output.stderr}')
        return output.stdout

    def get_service_log(self, service_name: str, line_num: str | int = 20) -> str:
        """
        Retrieve the log entries for the specified service from the journal.

        :param service_name: Name of the service to retrieve logs for.
        :param line_num: Number of log lines to retrieve. Defaults to 20.
        :return: The service log entries.
        """
        command = f'journalctl -n {line_num} -u {service_name}'
        return self.exec_command(command, stdout=False, stderr=False).stdout

