"""
SkyCadastre backend.
- Ingests DJI Fly flight tracks (KML / KMZ / GPX)
- Queries TKGM public CBS API for each track point to resolve
  (il / ilce / mahalle / ada / parsel / nitelik / geometry)
- Persists flights + resolved parcels in MongoDB
"""
from __future__ import annotations

import io
import logging
import math
import os
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional, Tuple

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, File, HTTPException, Query, UploadFile
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]
flights_col = db["flights"]
parcels_cache_col = db["parcels_cache"]

app = FastAPI(title="SkyCadastre API")
api = APIRouter(prefix="/api")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("skycadastre")

TKGM_BASE = os.environ.get(
    "TKGM_BASE_URL",
    "https://cbsapi.tkgm.gov.tr/megsiswebapi.v3.1/api",
)
TKGM_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (compatible; SkyCadastre/1.0)",
}

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TrackPoint(BaseModel):
    lat: float
    lng: float
    alt: Optional[float] = None
    t: Optional[str] = None  # ISO timestamp


class ParcelInfo(BaseModel):
    key: str  # mahalleId/adaNo/parselNo
    mahalleId: Optional[int] = None
    ilAd: str = ""
    ilceAd: str = ""
    mahalleAd: str = ""
    adaNo: str = ""
    parselNo: str = ""
    nitelik: str = ""
    mevkii: str = ""
    pafta: str = ""
    alan: str = ""
    ozet: str = ""
    center: Optional[dict] = None  # {lat, lng}
    geometry: Optional[dict] = None  # GeoJSON geometry


class Flight(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    name: str
    source_format: str  # kml / kmz / gpx
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    point_count: int
    distance_m: float
    track: List[TrackPoint]
    bbox: dict  # {minLat, maxLat, minLng, maxLng}
    parcels: List[ParcelInfo] = []
    resolved: bool = False


class FlightSummary(BaseModel):
    id: str
    name: str
    created_at: str
    point_count: int
    distance_m: float
    parcel_count: int
    resolved: bool
    bbox: dict


# ---------------------------------------------------------------------------
# Track parsers (KML / KMZ / GPX)
# ---------------------------------------------------------------------------


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_coord_triplet(text: str) -> List[TrackPoint]:
    """KML <coordinates> = 'lng,lat[,alt] lng,lat[,alt] ...'"""
    points: List[TrackPoint] = []
    for raw in re.split(r"\s+", (text or "").strip()):
        if not raw:
            continue
        parts = raw.split(",")
        if len(parts) < 2:
            continue
        try:
            lng = float(parts[0])
            lat = float(parts[1])
            alt = float(parts[2]) if len(parts) >= 3 else None
        except ValueError:
            continue
        points.append(TrackPoint(lat=lat, lng=lng, alt=alt))
    return points


def parse_kml(xml_bytes: bytes) -> List[TrackPoint]:
    root = ET.fromstring(xml_bytes)
    pts: List[TrackPoint] = []
    for elem in root.iter():
        tag = _strip_ns(elem.tag).lower()
        if tag == "coordinates" and elem.text:
            pts.extend(_parse_coord_triplet(elem.text))
        elif tag == "gx:coord" or tag == "coord":  # gx:Track
            if elem.text:
                parts = elem.text.strip().split()
                if len(parts) >= 2:
                    try:
                        lng = float(parts[0])
                        lat = float(parts[1])
                        alt = float(parts[2]) if len(parts) >= 3 else None
                        pts.append(TrackPoint(lat=lat, lng=lng, alt=alt))
                    except ValueError:
                        pass
    return pts


def parse_kmz(kmz_bytes: bytes) -> List[TrackPoint]:
    with zipfile.ZipFile(io.BytesIO(kmz_bytes)) as z:
        # doc.kml is standard; fall back to first .kml file
        kml_name = None
        for name in z.namelist():
            if name.lower().endswith("doc.kml"):
                kml_name = name
                break
        if kml_name is None:
            for name in z.namelist():
                if name.lower().endswith(".kml"):
                    kml_name = name
                    break
        if kml_name is None:
            raise ValueError("KMZ içinde .kml dosyası bulunamadı")
        with z.open(kml_name) as f:
            return parse_kml(f.read())


def parse_gpx(xml_bytes: bytes) -> List[TrackPoint]:
    root = ET.fromstring(xml_bytes)
    pts: List[TrackPoint] = []
    for elem in root.iter():
        tag = _strip_ns(elem.tag).lower()
        if tag in ("trkpt", "rtept", "wpt"):
            try:
                lat = float(elem.attrib.get("lat"))
                lon = float(elem.attrib.get("lon"))
            except (TypeError, ValueError):
                continue
            alt = None
            t = None
            for child in list(elem):
                ct = _strip_ns(child.tag).lower()
                if ct == "ele" and child.text:
                    try:
                        alt = float(child.text.strip())
                    except ValueError:
                        pass
                elif ct == "time" and child.text:
                    t = child.text.strip()
            pts.append(TrackPoint(lat=lat, lng=lon, alt=alt, t=t))
    return pts


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    R = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def total_distance_m(pts: List[TrackPoint]) -> float:
    total = 0.0
    for i in range(1, len(pts)):
        total += haversine_m(pts[i - 1].lat, pts[i - 1].lng, pts[i].lat, pts[i].lng)
    return total


def compute_bbox(pts: List[TrackPoint]) -> dict:
    lats = [p.lat for p in pts]
    lngs = [p.lng for p in pts]
    return {
        "minLat": min(lats),
        "maxLat": max(lats),
        "minLng": min(lngs),
        "maxLng": max(lngs),
    }


def sample_points_by_distance(pts: List[TrackPoint], step_m: float = 15.0) -> List[TrackPoint]:
    """Reduce dense tracks: keep first point + one point every step_m meters."""
    if not pts:
        return []
    kept = [pts[0]]
    last = pts[0]
    for p in pts[1:]:
        if haversine_m(last.lat, last.lng, p.lat, p.lng) >= step_m:
            kept.append(p)
            last = p
    if kept[-1] is not pts[-1]:
        kept.append(pts[-1])
    return kept


# ---------------------------------------------------------------------------
# TKGM client
# ---------------------------------------------------------------------------


async def tkgm_parcel_by_coord(lat: float, lng: float) -> Optional[dict]:
    """Query TKGM public CBS API. Returns raw GeoJSON Feature or None."""
    # Cache by rounded coordinate (5 decimals ~ 1m) to avoid hammering.
    cache_key = f"{round(lat, 5)}|{round(lng, 5)}"
    cached = await parcels_cache_col.find_one({"_id": cache_key})
    if cached is not None:
        return cached.get("feature")

    url = f"{TKGM_BASE}/parsel/{lat}/{lng}/"
    try:
        async with httpx.AsyncClient(timeout=15.0, headers=TKGM_HEADERS) as c:
            r = await c.get(url)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict) and data.get("type") == "Feature":
                await parcels_cache_col.update_one(
                    {"_id": cache_key},
                    {"$set": {"feature": data, "ts": datetime.now(timezone.utc).isoformat()}},
                    upsert=True,
                )
                return data
        # 404 = "Parsel Bulunamadı" — store null so we don't retry
        await parcels_cache_col.update_one(
            {"_id": cache_key},
            {"$set": {"feature": None, "ts": datetime.now(timezone.utc).isoformat()}},
            upsert=True,
        )
        return None
    except Exception as e:
        log.warning(f"TKGM query failed lat={lat} lng={lng}: {e}")
        return None


