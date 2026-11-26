"""Run a bounded scheduled import and publish only after successful verification."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from sync_tiktok import HERE, r2_config, upload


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


def import_complete(report):
    accepted = {
        'already_present', 'imported', 'outside_365_days',
        'outside_365_days_profile_date', 'previously_verified_outside_365_days',
    }
    ids = report.get('enumerated_ids', [])
    results = report.get('results', [])
    return (
        report.get('status') == 'complete'
        and report.get('full_profile_scan') is True
        and report.get('dry_run') is False
        and bool(ids)
        and sorted(ids) == sorted(row['id'] for row in results if row['status'] in accepted)
        and len(ids) == len(results)
    )


def main():
    started = datetime.now(timezone.utc)
    stamp = started.strftime('%Y%m%dT%H%M%S%fZ')
    config = r2_config()
    with TemporaryDirectory() as directory:
        report_path = Path(directory) / 'import.json'
        report = {'status': 'failed'}
        stage = 'import'
        try:
            run_step('sync_tiktok.py', 600, '--backfill', '--downloads', '80',
                     '--report', str(report_path))
            report = json.loads(report_path.read_text())
            if not import_complete(report):
                raise RuntimeError('Import incomplete; the live manifest was preserved')
            stage = 'publish'
            run_step('publish_manifest.py', 210)
            report['publication'] = 'published'
        except Exception as exc:
            if stage == 'import' and report_path.exists():
                report = json.loads(report_path.read_text())
            report['publication'] = f'{stage}_failed'
            report['failure_type'] = type(exc).__name__
            raise
        finally:
            report['scheduled_at'] = os.getenv('REELS_SYNC_RUN_ID')
            report['started_at'] = started.isoformat()
            report_path.write_text(json.dumps(report, indent=2) + '\n')
            audit_key = f'website_reels/audits/{stamp}.json'
            upload(config, audit_key, report_path, 'application/json')
            print(f"Reel sync publication: {report['publication']}; audit: {audit_key}", flush=True)


if __name__ == '__main__':
    main()
