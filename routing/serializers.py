"""DRF serializers for validating route requests and station queries."""

from rest_framework import serializers


class LocationField(serializers.Field):
    """Accepts either a location string ('City, ST' / address) or {'lat': ..., 'lon': ...}."""

    def to_internal_value(self, data):
        if isinstance(data, str):
            stripped = data.strip()
            if not stripped:
                raise serializers.ValidationError("Location string cannot be empty.")
            return stripped
        if isinstance(data, dict):
            lat = data.get("lat") if "lat" in data else data.get("latitude")
            lon = data.get("lon") if "lon" in data else data.get("lng", data.get("longitude"))
            if lat is None or lon is None:
                raise serializers.ValidationError(
                    "Coordinate object must contain 'lat' and 'lon' (or 'lng')."
                )
            try:
                return {"lat": float(lat), "lon": float(lon)}
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError("Latitude and longitude must be numbers.") from exc
        raise serializers.ValidationError(
            "Location must be a non-empty string or a {'lat': ..., 'lon': ...} object."
        )

    def to_representation(self, value):
        return value


class RoutePlanRequestSerializer(serializers.Serializer):
    """Validates inputs for route and optimal refueling calculation."""

    start = LocationField(required=True)
    finish = LocationField(required=True)
    corridor_miles = serializers.FloatField(
        required=False,
        default=15.0,
        min_value=1.0,
        max_value=60.0,
    )
    initial_fuel_gallons = serializers.FloatField(
        required=False,
        default=50.0,
        min_value=0.0,
        max_value=50.0,
    )
    stop_penalty_usd = serializers.FloatField(
        required=False,
        default=3.0,
        min_value=0.0,
        max_value=25.0,
    )
    include_geometry = serializers.BooleanField(required=False, default=True)
