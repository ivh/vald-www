# The nine rank columns kept their positions all along - that is what preselect5
# reads - but carried the wrong names from the third on. Renaming in place keeps
# every stored value where it is. The order matters: each name must be vacated
# before it is reused.

from django.db import migrations, models

# old name -> new name, by position: 2 rad->elo, 3 stark->eup, 5 lande->rad,
# 4 waals->lande, 6 term->stark, 8 zeeman->term, 7 ext_vdw->vdw
RENAMES = [
    ('rad', 'elo'),
    ('stark', 'eup'),
    ('lande', 'rad'),
    ('waals', 'lande'),
    ('term', 'stark'),
    ('zeeman', 'term'),
    ('ext_vdw', 'vdw'),
]

HELP = {
    'wl': 'Wavelength rank (0-9)',
    'gf': 'Oscillator strength (log gf) rank',
    'elo': 'Lower level energy rank',
    'eup': 'Upper level energy rank',
    'lande': 'Landé factor rank',
    'rad': 'Radiative damping rank',
    'stark': 'Stark damping rank',
    'vdw': 'Van der Waals damping rank',
    'term': 'Term designation rank',
}


def operations():
    ops = []
    for model, prefix in (('linelist', 'default_rank_'), ('configlinelist', 'rank_')):
        for old, new in RENAMES:
            ops.append(migrations.RenameField(model, prefix + old, prefix + new))
    for model, prefix in (('linelist', 'default_rank_'), ('configlinelist', 'rank_')):
        for name, text in HELP.items():
            ops.append(migrations.AlterField(
                model, prefix + name, models.IntegerField(default=3, help_text=text)))
    return ops


class Migration(migrations.Migration):

    dependencies = [
        ('vald', '0016_config_snapshot_of'),
    ]

    operations = operations()
