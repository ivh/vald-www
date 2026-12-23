"""
Job runner module - replaces parserequest.c and shell script generation.

This module generates input files directly and runs Fortran binaries via subprocess,
eliminating the need for C compilation and shell script intermediaries.
"""

import os
import gzip
import re
import logging
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional, Tuple, List
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from . import abundances, krz
from .converters.parser import parse_stellar_preamble

logger = logging.getLogger(__name__)

# Wall-clock budget for a whole pipeline, not per process.
DEFAULT_PIPELINE_TIMEOUT = 3600

# How much of a stage's stderr to read when building an error message
STDERR_EXCERPT_BYTES = 2000

# How much of it to show the user
USER_ERROR_MAX_CHARS = 200

# preselect5 and showline report input they cannot use - above all a species
# missing from VALD_list_of_species.csv - with an ERROR line on stdout and exit
# 0. For preselect5 that line goes down the pipe, so all the request showed was
# the next stage's EOF: "presformat5 failed: ... End of file".
STDOUT_ERROR_RE = re.compile(r'^\s*(ERROR:.*)$', re.M)

# Bounds the re-run in _preselect_complaint(). preselect5 rejects its input
# before opening a single linelist, within milliseconds, so this is only reached
# on a run it accepted - for the same reason a timed-out job is never probed.
PRESELECT_PROBE_TIMEOUT = 5

JOB_TIMED_OUT = "Job execution timed out"

# Hitting VALD_MAX_LINES_PER_REQUEST is not an error, so no stage reports it in
# its return code - both exit 0 having quietly stopped early. The two that
# enforce the cap say so in different places instead: preselect5 stops with this
# in its STOP message (extract), select5 writes its warning into the output it
# produces (stellar). create_job_config() decides which of them gets the cap.
PRESELECT_TRUNCATED = 'VALD-TRUNCATED'
SELECT_TRUNCATED = 'WARNING: Output was truncated to'

# select5 puts its warning on the first line of select.out, ahead of the range
# line; the HFS stages pass it through at the same place. A couple of lines of
# slack in case a stage prepends something later.
TRUNCATION_HEAD_LINES = 3

# What showline prints, exiting 0, for a query that matches nothing.
SHOWLINE_NO_LINES = 'Sorry, VALD contains no lines'

# The two numeric fields of a model name format: Teff, then log g - the latter
# as log g x 10 in the ATLAS9 names ('%02d') and as a signed decimal in the
# MARCS ones ('%+04.1f'). Both directions go through model_name_pattern(), so
# the two spellings never have to be told apart anywhere else.
MODEL_FORMAT_FIELD = re.compile(r'%\+?0?(\d+)(?:\.(\d+))?([df])')

# Which setting names the filenames of each grid a request may ask for, keyed by
# the value stored in parameters['modelgrid']. 'upload' is not here: a request
# that names its own model never looks at a grid.
MODEL_GRID_FORMAT_SETTINGS = {
    'atlas9': 'VALD_MODEL_NAME_FORMATS',
    'marcs': 'VALD_MODEL_NAME_FORMATS_MARCS',
}

# What to call each grid where a request is summarised for a user. Short
# because it appears in a one-line description beside everything else about the
# request; the forms spell the same grids out at length.
MODEL_GRID_NAMES = {
    'atlas9': 'ATLAS9',
    'marcs': 'MARCS',
}

# The grid a request that says nothing gets. Every stellar request predating
# parameters['modelgrid'] ran against ATLAS9, so this is what keeps their
# re-runs answering the same.
MODEL_GRID_DEFAULT = 'atlas9'


def summarise_stage_error(stderr_text: str) -> str:
    """Condense Fortran stderr into something safe to show a user.

    gfortran runtime errors come with a hex backtrace and absolute source paths,
    which are noise to the user and disclose the server layout. Keep the first
    couple of meaningful lines and reduce paths to their basename.
    """
    if not stderr_text:
        return ''

    interesting = [
        line.strip() for line in stderr_text.splitlines()
        if line.strip()
        and not line.strip().startswith('#')          # backtrace frames
        and not line.strip().startswith('Error termination')
        # gfortran writes "STOP 1" for a STOP that carries an exit code, which
        # says only that the stage failed - never why.
        and not re.fullmatch(r'STOP\s+\d+', line.strip())
    ]
    summary = ' '.join(interesting[:2])

    # /Users/tom/VALD3/SOURCE/SELECT/post_hfs_format5.f -> post_hfs_format5.f
    summary = re.sub(r'(?:/[^\s\'"/]+)+/', '', summary)

    if len(summary) > USER_ERROR_MAX_CHARS:
        summary = summary[:USER_ERROR_MAX_CHARS].rstrip() + '...'
    return summary


def stdout_error(text: str) -> str:
    """The ERROR line a binary wrote to stdout, condensed, or ''.

    The Fortran pads the species it echoes to the full field width, hence the
    whitespace collapsing.
    """
    match = STDOUT_ERROR_RE.search(text[:STDERR_EXCERPT_BYTES])
    if not match:
        return ''
    line = re.sub(r'"\s*([^"]*?)\s*"', r'"\1"', match.group(1))
    return summarise_stage_error(' '.join(line.split()))


@dataclass
class JobConfig:
    """Configuration for a VALD extraction job."""
    job_id: int
    job_dir: Path
    client_name: str
    request_type: str
    
    # Wavelength range
    wl_start: float
    wl_end: float
    
    # Max lines (0 = unlimited for stellar preselect)
    max_lines: int = 500000

    # Line cap passed to select5 via select.input. Distinct from max_lines
    # because stellar jobs give preselect 0 (take everything) and let select
    # apply the real limit - which is what parserequest.c did.
    select_max_lines: int = 500000
    
    # Element filter (empty for all)
    element: str = ""
    
    # Config file path
    config_path: str = ""
    
    # Output format flags (13 values)
    # 0: format (0=short eV, 1=long eV, 3=short cm⁻¹, 4=long cm⁻¹)
    # 1-5: have_rad, have_stark, have_waals, have_lande, have_term
    # 6: extended_vdw
    # 7-8: zeeman, stark_broadening (not implemented)
    # 9: medium (0=air, 1=vacuum)
    # 10: waveunit (0=Å, 1=nm, 2=cm⁻¹)
    # 11: isotopic_scaling
    # 12: hfs_splitting
    format_flags: List[int] = None
    
    # Stellar extraction params
    depth_limit: float = 0.0
    microturbulence: float = 0.0
    teff: float = 0.0
    logg: float = 0.0
    abundances: str = ""
    model_path: str = ""

    # Which grid _find_model() picks from, when model_path is empty. Ignored
    # when it is not: an uploaded model belongs to no grid.
    model_grid: str = MODEL_GRID_DEFAULT
    
    # Showline-specific: list of (wl_center, wl_window, element) tuples
    showline_queries: List[Tuple[float, float, str]] = None

    # Set by the runner, not by the caller: the job stopped at the line cap.
    # run() returns only (ok, path), so this is how the fact gets back out.
    truncated: bool = False

    # Likewise: the job ran fine and nothing matched.
    no_lines: bool = False

    # Likewise: the basename of the model atmosphere the stellar run resolved
    # to. Worth carrying back because it is not derivable from teff and logg -
    # _find_model() takes the nearest node of a ragged grid, and "nearest" has
    # been 2.5 dex away in log g.
    model_used: str = ""

    def __post_init__(self):
        if self.format_flags is None:
            self.format_flags = [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0]
        if self.showline_queries is None:
            self.showline_queries = []


