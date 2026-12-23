"""
Backend processing functions for direct VALD request submission.

Uses Python job_runner module with direct Fortran execution.
"""
import os
import hashlib
import logging
import queue
import threading
from pathlib import Path
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


class QueueFullError(Exception):
    """Raised when job queue is full and cannot accept new requests."""
    pass


class JobQueue:
    """
    FIFO job queue with worker threads to limit parallel job execution.

    Ensures only N jobs run concurrently while maintaining submission order.
    Jobs submitted while workers are busy will wait in queue.
    """

    def __init__(self, max_threads=2, max_queue_size=10):
        """
        Initialize job queue with worker threads.

        Args:
            max_threads: Maximum number of jobs to run in parallel (default: 2)
            max_queue_size: Maximum number of jobs waiting in queue (default: 10)
        """
        self.job_queue = queue.Queue(maxsize=max_queue_size)
        self.max_threads = max_threads
        self.max_queue_size = max_queue_size
        self.workers = []
        self._start_workers()

    def _start_workers(self):
        """Start worker threads that process jobs from the queue."""
        for i in range(self.max_threads):
            worker = threading.Thread(
                target=self._worker,
                name=f"VALDJobWorker-{i}",
                daemon=True
            )
            worker.start()
            self.workers.append(worker)

    def _worker(self):
        """Worker thread function - processes jobs from queue until program exits."""
        while True:
            job_func, result_queue = self.job_queue.get()
            try:
                result = job_func()
                result_queue.put(('success', result))
            except Exception as e:
                result_queue.put(('error', str(e)))
            finally:
                self.job_queue.task_done()

    def submit(self, job_func):
        """
        Submit a job to the queue and wait for result.

        Args:
            job_func: Callable that executes the job and returns result

        Returns:
            Result from job_func()

        Raises:
            QueueFullError: If queue is full and cannot accept new jobs
            Exception: If job_func raises an exception
        """
        result_queue = queue.Queue()
        try:
            self.job_queue.put_nowait((job_func, result_queue))
        except queue.Full:
            raise QueueFullError(
                f"Server is busy processing requests. Queue limit ({self.max_queue_size}) reached. "
                "Please try again in a few minutes."
            )
        status, result = result_queue.get()

        if status == 'error':
            raise Exception(result)
        return result


# Requests this process has admitted and not yet finished - from the submit
# gate, through the wait for a job thread, to the end of process_request. This
# is what VALD_MAX_QUEUE_SIZE limits, and what the admin rerun checks before
# starting a second job over the same job directory and output files. The queue
# lives in this process's memory (one gunicorn worker, deliberately), so the set
# is authoritative for the whole site, and empty after a restart - which is
# exactly the state that strands a row at 'processing' with nothing running.
_active_uuids = set()
_active_lock = threading.Lock()


def admit_request(uuid_obj):
    """Claim a place for a new submission, or refuse it.

    Returns (admitted, in_flight, limit). Check and claim under one lock: two
    submissions arriving together must not both see the last free place.
    """
    limit = getattr(settings, 'VALD_MAX_QUEUE_SIZE', 10)
    with _active_lock:
        in_flight = len(_active_uuids)
        if in_flight >= limit:
            return False, in_flight, limit
        _active_uuids.add(str(uuid_obj))
        return True, in_flight + 1, limit


def mark_active(uuid_obj):
    with _active_lock:
        _active_uuids.add(str(uuid_obj))


def release_request(uuid_obj):
    with _active_lock:
        _active_uuids.discard(str(uuid_obj))


def is_request_active(uuid_obj) -> bool:
    """Whether this process is currently queueing or running that request."""
    with _active_lock:
        return str(uuid_obj) in _active_uuids


# Global job queue instance
_job_queue = None
_queue_lock = threading.Lock()


def get_job_queue():
    """
    Get or create the global job queue instance.

    Returns:
        JobQueue: Singleton job queue instance
    """
    global _job_queue

    if _job_queue is None:
        with _queue_lock:
            # Double-check locking pattern
            if _job_queue is None:
                max_threads = getattr(settings, 'VALD_MAX_THREADS', 2)
                max_queue_size = getattr(settings, 'VALD_MAX_QUEUE_SIZE', 10)
                _job_queue = JobQueue(max_threads, max_queue_size)

    return _job_queue


QUEUE_FULL_NOTIFY_KEY = 'vald:queue-full-notified'


