"""parse_logs.py: every supported format, including lines in the exact
layout the chapter's log-formats/ configs produce."""

from __future__ import annotations

import gzip
import json
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest
from conftest import CHAPTER, GOOGLEBOT_UA, run_script

import parse_logs

# Apache with log-formats/apache-seo.conf (captured from httpd 2.4).
APACHE_SEO = [
    '127.0.0.1 - - [2026-12-08T00:54:17-0500] "GET /blog/post.html?utm_source=x'
    ' HTTP/1.1" 200 228 "https://ref.example/" "' + GOOGLEBOT_UA + '" 1813'
    ' www.example.com on',
    '127.0.0.1 - - [2026-12-08T00:54:17-0500] "GET / HTTP/1.1" 404 395 "-"'
    ' "Evil \\"quoted\\" Googlebot" 480 www.example.com -',
]
# The same, from the config as first published (no brackets).
APACHE_SEO_UNBRACKETED = (
    '127.0.0.1 - - 2026-12-08T00:54:17-0500 "GET / HTTP/1.1" 200 228 "-"'
    ' "curl/8.7.1" 1813 www.example.com -')
# nginx with log-formats/nginx-seo.conf seo_combined.
NGINX_SEO = [
    '66.249.66.1 - - [2026-12-07T10:00:00+00:00] "GET /products/shoes?color=red'
    ' HTTP/2.0" 200 5120 "-" "' + GOOGLEBOT_UA + '" 0.120 0.118'
    ' www.example.com https "-"',
    '66.249.66.1 - - [2026-12-07T10:00:01+00:00] "GET /cached HTTP/2.0" 304 0'
    ' "-" "Googlebot/2.1" 0.000 0.001, 0.002 shop.example.com https'
    ' "198.51.100.7"',
    # nginx escapes " as \x22 and non-ASCII bytes as \xHH.
    '66.249.66.1 - - [2026-12-07T10:00:02+00:00] "GET /caf\\xC3\\xA9 HTTP/1.1"'
    ' 200 1 "-" "say \\x22hi\\x22" 0.010 - www.example.com http "-"',
]
NGINX_DEFAULT = ('66.249.66.1 - - [07/Dec/2026:10:00:00 +0000] "GET / HTTP/1.1"'
                 ' 200 612 "-" "' + GOOGLEBOT_UA + '"')
NGINX_JSON = json.dumps({
    'timestamp': '2026-12-07T10:00:00+00:00', 'remote_addr': '66.249.66.1',
    'method': 'GET', 'host': 'www.example.com', 'uri': '/a?b=1',
    'status': 200, 'bytes_sent': 512, 'referer': '',
    'user_agent': 'Googlebot/2.1', 'request_time': 0.000,
    'upstream_response_time': '-', 'scheme': 'https', 'forwarded_for': '',
})
# AWS ALB, field layout from the ELB access-log documentation.
ALB = [
    'https 2026-12-07T10:00:00.123456Z app/my-lb/50dc6c495c0c9188'
    ' 66.249.66.1:2817 10.0.0.1:80 0.001 0.020 0.000 200 200 34 366'
    ' "GET https://www.example.com:443/products/shoes?color=red HTTP/1.1"'
    ' "' + GOOGLEBOT_UA + '" ECDHE-RSA-AES128-GCM-SHA256 TLSv1.2'
    ' arn:aws:elasticloadbalancing:us-east-2:123456789012:targetgroup/t/73e2'
    ' "Root=1-58337262-36d228ad5d99923122bbe354" "www.example.com" "-" 0'
    ' 2026-12-07T09:59:59.999000Z "forward" "-" "-" "10.0.0.1:80" "200" "-" "-"',
    'h2 2026-12-07T10:00:01.000000Z app/my-lb/50dc6c495c0c9188'
    ' 2001:4860:4801:10::1:2817 - -1 -1 -1 503 - 34 366'
    ' "GET https://www.example.com:443/ HTTP/2.0" "curl/8.0" - -'
    ' - "Root=1-1" "-" "-" 0 2026-12-07T10:00:00.999000Z "forward" "-" "-"'
    ' "-" "-" "-" "-"',
]


