"""Database models for storing US fuel stations and retail prices."""

from django.db import models


class FuelStation(models.Model):
    """Represents a deduplicated US fuel station from the OPIS dataset."""

    opis_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=120, db_index=True)
    state = models.CharField(max_length=10, db_index=True)
    rack_id = models.IntegerField(null=True, blank=True)
    retail_price = models.FloatField(db_index=True)
    latitude = models.FloatField(null=True, blank=True, db_index=True)
    longitude = models.FloatField(null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["retail_price", "opis_id"]
        indexes = [
            models.Index(fields=["state", "retail_price"], name="routing_fue_state_idx"),
            models.Index(fields=["latitude", "longitude"], name="routing_fue_lat_lon_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city}, {self.state}) - ${self.retail_price:.3f}"
