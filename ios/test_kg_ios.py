"""Tests for the WhatsApp database reader with a fake ChatStorage.sqlite. Run: python3 -m unittest ios/test_kg_ios.py"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import kg_ios  # noqa: E402

E = kg_ios.APPLE_EPOCH


def fake_db(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT, ZSESSIONTYPE INTEGER);
    CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZMEMBERJID TEXT, ZCONTACTNAME TEXT);
    CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, ZJID TEXT, ZPUSHNAME TEXT);
    CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZISFROMME INTEGER, ZTEXT TEXT, ZMESSAGEDATE REAL,
                             ZCHATSESSION INTEGER, ZGROUPMEMBER INTEGER);
    INSERT INTO ZWACHATSESSION VALUES (1,'972500000001@s.whatsapp.net','Dana',0),
                                      (2,'120363000@g.us','Class 7B',1),
                                      (3,'status@broadcast',NULL,0);
    INSERT INTO ZWAGROUPMEMBER VALUES (1,'972500000002@s.whatsapp.net',NULL);
    INSERT INTO ZWAPROFILEPUSHNAME VALUES (1,'972500000002@s.whatsapp.net','Tom');
    """)
    now = 1_800_000_000 - E
    c.executemany("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?)", [
        (1, 0, 'old message', now - 5 * 86400, 1, None),
        (2, 1, 'hi Dana', now - 60, 1, None),
        (3, 0, 'everyone hates you', now - 30, 2, 1),
        (4, 0, None, now - 20, 1, None),          # media, no text
        (5, 0, 'status text', now - 10, 3, None),  # status: skipped
    ])
    c.commit(); c.close()


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.db = os.path.join(self.d, 'ChatStorage.sqlite'); fake_db(self.db)

    def test_reads_text_and_names(self):
        msgs, chats, max_pk = kg_ios.read_messages(self.db, 0)
        self.assertEqual([m['pk'] for m in msgs], [1, 2, 3])
        self.assertEqual(max_pk, 5)
        g = msgs[2]
        self.assertTrue(g['isGroup']); self.assertEqual(g['chatName'], 'Class 7B'); self.assertEqual(g['sender'], 'Tom')
        self.assertTrue(msgs[1]['fromMe']); self.assertIsNone(msgs[1]['sender'])
        self.assertEqual(msgs[0]['sender'], 'Dana')
        self.assertIn('120363000@g.us', chats)

    def test_since_pk_and_ts(self):
        self.assertEqual([m['pk'] for m in kg_ios.read_messages(self.db, 2)[0]], [3])
        recent = kg_ios.read_messages(self.db, 0, since_ts=1_800_000_000 - 3600)[0]
        self.assertEqual([m['pk'] for m in recent], [2, 3])

    def test_cli_read_prints_json(self):
        r = subprocess.run([sys.executable, str(Path(__file__).parent / 'kg_ios.py'), 'read', '--db', self.db],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(r.stdout.strip().splitlines()[-1])['messages']), 3)

    def test_unencrypted_backup_extract(self):
        import hashlib, plistlib, shutil
        bk = Path(self.d) / 'bk'; bk.mkdir()
        (bk / 'Manifest.plist').write_bytes(plistlib.dumps({'IsEncrypted': False}))
        fid = hashlib.sha1(f'{kg_ios.WA_GROUP_DOMAIN}-ChatStorage.sqlite'.encode()).hexdigest()
        (bk / fid[:2]).mkdir(); shutil.copy(self.db, bk / fid[:2] / fid)
        m = sqlite3.connect(bk / 'Manifest.db')
        m.execute('CREATE TABLE Files (fileID TEXT, domain TEXT, relativePath TEXT)')
        m.execute('INSERT INTO Files VALUES (?,?,?)', (fid, kg_ios.WA_GROUP_DOMAIN, 'ChatStorage.sqlite')); m.commit(); m.close()
        out = Path(self.d) / 'out'; out.mkdir()
        db = kg_ios.extract_whatsapp(bk, out)
        self.assertEqual(len(kg_ios.read_messages(db, 0)[0]), 3)


if __name__ == '__main__':
    unittest.main()
