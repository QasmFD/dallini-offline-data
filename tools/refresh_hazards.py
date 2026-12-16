"""Refresh the public Iraq sign snapshot; never writes owner edits or routing data."""
from datetime import datetime, timezone
from contextlib import contextmanager
import argparse
import hashlib
import http.client
import json
from pathlib import Path
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request

from validate_hazards import parse, read, validate_revision

ORIGIN = 'https://download.geofabrik.de/asia/iraq/'
# Verbatim Iraq-only read-only relay (deploy/mobile-info/worker.mjs) used when hosted
# runners cannot connect to Geofabrik; every content guard below still applies.
RELAY = 'https://dallini-mobile-info.qasm.workers.dev/osm-iraq/'
ORIGINS = (ORIGIN, RELAY)
MAX_SOURCE = 200 * 1024 * 1024
ATTEMPTS = 3
BACKOFF_SECONDS = 5


@contextmanager
def ipv4_first():
    """Try IPv4 addresses before IPv6; GitHub runners have no IPv6 route (Errno 101)."""
    original = socket.getaddrinfo
    def ordered(*args, **kwargs):
        return sorted(original(*args, **kwargs), key=lambda info: info[0] != socket.AF_INET)
    socket.getaddrinfo = ordered
    try:
        yield
    finally:
        socket.getaddrinfo = original


def transient(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or 500 <= error.code < 600
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead))


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def page_timestamp(text):
    # Geofabrik's current page wraps the UTC date in <time datetime="...+00:00">.
    values = [legacy or current + 'Z' for current, legacy in re.findall(
        r'all OSM data up to\s*(?:<time\b[^>]*\bdatetime="(20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\+00:00"[^>]*>'
        r'|(?:<[^>]+>)*\s*(20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z))', text)]
    if len(values) != 1:
        raise ValueError('Official source page must expose one snapshot timestamp')
    datetime.strptime(values[0], '%Y-%m-%dT%H:%M:%SZ')
    return values[0]


