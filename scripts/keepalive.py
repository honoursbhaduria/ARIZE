import argparse
import os
import sys
import time
import urllib.error
import urllib.request


def ping_http(url: str, headers: dict[str, str] | None = None) -> bool:
    """Send a GET request to url and report status/latency. Returns True on 2xx."""
    started = time.time()
    request = urllib.request.Request(url, headers=headers or {}, method='GET')
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            elapsed_ms = int((time.time() - started) * 1000)
            ok = 200 <= response.status < 300
            print(f'OK {url} status={response.status} time_ms={elapsed_ms}')
            return ok
    except urllib.error.HTTPError as exc:
        elapsed_ms = int((time.time() - started) * 1000)
        print(f'HTTP_ERROR {url} status={exc.code} time_ms={elapsed_ms}')
        return False
    except Exception as exc:
        elapsed_ms = int((time.time() - started) * 1000)
        print(f'ERROR {url} error={exc} time_ms={elapsed_ms}')
        return False


def ping_postgres(database_url: str) -> bool:
    """Run a lightweight SELECT 1 against Postgres to keep managed DBs awake."""
    try:
        import psycopg
    except ImportError:
        print('SKIP postgres keepalive (psycopg is not installed)')
        return True

    started = time.time()
    try:
        with psycopg.connect(database_url, connect_timeout=15) as conn:
            with conn.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
        elapsed_ms = int((time.time() - started) * 1000)
        print(f'OK postgres SELECT 1 time_ms={elapsed_ms}')
        return True
    except Exception as exc:
        elapsed_ms = int((time.time() - started) * 1000)
        print(f'ERROR postgres error={exc} time_ms={elapsed_ms}')
        return False


def build_http_targets() -> list[tuple[str, dict[str, str]]]:
    """Collect configured HTTP keepalive targets from environment variables."""
    targets: list[tuple[str, dict[str, str]]] = []
    for env_key in ('KEEPALIVE_DJANGO_URL', 'KEEPALIVE_FASTAPI_URL'):
        value = os.getenv(env_key, '').strip()
        if value:
            targets.append((value, {}))

    supabase_url = (
        os.getenv('KEEPALIVE_SUPABASE_URL', '').strip()
        or os.getenv('SUPABASE_URL', '').strip()
    )
    supabase_key = (
        os.getenv('KEEPALIVE_SUPABASE_KEY', '').strip()
        or os.getenv('SUPABASE_ANON_KEY', '').strip()
    )
    if supabase_url:
        headers = {'apikey': supabase_key} if supabase_key else {}
        targets.append((f"{supabase_url.rstrip('/')}/auth/v1/settings", headers))

    return targets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Keep Render and Supabase services awake.')
    parser.add_argument(
        '--strict',
        action='store_true',
        help='Exit with code 1 if any configured target fails or none are configured.',
    )
    args = parser.parse_args(argv)

    http_targets = build_http_targets()
    database_url = (
        os.getenv('KEEPALIVE_DATABASE_URL', '').strip()
        or os.getenv('DATABASE_URL', '').strip()
    )

    configured = len(http_targets) + (1 if database_url else 0)
    if configured == 0:
        print(
            'No keepalive targets configured. Set SUPABASE_URL, DATABASE_URL, '
            'KEEPALIVE_DJANGO_URL, and/or KEEPALIVE_FASTAPI_URL.'
        )
        return 1 if args.strict else 0

    all_ok = True
    for url, headers in http_targets:
        if not ping_http(url, headers=headers):
            all_ok = False

    if database_url:
        if not ping_postgres(database_url):
            all_ok = False

    return 0 if (all_ok or not args.strict) else 1


if __name__ == '__main__':
    sys.exit(main())
