"""What the user is told when a request finds nothing, or fails."""
import gzip

import pytest

from vald.job_runner import JobConfig
from vald.models import Request
from vald.views import process_request

STELLAR_HEADER = (b' 5700.0, 5701.0, 0, 5697, 2.0 Wavelength region, lines selected, '
                  b'lines processed, Vmicro\n' + b'model and abundances\n' * 20)


@pytest.fixture
def run_request(approved_user, monkeypatch, tmp_path, settings):
    settings.VALD_WEBMASTER_EMAIL = 'webmaster@example.com'
    settings.VALD_FTP_DIR = tmp_path
    settings.VALD_WORKING_DIR = tmp_path / 'working'

    def run(ok=True, content=b'', no_lines=False, message='', notify=True, row=None,
            request_type='extractstellar'):
        gz = tmp_path / 'Tester.000001.gz'
        gz.write_bytes(gzip.compress(content))
        config = JobConfig(job_id=1, job_dir=tmp_path, client_name='Tester',
                           request_type=request_type, wl_start=5700.0, wl_end=5701.0)
        monkeypatch.setattr('vald.job_runner.create_job_config', lambda *a, **kw: config)

        def fake_run(self, cfg):
            cfg.no_lines = no_lines
            return (ok, str(gz) if ok else message)

        monkeypatch.setattr('vald.job_runner.JobRunner.run', fake_run)
        # process_request closes the connection it inherited, which here is the
        # test's own.
        monkeypatch.setattr('django.db.connections.close_all', lambda: None)
        row = row or Request.objects.create(
            user=approved_user, request_type=request_type,
            parameters={'stwvl': 5700.0, 'endwvl': 5701.0,
                        **({'email_notify': True} if notify else {})})
        process_request(row)
        row.refresh_from_db()
        return row

    return run


@pytest.mark.django_db
def test_an_empty_result_is_not_announced_as_results_ready(run_request, mailoutbox):
    req = run_request(content=STELLAR_HEADER, no_lines=True)

    assert req.status == 'complete'
    assert req.output_is_empty(), 'the web pages would still offer it as a download'
    [mail] = mailoutbox
    assert 'found no lines' in mail.subject
    assert 'results ready' not in mail.subject
    assert mail.attachments == []
    assert '/download/' not in mail.body
    assert str(req.uuid) in mail.body


@pytest.mark.django_db
def test_a_rerun_that_finds_lines_clears_the_empty_marker(run_request, mailoutbox):
    req = run_request(no_lines=True)
    req = run_request(content=b'DATA' * 100, row=req)

    assert not req.output_is_empty()
    assert 'results ready' in mailoutbox[-1].subject


@pytest.mark.django_db
def test_a_failure_is_mailed_with_its_reason(run_request, mailoutbox):
    req = run_request(ok=False, message='select5 failed: something specific')

    assert req.status == 'failed'
    mail, admin_mail = mailoutbox
    assert 'request failed' in mail.subject
    assert 'something specific' in mail.body
    assert mail.to == ['test@example.com']
    assert '/admin/' not in mail.body

    assert admin_mail.to == ['webmaster@example.com']
    assert 'something specific' in admin_mail.body
    assert 'test@example.com' in admin_mail.body
    assert f'/admin/vald/request/{req.pk}/change/' in admin_mail.body


@pytest.mark.django_db
def test_an_exception_is_mailed_as_a_failure_too(run_request, monkeypatch, mailoutbox):
    def explode(req, **kw):
        raise ValueError('uploaded model is gone')

    monkeypatch.setattr('vald.backend.submit_request_direct', explode)
    req = run_request()

    assert req.status == 'failed'
    assert len(mailoutbox) == 2
    assert all('uploaded model is gone' in mail.body for mail in mailoutbox)


@pytest.mark.django_db
def test_an_unticked_empty_result_mails_nobody(run_request, mailoutbox):
    run_request(notify=False, no_lines=True)
    assert mailoutbox == []


@pytest.mark.django_db
def test_an_unticked_failure_mails_only_the_admin(run_request, mailoutbox):
    run_request(notify=False, ok=False, message='boom')
    [mail] = mailoutbox
    assert mail.to == ['webmaster@example.com']
