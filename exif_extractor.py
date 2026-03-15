"""
EXIF Extractor Module for Civic Issue System
Extracts GPS location and timestamp from uploaded image files.
Adapted from location-extractor/exif.py
"""

import os

try:
    import exifread
    EXIFREAD_AVAILABLE = True
except ImportError:
    EXIFREAD_AVAILABLE = False
    print("⚠️ exifread not installed. Run: pip install exifread")

try:
    from geopy.geocoders import Nominatim
    GEOPY_AVAILABLE = True
except ImportError:
    GEOPY_AVAILABLE = False


def _get_decimal_from_dms(dms, ref):
    """Convert degrees/minutes/seconds IFD rational values to decimal degrees."""
    try:
        degrees = float(dms[0].num) / float(dms[0].den)
        minutes = float(dms[1].num) / float(dms[1].den)
        seconds = float(dms[2].num) / float(dms[2].den)
        decimal = degrees + (minutes / 60.0) + (seconds / 3600.0)
        if ref in ('S', 'W'):
            decimal = -decimal
        return decimal
    except Exception:
        return None


def extract_exif_data(image_path, reverse_geocode=True):
    """
    Extract EXIF metadata from an image file.

    Returns a dict with keys:
        - timestamp (str | None): original capture time as 'YYYY:MM:DD HH:MM:SS'
        - latitude (float | None)
        - longitude (float | None)
        - exif_location (str | None): human-readable address or 'lat,lon' fallback
        - camera_make (str | None)
        - camera_model (str | None)
    """
    result = {
        "timestamp": None,
        "latitude": None,
        "longitude": None,
        "exif_location": None,
        "camera_make": None,
        "camera_model": None,
    }

    if not EXIFREAD_AVAILABLE:
        return result

    if not image_path or not os.path.isfile(image_path):
        return result

    try:
        with open(image_path, "rb") as f:
            tags = exifread.process_file(f, details=False)
    except Exception as e:
        print(f"⚠️ EXIF read failed for {image_path}: {e}")
        return result

    # --- Timestamp ---
    if "EXIF DateTimeOriginal" in tags:
        result["timestamp"] = str(tags["EXIF DateTimeOriginal"])

    # --- Camera ---
    if "Image Make" in tags:
        result["camera_make"] = str(tags["Image Make"])
    if "Image Model" in tags:
        result["camera_model"] = str(tags["Image Model"])

    # --- GPS ---
    gps_lat = tags.get("GPS GPSLatitude")
    gps_lat_ref = tags.get("GPS GPSLatitudeRef")
    gps_lon = tags.get("GPS GPSLongitude")
    gps_lon_ref = tags.get("GPS GPSLongitudeRef")

    if gps_lat and gps_lat_ref and gps_lon and gps_lon_ref:
        lat = _get_decimal_from_dms(gps_lat.values, str(gps_lat_ref))
        lon = _get_decimal_from_dms(gps_lon.values, str(gps_lon_ref))

        if lat is not None and lon is not None:
            result["latitude"] = round(lat, 6)
            result["longitude"] = round(lon, 6)

            # Try reverse geocoding first; fallback to coordinate string
            address = None
            if reverse_geocode and GEOPY_AVAILABLE:
                try:
                    geolocator = Nominatim(user_agent="civic_issue_system", timeout=5)
                    location = geolocator.reverse((lat, lon))
                    if location:
                        address = location.address
                except Exception as e:
                    print(f"⚠️ Reverse geocoding failed: {e}")

            result["exif_location"] = address if address else f"{round(lat, 5)}, {round(lon, 5)}"

    return result