def cloudflare(**fields) -> str:
    base = {
        'ClientIP': '66.249.66.1', 'ClientRequestHost': 'www.example.com',
        'ClientRequestMethod': 'GET', 'ClientRequestURI': '/a?b=1',
        'ClientRequestUserAgent': 'Googlebot/2.1', 'ClientRequestReferer': '',
        'EdgeResponseBytes': 1024, 'EdgeResponseStatus': 200,
    }
    base.update(fields)
    return json.dumps(base)


# --- Combined family -----------------------------------------------------

def test_apache_seo_combined_parses_with_microsecond_request_time():
    first, second = (parse_logs.parse_apache(line) for line in APACHE_SEO)
    assert first == {
        'timestamp': '2026-12-08T05:54:17+00:00',
        'remote_addr': '127.0.0.1',
        'method': 'GET',
        'host': 'www.example.com',
        'uri': '/blog/post.html?utm_source=x',
        'path': '/blog/post.html',
        'status': 200,
        'bytes_sent': 228,
        'referer': 'https://ref.example/',
        'user_agent': GOOGLEBOT_UA,
        'request_time': pytest.approx(0.001813),
    }
    assert second['user_agent'] == 'Evil "quoted" Googlebot'
    assert second['referer'] == ''
    assert second['status'] == 404


def test_unbracketed_iso_timestamp_from_the_old_apache_config_parses():
    record = parse_logs.parse_apache(APACHE_SEO_UNBRACKETED)
    assert record['timestamp'] == '2026-12-08T05:54:17+00:00'


def test_nginx_seo_combined_parses_with_host_and_seconds():
    first, second, third = (parse_logs.parse_nginx(line) for line in NGINX_SEO)
    assert first['timestamp'] == '2026-12-07T10:00:00+00:00'
    assert first['request_time'] == pytest.approx(0.12)
    assert first['host'] == 'www.example.com'
    assert first['path'] == '/products/shoes'
    # 0.000 is a real timing, and multi-upstream timings don't move
    # the host.
    assert second['request_time'] == 0.0
    assert second['host'] == 'shop.example.com'
    assert third['uri'] == '/café'
    assert third['user_agent'] == 'say "hi"'


def test_nginx_default_combined_still_parses():
    for parse in (parse_logs.parse_combined, parse_logs.parse_nginx):
        record = parse(NGINX_DEFAULT)
        assert record['timestamp'] == '2026-12-07T10:00:00+00:00'
        assert record['request_time'] is None
        assert record['referer'] == ''


def test_combined_rejects_garbage_and_tolerates_non_numeric_tail():
    assert parse_logs.parse_combined('not a log line') is None
    line = NGINX_DEFAULT + ' -'
    assert parse_logs.parse_combined(line)['request_time'] is None


# --- JSON formats --------------------------------------------------------

def test_nginx_json_keeps_zero_request_time():
    record = parse_logs.parse_nginx_json(NGINX_JSON)
    assert record['request_time'] == 0.0
    assert record['path'] == '/a'
    assert record['host'] == 'www.example.com'


