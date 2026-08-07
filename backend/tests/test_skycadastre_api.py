"""SkyCadastre backend tests: flights, from-photos, upload dedup."""
import os
import io
import pytest
import requests

BASE_URL = os.environ.get("EXPO_PUBLIC_BACKEND_URL", "https://aerial-parcel-viewer.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

SAMPLE_KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><LineString><coordinates>
32.4657,36.9756,900
32.4658,36.9757,905
32.4659,36.9758,910
32.4660,36.9759,915
</coordinates></LineString></Placemark></Document></kml>"""


@pytest.fixture
def client():
    s = requests.Session()
    return s


# ---- health ----
def test_root(client):
    r = client.get(f"{API}/")
    assert r.status_code == 200
    assert r.json().get("ok") is True


# ---- list flights (regression) ----
def test_list_flights_returns_array(client):
    r = client.get(f"{API}/flights")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    # store for later use
    pytest.existing_flights = data


def test_previous_test_flight_present(client):
    r = client.get(f"{API}/flights")
    assert r.status_code == 200
    names = [f.get("name") for f in r.json()]
    # not a hard requirement; log if missing
    if "test" not in names:
        pytest.skip(f"'test' flight not present, names={names}")


# ---- from-photos endpoint ----
def test_from_photos_valid_payload(client):
    payload = {
        "name": "TEST_photo_flight",
        "points": [
            {"lat": 36.9756, "lng": 32.4657, "t": "2025-06-01T10:00:00Z"},
            {"lat": 36.9757, "lng": 32.4658, "t": "2025-06-01T10:00:05Z"},
            {"lat": 36.9758, "lng": 32.4659, "t": "2025-06-01T10:00:10Z"},
        ],
    }
    r = client.post(f"{API}/flights/from-photos", json=payload)
    assert r.status_code == 200, r.text
    flight = r.json()
    assert flight["name"] == "TEST_photo_flight"
    assert flight["point_count"] == 3
    assert flight["source_format"] == "photos"
    assert "id" in flight
    # verify persistence via GET
    fid = flight["id"]
    g = client.get(f"{API}/flights/{fid}")
    assert g.status_code == 200
    assert g.json()["id"] == fid
    # cleanup
    client.delete(f"{API}/flights/{fid}")


def test_from_photos_single_point_accepted(client):
    """Iteration 5: min lowered to 1. Single GPS point must now yield 200."""
    payload = {"name": "TEST_one_point", "points": [{"lat": 36.9756, "lng": 32.4657, "t": "2025-06-01T10:00:00Z"}]}
    r = client.post(f"{API}/flights/from-photos", json=payload)
    assert r.status_code == 200, r.text
    flight = r.json()
    assert flight["point_count"] == 1
    assert flight["source_format"] == "photos"
    assert flight["distance_m"] == 0
    # bbox must not collapse to a point; epsilon expansion required for map rendering
    bb = flight["bbox"]
    assert bb["maxLat"] > bb["minLat"]
    assert bb["maxLng"] > bb["minLng"]
    fid = flight["id"]
    g = client.get(f"{API}/flights/{fid}")
    assert g.status_code == 200
    assert g.json()["point_count"] == 1
    client.delete(f"{API}/flights/{fid}")


def test_from_photos_empty_points(client):
    payload = {"name": "TEST_empty", "points": []}
    r = client.post(f"{API}/flights/from-photos", json=payload)
    assert r.status_code == 400


# ---- upload dedup ----
def test_upload_dedup_returns_same_id(client):
    fname = "TEST_dedup_flight.kml"
    files = {"file": (fname, io.BytesIO(SAMPLE_KML.encode()), "application/vnd.google-earth.kml+xml")}
    r1 = client.post(f"{API}/flights/upload", files=files)
    assert r1.status_code == 200, r1.text
    id1 = r1.json()["id"]

    # upload again - same file
    files2 = {"file": (fname, io.BytesIO(SAMPLE_KML.encode()), "application/vnd.google-earth.kml+xml")}
    r2 = client.post(f"{API}/flights/upload", files=files2)
    assert r2.status_code == 200, r2.text
    id2 = r2.json()["id"]

    assert id1 == id2, f"Dedup failed: {id1} != {id2}"
    # cleanup
    client.delete(f"{API}/flights/{id1}")


# ---- validation ----
def test_upload_empty_file(client):
    files = {"file": ("empty.kml", io.BytesIO(b""), "application/xml")}
    r = client.post(f"{API}/flights/upload", files=files)
    assert r.status_code == 400


def test_upload_unsupported_ext(client):
    files = {"file": ("bad.txt", io.BytesIO(b"hello"), "text/plain")}
    r = client.post(f"{API}/flights/upload", files=files)
    assert r.status_code == 400


def test_get_flight_404(client):
    r = client.get(f"{API}/flights/nonexistent_id_xyz")
    assert r.status_code == 404


# ---- Iteration 6: TKGM click-to-query endpoint ----
def test_tkgm_parcel_found_trabzon(client):
    """GET /api/tkgm/parcel with a Trabzon-area coordinate returns 200 + parcel JSON."""
    r = client.get(f"{API}/tkgm/parcel", params={"lat": 40.7580, "lng": 39.6633})
    assert r.status_code == 200, r.text
    data = r.json()
    # Response must be a ParcelInfo dict with expected fields
    for key in ("key", "adaNo", "parselNo", "ilAd", "ilceAd", "mahalleAd", "geometry"):
        assert key in data, f"missing field {key}: {data}"
    # Should be a real Turkish location (not empty)
    assert data["ilAd"], "ilAd should not be empty for a valid Turkish coordinate"
    assert data["adaNo"], "adaNo should not be empty"
    assert data["parselNo"], "parselNo should not be empty"
    # Geometry must be a polygon
    assert data["geometry"] is not None
    assert data["geometry"]["type"] == "Polygon"
    assert len(data["geometry"]["coordinates"][0]) >= 3


def test_tkgm_parcel_not_found_ocean(client):
    """Non-Turkey coordinates (0,0 in Atlantic) must return 404."""
    r = client.get(f"{API}/tkgm/parcel", params={"lat": 0, "lng": 0})
    assert r.status_code == 404
    assert "parsel" in r.json().get("detail", "").lower()


def test_tkgm_parcel_missing_params(client):
    """Missing lat/lng => 422 from FastAPI validation."""
    r = client.get(f"{API}/tkgm/parcel")
    assert r.status_code == 422


# ---- Upload the actual sample_flight.kml fixture (6 pts) used by the Playwright test ----
def test_upload_sample_flight_kml_6_points(client):
    """Simulates what the browser will do: POST /api/flights/upload with sample_flight.kml.
    Verifies point_count=6, distance ~2 km, and GET-persistence.
    """
    fixture_path = "/app/tests/fixtures/sample_flight.kml"
    with open(fixture_path, "rb") as f:
        raw = f.read()
    fname = "TEST_sample_flight.kml"
    files = {"file": (fname, io.BytesIO(raw), "application/vnd.google-earth.kml+xml")}
    r = client.post(f"{API}/flights/upload", files=files)
    assert r.status_code == 200, r.text
    flight = r.json()
    assert flight["point_count"] == 6, flight
    assert flight["source_format"] == "kml"
    # sample fixture spans ~1.1 km based on coords (last leg jumps ~700m)
    assert 800 < flight["distance_m"] < 2500, flight["distance_m"]
    fid = flight["id"]
    # Persistence check
    g = client.get(f"{API}/flights/{fid}")
    assert g.status_code == 200
    body = g.json()
    assert body["point_count"] == 6
    assert len(body["track"]) == 6
    # cleanup
    client.delete(f"{API}/flights/{fid}")