def get_config_path_for_request(user, job_dir: Path, pconf: str) -> str:
    """
    Write the .cfg this request asked for into its job directory.

    Args:
        user: User model instance (required - only logged-in users make requests)
        job_dir: Job working directory for temp file generation
        pconf: the request's parameters['pconf'] - 'default', 'personal', or the
               slug of one of the alternative system configs

    Returns:
        str: Path to config file to use

    Raises:
        ValueError: the choice names no config that exists. Deliberately not a
            fall back to the default: a job that quietly used different
            linelists from the ones the stored request names is worse than one
            that fails.
    """
    from vald.persconfig import resolve_pconf

    config = resolve_pconf(user, pconf)
    if not config:
        raise ValueError(f"Linelist configuration '{pconf}' no longer exists")

    # Generate temp config file
    temp_config_path = job_dir / 'config.cfg'
    with open(temp_config_path, 'w') as f:
        f.write(config.generate_cfg_content())

    return str(temp_config_path)


class JobRunner:
    """Runs VALD extraction jobs by calling Fortran binaries directly."""
    
    def __init__(self):
        self.vald_home = getattr(settings, 'VALD_HOME', Path('/home/tom/VALD3'))
        self.ftp_dir = settings.VALD_FTP_DIR
        self.default_config = self.vald_home / 'CONFIG' / 'default.cfg'
        
        # Binary paths
        self.bin_dir = self.vald_home / 'bin'
        self.preselect = self.bin_dir / 'preselect5'
        self.presformat = self.bin_dir / 'presformat5'
        self.select = self.bin_dir / 'select5'
        self.showline = self.bin_dir / 'showline4.1'
        self.hfs_split = self.bin_dir / 'hfs_pres'
        self.post_hfs_format = self.bin_dir / 'post_hfs_format5'
        
        # Model atmosphere directory
        self.models_dir = self.vald_home / 'MODELS'
        self.stellar_dir = self.models_dir / 'STELLAR'

        self.pipeline_timeout = getattr(
            settings, 'VALD_JOB_TIMEOUT', DEFAULT_PIPELINE_TIMEOUT
        )

    # ------------------------------------------------------------------
    # Process pipeline plumbing
    #
    # Two things matter here and both used to be wrong:
    #
    #  * Only the last process had a timeout. The upstream .wait() calls could
    #    block forever, permanently consuming one of VALD_MAX_THREADS threads,
    #    and on TimeoutExpired nothing killed the children - they were left
    #    running as orphans.
    #  * Every stage was created with stderr=PIPE and nothing ever read those
    #    pipes, so a stage emitting more than the pipe buffer (~64 KB) of
    #    warnings would deadlock. Stage stderr now goes to a file in the job
    #    directory instead, which also leaves it on disk for debugging.
    # ------------------------------------------------------------------

    def _stderr_path(self, cwd: Path, stage: str) -> Path:
        return cwd / f'{stage}.err'

    def _stdout_path(self, cwd: Path, stage: str) -> Path:
        """Where a stage's stdout is kept, for the stages whose stdout is not a pipe.

        select5 writes its diagnostics here rather than to stderr - including
        the ones it exits 0 after - so this is not the low-value stream the
        name suggests.
        """
        return cwd / f'{stage}.out'

    def _stage_complaint(self, cwd: Path, stage: str) -> str:
        """What a stage said on stdout, condensed, or '' if it said nothing.

        For select5 this is the only account of a failure it reported without a
        return code to match: a model atmosphere it could not open, or a line it
        could not parse. Before this was captured the reason was discarded and
        the request failed with nothing but "Output file not found".
        """
        try:
            raw = self._stdout_path(cwd, stage).read_bytes()
        except OSError:
            return ''
        text = raw[-STDERR_EXCERPT_BYTES:].decode('utf-8', 'replace').strip()
        return summarise_stage_error(text)

    def _preselect_complaint(self, config: JobConfig) -> str:
        """preselect5's own ERROR line for a failed job, or ''.

        That line went into the pipe and was consumed by the next stage, so it
        is recovered by running preselect5 again on the same pres_in and reading
        only its first line - an ERROR, or on input it accepted, the config path.
        """
        pres_in_path = config.job_dir / f"pres_in.{config.job_id:06d}"
        if not pres_in_path.exists():
            return ''
        with open(pres_in_path, 'r') as pres_in:
            proc = subprocess.Popen(
                [str(self.preselect)],
                stdin=pres_in,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=config.job_dir
            )
        try:
            ready, _, _ = select.select([proc.stdout], [], [], PRESELECT_PROBE_TIMEOUT)
            first = proc.stdout.readline(STDERR_EXCERPT_BYTES) if ready else b''
        finally:
            self._kill_all([proc])
            proc.stdout.close()
        complaint = stdout_error(first.decode('utf-8', 'replace'))
        if complaint:
            logger.error("preselect5 rejected its input in %s: %s",
                         config.job_dir, complaint)
        return complaint

    def _kill_all(self, procs):
        """Kill any still-running process in the pipeline and reap them all."""
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        for proc in procs:
            try:
                proc.wait(timeout=10)
            except Exception:
                pass

    def _wait_all(self, procs, timeout: float):
        """Wait for every process under one shared deadline.

        Raises subprocess.TimeoutExpired after killing the whole pipeline.
        """
        deadline = time.monotonic() + timeout
        for proc in procs:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill_all(procs)
                raise subprocess.TimeoutExpired(proc.args, timeout)
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                self._kill_all(procs)
                raise

    def _stage_error(self, cwd: Path, stage: str, proc) -> str:
        """Build an error message for a failed stage from its stderr file.

        The full text is logged; what is returned goes into Request.error_message
        and is shown to the user, so it is condensed and stripped of server paths
        rather than being a raw Fortran backtrace (R25).
        """
        streams = []
        # stdout first: where it is captured at all, it holds the stage's own
        # account of what went wrong, while stderr may carry only gfortran's
        # "STOP 1".
        for path in (self._stdout_path(cwd, stage), self._stderr_path(cwd, stage)):
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            text = raw[-STDERR_EXCERPT_BYTES:].decode('utf-8', 'replace').strip()
            if text:
                streams.append(text)
        detail = '\n'.join(streams)
        logger.error("VALD stage %s failed (rc=%s) in %s: %s",
                     stage, proc.returncode, cwd, detail)

        summary = summarise_stage_error(detail)
        if summary:
            return f"{stage} failed: {summary}"
        return f"{stage} failed with code {proc.returncode}"

    def _check_stages(self, cwd: Path, stages) -> Optional[Tuple[bool, str]]:
        """Return an error tuple for the first failed stage, checking downstream first.

        `stages` is ordered upstream -> downstream. Downstream is checked first
        because its failure causes SIGPIPE upstream, which would otherwise be
        reported as the more confusing error.

        SIGPIPE on an upstream stage is not a failure: a downstream stage that
        stops early - select5 does exactly this when it reaches the MAXLIN cap in
        select.input - closes the pipe and the upstream stage dies with signal 13
        having done its job. Observed with a real stellar extraction, where this
        surfaced as "preselect5 failed with code -13" on a run that had in fact
        produced correctly truncated output.
        """
        # A process killed by a signal reports -N; a shell wrapper whose child
        # was killed reports 128+N. Accept both so the check does not depend on
        # whether a stage happens to be invoked through a shell.
        sigpipe_codes = (-signal.SIGPIPE, 128 + signal.SIGPIPE)

        last_index = len(stages) - 1
        for index in range(last_index, -1, -1):
            stage, proc = stages[index]
            if proc.returncode == 0:
                continue
            if index < last_index and proc.returncode in sigpipe_codes:
                logger.info("Stage %s took SIGPIPE in %s - downstream stopped "
                            "early, treating as normal", stage, cwd)
                continue
            return (False, self._stage_error(cwd, stage, proc))
        return None

    def run(self, config: JobConfig) -> Tuple[bool, str]:
        """
        Execute a VALD extraction job.
        
        Args:
            config: JobConfig with all job parameters
            
        Returns:
            Tuple of (success: bool, output_path_or_error: str)
        """
        try:
            if config.request_type == 'showline':
                return self._run_showline(config)
            elif config.request_type == 'extractstellar':
                result = self._run_stellar(config)
            else:
                result = self._run_extract(config)
            if not result[0] and result[1] != JOB_TIMED_OUT:
                complaint = self._preselect_complaint(config)
                if complaint:
                    return (False, f"preselect5 failed: {complaint}")
            return result
        except Exception as e:
            return (False, f"Job execution error: {summarise_stage_error(str(e))}")
    
    def _run_extract(self, config: JobConfig) -> Tuple[bool, str]:
        """Run extract all/element pipeline: preselect | presformat"""
        
        # Generate pres_in file
        pres_in_path = config.job_dir / f"pres_in.{config.job_id:06d}"
        self._write_pres_in(config, pres_in_path)
        
        # Determine pipeline based on HFS flag
        use_hfs = config.format_flags[12] == 1
        
        output_file = config.job_dir / f"{config.client_name}.{config.job_id:06d}"
        bib_file = config.job_dir / f"{config.client_name}.{config.job_id:06d}.bib"
        
        try:
            with open(pres_in_path, 'r') as pres_in:
                if use_hfs:
                    # preselect | presformat | hfs_split | post_hfs_format
                    result = self._run_pipeline_hfs(
                        pres_in,
                        output_file,
                        bib_file,
                        config.job_dir
                    )
                else:
                    # preselect | presformat
                    result = self._run_pipeline_simple(
                        pres_in,
                        output_file,
                        bib_file,
                        config.job_dir
                    )
            
            if not result[0]:
                return result
            
            # Compress and move to FTP directory
            return self._finalize_output(config, output_file, bib_file)
            
        except subprocess.TimeoutExpired:
            logger.error("Extract pipeline timed out after %ss in %s",
                         self.pipeline_timeout, config.job_dir)
            return (False, JOB_TIMED_OUT)
        except Exception as e:
            logger.exception("Extract pipeline error in %s", config.job_dir)
            return (False, f"Pipeline error: {summarise_stage_error(str(e))}")
    
    def _run_pipeline_simple(self, pres_in, output_file: Path, bib_file: Path,
                             cwd: Path) -> Tuple[bool, str]:
        """Run preselect | presformat pipeline."""

        procs = []
        try:
            with open(self._stderr_path(cwd, 'preselect5'), 'wb') as pre_err, \
                 open(self._stderr_path(cwd, 'presformat5'), 'wb') as fmt_err, \
                 open(output_file, 'w') as out:

                preselect_proc = subprocess.Popen(
                    [str(self.preselect)],
                    stdin=pres_in,
                    stdout=subprocess.PIPE,
                    stderr=pre_err,
                    cwd=cwd
                )
                procs.append(preselect_proc)

                presformat_proc = subprocess.Popen(
                    [str(self.presformat)],
                    stdin=preselect_proc.stdout,
                    stdout=out,
                    stderr=fmt_err,
                    cwd=cwd
                )
                procs.append(presformat_proc)

                # Close preselect's stdout in parent to allow SIGPIPE
                preselect_proc.stdout.close()

                self._wait_all([presformat_proc, preselect_proc], self.pipeline_timeout)

            failure = self._check_stages(cwd, [
                ('preselect5', preselect_proc),
                ('presformat5', presformat_proc),
            ])
            if failure:
                return failure
        finally:
            self._kill_all(procs)

        # presformat creates 'selected.bib' in cwd
        selected_bib = cwd / 'selected.bib'
        if selected_bib.exists():
            shutil.move(str(selected_bib), str(bib_file))

        return (True, str(output_file))
    
    def _run_pipeline_hfs(self, pres_in, output_file: Path, bib_file: Path,
                          cwd: Path) -> Tuple[bool, str]:
        """Run preselect | presformat | hfs_split | post_hfs_format pipeline."""
        
        procs = []
        try:
            with open(self._stderr_path(cwd, 'preselect5'), 'wb') as pre_err, \
                 open(self._stderr_path(cwd, 'presformat5'), 'wb') as fmt_err, \
                 open(self._stderr_path(cwd, 'hfs_pres'), 'wb') as hfs_err, \
                 open(self._stderr_path(cwd, 'post_hfs_format5'), 'wb') as post_err, \
                 open(output_file, 'w') as out:

                preselect_proc = subprocess.Popen(
                    [str(self.preselect)],
                    stdin=pres_in,
                    stdout=subprocess.PIPE,
                    stderr=pre_err,
                    cwd=cwd
                )
                procs.append(preselect_proc)

                presformat_proc = subprocess.Popen(
                    [str(self.presformat)],
                    stdin=preselect_proc.stdout,
                    stdout=subprocess.PIPE,
                    stderr=fmt_err,
                    cwd=cwd
                )
                procs.append(presformat_proc)
                preselect_proc.stdout.close()

                hfs_proc = subprocess.Popen(
                    [str(self.hfs_split)],
                    stdin=presformat_proc.stdout,
                    stdout=subprocess.PIPE,
                    stderr=hfs_err,
                    cwd=cwd
                )
                procs.append(hfs_proc)
                presformat_proc.stdout.close()

                post_hfs_proc = subprocess.Popen(
                    [str(self.post_hfs_format)],
                    stdin=hfs_proc.stdout,
                    stdout=out,
                    stderr=post_err,
                    cwd=cwd
                )
                procs.append(post_hfs_proc)
                hfs_proc.stdout.close()

                self._wait_all(
                    [post_hfs_proc, hfs_proc, presformat_proc, preselect_proc],
                    self.pipeline_timeout
                )

            failure = self._check_stages(cwd, [
                ('preselect5', preselect_proc),
                ('presformat5', presformat_proc),
                ('hfs_pres', hfs_proc),
                ('post_hfs_format5', post_hfs_proc),
            ])
            if failure:
                return failure
        finally:
            self._kill_all(procs)

        # post_hfs creates 'post_selected.bib' in cwd
        post_bib = cwd / 'post_selected.bib'
        selected_bib = cwd / 'selected.bib'
        if post_bib.exists():
            shutil.move(str(post_bib), str(bib_file))
        elif selected_bib.exists():
            shutil.move(str(selected_bib), str(bib_file))
        
        return (True, str(output_file))
    
    def _run_stellar(self, config: JobConfig) -> Tuple[bool, str]:
        """Run stellar extraction: preselect | select"""
        
        # Generate pres_in file
        pres_in_path = config.job_dir / f"pres_in.{config.job_id:06d}"
        self._write_pres_in(config, pres_in_path)
        
        # Generate select.input file
        select_input_path = config.job_dir / 'select.input'
        self._write_select_input(config, select_input_path)
        
        output_file = config.job_dir / f"{config.client_name}.{config.job_id:06d}"
        bib_file = config.job_dir / f"{config.client_name}.{config.job_id:06d}.bib"
        
        use_hfs = config.format_flags[12] == 1
        
        cwd = config.job_dir
        procs = []
        try:
            with open(pres_in_path, 'r') as pres_in, \
                 open(self._stderr_path(cwd, 'preselect5'), 'wb') as pre_err, \
                 open(self._stderr_path(cwd, 'select5'), 'wb') as sel_err:

                preselect_proc = subprocess.Popen(
                    [str(self.preselect)],
                    stdin=pres_in,
                    stdout=subprocess.PIPE,
                    stderr=pre_err,
                    cwd=cwd
                )
                procs.append(preselect_proc)

                if use_hfs:
                    # preselect | select | hfs_split | post_hfs_format
                    with open(self._stderr_path(cwd, 'hfs_pres'), 'wb') as hfs_err, \
                         open(self._stderr_path(cwd, 'post_hfs_format5'), 'wb') as post_err, \
                         open(output_file, 'w') as out:

                        select_proc = subprocess.Popen(
                            [str(self.select)],
                            stdin=preselect_proc.stdout,
                            stdout=subprocess.PIPE,
                            stderr=sel_err,
                            cwd=cwd
                        )
                        procs.append(select_proc)
                        preselect_proc.stdout.close()

                        hfs_proc = subprocess.Popen(
                            [str(self.hfs_split)],
                            stdin=select_proc.stdout,
                            stdout=subprocess.PIPE,
                            stderr=hfs_err,
                            cwd=cwd
                        )
                        procs.append(hfs_proc)
                        select_proc.stdout.close()

                        post_hfs_proc = subprocess.Popen(
                            [str(self.post_hfs_format)],
                            stdin=hfs_proc.stdout,
                            stdout=out,
                            stderr=post_err,
                            cwd=cwd
                        )
                        procs.append(post_hfs_proc)
                        hfs_proc.stdout.close()

                        self._wait_all(
                            [post_hfs_proc, hfs_proc, select_proc, preselect_proc],
                            self.pipeline_timeout
                        )

                    failure = self._check_stages(cwd, [
                        ('preselect5', preselect_proc),
                        ('select5', select_proc),
                        ('hfs_pres', hfs_proc),
                        ('post_hfs_format5', post_hfs_proc),
                    ])
                    if failure:
                        return failure

                    # Bib file
                    post_bib = cwd / 'post_selected.bib'
                    select_bib = cwd / 'selected.bib'
                    if post_bib.exists():
                        shutil.move(str(post_bib), str(bib_file))
                    elif select_bib.exists():
                        shutil.move(str(select_bib), str(bib_file))
                else:
                    # preselect | select
                    # Note: select writes its line list to the 'select.out'
                    # file, not stdout. Its stdout carries diagnostics, so it
                    # is captured to a file rather than piped - nothing reads
                    # the pipe, and select5 reports a refused model atmosphere
                    # or an unparsable line there and then exits 0. Discarding
                    # it once cost a whole afternoon.
                    with open(self._stdout_path(cwd, 'select5'), 'wb') as sel_out:
                        select_proc = subprocess.Popen(
                            [str(self.select)],
                            stdin=preselect_proc.stdout,
                            stdout=sel_out,
                            stderr=sel_err,
                            cwd=cwd
                        )
                    procs.append(select_proc)
                    preselect_proc.stdout.close()

                    self._wait_all([select_proc, preselect_proc], self.pipeline_timeout)

                    failure = self._check_stages(cwd, [
                        ('preselect5', preselect_proc),
                        ('select5', select_proc),
                    ])
                    if failure:
                        return failure

                    # select creates 'select.bib' in cwd
                    select_bib = cwd / 'select.bib'
                    if select_bib.exists():
                        shutil.move(str(select_bib), str(bib_file))

            # select writes output to 'select.out' file
            select_out = cwd / 'select.out'
            if select_out.exists():
                shutil.move(str(select_out), str(output_file))
            elif not output_file.exists():
                # No output and a clean return code, so _check_stages passed:
                # select5 refuses a model atmosphere or an unparsable line by
                # printing to stdout and exiting 0. Its own words beat the
                # "Output file not found" _finalize_output would report.
                complaint = self._stage_complaint(cwd, 'select5')
                if complaint:
                    return (False, f"select5 failed: {complaint}")

            return self._finalize_output(config, output_file, bib_file)

        except subprocess.TimeoutExpired:
            logger.error("Stellar pipeline timed out after %ss in %s",
                         self.pipeline_timeout, cwd)
            return (False, JOB_TIMED_OUT)
        except Exception as e:
            logger.exception("Stellar pipeline error in %s", cwd)
            return (False, f"Stellar pipeline error: {summarise_stage_error(str(e))}")
        finally:
            self._kill_all(procs)
    
    def _run_showline(self, config: JobConfig) -> Tuple[bool, str]:
        """Run showline query (no extraction, just line info)."""
        
        output_file = config.job_dir / f"result.{config.job_id:06d}"

        # Generate show_in files for each query
        queries = self._parse_showline_queries(config)

        # A query that fails must not be reported as a completed request: the
        # error text used to be written into the result file while run() still
        # returned success, so the user saw "Complete" with an error inside.
        failures = []

        # showline's own -html mode, which the PHP interface used for the whole
        # of its Show Line page. Collected alongside the plain text rather than
        # instead of it: the text file is what the user downloads, the fragment
        # is only what the detail page renders. A second run costs about as much
        # as the first (well under a second), and a failing one is not fatal -
        # see _showline_html().
        html_fragments = []
        queries_without_lines = 0

        with open(output_file, 'w') as out:
            for i, (wl_center, wl_window, element) in enumerate(queries):
                show_in_path = config.job_dir / f"show_in.{config.job_id:06d}_{i:03d}"
                self._write_show_in(config, show_in_path, wl_center, wl_window, element)

                # Separator between queries
                if i > 0:
                    out.write("\n" + "=" * 79 + "\n\n")

                try:
                    cmd = [str(self.showline)] + self.showline_args(config)


                    with open(show_in_path, 'r') as show_in:
                        result = subprocess.run(
                            cmd,
                            stdin=show_in,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            cwd=config.job_dir,
                            timeout=600
                        )
                    
                    if result.returncode != 0:
                        # returncode was previously ignored entirely, so a
                        # failing binary produced an empty "Complete" result
                        raw = result.stderr.decode('utf-8', 'replace').strip()
                        logger.error("showline query %d (%s %s) failed rc=%s: %s",
                                     i, element, wl_center, result.returncode, raw)
                        # Scrubbed the same way the pipeline stages are (R25):
                        # the full text goes to the log, what reaches the user
                        # is condensed and stripped of server paths. showline
                        # does not go through _stage_error, so it was the one
                        # pipeline still showing raw gfortran backtraces - and
                        # this text is also written into the result file, which
                        # the vhost serves directly (R37).
                        detail = summarise_stage_error(raw)
                        failures.append(
                            f"query {i + 1} ({element} at {wl_center}): "
                            f"{detail or f'exited with code {result.returncode}'}"
                        )
                        out.write(f"Query failed: {detail}\n")
                        continue

                    output_text = result.stdout.decode('utf-8', 'replace')
                    complaint = stdout_error(output_text)
                    if complaint:
                        logger.error("showline query %d (%s %s) rejected: %s",
                                     i, element, wl_center, complaint)
                        failures.append(
                            f"query {i + 1} ({element} at {wl_center}): {complaint}")
                        out.write(f"Query failed: {complaint}\n")
                        continue

                    if SHOWLINE_NO_LINES in output_text:
                        queries_without_lines += 1

                    # Write output, skipping the interactive prompts
                    # Prompts end after "Which data base information file..."
                    lines = output_text.split('\n')
                    
                    # Find where actual data starts (after the prompts)
                    data_start = 0
                    for j, line in enumerate(lines):
                        if 'Which data base information file' in line:
                            data_start = j + 1
                            break
                    
                    # Write the actual data (skip prompts)
                    for line in lines[data_start:]:
                        out.write(line + '\n')

                    fragment = self._showline_html(config, show_in_path, i,
                                                   wl_center, element)
                    if fragment:
                        html_fragments.append(fragment)


                except subprocess.TimeoutExpired:
                    logger.error("showline query %d (%s %s) timed out",
                                 i, element, wl_center)
                    failures.append(f"query {i + 1} ({element} at {wl_center}): timed out")
                    out.write("Query timed out\n")
                except Exception as e:
                    logger.exception("showline query %d (%s %s) errored",
                                     i, element, wl_center)
                    detail = summarise_stage_error(str(e))
                    failures.append(f"query {i + 1} ({element} at {wl_center}): {detail}")
                    out.write(f"Error processing query: {detail}\n")

        # A failed run must not be published. The results directory is served
        # directly by the vhost (R37), so a file moved there is reachable by URL
        # - while on failure no Request row ever points at it, leaving an orphan
        # full of error text until the sweep. Keep it in the job directory
        # instead, next to the stage .err files, where it is just as useful for
        # debugging and not web-reachable.
        if failures:
            return (False, "Showline failed for " + "; ".join(failures))

        config.no_lines = bool(queries) and queries_without_lines == len(queries)

        final_output = self.ftp_dir / f"{config.client_name}.{config.job_id:06d}.txt"
        self.ftp_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(output_file), str(final_output))
        os.chmod(final_output, 0o644)

        if html_fragments:
            html_output = final_output.with_suffix('.html')
            html_output.write_text('\n<hr>\n'.join(html_fragments))
            os.chmod(html_output, 0o644)

        return (True, str(final_output))

    def _showline_html(self, config: JobConfig, show_in_path: Path, i: int,
                       wl_center: float, element: str) -> str:
        """One query's output again, in showline's own HTML markup.

        Returns '' rather than raising if the run fails. The text output is the
        result; this only decides whether the detail page shows tables or a
        <pre>, so a binary whose -html mode is broken - as every build before
        the missing comma in showline4.1.f90's row FORMAT was fixed - must
        degrade to the plain text, not fail the request.
        """
        try:
            with open(show_in_path, 'r') as show_in:
                result = subprocess.run(
                    [str(self.showline)] + self.showline_args(config, html=True),
                    stdin=show_in,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=config.job_dir,
                    timeout=600,
                )
        except Exception:
            logger.exception("showline -html query %d (%s %s) errored",
                             i, element, wl_center)
            return ''

        if result.returncode != 0:
            logger.warning("showline -html query %d (%s %s) failed rc=%s: %s",
                           i, element, wl_center, result.returncode,
                           result.stderr.decode('utf-8', 'replace').strip())
            return ''

        # No banner or prompts to skip here: showline prints those only in text
        # mode, so its HTML output starts at the first tag.
        return result.stdout.decode('utf-8', 'replace')


    # The _*_text() methods exist separately from the _write_*() ones so the
    # admin can show the exact stdin a job was given without writing anything.

    def _pres_in_text(self, config: JobConfig) -> str:
        """Contents of the pres_in file preselect reads on stdin."""
        config_path = config.config_path or str(self.default_config)
        return ''.join(line + '\n' for line in [
            f"{config.wl_start},{config.wl_end}",          # wavelength range
            f"{config.max_lines}",                         # max lines
            f"{config.element}",                           # element (empty = all)
            f"'{config_path}'",                            # config file, quoted
            ' '.join(str(x) for x in config.format_flags), # 13 format flags
        ])

    def _write_pres_in(self, config: JobConfig, path: Path):
        """Write pres_in file for preselect."""
        path.write_text(self._pres_in_text(config))

    def _select_input_text(self, config: JobConfig) -> str:
        """Contents of select.input, which select5 opens by name.

        Records the resolved model on the config on the way past. This is the
        one place that knows which file the run will open, whether it came
        from an upload or from the grid, and it runs before the pipeline
        starts - so the name is there for the caller to persist even if a
        later stage fails.
        """
        model_path = config.model_path or self._find_model(
            config.teff, config.logg, config.model_grid)
        config.model_used = os.path.basename(model_path)
        lines = [
            # wavelength range, depth limit, microturbulence
            f"{config.wl_start},{config.wl_end},{config.depth_limit},{config.microturbulence}",
            f"'{model_path}'",
        ]

        # Abundances, as quoted comma-terminated tokens. select5 reads these as
        # Fortran character literals, so the raw form the user typed
        # ("Fe: -4.50") is not equivalent to "'Fe:-4.50',". Format follows
        # CheckAbund() in old/backend/parserequest.c.
        if config.abundances:
            try:
                pairs = abundances.parse(config.abundances)
            except ValueError as e:
                # Should be unreachable: the form validates the same grammar
                logger.error("Discarding unparsable abundances %r (token %r)",
                             config.abundances, e.args[0])
                pairs = []
            if pairs:
                lines.append(abundances.to_select_input(pairs))
        lines.append("'END'")

        lines.append("'Synth'")       # output format
        lines.append("'select.out'")
        # Line cap applied by select, not the 0 that preselect gets
        lines.append(f"{config.select_max_lines}")

        return ''.join(line + '\n' for line in lines)

    def _write_select_input(self, config: JobConfig, path: Path):
        """Write select.input file for stellar extraction."""
        path.write_text(self._select_input_text(config))

    def _show_in_text(self, config: JobConfig, wl_center: float,
                      wl_window: float, element: str) -> str:
        """Contents of one show_in file, read by showline on stdin."""
        config_path = config.config_path or str(self.default_config)
        return ''.join(line + '\n' for line in [
            f"{wl_center},{wl_window}",
            f"{element}",
            config_path,  # showline expects the path unquoted, unlike preselect
        ])

    def _write_show_in(self, config: JobConfig, path: Path,
                       wl_center: float, wl_window: float, element: str):
        """Write show_in file for showline."""
        path.write_text(self._show_in_text(config, wl_center, wl_window, element))

    def showline_args(self, config: JobConfig, html: bool = False) -> List[str]:
        """Command-line switches showline gets for this job."""
        args = []
        if html:
            args.append('-html')
        if config.format_flags[12] == 1:
            args.append('-HFS')
        if config.format_flags[11] == 0:
            args.append('-noisotopic')
        return args

    def pipeline_binaries(self, config: JobConfig) -> List[Path]:
        """Stage binaries, upstream first, for a non-showline job.

        Mirrors _run_extract/_run_stellar; keep it in step with them - it is what
        the admin's copy-paste recipe is built from.
        """
        if config.request_type == 'extractstellar':
            stages = [self.preselect, self.select]
        else:
            stages = [self.preselect, self.presformat]
        if config.format_flags[12] == 1:
            stages += [self.hfs_split, self.post_hfs_format]
        return stages


    def _parse_showline_queries(self, config: JobConfig) -> List[Tuple[float, float, str]]:
        """Parse showline queries from config. Returns list of (wl_center, wl_window, element)."""
        if config.showline_queries:
            return config.showline_queries
        # Fallback: single query from wl_start/wl_end and element
        return [(config.wl_start, config.wl_end, config.element)]
    
    def _find_model(self, teff: float, logg: float,
                    grid: str = MODEL_GRID_DEFAULT) -> str:
        """The `grid` model atmosphere nearest the requested Teff and log g.

        Only ever returns a path that was read out of the directory, so the name
        cannot be one the grid does not hold. It used to fall back to a name
        built from the request when the scan found nothing, and in 2026-09 that
        turned a renamed grid into five stellar requests failing with "Output
        file not found": select5 refuses a model it cannot open by printing to
        stdout, which _run_stellar discards, and still exits 0.

        The nodes of the other grid are invisible here rather than merely
        further away: they are named by formats this grid's patterns do not
        explain, so a request for MARCS can never be answered with an ATLAS9
        atmosphere just because it sits nearer in Teff.

        Raises:
            ValueError: the grid is unknown or unreadable, or holds no name any
                of its formats explains. Legacy parserequest.c failed here too,
                with "VALD could not find any atmosphere model"
                (old/backend/parserequest.c:1106).
        """
        iteff = int(round(teff))
        ilogg = int(round(logg * 10))

        formats = model_name_formats(grid)
        patterns = [model_name_pattern(fmt) for fmt in formats]

        try:
            # sorted() so that nodes an equal distance away resolve the same way
            # on every run, rather than in directory order.
            entries = sorted(self.stellar_dir.iterdir())
        except OSError as e:
            raise ValueError(
                f"Cannot read the model atmosphere grid {self.stellar_dir}: {e}"
            ) from e

        best_match = None
        best_dist = float('inf')
        for model_file in entries:
            node = model_node(patterns, model_file.name)
            if node is None:
                continue
            m_teff, m_logg = node
            # Distance metric (teff has more weight)
            dist = abs(m_teff - iteff) + abs(m_logg - ilogg) * 100
            if dist < best_dist:
                best_dist = dist
                best_match = model_file

        if best_match is None:
            raise ValueError(
                f"No model atmosphere in {self.stellar_dir} is named like "
                f"{formats[0]} - the {grid} grid is missing, empty, "
                f"or has been renamed"
            )

        if best_dist:
            # Legacy put this in the user's result file as "VALD does not have
            # the exact model, will use X instead"; here it is only logged.
            logger.info("No exact %s model for Teff %s / log g %s - using %s",
                        grid, teff, logg, best_match.name)

        # MONAME is a CHARACTER*120 holding the whole path, and select5 answers
        # a truncated one with "Wrong model atmosphere fielname". The MARCS
        # names are 76 characters before $VALD_HOME, so a deeper checkout than
        # the ones this runs on could reach the limit; the job then fails with
        # select5's complaint, and this is what says why in the log. Not raised,
        # because a long tmp_path makes it reachable in tests where nothing is
        # actually wrong.
        path = str(best_match)
        if len(path) > krz.MONAME_MAX:
            logger.warning(
                "Model atmosphere path is %d characters and select5 holds %d, "
                "so it will be truncated: %s",
                len(path), krz.MONAME_MAX, path)
        return path

    def _model_node(self, filename: str,
                    grid: str = MODEL_GRID_DEFAULT) -> Optional[Tuple[int, int]]:
        """(Teff, log g x 10) in a filename of `grid`, or None if it is not one."""
        patterns = [model_name_pattern(fmt) for fmt in model_name_formats(grid)]
        return model_node(patterns, filename)

    def _was_truncated(self, config: JobConfig, output_file: Path) -> bool:
        """Whether the job stopped at the line cap rather than running out of lines.

        Checked in both places because which stage enforces the cap depends on
        the request type, and neither raises the return code to say so. The
        signal is read here rather than per pipeline so extract and stellar
        cannot drift apart.

        A run whose line count lands exactly on the cap reports itself truncated
        even though nothing was lost - both stages compare with >= / .EQ. That
        false positive is in the Fortran and users already see select5's warning
        in their stellar files; it is not worth second-guessing from here.
        """
        try:
            stderr = self._stderr_path(config.job_dir, 'preselect5').read_text(errors='replace')
            if PRESELECT_TRUNCATED in stderr:
                return True
        except OSError:
            pass

        try:
            with open(output_file, 'r', errors='replace') as f:
                head = [line for _, line in zip(range(TRUNCATION_HEAD_LINES), f)]
        except OSError:
            return False
        return any(SELECT_TRUNCATED in line for line in head)

    @staticmethod
    def _found_no_lines(output_file: Path) -> bool:
        """Whether an extraction matched nothing.

        presformat5 writes an empty file then, but select5 still writes its
        header, model and abundance block, so there the count in its first line
        is what tells.
        """
        if output_file.stat().st_size == 0:
            return True
        with open(output_file, 'r', errors='replace') as f:
            return parse_stellar_preamble(f.readline()).get('lines_selected') == 0

    def _finalize_output(self, config: JobConfig, output_file: Path,
                         bib_file: Path) -> Tuple[bool, str]:
        """Compress output and move to FTP directory."""

        if not output_file.exists():
            return (False, f"Output file not found: {output_file.name}")

        config.no_lines = self._found_no_lines(output_file)
        config.truncated = self._was_truncated(config, output_file)
        if config.truncated:
            logger.info("Job %06d stopped at the line cap in %s",
                        config.job_id, config.job_dir)

        self.ftp_dir.mkdir(parents=True, exist_ok=True)
        
        # Compress main output
        gz_name = f"{config.client_name}.{config.job_id:06d}.gz"
        gz_path = self.ftp_dir / gz_name
        
        with open(output_file, 'rb') as f_in:
            with gzip.open(gz_path, 'wb') as f_out:
                shutil.copyfileobj(f_in, f_out)
        os.chmod(gz_path, 0o644)

        # Drop the uncompressed copy now the gzip exists - otherwise every job
        # costs roughly twice its output size until the job directory is swept,
        # and a large extraction can be hundreds of MB.
        self._discard(output_file)

        # Compress bib file if exists
        if bib_file.exists():
            bib_gz_name = f"{config.client_name}.{config.job_id:06d}.bib.gz"
            bib_gz_path = self.ftp_dir / bib_gz_name
            with open(bib_file, 'rb') as f_in:
                with gzip.open(bib_gz_path, 'wb') as f_out:
                    shutil.copyfileobj(f_in, f_out)
            os.chmod(bib_gz_path, 0o644)
            self._discard(bib_file)

        return (True, str(gz_path))

    def _discard(self, path: Path):
        """Remove an intermediate file, logging rather than failing on error."""
        try:
            path.unlink()
        except OSError as e:
            logger.warning("Could not remove intermediate file %s: %s", path, e)


