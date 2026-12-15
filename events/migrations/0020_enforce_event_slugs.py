from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("events", "0019_claim_historical_slugs")]
    operations = [
        migrations.AlterField(
            model_name="event", name="slug", field=models.SlugField(max_length=255, unique=True)
        ),
        migrations.AddConstraint(
            model_name="event",
            constraint=models.CheckConstraint(condition=~models.Q(slug=""), name="event_slug_nonempty"),
        ),
    ]
