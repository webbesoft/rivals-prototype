from django.core.serializers.json import DjangoJSONEncoder
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("rivals", "0029_forecast_observations")]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="deadlinedigest",
                    name="report",
                    field=models.JSONField(default=dict, encoder=DjangoJSONEncoder),
                ),
            ],
        ),
    ]