def model_name_pattern(fmt: str) -> re.Pattern:
    """Regex matching the filenames `fmt` produces for a grid node.

    Derived from the format rather than written down beside it, so a rename
    needs one edit and the two directions cannot drift apart - which is what
    legacy parserequest.c got for free by handing the same MODEL_NAME_FORMAT to
    both sprintf and sscanf (old/backend/parserequest.c:496-517).

    Each integer width is a minimum, not a maximum: '%05d' pads 7900 to '07900'
    but leaves a six-figure Teff six digits long, and the pattern has to match
    what the format would actually emit. A float field matches its own number of
    decimals exactly, since that is all the format ever writes.

    Group 1 is Teff; group 2 is log g, in whichever of the two spellings the
    format uses. model_node() turns it back into log g x 10.
    """
    fields = list(MODEL_FORMAT_FIELD.finditer(fmt))
    if len(fields) != 2:
        raise ImproperlyConfigured(
            f"Model name format {fmt!r} must hold exactly two width-qualified "
            f"numeric fields, Teff then log g"
        )

    parts = []
    end = 0
    for field in fields:
        width, decimals, conversion = field.groups()
        parts.append(re.escape(fmt[end:field.start()]))
        if conversion == 'd':
            parts.append(rf'(\d{{{width},}})')
        else:
            parts.append(rf'([-+]?\d+\.\d{{{decimals or 6}}})')
        end = field.end()
    parts.append(re.escape(fmt[end:]))

    # Case-insensitive because the 2026-09 rename also moved .KRZ to .krz, and
    # the grid is not guaranteed to be consistent mid-transition.
    return re.compile(''.join(parts), re.IGNORECASE)


