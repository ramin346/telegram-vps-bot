from unittest import TestCase
from cryptography.fernet import Fernet
import database_backup as db


class RestoreMigration(TestCase):
    def setUp(self):
        self.old = Fernet(Fernet.generate_key())
        self.new = Fernet(Fernet.generate_key())
        self.rows = {table: [] for table in db.TABLES}
        self.rows.pop("linode_passwords")
        self.rows["ai_settings"] = [(123, 0, "{}")]
        self.rows["ai_keys"] = [(123, "Vibi", "demo", self.old.encrypt(b"example"))]
        self.rows["server_folders"] = [(1, 123, "Linode")]
        self.rows["cloud_saved_pending"] = [
            (1, 123, "linode", "12345", 0, 1, "us-east", "web", "root", None, 123, 999, "pending")]

    def test_move_to_new_host(self):
        data = db.export_file(self.rows, self.old, "demo-password")
        rows = db.restore_file(data, "demo-password", self.new)
        self.assertEqual(tuple(rows["ai_settings"][0]), self.rows["ai_settings"][0])
        self.assertEqual(rows["cloud_saved_pending"][0][4], 0)
        self.assertEqual(self.new.decrypt(rows["ai_keys"][0][-1]), b"example")
        with self.assertRaises(db.BackupError) as err:
            db.restore_file(data, "different-password", self.new)
        self.assertNotIsInstance(err.exception, db.BackupDataError)

    def test_reject_invalid_user_after_decryption(self):
        self.rows["ai_settings"] = [(0, 0, "{}")]
        data = db.export_file(self.rows, self.old, "demo-password")
        with self.assertRaises(db.BackupDataError) as err:
            db.restore_file(data, "demo-password", self.new)
        self.assertEqual(err.exception.section, "ai_settings")
