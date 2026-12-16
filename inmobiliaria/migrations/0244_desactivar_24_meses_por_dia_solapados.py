"""
Apaga 24 meses en fichas que también figuran en alquiler por día
(misma situación que Belgrano 2347 / ficha 123).
"""
from django.db import migrations


PROPIEDAD_IDS = ('4160', '28545', '200338', '300265')


def forwards(apps, schema_editor):
    AlquilerMeses = apps.get_model('inmobiliaria', 'AlquilerMeses')
    AlquilerMeses.objects.filter(
        propiedad_id__in=PROPIEDAD_IDS,
        disponible=True,
    ).update(disponible=False)


def backwards(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0243_desactivar_24_meses_ficha_123'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
