import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0017_alter_videoasset_unguessable_upload_names'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='EventSlugAlias',
            fields=[
                ('slug', models.SlugField(max_length=255, primary_key=True, serialize=False)),
                ('kind', models.CharField(choices=[('canonical', 'Canonical'), ('alias', 'Alias'), ('ambiguous', 'Ambiguous'), ('reserved', 'Reserved')], max_length=10)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name='MediaAudit',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('passed', models.BooleanField()),
                ('details', models.JSONField()),
            ],
        ),
        migrations.CreateModel(
            name='PublicationCandidate',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('processed_at', models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name='ViewReceipt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('operation_id', models.UUIDField()),
                ('event_id', models.PositiveBigIntegerField()),
                ('view_count', models.PositiveIntegerField()),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
            ],
        ),
        migrations.AddField(
            model_name='event',
            name='first_eligible_at',
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='event',
            name='publication_suppressed',
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name='event',
            name='review_only',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='event',
            name='visibility_version',
            field=models.PositiveBigIntegerField(default=1, editable=False),
        ),
        migrations.AddField(
            model_name='videoasset',
            name='association_id',
            field=models.UUIDField(default=uuid.uuid4, editable=False),
        ),
        migrations.AddField(
            model_name='videoasset',
            name='media_version',
            field=models.PositiveIntegerField(default=1, editable=False),
        ),
        migrations.AddField(
            model_name='videoasset',
            name='playable_on_mobile',
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name='eventslugalias',
            name='event',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='slug_claims', to='events.event'),
        ),
        migrations.AddField(
            model_name='mediaaudit',
            name='asset',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='audits', to='events.videoasset'),
        ),
        migrations.AddField(
            model_name='publicationcandidate',
            name='event',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to='events.event'),
        ),
        migrations.AddField(
            model_name='viewreceipt',
            name='user',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddConstraint(
            model_name='eventslugalias',
            constraint=models.CheckConstraint(condition=models.Q(('slug', ''), _negated=True), name='slug_claim_nonempty'),
        ),
        migrations.AddConstraint(
            model_name='eventslugalias',
            constraint=models.CheckConstraint(condition=models.Q(('event__isnull', False), ('kind__in', ['ambiguous', 'reserved']), _negated=True), name='slug_claim_unowned_kinds'),
        ),
        migrations.AddConstraint(
            model_name='viewreceipt',
            constraint=models.UniqueConstraint(fields=('user', 'operation_id'), name='unique_view_operation'),
        ),
    ]
