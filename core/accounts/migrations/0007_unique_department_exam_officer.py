from django.db import migrations, models
from django.db.models import Q


def keep_one_exam_officer_per_department(apps, schema_editor):
    AdminOfficer = apps.get_model("accounts", "AdminOfficer")
    duplicate_departments = (
        AdminOfficer.objects.filter(
            level="department",
            is_exam_officer=True,
            scope_department__isnull=False,
        )
        .values_list("scope_department_id", flat=True)
        .distinct()
    )
    for department_id in duplicate_departments:
        officers = AdminOfficer.objects.filter(
            level="department",
            is_exam_officer=True,
            scope_department_id=department_id,
        ).order_by("-user__is_active", "id")
        keep_id = officers.values_list("id", flat=True).first()
        officers.exclude(id=keep_id).update(is_exam_officer=False)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0006_adminofficer_is_exam_officer_and_more"),
    ]

    operations = [
        migrations.RunPython(keep_one_exam_officer_per_department, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="adminofficer",
            constraint=models.UniqueConstraint(
                fields=("scope_department",),
                condition=Q(level="department", is_exam_officer=True),
                name="unique_department_exam_officer",
            ),
        ),
    ]