def model_node(patterns, filename: str) -> Optional[Tuple[int, int]]:
    """(Teff, log g x 10) encoded in a grid filename, or None if it is not one.

    log g x 10 rather than log g so that ATLAS9's 'G45' and MARCS's 'g+4.5'
    become the same integer and _find_model can measure a distance in one
    metric whichever grid it is walking.
    """
    for pattern in patterns:
        match = pattern.fullmatch(filename)
        if match:
            teff, logg = match.group(1), match.group(2)
            if '.' in logg:
                return int(teff), int(round(float(logg) * 10))
            return int(teff), int(logg)
    return None


def model_name_formats(grid: str) -> Tuple[str, ...]:
    """The filename formats of one grid, by the key a request stores.

    Raises:
        ValueError: the request names a grid this deployment does not have.
            Same reasoning as get_config_path_for_request: failing beats
            silently answering with a different atmosphere than the one the
            stored request names.
    """
    try:
        setting = MODEL_GRID_FORMAT_SETTINGS[grid]
    except KeyError:
        raise ValueError(
            f"Unknown model atmosphere grid {grid!r} - expected one of "
            f"{', '.join(sorted(MODEL_GRID_FORMAT_SETTINGS))}"
        ) from None
    return tuple(getattr(settings, setting))


@lru_cache(maxsize=None)
def grid_extent(grid: str, stellar_dir: str) -> Optional[Tuple[int, int, float, float]]:
    """(Teff min, Teff max, log g min, log g max) of the nodes actually present.

    Read off the directory rather than written down beside the format, because
    the forms quote it at the user and a range that is merely asserted goes
    stale the next time the grid is synced. None when the grid is unreadable or
    holds nothing this grid's formats explain - the caller then says nothing
    about the range rather than guessing.

    Cached for the life of the process: MODELS/STELLAR changes only on an SVN
    sync, which comes with a restart to install the binaries anyway.
    """
    patterns = [model_name_pattern(fmt) for fmt in model_name_formats(grid)]
    try:
        names = os.listdir(stellar_dir)
    except OSError as e:
        logger.warning("Cannot read the model atmosphere grid %s: %s",
                       stellar_dir, e)
        return None

    nodes = [node for node in (model_node(patterns, name) for name in names)
             if node is not None]
    if not nodes:
        return None
    teffs = [teff for teff, _ in nodes]
    loggs = [logg for _, logg in nodes]
    return min(teffs), max(teffs), min(loggs) / 10, max(loggs) / 10


