"""
Belgrano 2347 (ficha 123): es alquiler por día, no debe figurar en 24 meses.
"""
from django.db import migrations


PROPIEDAD_ID = '123'


def forwards(apps, schema_editor):
    AlquilerMeses = apps.get_model('inmobiliaria', 'AlquilerMeses')
    AlquilerMeses.objects.filter(
        propiedad_id=PROPIEDAD_ID,
        disponible=True,
    ).update(disponible=False)


def backwards(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0242_pausado_por_invierno_y_restaurar_24_meses'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
