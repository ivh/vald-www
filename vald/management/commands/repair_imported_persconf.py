"""
One-off: rewrite personal configs imported before the shifted-rank fix.

Two import bugs left these configs differing from the legacy files they came
from:

  - lines the legacy web updater wrote with shifted ranks were stored verbatim
    (see vald.ranks.unshift_ranks);
  - ConfigLinelist.save() replaced every rank equal to 3 with the linelist's
    default in that position, so a deliberate 3 was lost - and on a shifted line
    the substitution scrambled the shifted values further.

The database alone cannot undo the second, so this re-reads each file with the
fixed importer. It only touches configs still exactly as that import left them:
the old import is replayed and compared, and a config a user has edited here
since is reported and left alone.

Delete this command once it has run on the server.

Usage:
    python manage.py repair_imported_persconf --dry-run
    python manage.py repair_imported_persconf
"""

import io
import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from vald.management.commands.import_persconf import Command as ImportCommand
from vald.models import Config, Linelist


def candidate_files(name):
    """Where a user's legacy config can be, the web interface's name first.

    The PHP interface stripped whitespace from the name; the older email path
    also dropped punctuation, and sometimes case differs, and some users have
    more than one file. Which one was imported is settled by the replay, not by
    preference.
    """
    exact = settings.PERSCONFIG_DIR / (re.sub(r'\s+', '', name) + '.cfg')
    key = loose_key(name)
    loose = sorted(f for f in settings.PERSCONFIG_DIR.glob('*.cfg')
                   if loose_key(f.stem) == key and f != exact)
    return [exact] + loose


def loose_key(name):
    return ''.join(ch for ch in name if ch.isalnum()).casefold()


def row_key(priority, enabled, mergeable, window, ranks):
    return (priority, bool(enabled), mergeable, window, *ranks)


class Command(BaseCommand):
    help = 'Re-import legacy personal configs damaged by the pre-fix importer'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true',
                            help='Report what would change without writing')

    def handle(self, *args, dry_run=False, **options):
        default_config = Config.get_default_config()
        if not default_config:
            raise CommandError('No default config in database.')

        # The importer's own steps, so this cannot drift from what a fresh
        # import produces. Its per-file chatter goes nowhere.
        importer = ImportCommand(stdout=io.StringIO(), stderr=io.StringIO())
        lookup = importer.default_lookup(default_config)
        linelists = {ll.path: ll for ll in Linelist.objects.all()}
        outcome = {k: [] for k in ('rewritten', 'unchanged', 'edited', 'no file')}
        shifted_total = 0

        configs = (Config.objects.filter(user__isnull=False, snapshot_at__isnull=False)
                   .select_related('user').order_by('user__name'))
        for config in configs:
            user = config.user
            paths = [p for p in candidate_files(user.name) if p.exists()]
            if not paths:
                outcome['no file'].append(user.name)
                continue

            have = {
                cl.linelist_id: row_key(cl.priority, cl.is_enabled, cl.mergeable,
                                        cl.replacement_window, cl.ranks)
                for cl in config.configlinelist_set.all()
            }
            for path in paths:
                _, entries = importer.read_entries(path)
                old = self.as_old_import_wrote(entries, linelists, config)
                shifted = importer.repair_shifted(entries, lookup)
                new = {
                    linelists[e['path']].id: row_key(e['priority'], e['enabled'], e['mergeable'],
                                                     e['replacement_window'], e['ranks'])
                    for e in entries if e['path'] in linelists
                }
                # Checked first, so a second run finds its own work correct
                # rather than mistaking it for a user's edit.
                if have == new:
                    outcome['unchanged'].append(user.name)
                    break
                if have == old:
                    outcome['rewritten'].append(user.name)
                    shifted_total += shifted
                    if not dry_run:
                        with transaction.atomic():
                            config.configlinelist_set.all().delete()
                            importer.create_rows(config, entries)
                            config.save()  # updated_at: the rows changed
                    break
            else:
                outcome['edited'].append(user.name)

        self.report(outcome, shifted_total, dry_run)

    @staticmethod
    def as_old_import_wrote(entries, linelists, config):
        """The rows the pre-fix import produced from these entries.

        Linelists that did not exist yet were skipped then, so they are here too;
        they are told apart by being created after the config was.
        """
        rows = {}
        for e in entries:
            ll = linelists.get(e['path'])
            if ll is None or ll.created_at > config.created_at:
                continue
            raw = ([e['element_max'], e['mergeable']] + e['ranks'][:7]
                   if e['shifted'] else e['ranks'])
            raw = [d if r == 3 else r for r, d in zip(raw, ll.default_ranks)]
            rows[ll.id] = row_key(e['priority'], e['enabled'], e['mergeable'],
                                  e['replacement_window'], raw)
        return rows

    def report(self, outcome, shifted_total, dry_run):
        w = self.stdout.write
        w(f"Rewritten from file:          {len(outcome['rewritten'])}"
          f"  ({shifted_total} shifted lines repaired)")
        w(f"Already correct:              {len(outcome['unchanged'])}")
        for key, why in (('edited', 'edited here since import, left alone'),
                         ('no file', 'no legacy file found, left alone')):
            names = outcome[key]
            w(f"{why}: {len(names)}" + (f"\n    {', '.join(names)}" if names else ''))
        if dry_run:
            w(self.style.WARNING('DRY RUN - nothing written'))
