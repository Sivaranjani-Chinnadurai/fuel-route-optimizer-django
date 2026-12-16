"""Initial migration for the FuelStation model."""

from django.db import migrations, models


class Migration(migrations.Migration):
    """Creates the FuelStation table and spatial/price indexes."""

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="FuelStation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("opis_id", models.IntegerField(db_index=True, unique=True)),
                ("name", models.CharField(max_length=255)),
                ("address", models.CharField(max_length=255)),
                ("city", models.CharField(db_index=True, max_length=120)),
                ("state", models.CharField(db_index=True, max_length=10)),
                ("rack_id", models.IntegerField(blank=True, null=True)),
                ("retail_price", models.FloatField(db_index=True)),
                ("latitude", models.FloatField(blank=True, db_index=True, null=True)),
                ("longitude", models.FloatField(blank=True, db_index=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["retail_price", "opis_id"],
                "indexes": [
                    models.Index(
                        fields=["state", "retail_price"],
                        name="routing_fue_state_idx",
                    ),
                    models.Index(
                        fields=["latitude", "longitude"],
                        name="routing_fue_lat_lon_idx",
                    ),
                ],
            },
        ),
    ]
