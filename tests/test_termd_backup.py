import os, sys, tempfile, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import termd  # noqa: E402



def _real_wait(sec):
    # other test modules stub time.sleep globally, so wait on an Event instead
    import threading
    threading.Event().wait(sec)


class BackupTriggerTests(unittest.TestCase):
    def test_changes_create_the_trigger_file_once_after_the_debounce(self):
        d = tempfile.mkdtemp(); trig = os.path.join(d, "backup_now")
        os.environ["BACKUP_TRIGGER_FILE"] = trig
        try:
            for _ in range(5):
                termd.request_backup(delay=0.3)       # five changes in a row ...
                _real_wait(0.05)
            self.assertFalse(os.path.exists(trig))     # ... nothing yet (debounce restarts each time)
            _real_wait(0.6)
            self.assertTrue(os.path.exists(trig))      # ... then ONE trigger
        finally:
            os.environ.pop("BACKUP_TRIGGER_FILE", None)

    def test_closing_a_shell_requests_a_backup(self):
        d = tempfile.mkdtemp(); trig = os.path.join(d, "backup_now")
        os.environ["BACKUP_TRIGGER_FILE"] = trig; os.environ["BACKUP_DEBOUNCE"] = "0.2"
        try:
            sid = termd.open_session(24, 80, "test"); termd.close(sid)
            _real_wait(0.6)
            self.assertTrue(os.path.exists(trig))
        finally:
            os.environ.pop("BACKUP_TRIGGER_FILE", None); os.environ.pop("BACKUP_DEBOUNCE", None)


if __name__ == "__main__":
    unittest.main()
