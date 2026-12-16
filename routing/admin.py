"""Django admin registration for FuelStation."""

from django.contrib import admin

from routing.models import FuelStation


@admin.register(FuelStation)
class FuelStationAdmin(admin.ModelAdmin):
    """Admin interface for browsing loaded fuel stations."""

    list_display = ("opis_id", "name", "city", "state", "retail_price", "latitude", "longitude")
    list_filter = ("state",)
    search_fields = ("opis_id", "name", "city", "address")
    ordering = ("retail_price",)