def get_model_path_for_request(params, job_dir: Path,
                               krz_content: Optional[str], write: bool) -> str:
    """The model atmosphere a stellar request must run with, as a path.

    Empty for a request that named no model of its own, which leaves
    _find_model() to pick the nearest node of the VALD grid from Teff and log g.

    An uploaded model lives in the job directory and nowhere else. On the
    submission that carried it, `krz_content` is that upload and this writes it.
    On a re-run there is no upload - the content was deliberately never stored -
    so the file written the first time is the only copy, and it survives exactly
    as long as the job directory does: cleanup_old_results removes both after
    VALD_RESULT_RETENTION_DAYS, at which point the results it produced have
    expired too.

    Past that, this raises. The alternative is running the request against a
    grid model while the stored request says otherwise, which is the same
    mismatch get_config_path_for_request refuses to create for linelists. The
    caller turns it into a failed request, so a re-run of an expired upload
    tells the user to upload it again instead of quietly answering a different
    question.

    Raises:
        ValueError: the request names an uploaded model that is no longer there.
    """
    name = params.get('model_name')
    if not name:
        return ''

    # Rebuilt from the stored name rather than trusted as a path: it reaches
    # Fortran as a filename in a quoted literal, and this is the last point
    # where that is under our control.
    path = job_dir / krz.safe_filename(name, krz.MONAME_MAX)

    if krz_content is not None and write:
        path.write_text(krz_content)
    elif write and not path.exists():
        raise ValueError(
            f"The model atmosphere uploaded with this request ({name}) has "
            f"been deleted, along with the request's results. Please submit "
            f"the request again with the model attached."
        )
    return str(path)