@pytest.mark.parametrize('start, end, expected_ts, expected_rt', [
    # unixnano (the Logpush default)
    (1796637600000000000, 1796637600250000000,
     '2026-12-07T10:00:00+00:00', 0.25),
    # unix seconds
    (1796637600, 1796637601, '2026-12-07T10:00:00+00:00', 1.0),
    # milliseconds
    (1796637600123, None, '2026-12-07T10:00:00.123000+00:00', None),
    # RFC 3339 with nanoseconds
    ('2026-12-07T10:00:00.123456789Z', '2026-12-07T10:00:00.223456789Z',
     '2026-12-07T10:00:00.123456+00:00', 0.1),
])
def test_cloudflare_timestamps_and_request_time(start, end, expected_ts,
                                                expected_rt):
    fields = {'EdgeStartTimestamp': start}
    if end is not None:
        fields['EdgeEndTimestamp'] = end
    record = parse_logs.parse_cloudflare(cloudflare(**fields))
    assert record['timestamp'] == expected_ts
    assert record['request_time'] == (pytest.approx(expected_rt)
                                      if expected_rt is not None else None)
    assert record['status'] == 200
    assert record['path'] == '/a'


# --- ALB -----------------------------------------------------------------

def test_alb_fields_come_from_the_documented_positions():
    record = parse_logs.parse_alb(ALB[0])
    assert record == {
        'timestamp': '2026-12-07T10:00:00.123456+00:00',
        'remote_addr': '66.249.66.1',
        'method': 'GET',
        'host': 'www.example.com',
        'uri': '/products/shoes?color=red',
        'path': '/products/shoes',
        'status': 200,
        'bytes_sent': 366,
        'referer': '',
        'user_agent': GOOGLEBOT_UA,
        'request_time': pytest.approx(0.021),
    }


def test_alb_ipv6_client_and_failed_dispatch():
    record = parse_logs.parse_alb(ALB[1])
    assert record['remote_addr'] == '2001:4860:4801:10::1'
    assert record['status'] == 503
    assert record['request_time'] is None
    assert record['uri'] == '/'


# --- Autodetection -------------------------------------------------------

@pytest.mark.parametrize('line, expected', [
    (NGINX_DEFAULT, 'combined'),
    (NGINX_SEO[0], 'nginx'),
    (NGINX_JSON, 'nginx_json'),
    (cloudflare(EdgeStartTimestamp=1796637600), 'cloudflare'),
    (ALB[0], 'alb'),
    (ALB[1], 'alb'),
])
def test_detect_format(line, expected):
    assert parse_logs.detect_format(line) == expected


# --- CLI: inputs, gzip, globs, exit codes -------------------------------

def _records(stdout: bytes) -> list[dict]:
    return [json.loads(line) for line in stdout.decode().splitlines()]


def test_cli_gzip_file_detected_by_content(tmp_path):
    path = tmp_path / 'access.log.1'  # rotated, gzipped, no .gz suffix
    path.write_bytes(gzip.compress((NGINX_DEFAULT + '\n').encode()))
    result = run_script('parse_logs.py', '--input', path)
    assert result.returncode == 0, result.stderr
    assert _records(result.stdout)[0]['status'] == 200


def test_cli_gzip_on_stdin():
    # The README's `aws s3 cp ... - | parse_logs.py --input -` pattern.
    data = gzip.compress(('\n'.join(ALB) + '\n').encode())
    result = run_script('parse_logs.py', '--format', 'alb', '--input', '-',
                        stdin=data)
    assert result.returncode == 0, result.stderr
    assert [r['remote_addr'] for r in _records(result.stdout)] == [
        '66.249.66.1', '2001:4860:4801:10::1']


def test_cli_glob_input_and_output_file(tmp_path):
    for day in ('01', '02'):
        (tmp_path / f'cf-{day}.ndjson.gz').write_bytes(gzip.compress(
            (cloudflare(EdgeStartTimestamp=f'2026-12-{day}T00:00:00Z')
             + '\n').encode()))
    out = tmp_path / 'normalized.ndjson'
    result = run_script('parse_logs.py', '--format', 'cloudflare',
                        '--input', tmp_path / '*.ndjson.gz', '--output', out)
    assert result.returncode == 0, result.stderr
    stamps = [json.loads(line)['timestamp'] for line in out.read_text().splitlines()]
    assert stamps == ['2026-12-01T00:00:00+00:00', '2026-12-02T00:00:00+00:00']