def checksum(text):
    match = re.fullmatch(r'([a-f0-9]{32})\s+\*?iraq-latest\.osm\.pbf\s*', text)
    if not match:
        raise ValueError('Unexpected official checksum response')
    return match[1]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Only the latest-to-dated PBF alias may redirect, once, within the same approved origin."""
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        origin = next((o for o in ORIGINS if request.full_url == o + 'iraq-latest.osm.pbf'), None)
        if (origin is None or request.get_method() != 'GET'
                or code not in (301, 302, 303, 307, 308)
                or re.fullmatch(re.escape(origin) + r'iraq-\d{6}\.osm\.pbf', newurl) is None):
            raise ValueError('Unexpected source redirect')
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def fetch(name, limit, output=None, *, sleep=time.sleep):
    if name not in ('index.html', 'iraq-latest.osm.pbf.md5', 'iraq-latest.osm.pbf'):
        raise ValueError('Unknown source resource')
    for attempt in range(ATTEMPTS):
        for origin, timeout in ((ORIGIN, 8), (RELAY, 60)):
            if output is not None:
                output.seek(0)
                output.truncate()
            try:
                with ipv4_first():
                    return fetch_once(name, limit, output, origin=origin, timeout=timeout)
            except Exception as error:
                # Guard failures (ValueError) are never retried; only bounded network faults fall back.
                if not transient(error):
                    raise
                last = error
                print(json.dumps({'retry': name, 'origin': origin, 'attempt': attempt + 1, 'error': repr(error)}), flush=True)
        if attempt == ATTEMPTS - 1:
            raise last
        sleep(BACKOFF_SECONDS * 2 ** attempt)


def fetch_once(name, limit, output=None, *, origin=ORIGIN, timeout=60):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request = urllib.request.Request(origin + name, headers={'User-Agent': 'Dallini-public-map-refresh/1.0', 'Accept-Encoding': 'identity'})
    start, chunks, size = time.monotonic(), [], 0
    with opener.open(request, timeout=timeout) as response:
        if response.status != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity':
            raise ValueError('Unexpected source response')
        declared = response.headers.get('Content-Length')
        if declared is not None and int(declared) > limit:
            raise ValueError('Source exceeds byte budget')
        while block := response.read(1024 * 1024):
            size += len(block)
            if size > limit or time.monotonic() - start > 300:
                raise ValueError('Source exceeds bounded download budget')
            if output is not None:
                output.write(block)
            else:
                chunks.append(block)
        if declared is not None and size != int(declared):
            raise ValueError('Incomplete source download')
    return b''.join(chunks)


def prepare(raw, manifest, previous):
    if (manifest['bytes'] != len(raw) or manifest['sha256'] != hashlib.sha256(raw).hexdigest()
            or manifest['published_md5_verified'] is not True or manifest['latest_snapshot_verified'] is not True
            or manifest['invalid_geometry'] != 0):
        raise ValueError('Extract integrity or geometry check failed')
    candidate = json.loads(raw)
    if not candidate['features'] or candidate['osm_timestamp'] != manifest['osm_timestamp']:
        raise ValueError('Empty automatic extract or conflicting timestamp')
    candidate.update(schema_version=1, revision=previous['revision'], source_sha256=manifest['source_sha256'])
    parse(encode(candidate))
    if candidate == previous:
        return None
    candidate['revision'] += 1
    validate_revision(candidate, previous)
    return parse(encode(candidate))


def _geofabrik_sequence():
    """Fetch current Geofabrik updates sequenceNumber when reachable; None on network error."""
    req = urllib.request.Request(
        ORIGIN + 'updates/state.txt',
        headers={'User-Agent': 'Dallini-public-map-refresh/1.0', 'Accept-Encoding': 'identity'},
    )
    try:
        with ipv4_first():
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status != 200:
                    return None
                for line in resp.read(8192).decode('utf-8', errors='replace').splitlines():
                    if line.startswith('sequenceNumber='):
                        raw = line.split('=', 1)[1].strip()
                        if raw.isdigit():
                            return int(raw)
    except Exception:
        return None
    return None


def refresh_osm_conditions_and_daily(root, source_pbf, expected_md5, timestamp):
    """Build osm-road-conditions.{geojson,json} and osm-daily-incidents.json atomically."""
    from build_osm_road_conditions import build as build_conditions, build_daily_incidents
    folder = Path(root) / 'hazards'
    seq = _geofabrik_sequence()
    cond_manifest = build_conditions(
        source_pbf,
        output=folder / 'osm-road-conditions.geojson',
        expected_md5=expected_md5,
        latest_timestamp=timestamp,
    )
    daily_manifest = build_daily_incidents(
        source_pbf,
        output=folder / 'osm-daily-incidents.json',
        expected_md5=expected_md5,
        latest_timestamp=timestamp,
        geofabrik_sequence=seq,
        include_osm_api=True,
    )
    return {'ok': True, 'osm_road_conditions': cond_manifest, 'osm_daily_incidents': daily_manifest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--source', type=Path, help='Existing source bytes for reproducibility verification')
    parser.add_argument('--verify-current', action='store_true', help='Reproduce extraction even when the official checksum is unchanged')
    args = parser.parse_args()
    folder = args.root / 'hazards'
    current_path = folder / 'road-hazards.geojson'
    previous_bytes = current_path.read_bytes()
    previous = parse(previous_bytes)
    page = fetch('index.html', 1024 * 1024).decode('utf-8')
    timestamp = page_timestamp(page)
    expected = checksum(fetch('iraq-latest.osm.pbf.md5', 1024).decode('ascii'))
    if timestamp < previous['osm_timestamp']:
        raise ValueError('Official source date regressed; keeping current data')
    provenance_path = folder / 'provenance.json'
    prior = json.loads(provenance_path.read_text(encoding='utf-8'))
    if (not args.source and not args.verify_current and timestamp == previous['osm_timestamp'] and expected == prior.get('source_md5')
            and prior.get('display_snapshot', {}).get('sha256') == hashlib.sha256(previous_bytes).hexdigest()):
        print(json.dumps({'changed': False, 'revision': previous['revision'], 'reason': 'official snapshot unchanged'}))
        return
    # Import native dependencies only when a fresh extraction is needed.
    from build_native_road_hazards import build
    with tempfile.TemporaryDirectory(prefix='dallini-signs-') as temporary:
        stage = Path(temporary)
        source = args.source or stage / 'iraq-latest.osm.pbf'
        if not args.source:
            with source.open('xb') as stream:
                fetch('iraq-latest.osm.pbf', MAX_SOURCE, stream)
        if checksum(fetch('iraq-latest.osm.pbf.md5', 1024).decode('ascii')) != expected:
            raise ValueError('Official publication changed during download; keep current data')
        extracted = stage / 'extracted.geojson'
        manifest = build(source, extracted, expected, timestamp)
        candidate = prepare(extracted.read_bytes(), manifest, previous)
        if candidate is None:
            print(json.dumps({'changed': False, 'revision': previous['revision'], 'reason': 'verified identical extraction'}))
            return
        payload = encode(candidate)
        receipt = dict(revision=candidate['revision'], bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
                       features=len(candidate['features']), osm_timestamp=timestamp, source_sha256=candidate['source_sha256'],
                       features_by_kind=manifest['features_by_kind'])
        provenance = manifest | {'display_snapshot': receipt, 'refreshed_at': datetime.now(timezone.utc).isoformat()}
        # Neither file is externally visible until the workflow commits both together.
        if current_path.read_bytes() != previous_bytes:
            raise ValueError('Snapshot changed concurrently')
        current_path.write_bytes(payload)
        provenance_path.write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps({'changed': True, **receipt}))


if __name__ == '__main__':
    main()
