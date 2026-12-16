"""
Apaga 24 meses en departamentos de alquiler por día que quedaron con
info_meses.disponible=True tras la reactivación automática al liberar invierno.
"""
from django.db import migrations


# Fichas reportadas / visibles en portal como 24 meses indebido (alquiler por día).
FORCE_OFF_IDS = ('102043', '128', '1623', '17')


def forwards(apps, schema_editor):
    AlquilerMeses = apps.get_model('inmobiliaria', 'AlquilerMeses')
    ContratoAlquiler = apps.get_model('inmobiliaria', 'ContratoAlquiler')
    Disponibilidad = apps.get_model('inmobiliaria', 'Disponibilidad')
    Precio = apps.get_model('inmobiliaria', 'Precio')

    # Casos puntuales señalados (aunque tengan historial de contrato 24 meses).
    AlquilerMeses.objects.filter(
        propiedad_id__in=FORCE_OFF_IDS,
        disponible=True,
    ).update(disponible=False)

    qs = AlquilerMeses.objects.filter(disponible=True, estado='disponible')
    for info in qs.iterator():
        prop_id = info.propiedad_id
        if ContratoAlquiler.objects.filter(propiedad_id=prop_id).exclude(duracion_meses=9).exists():
            continue
        tiene_dia = (
            Disponibilidad.objects.filter(propiedad_id=prop_id).exists()
            or Precio.objects.filter(propiedad_id=prop_id, precio_por_dia__gt=0).exists()
        )
        if not tiene_dia:
            continue
        info.disponible = False
        info.save(update_fields=['disponible'])


def backwards(apps, schema_editor):
    # No se puede restaurar con seguridad cuáles estaban mal activados.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0240_observacioncobropago'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