def create_job_config(request_obj, backend_id: int, job_dir: Path,
                      client_name: str, config_path: Optional[str] = None,
                      krz_content: Optional[str] = None) -> JobConfig:
    """
    Create JobConfig from a Request model instance.

    Args:
        request_obj: Request model instance
        backend_id: 6-digit job ID
        job_dir: Working directory for job
        client_name: Alphanumeric client name
        config_path: path to use as the .cfg, instead of writing one into
            job_dir. Only for callers that must not touch the filesystem -
            rendering a job's inputs for inspection, not running it. Also
            suppresses writing an uploaded model, and the check that a re-run's
            model still exists: inspecting a job must not depend on files a
            nightly sweep is entitled to remove.
        krz_content: an uploaded model atmosphere, on the submission that
            carried it. None on every re-run, where the copy in the job
            directory is the only one.

    Returns:
        JobConfig instance
    """
    params = request_obj.parameters
    reqtype = request_obj.request_type
    
    # Base config
    config = JobConfig(
        job_id=backend_id,
        job_dir=job_dir,
        client_name=client_name,
        request_type=reqtype,
        wl_start=float(params.get('stwvl', 0)),
        wl_end=float(params.get('endwvl', 0)),
        max_lines=getattr(settings, 'VALD_MAX_LINES_PER_REQUEST', 500000),
    )
    
    # Element filter
    if reqtype == 'extractelement':
        config.element = params.get('elmion', '')
    
    config.config_path = config_path or get_config_path_for_request(
        request_obj.user, job_dir, params.get('pconf', 'default'))
    
    # Build format flags
    flags = [0] * 13
    
    # Flag 0: format (0=short eV, 1=long eV, 3=short cm⁻¹, 4=long cm⁻¹)
    format_val = params.get('format', 'short')
    energy = params.get('energyunit', 'eV')
    if energy == '1/cm':
        flags[0] = 4 if format_val == 'long' else 3
    else:
        flags[0] = 1 if format_val == 'long' else 0
    
    # Flags 1-5: have_rad, have_stark, have_waals, have_lande, have_term
    flags[1] = 1 if params.get('hrad') else 0
    flags[2] = 1 if params.get('hstark') else 0
    flags[3] = 1 if params.get('hwaals') else 0
    flags[4] = 1 if params.get('hlande') else 0
    flags[5] = 1 if params.get('hterm') else 0
    
    # Flag 6: extended vdw
    flags[6] = 1 if params.get('vdwformat') == 'extended' else 0
    
    # Flags 7-8: zeeman, stark_broadening (not implemented)
    flags[7] = 0
    flags[8] = 0
    
    # Flag 9: medium (0=air, 1=vacuum)
    flags[9] = 1 if params.get('medium') == 'vacuum' else 0
    
    # Flag 10: waveunit (0=Å, 1=nm, 2=cm⁻¹)
    waveunit = params.get('waveunit', 'angstrom')
    if waveunit == 'nm':
        flags[10] = 1
    elif waveunit == '1/cm':
        flags[10] = 2
    else:
        flags[10] = 0
    
    # Flag 11: isotopic scaling
    flags[11] = 0 if params.get('isotopic_scaling') == 'off' else 1
    
    # Flag 12: HFS splitting
    flags[12] = 1 if params.get('hfssplit') else 0
    
    config.format_flags = flags
    
    # Stellar-specific params
    if reqtype == 'extractstellar':
        # preselect takes everything; select applies the cap (parserequest.c did
        # exactly this - 0 in pres_in, MAX_LINES_PER_* in select.input)
        config.select_max_lines = config.max_lines
        config.max_lines = 0
        config.depth_limit = float(params.get('dlimit', 0.01))
        config.microturbulence = float(params.get('micturb', 2.0))
        config.teff = float(params.get('teff', 5800))
        config.logg = float(params.get('logg', 4.5))
        config.abundances = params.get('chemcomp', '')
        config.model_path = get_model_path_for_request(
            params, job_dir, krz_content, write=config_path is None)
        config.model_grid = params.get('modelgrid') or MODEL_GRID_DEFAULT
    
    # Showline-specific: parse multiple queries (up to 5)
    if reqtype == 'showline':
        queries = []
        for i in range(5):
            wvl = params.get(f'wvl{i}')
            win = params.get(f'win{i}')
            el = params.get(f'el{i}', '')
            
            # Skip if wavelength or window is None/empty
            if wvl is not None and win is not None:
                try:
                    queries.append((float(wvl), float(win), el))
                except (ValueError, TypeError):
                    continue
        
        config.showline_queries = queries
        # Set first query for backward compat
        if queries:
            config.wl_start = queries[0][0]
            config.wl_end = queries[0][1]
            config.element = queries[0][2]

    return config


