"""
Import personal configuration from a .cfg file into the database.

Two kinds of file live side by side in PERSCONFIG_DIR, both written by the
legacy PHP interface for the same user:

    <Name>.cfg           the personal linelist configuration
    <Name>-HTMLdefs.cfg  the unit preferences (energy, medium, wavelength, ...)

Usage:
    python manage.py import_persconf ThomasMarquart.cfg
    python manage.py import_persconf ThomasMarquart-HTMLdefs.cfg
    python manage.py import_persconf --all  # Both kinds, every file in PERSCONFIG_DIR
    python manage.py import_persconf --all --prefs-only  # Only the -HTMLdefs files
"""

from datetime import datetime
from pathlib import Path
import re

from django.core.management.base import BaseCommand, CommandError
from django.conf import settings
from django.db import transaction
from django.utils.timezone import get_current_timezone

from vald.models import User, Config, ConfigLinelist, Linelist, UserPreferences
from vald.ranks import RANK_FIELDS, RANK_NAMES, unshift_ranks


HTMLDEFS_SUFFIX = '-HTMLdefs.cfg'


class Command(BaseCommand):
    help = 'Import personal configuration from .cfg file(s) into the database'

    def add_arguments(self, parser):
        parser.add_argument(
            'filename',
            type=str,
            nargs='?',
            help='Config file to import (e.g., ThomasMarquart.cfg)',
        )
        parser.add_argument(
            '--all',
            action='store_true',
            help='Import all .cfg files from PERSCONFIG_DIR',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be imported without making changes',
        )
        parser.add_argument(
            '--prefs-only',
            action='store_true',
            help='With --all, import only the -HTMLdefs.cfg unit preferences. '
                 'Importing a linelist config replaces the one in the database, '
                 'so this is the safe way to pick up preferences on a site whose '
                 'users have already edited their configs here.',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Overwrite unit preferences the user has already changed in '
                 'this interface (they are otherwise left alone).',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        import_all = options['all']
        filename = options.get('filename')
        prefs_only = options['prefs_only']
        force = options['force']

        if import_all:
            self._import_all(dry_run, prefs_only, force)
        elif filename:
            self._import_file(filename, dry_run, force)
        else:
            raise CommandError('Provide a filename or use --all')

    def _import_all(self, dry_run, prefs_only, force):
        """Import all .cfg files from PERSCONFIG_DIR."""
        cfg_dir = settings.PERSCONFIG_DIR
        if not cfg_dir.exists():
            raise CommandError(f'PERSCONFIG_DIR not found: {cfg_dir}')

        cfg_files = sorted(cfg_dir.glob('*.cfg'))
        if not cfg_files:
            self.stdout.write('No .cfg files found')
            return

        htmldefs = [f for f in cfg_files if f.name.endswith(HTMLDEFS_SUFFIX)]
        configs = [] if prefs_only else [
            f for f in cfg_files if not f.name.endswith(HTMLDEFS_SUFFIX)]

        self.stdout.write(
            f'Found {len(configs)} linelist configs and {len(htmldefs)} preference files')

        success, failed = self._import_batch(configs, dry_run, force)
        s, f = self._import_batch(htmldefs, dry_run, force)

        self.stdout.write(
            self.style.SUCCESS(f'\nImported: {success + s}, Failed: {failed + f}')
        )

    def _import_batch(self, files, dry_run, force):
        """Import a list of files, returning (success, failed)."""
        success = 0
        failed = 0
        for cfg_file in files:
            try:
                self._import_file(cfg_file.name, dry_run, force)
                success += 1
            except CommandError as e:
                self.stderr.write(self.style.WARNING(f'{cfg_file.name}: {e}'))
                failed += 1
            except Exception as e:
                # Anything unexpected must cost one file, not the whole run.
                # A duplicate linelist path used to raise IntegrityError here and
                # abort at that file, leaving the rest of the register
                # unprocessed and the operator reading a traceback instead of a
                # summary. Each file has its own transaction, so the ones already
                # done are committed and safe.
                self.stderr.write(self.style.ERROR(
                    f'{cfg_file.name}: {e.__class__.__name__}: {e}'))
                failed += 1
        return success, failed

    def _import_file(self, filename, dry_run, force=False):
        """Import a single .cfg file, dispatching on which kind it is."""
        filepath = Path(filename)
        if not filepath.is_absolute():
            filepath = settings.PERSCONFIG_DIR / filename

        if not filepath.exists():
            raise CommandError(f'File not found: {filepath}')

        if filepath.name.endswith(HTMLDEFS_SUFFIX):
            self._import_htmldefs(filepath, dry_run, force)
        else:
            self._import_linelist_config(filepath, dry_run)

    def _import_htmldefs(self, filepath, dry_run, force):
        """Import a <Name>-HTMLdefs.cfg unit-preferences file."""
        name_from_file = filepath.name[:-len(HTMLDEFS_SUFFIX)]
        user = self._find_user_by_filename(name_from_file)
        if not user:
            raise CommandError(
                f'No user matches "{name_from_file}". '
                f'Filename should be user name without spaces.'
            )

        values = self._parse_htmldefs(filepath)
        if not values:
            raise CommandError(f'No usable settings in {filepath.name}')

        defaults = {name: UserPreferences._meta.get_field(name).default
                    for name in self._pref_choices()}
        # Keys the file merely restates the site default for say nothing about
        # the user; only report the rest.
        chosen = {k: v for k, v in values.items() if v != defaults[k]}

        prefs = UserPreferences.objects.filter(user=user).first()
        if prefs and not force:
            # A row exists for everyone who ever opened the units page, since
            # get_preferences() creates one; that alone is not a choice. Only a
            # value differing from the default is.
            customised = [k for k, default in defaults.items()
                          if getattr(prefs, k) != default]
            if customised:
                self.stdout.write(self.style.WARNING(
                    f'{filepath.name}: {user.name} already set '
                    f'{", ".join(sorted(customised))} here - skipping (--force to overwrite)'))
                return

        summary = ', '.join(f'{k}={v}' for k, v in sorted(chosen.items())) or 'site defaults'
        if dry_run:
            self.stdout.write(f'{filepath.name}: would set {summary} for {user.name}')
            return

        prefs = prefs or UserPreferences(user=user)
        for key, value in values.items():
            setattr(prefs, key, value)
        prefs.save()
        self.stdout.write(f'{filepath.name}: {summary} for {user.name}')

    def _pref_choices(self):
        """{field name: set of accepted values} for the unit preferences."""
        return {f.name: {value for value, _label in f.choices}
                for f in UserPreferences._meta.get_fields()
                if getattr(f, 'choices', None)}

    def _parse_htmldefs(self, filepath):
        """Parse the legacy key/value file, dropping anything the model rejects.

        The legacy interface rewrote this file on every login from whatever the
        site default contained at the time, so old files can carry keys and
        values this version knows nothing about. Those must not reach the
        database: SQLite does not enforce max_length and Django does not enforce
        choices on save(), so a bad value would sit there until it reached
        pres_in flag generation.
        """
        accepted = self._pref_choices()
        values = {}
        with open(filepath, 'r') as f:
            for line in f:
                fields = line.split(None, 1)
                if len(fields) != 2:
                    continue
                key, value = fields[0], fields[1].strip()
                if key not in accepted:
                    self.stdout.write(self.style.WARNING(
                        f'  {filepath.name}: unknown setting "{key}" - ignored'))
                elif value not in accepted[key]:
                    self.stdout.write(self.style.WARNING(
                        f'  {filepath.name}: {key}="{value}" is not a valid choice - ignored'))
                else:
                    values[key] = value
        return values

    def _import_linelist_config(self, filepath, dry_run):
        """Import a <Name>.cfg personal linelist configuration."""
        # Find user by filename
        name_from_file = filepath.stem
        user = self._find_user_by_filename(name_from_file)

        if not user:
            raise CommandError(
                f'No user matches "{name_from_file}". '
                f'Filename should be user name without spaces.'
            )

        self.stdout.write(f'Importing {filepath.name} for user: {user.name}')

        global_params, linelist_entries = self.read_entries(filepath)

        if not linelist_entries:
            raise CommandError(f'No linelists found in {filepath}')

        self.stdout.write(f'  Found {len(linelist_entries)} linelists')

        # Get default config for comparison
        default_config = Config.get_default_config()
        if not default_config:
            raise CommandError('No default config in database. Run import_default_config first.')

        default_lookup = self.default_lookup(default_config)
        self.repair_shifted(linelist_entries, default_lookup)

        differences = self.differences(linelist_entries, default_lookup)

        if not differences:
            self.stdout.write('  No differences from default config')
            return

        self.stdout.write(f'  {len(differences)} linelists differ from default:')
        for d in differences[:5]:
            self.stdout.write(f"    {d['entry']['name']}: {', '.join(d['diffs'])}")
        if len(differences) > 5:
            self.stdout.write(f'    ... and {len(differences) - 5} more')

        if dry_run:
            self.stdout.write(self.style.WARNING('  DRY RUN - no changes made'))
            return

        # Create or update user's config
        with transaction.atomic():
            # Delete existing user config if present
            Config.objects.filter(user=user).delete()

            # Create new config for user
            user_config = Config.objects.create(
                name=f"{user.name}'s Config",
                user=user,
                is_default=True,
                # When the user actually made these choices. created_at will say
                # today, which tells nobody anything about a config carried over
                # from the legacy interface.
                snapshot_at=datetime.fromtimestamp(
                    filepath.stat().st_mtime, tz=get_current_timezone()),
                wl_window_ref=global_params.get('wl_window', 0.05),
                wl_ref=global_params.get('wl_ref', 5000.0),
                max_ionization=global_params.get('max_ion', 9),
                max_excitation_eV=global_params.get('max_exc', 150.0),
            )

            # Copy all entries from file (not just differences)
            self.create_rows(user_config, linelist_entries)

        self.stdout.write(
            self.style.SUCCESS(f'  Imported config for {user.name}')
        )

    def read_entries(self, filepath):
        """(global_params, linelist entries) from a personal .cfg, deduplicated.

        Shifted lines still have None for their last two ranks; see
        repair_shifted().
        """
        global_params, linelist_entries = self._parse_cfg_file(filepath)

        # A legacy file may name the same linelist twice. ConfigLinelist is
        # unique on (config, linelist), so creating both raised IntegrityError
        # and - before the per-file guard in _import_batch - aborted the whole run. Keep the
        # first occurrence: the file's order is its read order, so the first is
        # the one preselect5 would have reached first.
        seen = {}
        duplicates = []
        for entry in linelist_entries:
            if entry['path'] in seen:
                duplicates.append(entry['path'])
            else:
                seen[entry['path']] = entry
        if duplicates:
            self.stdout.write(self.style.WARNING(
                f'  {len(duplicates)} duplicate linelist(s), keeping the first '
                f'of each: {", ".join(sorted(set(duplicates)))}'))
        return global_params, list(seen.values())

    @staticmethod
    def default_lookup(default_config):
        return {cl.linelist.path: cl
                for cl in default_config.configlinelist_set.select_related('linelist')}

    def repair_shifted(self, entries, default_lookup):
        shifted = [e for e in entries if e['shifted']]
        for entry in shifted:
            self._fill_lost_ranks(entry, default_lookup.get(entry['path']))
        if shifted:
            self.stdout.write(self.style.WARNING(
                f'  {len(shifted)} line(s) with ranks shifted by the legacy updater, '
                f'repaired; their vdW and term ranks are the default\'s'))
        return len(shifted)

    def differences(self, entries, default_lookup):
        """Entries that differ from the default, as dicts with their diffs."""
        differences = []
        for entry in entries:
            default_cl = default_lookup.get(entry['path'])
            if not default_cl:
                self.stdout.write(
                    self.style.WARNING(f"  Unknown linelist: {entry['path']}")
                )
                continue
            diffs = self._compare_entry(entry, default_cl)
            if diffs:
                differences.append({'entry': entry, 'default_cl': default_cl, 'diffs': diffs})
        return differences

    @staticmethod
    def create_rows(config, entries):
        linelists = Linelist.objects.in_bulk([e['path'] for e in entries], field_name='path')
        ConfigLinelist.objects.bulk_create([
            ConfigLinelist(
                config=config,
                linelist=linelists[entry['path']],
                priority=entry['priority'],
                is_enabled=entry['enabled'],
                mergeable=entry['mergeable'],
                replacement_window=entry.get('replacement_window', 0.05),
                **dict(zip(RANK_FIELDS, entry['ranks'])),
            )
            for entry in entries if entry['path'] in linelists  # skip unknown linelists
        ])

    def _find_user_by_filename(self, name_from_file):
        """Find user whose name matches filename (spaces removed)."""
        for user in User.objects.all():
            name_no_spaces = re.sub(r'\s+', '', user.name)
            if name_no_spaces == name_from_file:
                return user
        return None

    def _parse_cfg_file(self, filepath):
        """Parse a .cfg file, returning (global_params, linelist_entries)."""
        with open(filepath, 'r') as f:
            lines = f.readlines()

        global_params = None
        linelist_entries = []

        for line in lines:
            line = line.strip()

            # Skip empty lines and pure comments
            if not line or (line.startswith(';') and "'" not in line and '/' not in line):
                continue

            # First data line is global params (doesn't start with path or quote)
            if global_params is None and not line.startswith("'") and not line.startswith("/") and not line.startswith(";"):
                global_params = self._parse_global_params(line)
                continue

            # Parse linelist entry
            entry = self._parse_linelist_entry(line)
            if entry:
                linelist_entries.append(entry)

        return global_params or {}, linelist_entries

    def _parse_global_params(self, line):
        """Parse first line: wl_window,wl_ref,max_ion,max_exc"""
        parts = line.replace(' ', '').split(',')
        try:
            return {
                'wl_window': float(parts[0]) if parts else 0.05,
                'wl_ref': float(parts[1].rstrip('.')) if len(parts) > 1 else 5000.0,
                'max_ion': int(parts[2]) if len(parts) > 2 else 9,
                'max_exc': float(parts[3]) if len(parts) > 3 else 150.0,
            }
        except (ValueError, IndexError):
            return {'wl_window': 0.05, 'wl_ref': 5000.0, 'max_ion': 9, 'max_exc': 150.0}

    def _parse_linelist_entry(self, line):
        """Parse a linelist entry line. Handles both quoted and unquoted paths."""
        enabled = True
        if line.startswith(';'):
            enabled = False
            line = line[1:].strip()

        # Handle quoted path: '/path/to/file', ...
        if line.startswith("'"):
            path_match = re.match(r"'([^']+)'", line)
            if not path_match:
                return None
            path = path_match.group(1)
            rest = line[path_match.end():].strip().lstrip(',').strip()
        # Handle unquoted path: /path/to/file, ...
        elif line.startswith('/'):
            parts = line.split(',', 1)
            path = parts[0].strip()
            rest = parts[1].strip() if len(parts) > 1 else ''
        else:
            return None

        # Extract name (last quoted string)
        name_match = re.search(r"'([^']+)'(?:\s*,\s*([\d.]+))?$", rest)
        if name_match:
            name = name_match.group(1)
            replacement_window = float(name_match.group(2)) if name_match.group(2) else 0.05
            rest = rest[:name_match.start()].strip().rstrip(',')
        else:
            name = path.split('/')[-1]
            replacement_window = 0.05

        # Parse numbers
        numbers = re.findall(r'-?\d+(?:\.\d+)?', rest)
        if len(numbers) < 13:
            return None

        try:
            element_max, mergeable = int(numbers[2]), int(numbers[3])
            ranks = [int(numbers[i]) for i in range(4, 13)]
        except (ValueError, IndexError):
            return None
        unshifted = unshift_ranks(element_max, mergeable, ranks)
        return {
            'path': path,
            'name': name,
            'priority': int(numbers[0]),
            'element_min': int(numbers[1]),
            'element_max': element_max,
            'mergeable': mergeable,
            # The last two are None on a shifted line, until _fill_lost_ranks
            'ranks': unshifted or ranks,
            'shifted': unshifted is not None,
            'enabled': enabled,
            'replacement_window': replacement_window,
        }

    def _compare_entry(self, entry, default_cl):
        """Compare entry to default ConfigLinelist, return list of differences."""
        diffs = []

        if entry['enabled'] != default_cl.is_enabled:
            diffs.append('enabled' if entry['enabled'] else 'disabled')

        for name, entry_rank, default_rank in zip(RANK_NAMES, entry['ranks'], default_cl.ranks):
            if entry_rank != default_rank:
                diffs.append(f'rank_{name}')

        return diffs

    def _fill_lost_ranks(self, entry, default_cl):
        """Supply the two ranks a shifted line lost, from the default.

        Nothing else knows what they were. For all but four of the shifted
        lines in the legacy files the surviving seven are the default's anyway.
        """
        if default_cl is not None:
            fill = default_cl.ranks
        else:
            linelist = Linelist.objects.filter(path=entry['path']).first()
            if linelist is None:
                return  # unknown linelist, skipped at creation anyway
            fill = linelist.default_ranks
        entry['ranks'] = [f if r is None else r for r, f in zip(entry['ranks'], fill)]
