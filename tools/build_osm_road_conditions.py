"""Build licensed permanent Iraq OSM road hazards (speed bumps, road dips, fixed checkpoints).

Source: Geofabrik Iraq OSM extract (ODbL-1.0).
https://wiki.openstreetmap.org/wiki/Key:traffic_calming
https://wiki.openstreetmap.org/wiki/Tag:police%3Dcheckpoint

Emits ONLY permanent physical on-road features (speed_bump, road_dip, police_checkpoint).
Dynamic road closures and construction/roadworks come exclusively from live TTL-bounded feeds
(/v1/feeds/licensed-incidents and verified Dallini community reports) — never from stale static
OSM construction ways or unverified barrier=block / access=no nodes.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import urllib.error
import urllib.request

try:
    import httpx
except ImportError:  # pragma: no cover - optional in minimal public-data CI
    httpx = None

import osmium
from shapely.geometry import shape

if __package__:
    from .build_native_road_hazards import VERTICAL_CALMING, INACTIVE, file_digest
else:
    from build_native_road_hazards import VERTICAL_CALMING, INACTIVE, file_digest

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "data/iraq-latest.osm.pbf"
DEFAULT_OUTPUT = ROOT / "hazards/osm-road-conditions.geojson"
DAILY_INCIDENTS_OUTPUT = ROOT / "hazards/osm-daily-incidents.json"
ANDROID_ASSET_OUTPUT = ROOT / "mobile/android/app/src/main/assets/map-assets/osm-road-conditions.geojson"

IRAQ_BOUNDS = (36.5, 27.0, 50.5, 39.0)
MAX_FEATURES = 20_000
MAX_BYTES = 8_000_000
NEW_FEATURE_WINDOW_DAYS = 14
DAILY_INCIDENT_WINDOW_DAYS = 14
MAX_DAILY_INCIDENTS = 500
MAX_DAILY_INCIDENTS_BYTES = 512 * 1024
DAILY_DEDUP_METRES = 150.0
OSM_API_CAPABILITIES_URL = "https://api.openstreetmap.org/api/capabilities.json"
OSM_API_NOTES_URL = "https://api.openstreetmap.org/api/0.6/notes.json"
OSM_USER_AGENT = "Dallini-OSM-Feeder/1.0 (+https://dallini-mobile-info.qasm.workers.dev)"

IRAQ_OSM_NOTE_HUBS: dict[str, tuple[float, float, float, float]] = {
    "baghdad": (44.05, 33.10, 44.70, 33.55),
    "basra": (47.55, 30.30, 48.05, 30.70),
    "erbil": (43.80, 36.05, 44.25, 36.35),
    "mosul": (42.95, 36.20, 43.40, 36.50),
    "najaf_karbala": (43.90, 31.90, 44.50, 32.70),
    "kirkuk": (44.20, 35.30, 44.60, 35.60),
}

DRIVABLE_HIGHWAYS = frozenset({
    "motorway", "trunk", "primary", "secondary", "tertiary", "unclassified",
    "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link",
})
EXCLUDED_ROAD_HIGHWAYS = frozenset({
    "footway", "pedestrian", "cycleway", "path", "steps", "service", "track", "bridleway", "corridor",
})
ALLOWED_OSM_HAZARDS = frozenset({
    "pothole", "falling_rocks", "flooding", "bump", "damaged_road",
    "loose_gravel", "slippery", "roadworks", "bad_road",
})

DIP_CALMING = {"dip", "damaged_road"}
EXCLUDED_STATUS_KEYS = ("disused", "abandoned", "demolished", "removed", "proposed")

PROPERTY_KEYS = (
    "name", "name:ar", "name:en", "name:ku", "name:ckb", "ref", "operator",
    "highway", "barrier", "traffic_calming", "police", "direction", "maxspeed",
    "opening_hours", "check_date", "survey:date", "start_date", "end_date",
)

PRIORITY_ORDER = {
    "police_checkpoint": 0,
    "speed_bump": 1,
    "road_dip": 2,
}

DAILY_PRIORITY_ORDER = {
    "closure": 0,
    "accident": 1,
    "flood": 2,
    "traffic_heavy": 3,
    "construction": 4,
    "speed_bump": 5,
    "road_dip": 6,
    "temp_checkpoint": 7,
    "hazard_on_road": 8,
}

DAILY_TITLES_AR = {
    "closure": "إغلاق طريق (OSM)",
    "accident": "حادث مروري (OSM)",
    "flood": "تجمع مياه / فيضان (OSM)",
    "traffic_heavy": "ازدحام مروري (OSM)",
    "construction": "أعمال طرق (OSM)",
    "speed_bump": "مطب صناعي جديد (OSM)",
    "road_dip": "هبوط طريق جديد (OSM)",
    "temp_checkpoint": "سيطرة / نقطة تفتيش (OSM)",
    "hazard_on_road": "خطر على الطريق (OSM)",
}

_NOTE_POI_NOISE_RE = re.compile(
    r"(?:add verified|poi name|poi types|amenity=|tourism-|shop=|dentist|clinic|restaurant|imagery|"
    r"اسم المحل|عيادة|مطعم|مسجد|جامع|صيدلية|مقهى|محل باسم|غير موجود)",
    re.IGNORECASE,
)
_NOTE_CLOSURE_RE = re.compile(
    r"(?:\broad\s*closed\b|\bclosure\b|\bblocked\b|\bbarricade\b|طريق\s*مغلق|شارع\s*مغلق|قطع\s*(?:طريق|شارع)|إغلاق|اغلاق|مقطوع|مسدود)",
    re.IGNORECASE,
)
_NOTE_ACCIDENT_RE = re.compile(
    r"(?:\baccident\b|\bcrash\b|\bcollision\b|\bvehicle\s+incident\b|حادث(?:\s*مروري)?|تصادم|اصطدام|انقلاب)",
    re.IGNORECASE,
)
_NOTE_BUMP_RE = re.compile(
    r"(?:\bspeed\s*bump\b|\bspeed\s*hump\b|\btraffic_calming\b|\bnew\s*bump\b|\bbump\b|مطب(?:\s*صناعي|\s*جديد)?|طسة|طسه)",
    re.IGNORECASE,
)
_NOTE_DIP_RE = re.compile(
    r"(?:\bpothole\b|\broad\s*dip\b|\bsinkhole\b|\bdamaged\s*road\b|حفرة|حفر|هبوط|تخسف|تضرر\s*الطريق)",
    re.IGNORECASE,
)
_NOTE_TRAFFIC_RE = re.compile(
    r"(?:\bheavy\s*traffic\b|\btraffic\s*jam\b|\bcongestion\b|\bgridlock\b|ازدحام|زخم\s*مروري|اختناق|توقف\s*السير)",
    re.IGNORECASE,
)
_NOTE_CONSTRUCTION_RE = re.compile(
    r"(?:\bconstruction\b|\broadwork\b|\broadworks\b|\bpaving\b|\bdetour\b|أعمال\s*طرق|اعمال\s*طرق|حفريات|تعبيد|إكساء|اكساء|تحويلة)",
    re.IGNORECASE,
)
_NOTE_CHECKPOINT_RE = re.compile(
    r"(?:\bcheckpoint\b|سيطرة|نقطة\s*تفتيش|مفرزة)",
    re.IGNORECASE,
)
_NOTE_FLOOD_RE = re.compile(
    r"(?:\bflood\b|\bflooded\b|\bwater\s*on\s*road\b|فيضان|تجمع\s*مياه|غرق\s*الشارع|سيول)",
    re.IGNORECASE,
)
_NOTE_HAZARD_RE = re.compile(
    r"(?:\broad\s*hazard\b|\bdebris\b|\bfallen\s*rock\b|خطر\s*(?:على\s*)?الطريق|عائق|أنقاض|انقاض)",
    re.IGNORECASE,
)


def in_iraq_bounds(lon: float, lat: float) -> bool:
    min_lon, min_lat, max_lon, max_lat = IRAQ_BOUNDS
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat


def classify_road_conditions(tags: dict[str, str], *, is_node: bool = False) -> list[str]:
    """Classify an OSM tag set into permanent physical on-road conditions only."""
    if any(tags.get(k) in INACTIVE for k in EXCLUDED_STATUS_KEYS):
        return []

    highway = tags.get("highway", "").strip()
    construction_val = tags.get("construction", "").strip()
    if highway == "construction" or (construction_val and construction_val not in ("no", "none")):
        return []

    barrier = tags.get("barrier", "").strip()
    calming = {part.strip() for part in tags.get("traffic_calming", "").split(";") if part.strip()}

    kinds: list[str] = []
    if calming & VERTICAL_CALMING or barrier in ("bump", "speed_bump"):
        kinds.append("speed_bump")
    if calming & DIP_CALMING:
        kinds.append("road_dip")
    if tags.get("police") == "checkpoint":
        kinds.append("police_checkpoint")

    return kinds


def _valid_elem_timestamp(obj) -> datetime | None:
    ts = getattr(obj, "timestamp", None)
    if ts is None or not isinstance(ts, datetime):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if ts.year < 2005:
        return None
    return ts


def _format_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    normalized = ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class RoadConditionsExtractor(osmium.SimpleHandler):
    def __init__(self, reference_dt: datetime | None = None):
        super().__init__()
        self.records: dict[str, dict] = {}
        self.counts: Counter = Counter()
        self.factory = osmium.geom.GeoJSONFactory()
        self.reference_dt = reference_dt
        self.cutoff_dt = (reference_dt - timedelta(days=NEW_FEATURE_WINDOW_DAYS)) if reference_dt else None

    @property
    def features(self) -> list[dict]:
        items = list(self.records.values())
        items.sort(key=lambda f: (PRIORITY_ORDER.get(f["properties"]["kind"], 99), f["id"]))
        if len(items) > MAX_FEATURES:
            items = items[:MAX_FEATURES]
        return items

    def _save(
        self,
        identifier: str,
        tags: dict[str, str],
        lon: float,
        lat: float,
        origin: str,
        *,
        is_node: bool,
        elem_dt: datetime | None = None,
    ):
        if not in_iraq_bounds(lon, lat):
            self.counts["outside_iraq"] += 1
            return
        kinds = classify_road_conditions(tags, is_node=is_node)
        if not kinds:
            return
        is_new = bool(elem_dt is not None and self.cutoff_dt is not None and elem_dt >= self.cutoff_dt)
        ts_str = _format_iso_utc(elem_dt)
        _, osm_type, osm_id = identifier.split(":")
        for kind in kinds:
            fid = f"{identifier}:{kind}"
            props = {k: str(tags[k])[:512] for k in PROPERTY_KEYS if tags.get(k)}
            props.update(
                kind=kind,
                source_id=identifier,
                source="OpenStreetMap",
                osm_type=osm_type,
                osm_id=int(osm_id),
                license="ODbL-1.0",
                geometry_origin=origin,
            )
            if ts_str is not None:
                props["osm_timestamp"] = ts_str
            if is_new:
                props["newly_added"] = True
            self.records[fid] = {
                "type": "Feature",
                "id": fid,
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": props,
            }

    def node(self, node):
        tags = dict(node.tags)
        if classify_road_conditions(tags, is_node=True) and node.location.valid():
            self._save(
                f"osm:node:{node.id}",
                tags,
                node.location.lon,
                node.location.lat,
                "mapped_node",
                is_node=True,
                elem_dt=_valid_elem_timestamp(node),
            )

    def way(self, way):
        tags = dict(way.tags)
        if not classify_road_conditions(tags, is_node=False):
            return
        try:
            line = shape(json.loads(self.factory.create_linestring(way)))
            if line.is_empty:
                self.counts["invalid_geometry"] += 1
                return
            pt = line.interpolate(0.5, normalized=True)
            self._save(
                f"osm:way:{way.id}",
                tags,
                pt.x,
                pt.y,
                "mapped_way_midpoint",
                is_node=False,
                elem_dt=_valid_elem_timestamp(way),
            )
        except (RuntimeError, ValueError, osmium.InvalidLocationError):
            self.counts["invalid_geometry"] += 1


def extract(source: Path, *, reference_dt: datetime | None = None) -> RoadConditionsExtractor:
    handler = RoadConditionsExtractor(reference_dt=reference_dt)
    handler.apply_file(
        str(source),
        locations=True,
        idx="flex_mem",
        filters=[
            osmium.filter.KeyFilter(
                "highway", "construction", "barrier", "traffic_calming", "police",
            )
        ],
    )
    handler.counts.update(f["properties"]["kind"] for f in handler.features)
    return handler


def _check_existing(timestamp: str | None, *targets: Path | None) -> int:
    incoming = _parse_iso_utc(timestamp)
    next_revision = 1
    for target in targets:
        if target is None or not target.is_file():
            continue
        existing = json.loads(target.read_bytes())
        prev_ts = existing.get("osm_timestamp")
        prev_dt = _parse_iso_utc(prev_ts)
        if prev_dt is not None and (incoming is None or incoming < prev_dt):
            raise ValueError(
                f"Cannot replace newer OSM road conditions in {target} ({prev_ts}) with {timestamp or 'an undated extract'}"
            )
        prev_rev = existing.get("revision")
        if isinstance(prev_rev, int) and prev_rev >= next_revision:
            next_revision = prev_rev + 1
    return next_revision


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def build(
    source: Path = DEFAULT_SOURCE,
    output: Path = DEFAULT_OUTPUT,
    *,
    expected_md5: str | None = None,
    latest_timestamp: str | None = None,
    android_output: Path | None = None,
) -> dict:
    source, output = Path(source), Path(output)
    actual_md5 = file_digest(source, "md5")
    if expected_md5 is not None and actual_md5.lower() != expected_md5.lower():
        raise ValueError("Source MD5 does not match the published Geofabrik checksum")
    source_sha256 = file_digest(source, "sha256")
    with osmium.io.Reader(str(source)) as reader:
        header = reader.header()
        timestamp = header.get("osmosis_replication_timestamp") or header.get("timestamp")
    if not timestamp:
        raise ValueError("Source is missing its OSM snapshot timestamp")
    if latest_timestamp is not None and timestamp != latest_timestamp:
        raise ValueError("Source does not match the latest verified Geofabrik timestamp")

    manifest_path = output.with_suffix(".json")
    revision = _check_existing(timestamp, output, manifest_path, android_output)

    ref_dt = _parse_iso_utc(timestamp)
    handler = extract(source, reference_dt=ref_dt)
    features = handler.features
    collection = {
        "type": "FeatureCollection",
        "name": "Iraq licensed OSM road conditions",
        "attribution": "© OpenStreetMap contributors, ODbL 1.0",
        "schema_version": 1,
        "revision": revision,
        "osm_timestamp": timestamp,
        "source_sha256": source_sha256,
        "features": features,
    }
    payload = json.dumps(collection, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_BYTES:
        raise ValueError(f"Generated osm-road-conditions payload exceeds {MAX_BYTES} bytes ({len(payload)})")

    _write_atomic(output, payload)
    if android_output is not None:
        _write_atomic(Path(android_output), payload)

    counts = dict(Counter(f["properties"]["kind"] for f in features))
    new_bumps_14d = sum(
        1 for f in features
        if f["properties"].get("newly_added") is True
        and f["properties"].get("kind") in ("speed_bump", "road_dip")
    )
    manifest = {
        "ok": True,
        "asset": output.name,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "schema_version": 1,
        "revision": revision,
        "source": source.name,
        "source_url": "https://download.geofabrik.de/asia/iraq.html",
        "osm_timestamp": timestamp,
        "source_sha256": source_sha256,
        "source_md5": actual_md5,
        "published_md5_verified": expected_md5 is not None,
        "latest_snapshot_verified": latest_timestamp is not None,
        "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "license": "ODbL-1.0",
        "attribution": "© OpenStreetMap contributors, ODbL 1.0",
        "total_features": len(features),
        "new_bumps_14d": new_bumps_14d,
        "features_by_kind": counts,
        "invalid_geometry": handler.counts["invalid_geometry"],
        "outside_iraq": handler.counts["outside_iraq"],
    }
    _write_atomic(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    print(json.dumps(manifest, ensure_ascii=False), flush=True)
    return manifest


def _haversine_metres(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2.0) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2.0) ** 2
    )
    return 2.0 * 6_371_008.8 * math.asin(min(1.0, math.sqrt(a)))


def _sanitize_text(raw: str | None, max_len: int) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f<>]", " ", raw)
    return re.sub(r"\s+", " ", cleaned).strip()[:max_len]


def _parse_osm_note_date(raw: str | None) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(" UTC"):
        text = text[:-4].strip() + "+00:00"
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def classify_osm_note_incident(text: str | None) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    clean = _sanitize_text(text, 800)
    if not clean or _NOTE_POI_NOISE_RE.search(clean):
        return None
    if _NOTE_CLOSURE_RE.search(clean):
        return "closure"
    if _NOTE_ACCIDENT_RE.search(clean):
        return "accident"
    if _NOTE_BUMP_RE.search(clean):
        return "speed_bump"
    if _NOTE_DIP_RE.search(clean):
        return "road_dip"
    if _NOTE_TRAFFIC_RE.search(clean):
        return "traffic_heavy"
    if _NOTE_CONSTRUCTION_RE.search(clean):
        return "construction"
    if _NOTE_CHECKPOINT_RE.search(clean):
        return "temp_checkpoint"
    if _NOTE_FLOOD_RE.search(clean):
        return "flood"
    if _NOTE_HAZARD_RE.search(clean):
        return "hazard_on_road"
    return None


def _http_get_json(url: str, *, timeout: float = 12.0, transport=None) -> tuple[int, dict]:
    if transport is not None or httpx is not None:
        kwargs = {
            "timeout": httpx.Timeout(timeout, connect=8.0),
            "follow_redirects": False,
            "trust_env": False,
            "headers": {"Accept": "application/json", "User-Agent": OSM_USER_AGENT},
        }
        if transport is not None:
            kwargs["transport"] = transport
        with httpx.Client(**kwargs) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return resp.status_code, {}
            return resp.status_code, resp.json()
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": OSM_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return resp.status, {}
            return resp.status, json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def fetch_osm_api_notes(
    now_utc: datetime | None = None,
    *,
    window_days: int = DAILY_INCIDENT_WINDOW_DAYS,
    transport=None,
) -> tuple[list[dict], dict]:
    now_dt = now_utc or datetime.now(timezone.utc)
    cutoff_dt = now_dt - timedelta(days=window_days)
    capabilities_ok = False
    try:
        cap_status, cap_json = _http_get_json(OSM_API_CAPABILITIES_URL, timeout=10.0, transport=transport)
        capabilities_ok = cap_status == 200 and str((cap_json.get("version") or "")) == "0.6"
    except Exception:
        capabilities_ok = False

    items: list[dict] = []
    seen_ids: set[str] = set()
    hubs_ok = 0
    notes_scanned = 0

    for hub_name, (west, south, east, north) in IRAQ_OSM_NOTE_HUBS.items():
        url = f"{OSM_API_NOTES_URL}?bbox={west},{south},{east},{north}&closed=0&limit=100"
        try:
            status, doc = _http_get_json(url, timeout=12.0, transport=transport)
        except Exception:
            continue
        if status != 200 or doc.get("type") != "FeatureCollection":
            continue
        hubs_ok += 1
        for feat in doc.get("features") or []:
            if not isinstance(feat, dict):
                continue
            coords = (feat.get("geometry") or {}).get("coordinates") or []
            if len(coords) < 2:
                continue
            lon, lat = float(coords[0]), float(coords[1])
            if not in_iraq_bounds(lon, lat):
                continue
            props = feat.get("properties") or {}
            if str(props.get("status") or "").lower() != "open":
                continue
            note_id = props.get("id")
            if not note_id:
                continue
            notes_scanned += 1
            comments = props.get("comments") or []
            comment_texts = [
                str(c.get("text") or "") for c in comments
                if isinstance(c, dict) and isinstance(c.get("text"), str)
            ]
            combined_text = " ".join(comment_texts)
            kind = classify_osm_note_incident(combined_text)
            if kind is None:
                continue
            latest_dt = _parse_osm_note_date(props.get("date_created"))
            for c in comments:
                if isinstance(c, dict):
                    cdt = _parse_osm_note_date(c.get("date"))
                    if cdt is not None and (latest_dt is None or cdt > latest_dt):
                        latest_dt = cdt
            if latest_dt is None or latest_dt < cutoff_dt:
                continue
            ext_id = f"osm:note:{note_id}"
            if ext_id in seen_ids:
                continue
            seen_ids.add(ext_id)
            title = _sanitize_text(comment_texts[-1] if comment_texts else "", 140) or DAILY_TITLES_AR[kind]
            items.append({
                "id": ext_id,
                "provider": "osm_api",
                "kind": kind,
                "title_ar": title,
                "description": f"OSM Note ({hub_name})",
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "osm_timestamp": _format_iso_utc(latest_dt),
                "newly_added": kind in ("speed_bump", "road_dip"),
                "ttl_hours": 12,
                "attribution": "© OpenStreetMap contributors, ODbL 1.0",
                "license": "ODbL-1.0",
            })

    meta = {
        "osm_api_ok": bool(capabilities_ok or hubs_ok > 0),
        "capabilities_ok": capabilities_ok,
        "hubs_ok": hubs_ok,
        "hubs_total": len(IRAQ_OSM_NOTE_HUBS),
        "notes_scanned": notes_scanned,
        "incidents_matched": len(items),
    }
    return items, meta


def _parse_osm_date_only(raw: str | None) -> datetime | None:
    if not isinstance(raw, str):
        return None
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw.strip())
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None


class _DailyGeofabrikExtractor(osmium.SimpleHandler):
    def __init__(self, extract_dt: datetime, window_days: int = DAILY_INCIDENT_WINDOW_DAYS):
        super().__init__()
        self.extract_dt = extract_dt
        self.cutoff_dt = extract_dt - timedelta(days=window_days)
        self.extract_day = datetime(extract_dt.year, extract_dt.month, extract_dt.day, tzinfo=timezone.utc)
        self.factory = osmium.geom.GeoJSONFactory()
        self.candidates: list[dict] = []

    def _is_fresh_or_active(self, elem, tags: dict[str, str]) -> tuple[bool, datetime | None]:
        elem_dt = _valid_elem_timestamp(elem)
        if elem_dt is not None and elem_dt >= self.cutoff_dt:
            return True, elem_dt
        for key in ("end_date", "opening_date"):
            d = _parse_osm_date_only(tags.get(key))
            if d is not None and d >= self.extract_day:
                return True, elem_dt or self.extract_dt
        return False, elem_dt

    def _classify_daily(self, tags: dict[str, str], *, is_node: bool, fresh: bool) -> list[tuple[str, str]]:
        if any(tags.get(k) in INACTIVE for k in EXCLUDED_STATUS_KEYS):
            return []
        if not fresh:
            return []
        hw = tags.get("highway", "").strip()
        if hw in EXCLUDED_ROAD_HIGHWAYS:
            return []

        results: list[tuple[str, str]] = []
        calming = {part.strip() for part in tags.get("traffic_calming", "").split(";") if part.strip()}
        barrier = tags.get("barrier", "").strip()
        if calming & VERTICAL_CALMING or barrier in ("bump", "speed_bump"):
            results.append(("speed_bump", DAILY_TITLES_AR["speed_bump"]))
        if calming & DIP_CALMING:
            results.append(("road_dip", DAILY_TITLES_AR["road_dip"]))
        if tags.get("police") == "checkpoint":
            results.append(("temp_checkpoint", DAILY_TITLES_AR["temp_checkpoint"]))

        construction_val = tags.get("construction", "").strip()
        if hw == "construction":
            if construction_val in DRIVABLE_HIGHWAYS:
                results.append(("construction", DAILY_TITLES_AR["construction"]))
        elif construction_val in DRIVABLE_HIGHWAYS and hw in DRIVABLE_HIGHWAYS:
            results.append(("construction", DAILY_TITLES_AR["construction"]))

        if not is_node and hw in DRIVABLE_HIGHWAYS and (
            tags.get("access") == "no" or tags.get("motor_vehicle") == "no"
        ):
            results.append(("closure", DAILY_TITLES_AR["closure"]))
        elif is_node and barrier in ("block", "jersey_barrier", "debris"):
            results.append(("closure", DAILY_TITLES_AR["closure"]))

        haz = tags.get("hazard", "").strip().lower()
        if haz in ALLOWED_OSM_HAZARDS:
            results.append(("hazard_on_road", DAILY_TITLES_AR["hazard_on_road"]))

        return results

    def _emit(self, identifier: str, tags: dict[str, str], lon: float, lat: float, elem_dt: datetime | None, *, is_node: bool, fresh: bool):
        if not in_iraq_bounds(lon, lat):
            return
        for kind, default_title in self._classify_daily(tags, is_node=is_node, fresh=fresh):
            road_name = _sanitize_text(tags.get("name:ar") or tags.get("name") or tags.get("ref"), 100)
            title = f"{default_title} — {road_name}" if road_name else default_title
            self.candidates.append({
                "id": f"{identifier}:{kind}",
                "provider": "osm_geofabrik",
                "kind": kind,
                "title_ar": title[:160],
                "description": _sanitize_text(tags.get("note") or tags.get("description") or "", 240),
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "osm_timestamp": _format_iso_utc(elem_dt or self.extract_dt),
                "newly_added": kind in ("speed_bump", "road_dip"),
                "ttl_hours": 24,
                "attribution": "© OpenStreetMap contributors, ODbL 1.0",
                "license": "ODbL-1.0",
            })

    def node(self, node):
        tags = dict(node.tags)
        fresh, elem_dt = self._is_fresh_or_active(node, tags)
        if fresh and node.location.valid() and self._classify_daily(tags, is_node=True, fresh=fresh):
            self._emit(f"osm:node:{node.id}", tags, node.location.lon, node.location.lat, elem_dt, is_node=True, fresh=fresh)

    def way(self, way):
        tags = dict(way.tags)
        fresh, elem_dt = self._is_fresh_or_active(way, tags)
        if not fresh or not self._classify_daily(tags, is_node=False, fresh=fresh):
            return
        try:
            line = shape(json.loads(self.factory.create_linestring(way)))
            if line.is_empty:
                return
            pt = line.interpolate(0.5, normalized=True)
            self._emit(f"osm:way:{way.id}", tags, pt.x, pt.y, elem_dt, is_node=False, fresh=fresh)
        except (RuntimeError, ValueError, osmium.InvalidLocationError):
            return


def extract_daily_geofabrik_incidents(
    source: Path,
    extract_dt: datetime,
    *,
    window_days: int = DAILY_INCIDENT_WINDOW_DAYS,
) -> list[dict]:
    handler = _DailyGeofabrikExtractor(extract_dt, window_days=window_days)
    handler.apply_file(
        str(source),
        locations=True,
        idx="flex_mem",
        filters=[
            osmium.filter.KeyFilter(
                "highway", "construction", "access", "motor_vehicle",
                "barrier", "traffic_calming", "police", "hazard",
                "opening_date", "end_date", "check_date",
            )
        ],
    )
    return handler.candidates


def _dedupe_and_cap_daily_items(items: list[dict]) -> list[dict]:
    ordered = sorted(
        items,
        key=lambda item: (
            DAILY_PRIORITY_ORDER.get(item.get("kind", ""), 99),
            0 if item.get("provider") == "osm_api" else 1,
            str(item.get("id", "")),
        ),
    )
    kept: list[dict] = []
    seen_ids: set[str] = set()
    by_kind_buckets: dict[tuple[str, int, int], list[tuple[float, float]]] = {}
    kind_counts: Counter = Counter()
    kind_caps = {
        "closure": 120,
        "construction": 120,
    }
    for item in ordered:
        if len(kept) >= MAX_DAILY_INCIDENTS:
            break
        fid = item.get("id")
        kind = item.get("kind")
        if not fid or not kind or fid in seen_ids:
            continue
        lon, lat = float(item["lon"]), float(item["lat"])
        if not in_iraq_bounds(lon, lat):
            continue
        cap = kind_caps.get(kind)
        if cap is not None and kind_counts[kind] >= cap:
            continue
        cx = int(math.floor(lon / 0.002))
        cy = int(math.floor(lat / 0.002))
        dup = False
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for ex_lon, ex_lat in by_kind_buckets.get((kind, cx + dx, cy + dy), ()):
                    if _haversine_metres(lon, lat, ex_lon, ex_lat) <= DAILY_DEDUP_METRES:
                        dup = True
                        break
                if dup:
                    break
            if dup:
                break
        if dup:
            continue
        seen_ids.add(fid)
        by_kind_buckets.setdefault((kind, cx, cy), []).append((lon, lat))
        kind_counts[kind] += 1
        kept.append(item)
    return kept


def build_daily_incidents(
    source: Path = DEFAULT_SOURCE,
    output: Path = DAILY_INCIDENTS_OUTPUT,
    *,
    expected_md5: str | None = None,
    latest_timestamp: str | None = None,
    geofabrik_sequence: int | None = None,
    include_osm_api: bool = True,
    transport=None,
) -> dict:
    source, output = Path(source), Path(output)
    actual_md5 = file_digest(source, "md5")
    if expected_md5 is not None and actual_md5.lower() != expected_md5.lower():
        raise ValueError("Source MD5 does not match the published Geofabrik checksum")
    source_sha256 = file_digest(source, "sha256")
    with osmium.io.Reader(str(source)) as reader:
        header = reader.header()
        timestamp = header.get("osmosis_replication_timestamp") or header.get("timestamp")
        if geofabrik_sequence is None:
            seq_raw = header.get("osmosis_replication_sequence_number")
            if seq_raw is not None and str(seq_raw).isdigit():
                geofabrik_sequence = int(seq_raw)
    if not timestamp:
        raise ValueError("Source is missing its OSM snapshot timestamp")
    if latest_timestamp is not None and timestamp != latest_timestamp:
        raise ValueError("Source does not match the latest verified Geofabrik timestamp")

    extract_dt = _parse_iso_utc(timestamp) or datetime.now(timezone.utc)
    revision = _check_existing(timestamp, output)

    geofabrik_items = extract_daily_geofabrik_incidents(source, extract_dt)
    if include_osm_api:
        osm_api_items, osm_api_meta = fetch_osm_api_notes(now_utc=datetime.now(timezone.utc), transport=transport)
    else:
        osm_api_items, osm_api_meta = [], {"osm_api_ok": False, "capabilities_ok": False, "hubs_ok": 0, "hubs_total": len(IRAQ_OSM_NOTE_HUBS), "notes_scanned": 0, "incidents_matched": 0}

    combined = _dedupe_and_cap_daily_items(osm_api_items + geofabrik_items)
    counts_by_kind = dict(Counter(item["kind"] for item in combined))
    counts_by_provider = dict(Counter(item["provider"] for item in combined))
    new_bumps_count = sum(1 for item in combined if item.get("kind") in ("speed_bump", "road_dip"))

    doc = {
        "ok": True,
        "geofabrik_ok": True,
        "osm_api_ok": bool(osm_api_meta.get("osm_api_ok", False)),
        "schema_version": 1,
        "revision": revision,
        "source": source.name,
        "source_url": "https://download.geofabrik.de/asia/iraq.html",
        "osm_timestamp": timestamp,
        "geofabrik_md5": actual_md5,
        "geofabrik_sequence": geofabrik_sequence,
        "source_sha256": source_sha256,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "attribution": "© OpenStreetMap contributors, ODbL 1.0",
        "license": "ODbL-1.0",
        "total_items": len(combined),
        "new_bumps_count": new_bumps_count,
        "counts_by_kind": counts_by_kind,
        "counts_by_provider": counts_by_provider,
        "osm_api": osm_api_meta,
        "items": combined,
    }
    payload = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_DAILY_INCIDENTS_BYTES:
        raise ValueError(f"Generated osm-daily-incidents payload exceeds {MAX_DAILY_INCIDENTS_BYTES} bytes ({len(payload)})")
    _write_atomic(output, payload)

    summary = {k: v for k, v in doc.items() if k != "items"}
    summary["bytes"] = len(payload)
    summary["sha256"] = hashlib.sha256(payload).hexdigest()
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--daily-output", type=Path, default=None)
    parser.add_argument("--android-output", type=Path, default=None)
    parser.add_argument("--expected-md5", default=None)
    parser.add_argument("--latest-timestamp", default=None)
    parser.add_argument("--geofabrik-sequence", type=int, default=None)
    parser.add_argument("--include-osm-api", action="store_true")
    args = parser.parse_args()
    build(
        args.source,
        args.output,
        expected_md5=args.expected_md5,
        latest_timestamp=args.latest_timestamp,
        android_output=args.android_output,
    )
    if args.daily_output is not None:
        build_daily_incidents(
            args.source,
            args.daily_output,
            expected_md5=args.expected_md5,
            latest_timestamp=args.latest_timestamp,
            geofabrik_sequence=args.geofabrik_sequence,
            include_osm_api=args.include_osm_api,
        )
