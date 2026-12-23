# -*- coding: utf-8 -*-
from unittest.mock import Mock

import paramiko
import pytest

from ssh_wrapper import Sftp, SftpExceptions, Ssh


@pytest.fixture
def sftp(server, server_data):
    with Sftp(server_data) as sftp:
        yield sftp


def test_upload(server, sftp, tmp_path, capsys):
    local = tmp_path / '[red]' / 'file.txt'
    local.parent.mkdir(parents=True)
    local.write_bytes(b'data')
    sftp.upload_file(local, '/file.txt', stdout=True)
    assert (server.root / 'file.txt').read_bytes() == b'data'
    assert '[red]' in capsys.readouterr().out.replace('\n', '')


def test_upload_missing_file(sftp, tmp_path):
    with pytest.raises(FileNotFoundError):
        sftp.upload_file(str(tmp_path / 'missing'), '/file.txt')


def test_download_file_to_the_current_directory(server, sftp, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (server.root / 'file.txt').write_bytes(b'data')
    sftp.download_file('/file.txt', 'file.txt')
    assert (tmp_path / 'file.txt').read_bytes() == b'data'


def test_download_dir(server, sftp, tmp_path):
    (server.root / 'report' / 'nested' / 'empty').mkdir(parents=True)
    (server.root / 'report' / 'a.csv').write_bytes(b'a')
    (server.root / 'report' / 'nested' / 'b.csv').write_bytes(b'b')
    sftp.download('/report', str(tmp_path / 'local'))
    assert (tmp_path / 'local' / 'a.csv').read_bytes() == b'a'
    assert (tmp_path / 'local' / 'nested' / 'b.csv').read_bytes() == b'b'
    assert (tmp_path / 'local' / 'nested' / 'empty').is_dir()


def test_download(server, sftp, tmp_path):
    (server.root / 'report').mkdir()
    (server.root / 'report' / 'a.csv').write_bytes(b'a')
    sftp.download('/report', str(tmp_path / 'report'))
    sftp.download('/report/a.csv', str(tmp_path / 'b.csv'))
    assert (tmp_path / 'report' / 'a.csv').read_bytes() == (tmp_path / 'b.csv').read_bytes() == b'a'


def test_error_of_a_download_that_wrote_nothing(sftp, tmp_path, monkeypatch):
    monkeypatch.setattr(sftp.client, 'get', Mock(side_effect=OSError('No space left')))
    with pytest.raises(OSError, match='No space left'):
        sftp.download_file('/file.txt', tmp_path / 'file.txt')


def test_download_dir_errors(server, sftp, tmp_path):
    (server.root / 'file.txt').write_bytes(b'data')
    with pytest.raises(SftpExceptions):
        sftp.download_dir('/file.txt', str(tmp_path / 'local'))
    with pytest.raises(FileNotFoundError):  # VBox_tests_runner relies on it
        sftp.download_dir('/missing', str(tmp_path / 'local'))


def test_failed_download_keeps_the_local_file(server, sftp, tmp_path):
    (server.root / 'secret').write_bytes(b'data')
    server.unreadable.add('/secret')
    local = tmp_path / 'local' / 'report.csv'
    local.parent.mkdir()
    local.write_bytes(b'old')
    for remote, error in (('/missing', FileNotFoundError), ('/secret', PermissionError)):
        with pytest.raises(error):
            sftp.download_file(remote, local)
    assert [(path.name, path.read_bytes()) for path in local.parent.iterdir()] == [('report.csv', b'old')]


def test_download_over_a_file_open_in_another_program(server, sftp, tmp_path):
    (server.root / 'report.csv').write_bytes(b'new')
    local = tmp_path / 'report.csv'
    local.write_bytes(b'old')
    with open(local, 'rb'):
        sftp.download_file('/report.csv', local)
    assert local.read_bytes() == b'new'
    assert not (tmp_path / 'report.csv.part').exists()


def test_link_lost_during_a_directory_download(server, sftp, tmp_path, monkeypatch):
    (server.root / 'report').mkdir()
    (server.root / 'report' / 'a.csv').write_bytes(b'a')
    server.links['/report/z.csv'] = '/report/a.csv'
    download_file = sftp.download_file

    def drop_after_the_first(*args):
        download_file(*args)
        server.drop()
        sftp.connection.client.get_transport().join(5)

    monkeypatch.setattr(sftp, 'download_file', drop_after_the_first)
    with pytest.raises((OSError, paramiko.SSHException)):
        sftp.download_dir('/report', str(tmp_path / 'local'))


def test_symlinks(server, sftp, tmp_path, capsys):
    (server.root / 'real').mkdir()
    (server.root / 'real' / 'a.csv').write_bytes(b'a')
    (server.root / 'report').mkdir()
    (server.root / 'report' / 'z.csv').write_bytes(b'z')
    server.links.update({
        '/latest': '/real', '/report/dir': '/real', '/report/file': '/real/a.csv', '/report/broken': '/missing'
    })
    sftp.download_dir('/latest', str(tmp_path / 'latest'))
    assert (tmp_path / 'latest' / 'a.csv').read_bytes() == b'a'

    sftp.download_dir('/report', str(tmp_path / 'report'))
    assert {path.name: path.read_bytes() for path in (tmp_path / 'report').iterdir()} == {'z.csv': b'z', 'file': b'a'}
    assert capsys.readouterr().out.count('Skipped') == 2


def test_own_connection_is_closed(server, server_data):
    sftp = Sftp(server_data)
    sftp.connect()
    sftp.close()
    assert not sftp.connection.connection_check()
    with pytest.raises(SftpExceptions):
        sftp.download('/file.txt', 'file.txt')


def test_connection_is_closed_when_sftp_does_not_start(server, server_data, monkeypatch):
    monkeypatch.setattr(paramiko.SSHClient, 'open_sftp', lambda _: (_ for _ in ()).throw(paramiko.SSHException))
    sftp = Sftp(server_data)
    with pytest.raises(paramiko.SSHException):
        sftp.connect()
    assert not sftp.connection.connection_check()


def test_shared_connection_stays_open(server, server_data):
    server.commands['ok'] = (b'ok', b'', 0)
    with Ssh(server_data) as ssh:
        with Sftp(server_data, ssh.connection):
            pass
        assert ssh.exec_command('ok').stdout == 'ok'
