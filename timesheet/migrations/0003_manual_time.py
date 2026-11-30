"""
Manual time support.

Existing punches keep their exact audit trail:
  * recorded_at <- timestamp (they were always server time)
  * is_manual_time = False
  * audit_hash_version = 1, so their original SHA-256 still verifies.
"""
from django.db import migrations, models
from django.db.models import F


def backfill_existing_entries(apps, schema_editor):
    TimeEntry = apps.get_model("timesheet", "TimeEntry")
    TimeEntry.objects.update(recorded_at=F("timestamp"), audit_hash_version=1)


class Migration(migrations.Migration):
    dependencies = [
        ("timesheet", "0002_company_punch_requirements"),
    ]

    operations = [
        # ---- Company -------------------------------------------------------
        migrations.AddField(
            model_name="company",
            name="allow_manual_time",
            field=models.BooleanField(
                default=False,
                help_text="O colaborador pode ajustar a data/hora da batida (o horário real de envio fica registrado).",
                verbose_name="Permitir informar horário manualmente",
            ),
        ),
        migrations.AddField(
            model_name="company",
            name="manual_time_tolerance_minutes",
            field=models.PositiveIntegerField(
                default=0,
                help_text="Diferença máxima aceita entre o horário informado e o horário do servidor.",
                verbose_name="Tolerância máxima em minutos (0 = sem limite)",
            ),
        ),
        # ---- TimeEntry: new columns (nullable first, then backfill) --------
        migrations.AddField(
            model_name="timeentry",
            name="recorded_at",
            field=models.DateTimeField(null=True, verbose_name="recebido pelo servidor em"),
        ),
        migrations.AddField(
            model_name="timeentry",
            name="is_manual_time",
            field=models.BooleanField(default=False, verbose_name="horário informado manualmente"),
        ),
        migrations.AddField(
            model_name="timeentry",
            name="audit_hash_version",
            field=models.PositiveSmallIntegerField(default=2, editable=False, verbose_name="versão do hash"),
        ),
        migrations.RunPython(backfill_existing_entries, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="timeentry",
            name="recorded_at",
            field=models.DateTimeField(auto_now_add=True, verbose_name="recebido pelo servidor em"),
        ),
        # ---- TimeEntry.timestamp is no longer auto-set ---------------------
        migrations.AlterField(
            model_name="timeentry",
            name="timestamp",
            field=models.DateTimeField(
                db_index=True,
                help_text="Horário que vale para a jornada. Igual a recorded_at, salvo ajuste manual permitido pela empresa.",
                verbose_name="horário registrado",
            ),
        ),
    ]