def recorded_backend_id(request_obj) -> Optional[int]:
    """The 6-digit id a finished request actually ran under.

    uuid_to_6digit() is only the first candidate: submit_request_direct walks it
    forward on collision, so for a request that produced output the filename is
    the authoritative source.
    """
    name = request_obj.output_file
    if not name:
        return None
    parts = Path(name).name.split('.')
    for part in parts[1:]:
        if len(part) == 6 and part.isdigit():
            return int(part)
    return None


def _heredoc(filename: str, text: str, tag: str) -> str:
    """A quoted heredoc, so the file lands byte-for-byte with no shell expansion."""
    return f"cat > {filename} <<'{tag}'\n{text}{tag}"


def _dump_cfg_command(request_obj, cfg_path: Path) -> str:
    """Command that writes this request's .cfg to cfg_path.

    Via bin/vald-manage, which is the supported way to run a management command
    by hand: it reads secrets.txt the way systemd's EnvironmentFile= does. A
    bare `python manage.py` line cannot work on the server, because
    settings_deploy takes SECRET_KEY from the environment and an interactive
    shell has none - it dies at import with KeyError: 'SECRET_KEY'.

    cfg_path must be absolute: vald-manage cd's to the application directory
    before exec'ing manage.py, so a relative -o lands there rather than in the
    job directory, and the pipeline then reads a config file that is not where
    pres_in says it is.
    """
    wrapper = Path(settings.BASE_DIR) / 'bin' / 'vald-manage'
    tail = f"dump_request_cfg {request_obj.uuid} -o {shlex.quote(str(cfg_path))}"
    if wrapper.exists():
        return f"{shlex.quote(str(wrapper))} {tail}"
    # No wrapper - a checkout that runs from the development settings, which
    # need no secrets.txt. Name the interpreter and settings this process is
    # itself using rather than guessing.
    settings_module = os.environ.get('DJANGO_SETTINGS_MODULE', 'vald_web.settings')
    manage = Path(settings.BASE_DIR) / 'manage.py'
    return (f"DJANGO_SETTINGS_MODULE={settings_module} {shlex.quote(sys.executable)} "
            f"{shlex.quote(str(manage))} {tail}")