def feature_to_parcel(feat: dict) -> ParcelInfo:
    props = feat.get("properties") or {}
    geom = feat.get("geometry") or {}
    ada = str(props.get("adaNo") or "").strip()
    parsel = str(props.get("parselNo") or "").strip()
    mahalle_id = props.get("mahalleId")
    key = f"{mahalle_id}/{ada}/{parsel}"
    center = None
    if geom.get("type") == "Polygon" and geom.get("coordinates"):
        ring = geom["coordinates"][0]
        if ring:
            center = {
                "lat": sum(c[1] for c in ring) / len(ring),
                "lng": sum(c[0] for c in ring) / len(ring),
            }
    return ParcelInfo(
        key=key,
        mahalleId=mahalle_id if isinstance(mahalle_id, int) else None,
        ilAd=str(props.get("ilAd") or ""),
        ilceAd=str(props.get("ilceAd") or ""),
        mahalleAd=str(props.get("mahalleAd") or ""),
        adaNo=ada,
        parselNo=parsel,
        nitelik=str(props.get("nitelik") or ""),
        mevkii=str(props.get("mevkii") or ""),
        pafta=str(props.get("pafta") or ""),
        alan=str(props.get("alan") or ""),
        ozet=str(props.get("ozet") or ""),
        center=center,
        geometry=geom if geom else None,
    )


async def resolve_parcels_for_track(track: List[TrackPoint], step_m: float = 20.0) -> List[ParcelInfo]:
    sampled = sample_points_by_distance(track, step_m=step_m)
    log.info(f"Resolving parcels: track={len(track)} sampled={len(sampled)}")
    seen: dict[str, ParcelInfo] = {}
    for p in sampled:
        feat = await tkgm_parcel_by_coord(p.lat, p.lng)
        if not feat:
            continue
        parcel = feature_to_parcel(feat)
        if parcel.key in seen:
            continue
        seen[parcel.key] = parcel
    return list(seen.values())


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@api.get("/")
async def root():
    return {"service": "skycadastre", "ok": True}


@api.get("/tkgm/parcel")
async def api_tkgm_parcel(lat: float = Query(...), lng: float = Query(...)):
    feat = await tkgm_parcel_by_coord(lat, lng)
    if not feat:
        raise HTTPException(status_code=404, detail="Bu koordinatta parsel bulunamadı")
    return feature_to_parcel(feat).dict()


