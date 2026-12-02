"""Run a bounded scheduled import and publish only after successful verification."""
from datetime import datetime, timezone
from email.message import EmailMessage
import json
import os
from pathlib import Path
import signal
import smtplib
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory

from r2_inventory import list_keys, read_json
from sync_tiktok import HERE, RECENT_SCAN_SIZE, r2_config, upload


def send_failure_alert(error, *, test=False):
    token = os.environ.get('REELS_EMAIL_SENDING_TOKEN')
    sender = os.environ['REELS_ALERT_FROM'] if token else os.environ['SMTP_USER']
    message = EmailMessage()
    message['From'] = sender
    message['To'] = os.environ['REELS_ALERT_EMAIL']
    message['Subject'] = ('California Earrings reel sync test alert' if test
                          else 'California Earrings reel sync failed')
    message.set_content(
        f"Scheduled run: {os.getenv('REELS_SYNC_RUN_ID') or 'unknown'}\n"
        f'Error type: {type(error).__name__}\n'
        'See the ce-reels-sync container logs in Cloudflare for details.\n'
    )
    if test:
        message.set_content('This is a delivery check for California Earrings reel sync alerts.')
    host = 'smtp.mx.cloudflare.net' if token else os.environ['SMTP_HOST']
    port = 465 if token else int(os.environ['SMTP_PORT'])
    tls = ssl.create_default_context()
    if port == 465:
        connection = smtplib.SMTP_SSL(host, port, timeout=10, context=tls)
    else:
        connection = smtplib.SMTP(host, port, timeout=10)
    with connection as client:
        if port != 465:
            client.starttls(context=tls)
        if token:
            client.login('api_token', token)
        else:
            client.login(os.environ['SMTP_USER'], os.environ['SMTP_PASS'])
        client.send_message(message)


def run_step(script, timeout, *args):
    command = [sys.executable, str(HERE / script), *args]
    with subprocess.Popen(command, start_new_session=True) as process:
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        if returncode:
            raise subprocess.CalledProcessError(returncode, command)


def import_complete(report, *, check_only=False):
    accepted = {
        'already_present', 'imported', 'outside_365_days',
        'outside_365_days_profile_date', 'previously_verified_outside_365_days', 'no_video_format',
    }
    ids = report.get('enumerated_ids', [])
    results = report.get('results', [])
    return (
        report.get('status') == 'complete'
        and report.get('coverage_verified') is True
        and (report.get('full_profile_scan') is True or len(report.get('checkpoint_overlap', [])) == 3)
        and report.get('dry_run') is check_only
        and bool(ids)
        and sorted(ids) == sorted(row['id'] for row in results if row['status'] in accepted)
        and len(ids) == len(results)
    )


def recent_scan_args(config, checkpoint_path):
    for key in sorted(list_keys(config, 'website_reels/audits/'), reverse=True):
        report = read_json(config, key)
        anchors = report.get('checkpoint_ids', [])
        if report.get('publication') == 'published' and import_complete(report) and len(anchors) >= 3:
            checkpoint_path.write_text(json.dumps(anchors))
            return ['--recent-from', str(checkpoint_path)]
    return ['--backfill']


def main():
    started = datetime.now(timezone.utc)
    stamp = started.strftime('%Y%m%dT%H%M%S%fZ')
    config = r2_config()
    check_only = os.getenv('REELS_SYNC_CHECK_ONLY') == '1'
    with TemporaryDirectory() as directory:
        report_path = Path(directory) / 'import.json'
        report = {'status': 'failed'}
        stage = 'import'
        try:
            import_args = recent_scan_args(config, Path(directory) / 'checkpoint.json')
            import_args += ['--downloads', '80', '--report', str(report_path)]
            if check_only:
                import_args.append('--dry-run')
            run_step('sync_tiktok.py', 600 if check_only else 60 * 60, *import_args)
            report = json.loads(report_path.read_text())
            if check_only:
                run_step('publish_manifest.py', 210, '--check-only')
                if not import_complete(report, check_only=True):
                    raise RuntimeError('Read-only check found posts requiring acquisition or verification')
                print('Read-only reel sync check passed. No R2 writes.', flush=True)
                return
            if not import_complete(report):
                raise RuntimeError('Import incomplete; the live manifest was preserved')
            stage = 'publish'
            run_step('publish_manifest.py', 210)
            report['publication'] = 'published'
            report['checkpoint_ids'] = sorted(report['enumerated_ids'], reverse=True)[:RECENT_SCAN_SIZE]
            stage = 'cleanup'
            run_step('prune_expired_reels.py', 360, '--apply')
            report['cleanup'] = 'complete'
        except Exception as exc:
            if stage == 'import' and report_path.exists():
                report = json.loads(report_path.read_text())
            if stage == 'cleanup':
                report['cleanup'] = 'failed'
            else:
                report['publication'] = f'{stage}_failed'
            report['failure_type'] = type(exc).__name__
            raise
        finally:
            report['scheduled_at'] = os.getenv('REELS_SYNC_RUN_ID')
            report['started_at'] = started.isoformat()
            report_path.write_text(json.dumps(report, indent=2) + '\n')
            if not check_only:
                audit_key = f'website_reels/audits/{stamp}.json'
                upload(config, audit_key, report_path, 'application/json')
                print(f"Reel sync publication: {report['publication']}; audit: {audit_key}", flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        if os.getenv('REELS_SYNC_CHECK_ONLY') == '1':
            raise
        try:
            send_failure_alert(error)
        except Exception as alert_error:
            print(f'Reel sync failure alert could not be sent: {type(alert_error).__name__}',
                  file=sys.stderr, flush=True)
        raise