def test_cli_skips_blank_lines_before_autodetecting(tmp_path):
    path = tmp_path / 'access.log'
    path.write_text('\n\n' + NGINX_SEO[0] + '\n')
    result = run_script('parse_logs.py', '--input', path)
    assert result.returncode == 0
    assert b'rejected: 0' in result.stderr
    assert _records(result.stdout)[0]['host'] == 'www.example.com'


@pytest.mark.parametrize('arg', ['missing.log', 'nothing-*.log'])
def test_cli_unreadable_input_exits_2_without_creating_output(tmp_path, arg):
    out = tmp_path / 'out.ndjson'
    result = run_script('parse_logs.py', '--input', tmp_path / arg,
                        '--output', out)
    assert result.returncode == 2
    assert b'Traceback' not in result.stderr
    assert not out.exists()


def test_cli_exits_1_when_no_line_parses(tmp_path):
    path = tmp_path / 'junk.log'
    path.write_text('junk\nmore junk\n')
    result = run_script('parse_logs.py', '--format', 'combined', '--input', path)
    assert result.returncode == 1
    assert b'rejected: 2' in result.stderr


# --- Live: Apache with the chapter's LogFormat --------------------------

APACHE_MODULES = Path('/usr/libexec/apache2')


@pytest.mark.skipif(not (shutil.which('httpd') or Path('/usr/sbin/httpd').exists())
                    or not (APACHE_MODULES / 'mod_logio.so').exists(),
                    reason='needs a local Apache httpd (macOS layout)')
def test_live_apache_with_chapter_logformat(tmp_path):
    import socket
    httpd = shutil.which('httpd') or '/usr/sbin/httpd'
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    logformat = next(
        line for line in (CHAPTER / 'log-formats/apache-seo.conf').read_text()
        .splitlines() if line.startswith('LogFormat'))
    docroot = tmp_path / 'htdocs'
    (docroot / 'blog').mkdir(parents=True)
    (docroot / 'blog' / 'post.html').write_text('post')
    conf = tmp_path / 'httpd.conf'
    modules = ''.join(
        f'LoadModule {name}_module {APACHE_MODULES}/mod_{name}.so\n'
        for name in ('mpm_prefork', 'authz_core', 'log_config', 'logio',
                     'unixd', 'mime'))
    conf.write_text(
        f'ServerRoot "{tmp_path}"\nListen 127.0.0.1:{port}\n{modules}'
        f'ServerName localhost\nPidFile {tmp_path}/httpd.pid\n'
        f'ErrorLog {tmp_path}/error.log\nDocumentRoot "{docroot}"\n'
        f'<Directory "{docroot}">\n  Require all granted\n</Directory>\n'
        f'{logformat}\nCustomLog {tmp_path}/access.log seo_combined\n')
    subprocess.run([httpd, '-f', str(conf), '-k', 'start'], check=True)
    try:
        deadline = time.time() + 10
        while True:
            try:
                urllib.request.urlopen(urllib.request.Request(
                    f'http://127.0.0.1:{port}/blog/post.html?utm_source=x',
                    headers={'User-Agent': 'Evil "quoted" Googlebot',
                             'Host': 'www.example.com'}), timeout=2).read()
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.2)
    finally:
        subprocess.run([httpd, '-f', str(conf), '-k', 'stop'], check=False)
    log = tmp_path / 'access.log'
    deadline = time.time() + 10
    while not (log.exists() and log.read_text().strip()) and time.time() < deadline:
        time.sleep(0.2)
    lines = log.read_text().splitlines()
    record = parse_logs.parse_apache(lines[0])
    assert record is not None, lines[0]
    assert record['path'] == '/blog/post.html'
    assert record['host'] == 'www.example.com'
    assert record['user_agent'] == 'Evil "quoted" Googlebot'
    assert 0 <= record['request_time'] < 5
