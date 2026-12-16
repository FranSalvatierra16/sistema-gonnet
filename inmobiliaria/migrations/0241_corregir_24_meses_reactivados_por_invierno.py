"""
Apaga 24 meses solo en departamentos claramente de alquiler por día:
tienen calendario/precios por día, sin precio mensual 24 meses y sin historial
de contrato 24 meses. No toca ofertas 24 meses/invierno del año siguiente.
"""
from decimal import Decimal

from django.db import migrations


# Confirmadas como alquiler por día (aunque tengan precio 24 meses cargado).
FORCE_OFF_IDS = ('102043', '128', '1623', '17')


def forwards(apps, schema_editor):
    AlquilerMeses = apps.get_model('inmobiliaria', 'AlquilerMeses')
    ContratoAlquiler = apps.get_model('inmobiliaria', 'ContratoAlquiler')
    Disponibilidad = apps.get_model('inmobiliaria', 'Disponibilidad')
    Precio = apps.get_model('inmobiliaria', 'Precio')

    AlquilerMeses.objects.filter(
        propiedad_id__in=FORCE_OFF_IDS,
        disponible=True,
    ).update(disponible=False)

    qs = AlquilerMeses.objects.filter(disponible=True, estado='disponible')
    for info in qs.iterator():
        prop_id = info.propiedad_id
        if ContratoAlquiler.objects.filter(propiedad_id=prop_id).exclude(duracion_meses=9).exists():
            continue
        if info.precio_mensual is not None and info.precio_mensual > Decimal('0'):
            # Oferta 24 meses con precio: se deja para el año que viene.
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
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('inmobiliaria', '0240_observacioncobropago'),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
