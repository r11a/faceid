"""Offline backup checks using only disposable 7.6.19 fixtures."""
from pathlib import Path
from unittest.mock import patch
import sqlite3
from contextlib import closing

from app import restore
from app.main import restore_audit
from app.backup_util import build_backup_gz
from test_7619 import Site, archive


def test_unlink_error_at_final_commit_does_not_expose_a_failed_restore(tmp_path):
    live = Site(tmp_path/'live', 'Local', event='local')
    old = Site(tmp_path/'old', 'From Backup', event='old')
    original = Path.unlink
    failed = []
    def once(p, *a, **kw):
        if p == live.root/restore.JOURNAL and not failed:
            failed.append(True)
            raise OSError('simulated failure to remove the restore marker')
        return original(p, *a, **kw)
    with patch.object(Path, 'unlink', once):
        try:
            live.restore(build_backup_gz(old.root))
        except OSError:
            print('Reported failure with current gallery',live.names(),'and events',live.events())
            assert live.names()==['Local']
            assert not (live.root/restore.JOURNAL).exists()
        else:
            assert live.names()==['From Backup']
            assert not (live.root/restore.JOURNAL).exists()


def test_two_replacements_before_restart_do_not_mix_sites(tmp_path):
    live = Site(tmp_path/'live', 'Local', event='local')
    first = Site(tmp_path/'one', 'One', event='one')
    second = Site(tmp_path/'two', 'Two')
    live.restore(build_backup_gz(first.root))
    try:
        live.restore(build_backup_gz(second.root))
    except (restore.Busy,ValueError):
        return
    restore.recover(live.root)
    restore_audit(live.root)
    print('After two restores and startup',live.names(),live.events())
    assert live.names()==['Two']
    assert 'one' not in live.events()


def test_integrity_check_alone_does_not_identify_a_faceid_database(tmp_path):
    live = Site(tmp_path/'live', 'Local', event='local')
    with closing(sqlite3.connect(tmp_path/'other.db')) as db:
        db.execute('CREATE TABLE unrelated (id INTEGER)')
        db.commit()
    data = archive({'persons':None,'system/audit.db':(tmp_path/'other.db').read_bytes()})
    try:
        live.restore(data)
    except ValueError:
        pass
    print('After unrelated SQLite history',live.names(),(live.root/'audit.restore-pending').is_file())
    assert not (live.root/'audit.restore-pending').exists()
    assert live.names()==['Local']
