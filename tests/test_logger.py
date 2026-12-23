# -*- coding: utf-8 -*-
import pytest

from ssh_wrapper.logger import log_out


@pytest.mark.parametrize('log_type, expected', [
    ('info', '|INFO|test|127.0.0.1| text'),
    ('WARNING', '|WARNING|test|127.0.0.1| text'),
    ('other', 'test|127.0.0.1| text'),
])
def test_log_out(server_data, capsys, log_type, expected):
    log_out('hidden', server_data, log_type, stdout=False)
    log_out('text', server_data, log_type)
    assert capsys.readouterr().out.strip() == expected