@api.post("/flights/upload", response_model=Flight)
async def api_upload_flight(file: UploadFile = File(...), name: Optional[str] = None):
    raw_name = file.filename or "flight"
    ext = raw_name.lower().rsplit(".", 1)[-1] if "." in raw_name else ""
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Dosya boş")

    # Deduplicate: same filename + same file size ⇒ return existing flight
    size = len(content)
    existing = await flights_col.find_one(
        {"source_name": raw_name, "source_size": size}, {"_id": 0}
    )
    if existing:
        return Flight(**existing)

    try:
        if ext == "kml":
            pts = parse_kml(content)
            source = "kml"
        elif ext == "kmz":
            pts = parse_kmz(content)
            source = "kmz"
        elif ext == "gpx":
            pts = parse_gpx(content)
            source = "gpx"
        else:
            raise HTTPException(status_code=400, detail="Desteklenen formatlar: .kml, .kmz, .gpx")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Dosya çözümlenemedi: {e}")

    if len(pts) < 2:
        raise HTTPException(status_code=400, detail="Dosyada geçerli GPS izi bulunamadı")

    display_name = name or raw_name.rsplit(".", 1)[0]
    flight = Flight(
        name=display_name,
        source_format=source,
        point_count=len(pts),
        distance_m=round(total_distance_m(pts), 2),
        track=pts,
        bbox=compute_bbox(pts),
    )
    doc = flight.model_dump()
    doc["source_name"] = raw_name
    doc["source_size"] = size
    await flights_col.insert_one(doc)
    return flight


class PhotoPointsPayload(BaseModel):
    name: str
    points: List[TrackPoint]


@api.post("/flights/from-photos", response_model=Flight)
async def api_flight_from_photos(payload: PhotoPointsPayload):
    if len(payload.points) < 1:
        raise HTTPException(status_code=400, detail="En az 1 GPS'li fotoğraf gerekiyor")
    # Sort by timestamp if provided
    pts = list(payload.points)
    if all(p.t for p in pts):
        pts.sort(key=lambda p: p.t or "")
    # If only one point, bbox uses a tiny epsilon around it to keep frontend maps happy.
    if len(pts) == 1:
        p0 = pts[0]
        bbox = {
            "minLat": p0.lat - 0.0001,
            "maxLat": p0.lat + 0.0001,
            "minLng": p0.lng - 0.0001,
            "maxLng": p0.lng + 0.0001,
        }
    else:
        bbox = compute_bbox(pts)
    flight = Flight(
        name=payload.name,
        source_format="photos",
        point_count=len(pts),
        distance_m=round(total_distance_m(pts), 2),
        track=pts,
        bbox=bbox,
    )
    doc = flight.model_dump()
    doc["source_name"] = f"photos::{payload.name}"
    doc["source_size"] = 0
    await flights_col.insert_one(doc)
    return flight


@api.get("/flights", response_model=List[FlightSummary])
async def api_list_flights():
    docs = await flights_col.find({}, {"_id": 0, "track": 0, "parcels": 0}).sort("created_at", -1).to_list(500)
    result: List[FlightSummary] = []
    for d in docs:
        d.setdefault("parcel_count", 0)
        d["parcel_count"] = d.get("parcel_count") or 0
        result.append(
            FlightSummary(
                id=d["id"],
                name=d["name"],
                created_at=d["created_at"],
                point_count=d["point_count"],
                distance_m=d["distance_m"],
                parcel_count=d.get("parcel_count", 0),
                resolved=d.get("resolved", False),
                bbox=d["bbox"],
            )
        )
    return result


@api.get("/flights/{flight_id}", response_model=Flight)
async def api_get_flight(flight_id: str):
    doc = await flights_col.find_one({"id": flight_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Uçuş bulunamadı")
    return Flight(**doc)


@api.post("/flights/{flight_id}/resolve", response_model=Flight)
async def api_resolve_flight(flight_id: str, step_m: float = Query(20.0, ge=5.0, le=200.0)):
    doc = await flights_col.find_one({"id": flight_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Uçuş bulunamadı")
    flight = Flight(**doc)
    parcels = await resolve_parcels_for_track(flight.track, step_m=step_m)
    flight.parcels = parcels
    flight.resolved = True
    await flights_col.update_one(
        {"id": flight_id},
        {"$set": {
            "parcels": [p.model_dump() for p in parcels],
            "parcel_count": len(parcels),
            "resolved": True,
        }},
    )
    return flight


@api.delete("/flights/{flight_id}")
async def api_delete_flight(flight_id: str):
    r = await flights_col.delete_one({"id": flight_id})
    return {"deleted": r.deleted_count == 1}


app.include_router(api)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("shutdown")
async def _shutdown():
    client.close()
