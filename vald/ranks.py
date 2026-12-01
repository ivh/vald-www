"""The nine merge-rank weights on a linelist configuration line.

preselect5 reads them positionally into wtlin(1..9) and merges in this order
(preselect5.f90, the merging loop), so the order here is not a choice. The
Django port originally labelled them rad/stark/waals/lande/term/ext_vdw/zeeman
from position 3 on, which matched nothing: the generated .cfg was still right,
because positions were kept, but every label from the third column on was wrong.

Deliberately free of model imports, so migrations can use it.
"""

# (name, column header, full label)
RANKS = (
    ('wl', 'WL', 'Wavelength'),
    ('gf', 'gf', 'Oscillator strength (log gf)'),
    ('elo', 'E low', 'Lower level energy'),
    ('eup', 'E up', 'Upper level energy'),
    ('lande', 'Landé', 'Landé factor'),
    ('rad', 'rad', 'Radiative damping'),
    ('stark', 'Stark', 'Stark damping'),
    ('vdw', 'vdW', 'Van der Waals damping'),
    ('term', 'term', 'Term designation'),
)

RANK_NAMES = tuple(name for name, _, _ in RANKS)
RANK_FIELDS = tuple(f'rank_{name}' for name in RANK_NAMES)
DEFAULT_RANK_FIELDS = tuple(f'default_rank_{name}' for name in RANK_NAMES)


def unshift_ranks(element_max, mergeable, ranks):
    """Undo the legacy web updater's corruption of a config line, or None.

    The PHP-era updater wrote 474 of the personal .cfg files with element-max
    and the merge flag repeated after themselves, then cut the line back to 13
    integers:

        written:  111, 17, 17, 0, 17, 0, 4, 3, 3, 3, 3, 3, 3
        meant:    111, 17, 17, 0,        4, 3, 3, 3, 3, 3, 3, 3, 3

    So the nine "ranks" start with element-max and the merge flag, the real
    first seven follow, and the last two (vdW, term) are lost. Returns the
    seven in their right places followed by None, None for the caller to fill;
    None if the line is not of that shape.

    A genuine line can only look like this if its wavelength rank equals the
    species code and its gf rank equals the merge flag. Species codes run into
    the hundreds, and the 21458 lines this matched in the legacy files all fit
    the shift: their remaining seven are the default's first seven, bar a few
    hundred taken from an older default and four the user had edited.
    """
    if len(ranks) != 9:
        return None
    if ranks[0] != element_max or ranks[1] != mergeable:
        return None
    return list(ranks[2:]) + [None, None]
