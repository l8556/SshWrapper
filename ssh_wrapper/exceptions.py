# -*- coding: utf-8 -*-


class SshException(Exception):
    def __init__(self, message: str = ''):
        super().__init__(message)
        self.message = message

class SftpExceptions(SshException): ...