def debug_shell_recipe(request_obj) -> str:
    """Shell commands that re-run this request's pipeline by hand.

    For copy-pasting into a shell on the server. The stage inputs are written out
    verbatim rather than referenced, so a job whose working directory the sweep
    has already removed is still reproducible, and pres_in can be edited and the
    pipeline re-run without going through the web form.

    Assumes VALD_HOME/bin is on PATH - the binaries are named bare.
    """
    from .backend import uuid_to_6digit

    backend_id = recorded_backend_id(request_obj)
    if backend_id is None:
        backend_id = uuid_to_6digit(request_obj.uuid)

    job_dir = Path(settings.VALD_WORKING_DIR) / f"{backend_id:06d}"
    client_name = request_obj.user.client_name if request_obj.user else 'vald'
    cfg_path = job_dir / 'config.cfg'
    config = create_job_config(request_obj, backend_id, job_dir, client_name,
                               config_path=str(cfg_path))
    runner = JobRunner()

    quoted_dir = shlex.quote(str(job_dir))
    lines = [
        f"# {request_obj.request_type} {request_obj.uuid}",
        f"mkdir -p {quoted_dir} && cd {quoted_dir}",
        _dump_cfg_command(request_obj, cfg_path),
    ]

    if config.request_type == 'showline':
        for i, (wl_center, wl_window, element) in enumerate(
                runner._parse_showline_queries(config)):
            show_in = f"show_in.{backend_id:06d}_{i:03d}"
            lines.append(_heredoc(
                show_in,
                runner._show_in_text(config, wl_center, wl_window, element),
                f"SHOW_IN_{i}"))
            cmd = [runner.showline.name] + runner.showline_args(config)
            lines.append(f"{' '.join(cmd)} < {show_in}")
        return '\n'.join(lines) + '\n'

    pres_in = f"pres_in.{backend_id:06d}"
    lines.append(_heredoc(pres_in, runner._pres_in_text(config), 'PRES_IN'))
    if config.request_type == 'extractstellar':
        # An uploaded model cannot be dumped here - it was never stored, only
        # written into the job directory - so the recipe says what it needs
        # rather than pretending to be self-contained.
        if request_obj.parameters.get('model_name'):
            lines.append(
                f"# needs the uploaded model atmosphere "
                f"{config.model_path}, which cleanup_old_results removes "
                f"with the rest of the job directory")
        lines.append(_heredoc('select.input', runner._select_input_text(config),
                              'SELECT_INPUT'))

    stages = [binary.name for binary in runner.pipeline_binaries(config)]
    pipe = f"{stages[0]} < {pres_in}" + ''.join(f" | {s}" for s in stages[1:])

    # Stellar without HFS is the one pipeline whose result is not on stdout:
    # select5 writes the file named in select.input and only prints its header.
    if config.request_type == 'extractstellar' and config.format_flags[12] != 1:
        lines.append(f"{pipe} > /dev/null   # results in select.out")
    else:
        lines.append(f"{pipe} > {client_name}.{backend_id:06d}")

    return '\n'.join(lines) + '\n'