def notify_queue_full():
    """Alert the webmaster that the queue is rejecting requests, at most once
    per VALD_QUEUE_FULL_COOLDOWN seconds.

    Called once per rejected submission, and a full queue is precisely the state
    that produces a burst of them, so without the cooldown a busy spell mails one
    alert per rejection. cache.add() is the whole guard: it only succeeds if the
    key is absent, and the file-based cache is shared across workers, so the
    check is atomic rather than per-process.
    """
    webmaster_email = getattr(settings, 'VALD_WEBMASTER_EMAIL', None)
    if not webmaster_email:
        return

    cooldown = getattr(settings, 'VALD_QUEUE_FULL_COOLDOWN', 1800)
    try:
        if not cache.add(QUEUE_FULL_NOTIFY_KEY, True, cooldown):
            return
    except Exception:
        logger.exception('Queue-full notification cooldown check failed')

    try:
        send_mail(
            subject='[VALD] Job queue full - requests being rejected',
            message=render_to_string('vald/email/queue_full.txt', {
                'max_queue_size': getattr(settings, 'VALD_MAX_QUEUE_SIZE', 10),
                'max_threads': getattr(settings, 'VALD_MAX_THREADS', 2),
            }),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[webmaster_email],
            fail_silently=True,
        )
    except Exception:
        pass  # Don't let email failure break request handling


def queue_snapshot():
    """(running, waiting) for requests this process is working on right now."""
    with _active_lock:
        active = len(_active_uuids)
    # Read _job_queue directly: get_job_queue() would start worker threads just
    # to report that nothing is running.
    waiting = _job_queue.job_queue.qsize() if _job_queue is not None else 0
    # A request is in _active_uuids a moment before it reaches the queue.
    waiting = min(waiting, active)
    return active - waiting, waiting


def uuid_to_6digit(uuid_obj):
    """
    Convert a UUID to a 6-digit number for legacy backend compatibility.

    The parserequest binary expects numeric IDs and uses atol() to parse them.
    We hash the UUID to get a deterministic 6-digit number.

    Args:
        uuid_obj: UUID object or string representation

    Returns:
        int: 6-digit number (0-999999)
    """
    uuid_str = str(uuid_obj)
    # Use SHA256 for deterministic hashing (unlike Python's hash())
    hash_bytes = hashlib.sha256(uuid_str.encode()).digest()
    # Convert first 4 bytes to integer
    hash_val = int.from_bytes(hash_bytes[:4], byteorder='big')
    # Return 6-digit number
    return hash_val % 1000000


def submit_request_direct(request_obj, krz_content=None):
    """
    Submit a request directly to the backend processing system.

    Args:
        request_obj: Request model instance with user, request_type, parameters
        krz_content: text of a model atmosphere uploaded with this request, on
            the submission that carried it and None on every re-run. Passed
            through memory rather than stored: the copy written into the job
            directory is what a re-run uses, and it expires with the results.

    Returns:
        tuple: (success, output_file_path or error_message)
    """
    from .job_runner import JobRunner, create_job_config
    
    # Get client name from user
    if not request_obj.user:
        return (False, "User not found")
    client_name = request_obj.user.client_name
    
    # Ensure working directory exists
    working_dir = settings.VALD_WORKING_DIR
    working_dir.mkdir(parents=True, exist_ok=True)
    
    # Convert UUID to 6-digit number for backend compatibility
    backend_id = uuid_to_6digit(request_obj.uuid)
    
    # Create isolated subdirectory for this job
    job_dir = working_dir / f"{backend_id:06d}"
    uuid_marker = job_dir / '.uuid'
    
    # Check for UUID collision
    max_collision_retries = 100
    for retry in range(max_collision_retries):
        if job_dir.exists() and uuid_marker.exists():
            try:
                existing_uuid = uuid_marker.read_text().strip()
                if existing_uuid == str(request_obj.uuid):
                    break  # Our directory, reuse it
                else:
                    # Collision! Try next ID
                    backend_id = (backend_id + 1) % 1000000
                    job_dir = working_dir / f"{backend_id:06d}"
                    uuid_marker = job_dir / '.uuid'
                    continue
            except Exception:
                backend_id = (backend_id + 1) % 1000000
                job_dir = working_dir / f"{backend_id:06d}"
                uuid_marker = job_dir / '.uuid'
                continue
        else:
            break
    else:
        return (False, f"Could not find available backend ID after {max_collision_retries} attempts")
    
    # Create directory and UUID marker
    try:
        job_dir.mkdir(exist_ok=True)
        uuid_marker.write_text(str(request_obj.uuid))
    except Exception as e:
        return (False, f"Failed to create job directory: {e}")
    
    # Create job config from request. An uploaded model atmosphere is written
    # into the job directory here, which is why the content is passed down
    # rather than stored: this is the first moment the directory exists.
    job_config = create_job_config(request_obj, backend_id, job_dir, client_name,
                                   krz_content=krz_content)
    
    # Define job execution function for queue
    def execute_job():
        runner = JobRunner()
        return runner.run(job_config)
    
    # Submit job to queue
    try:
        job_queue = get_job_queue()
        success, result = job_queue.submit(execute_job)
        if success and job_config.truncated:
            # Rides on the Request rather than the return tuple, which stays
            # "did it run, and where is the output". The caller saves the row on
            # success, which is what persists these.
            request_obj.parameters['truncated'] = True
            request_obj.parameters['truncated_at'] = (
                job_config.max_lines or job_config.select_max_lines)
        if success:
            # Stored either way: a rerun reuses the row, and absence means
            # the row predates this (see Request.output_is_empty).
            request_obj.parameters['no_lines'] = job_config.no_lines
        if success and job_config.model_used:
            request_obj.parameters['model_used'] = job_config.model_used
        return (success, result)
    except QueueFullError as e:
        notify_queue_full()
        return (False, str(e))
    except Exception as e:
        return (False, f"Error executing job: {e}")


