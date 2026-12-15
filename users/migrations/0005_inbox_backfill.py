from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("users", "0004_engagement")]

    operations = [
        migrations.RemoveConstraint(model_name="notification", name="uniq_user_seq"),
        migrations.RunSQL(
            """
            WITH numbered AS (
                SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at, id) AS seq
                FROM users_notification
            )
            UPDATE users_notification n SET user_seq = numbered.seq, display_at = n.created_at
            FROM numbered WHERE numbered.id = n.id;

            INSERT INTO inbox_userinboxstate (user_id, last_seq, last_display_at, read_through_seq)
            SELECT user_id, MAX(user_seq), MAX(display_at), 0 FROM users_notification GROUP BY user_id
            ON CONFLICT (user_id) DO UPDATE SET
                last_seq = GREATEST(inbox_userinboxstate.last_seq, EXCLUDED.last_seq),
                last_display_at = GREATEST(inbox_userinboxstate.last_display_at, EXCLUDED.last_display_at);
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.UniqueConstraint(fields=["user", "user_seq"], name="uniq_user_seq"),
        ),
    ]
