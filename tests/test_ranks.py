"""Rank weights: preselect5's order, and the legacy files' shifted lines."""
import pytest
from django.core.management import call_command

from vald.models import Config, User
from vald.ranks import RANK_FIELDS, unshift_ranks

DEFAULT_CFG = """0.05,5000.,9,150.
'/CVALD3/ATOMS/a', 10, 17, 17, 0, 4,3,3,3,3,3,3,2,5, 'List a'
'/CVALD3/ATOMS/b', 20, 1, 99, 0, 3,3,3,3,3,3,3,3,3, 'List b'
'/CVALD3/ATOMS/c', 30, 26, 26, 0, 4,4,4,4,4,4,4,4,4, 'List c'
"""

# a: shifted by the legacy updater; its real ranks are 6,3,3,3,3,3,3 + two lost
# c: a deliberate 3 where the default is 4
PERSONAL_CFG = """0.05,5000.,9,150.
'/CVALD3/ATOMS/a', 10, 17, 17, 0, 17, 0, 6, 3, 3, 3, 3, 3, 3, 'List a'
'/CVALD3/ATOMS/b', 20, 1, 99, 0, 3,3,3,3,3,3,3,3,3, 'List b'
'/CVALD3/ATOMS/c', 30, 26, 26, 0, 3,4,4,4,4,4,4,4,4, 'List c'
"""

REPAIRED = {
    '/CVALD3/ATOMS/a': [6, 3, 3, 3, 3, 3, 3, 2, 5],
    '/CVALD3/ATOMS/b': [3] * 9,
    '/CVALD3/ATOMS/c': [3, 4, 4, 4, 4, 4, 4, 4, 4],
}


@pytest.fixture
def default_config(db, tmp_path):
    path = tmp_path / 'default.cfg'
    path.write_text(DEFAULT_CFG)
    call_command('import_default_config', str(path), verbosity=0)
    return Config.get_default_config()


@pytest.fixture
def persconf_dir(tmp_path, settings):
    d = tmp_path / 'personal'
    d.mkdir()
    settings.PERSCONFIG_DIR = d
    (d / 'TestUser.cfg').write_text(PERSONAL_CFG)
    return d


def ranks_by_path(config):
    return {cl.linelist.path: cl.ranks
            for cl in config.configlinelist_set.select_related('linelist')}


def test_unshift_recognises_the_legacy_shift():
    assert unshift_ranks(17, 0, [17, 0, 4, 3, 3, 3, 3, 3, 3]) == [4, 3, 3, 3, 3, 3, 3, None, None]


def test_unshift_leaves_a_normal_line_alone():
    assert unshift_ranks(17, 0, [4, 3, 3, 3, 3, 3, 3, 3, 3]) is None
    assert unshift_ranks(17, 0, [17, 1, 3, 3, 3, 3, 3, 3, 3]) is None


def test_cfg_is_written_in_rank_field_order(default_config):
    cl = default_config.configlinelist_set.get(linelist__path='/CVALD3/ATOMS/b')
    cl.ranks = range(1, 10)
    cl.save()
    line = next(l for l in default_config.generate_cfg_content().splitlines()
                if '/CVALD3/ATOMS/b' in l)
    assert '1,2,3,4,5,6,7,8,9' in line.replace(' ', '')
    assert [getattr(cl, f) for f in RANK_FIELDS] == list(range(1, 10))


def test_import_repairs_shifted_lines_and_keeps_a_deliberate_3(default_config, persconf_dir):
    user = User.objects.create(name='Test User', password='x')
    call_command('import_persconf', str(persconf_dir / 'TestUser.cfg'), verbosity=0)
    assert ranks_by_path(Config.objects.get(user=user)) == REPAIRED


def test_persconf_page_labels_ranks_in_preselect_order(logged_in_client, default_config):
    html = logged_in_client.get('/persconf/').content.decode()
    titles = ['Wavelength', 'Oscillator strength (log gf)', 'Lower level energy',
              'Upper level energy', 'Landé factor', 'Radiative damping',
              'Stark damping', 'Van der Waals damping', 'Term designation']
    positions = [html.index(f'title="{t} rank"') for t in titles]
    assert positions == sorted(positions)