def format_request_file(request_obj):
    """
    Format request parameters into VALD email request format.
    
    This format can be copy-pasted by users into an email to use
    the legacy email-based request system.

    Args:
        request_obj: Request model instance

    Returns:
        str: Formatted request content
    """
    params = request_obj.parameters
    reqtype = request_obj.request_type

    lines = ["begin request"]

    # Request type
    type_map = {
        'extractall': 'extract all',
        'extractelement': 'extract element',
        'extractstellar': 'extract stellar',
        'showline': 'show line',
    }
    lines.append(type_map.get(reqtype, reqtype))

    # Configuration
    pconf = params.get('pconf', 'default')
    lines.append(f"{pconf} configuration")

    # Extract requests have via ftp and format, showline doesn't
    if reqtype in ['extractall', 'extractelement', 'extractstellar']:
        lines.append("via ftp")
        if 'format' in params:
            lines.append(f"{params['format']} format")

    # Units and medium
    if 'waveunit' in params:
        lines.append(f"waveunit {params['waveunit']}")
    if 'energyunit' in params:
        lines.append(f"energyunit {params['energyunit']}")
    if 'medium' in params:
        lines.append(f"medium {params['medium']}")

    # Isotopic scaling
    if 'isotopic_scaling' in params:
        lines.append(f"isotopic scaling {params['isotopic_scaling']}")

    # VdW format
    if 'vdwformat' in params and params['vdwformat'] != 'default':
        lines.append(f"{params['vdwformat']} waals")

    # Flags
    flag_labels = {
        'hfssplit': 'HFS splitting',
        'hrad': 'have rad',
        'hstark': 'have stark',
        'hwaals': 'have waals',
        'hlande': 'have lande',
        'hterm': 'have term',
    }
    for flag, label in flag_labels.items():
        flag_value = params.get(flag)
        if flag_value is True or (isinstance(flag_value, str) and flag_value):
            lines.append(label if flag_value is True else flag_value)

    # Request-specific parameters
    if reqtype == 'extractall':
        if 'stwvl' in params and 'endwvl' in params:
            lines.append(f"{params['stwvl']}, {params['endwvl']}")

    elif reqtype == 'extractelement':
        if 'stwvl' in params and 'endwvl' in params:
            lines.append(f"{params['stwvl']}, {params['endwvl']},")
        if 'elmion' in params:
            lines.append(params['elmion'])

    elif reqtype == 'extractstellar':
        if 'stwvl' in params and 'endwvl' in params:
            lines.append(f"{params['stwvl']}, {params['endwvl']},")
        if 'dlimit' in params and 'micturb' in params:
            lines.append(f"{params['dlimit']}, {params['micturb']},")
        if 'teff' in params and 'logg' in params:
            lines.append(f"{params['teff']}, {params['logg']},")
        # The email format has no way to carry an uploaded model atmosphere, so
        # this is a comment rather than a field. It is here because the panel
        # this text appears in exists for quoting in a problem report, and a
        # report about a stellar request has to say which atmosphere ran - the
        # Teff and log g above came out of the model's own header.
        if params.get('model_name'):
            lines.append(f"! uploaded model atmosphere: {params['model_name']}")
        else:
            # Same reason as the comment below it: the Teff and log g above do
            # not say which grid they were resolved against, and the two grids
            # overlap over most of their range.
            from .job_runner import MODEL_GRID_DEFAULT
            lines.append(f"! model atmosphere grid: "
                         f"{params.get('modelgrid', MODEL_GRID_DEFAULT)}")
        if 'chemcomp' in params:
            lines.append(params['chemcomp'])

    elif reqtype == 'showline':
        for i in range(5):
            wvl = params.get(f'wvl{i}')
            win = params.get(f'win{i}')
            el = params.get(f'el{i}', '')
            if wvl is not None and win is not None:
                lines.append(f"{wvl}, {win},")
                if el:
                    lines.append(el)

    lines.append("end request")

    return '\n'.join(lines) + '\n'


