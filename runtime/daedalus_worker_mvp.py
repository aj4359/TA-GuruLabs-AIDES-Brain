"""DAEDALUS offline repair worker MVP. Trusted local fixture workspaces only."""
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def connect(path):
    db = sqlite3.connect(path)
    db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT)')
    return db


def submit(db, spec):
    raw = json.dumps(spec, sort_keys=True)
    job = hashlib.sha256(raw.encode()).hexdigest()[:24]
    with db:
        db.execute('INSERT OR IGNORE INTO jobs VALUES (?, ?, ?, NULL)', (job, raw, 'queued'))
    return job


def run(db, job, workspace):
    """One explicit execution attempt; interrupted jobs require operator recovery."""
    root = Path(workspace).resolve()
    with db:
        claimed = db.execute("UPDATE jobs SET state='running' WHERE id=? AND state='queued'", (job,)).rowcount
    raw, state, prior = db.execute('SELECT spec,state,receipt FROM jobs WHERE id=?', (job,)).fetchone()
    if not claimed:
        return json.loads(prior) if prior else {'job_id':job, 'state':state, 'detail':'Not queued; do not retry blindly'}
    spec = json.loads(raw)
    receipt = {'job_id':job,'state':'blocked','attempts':[], 'provider':'local_exact_patch'}
    original = None
    changed = False
    try:
        target = (root / spec['file']).resolve()
        if not target.is_relative_to(root) or target.suffix != '.py' or not target.is_file():
            raise ValueError('Target must be an existing Python file within workspace')
        original = target.read_bytes()
        old, new = spec['old'].encode(), spec['new'].encode()
        if not old or original.count(old) != 1:
            raise ValueError('Exact patch must match once')
        receipt['before_sha256'] = hashlib.sha256(original).hexdigest()
        target.write_bytes(original.replace(old,new,1))
        changed = True
        # Tests are trusted workspace code, not a security sandbox. No shell.
        result = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-v'], cwd=root, capture_output=True, text=True, timeout=20, env={'PYTHONIOENCODING':'utf-8'})
        log = (result.stdout + result.stderr)[-6000:]
        receipt['attempts'].append({'exit_code':result.returncode,'log':log})
        if result.returncode or 'Ran 0 tests' in log or 'Ran ' not in log:
            raise ValueError('Verification failed or no tests executed')
        receipt['after_sha256'] = hashlib.sha256(target.read_bytes()).hexdigest()
        receipt['state'] = 'verified'
    except Exception as exc:
        receipt['error'] = f'{type(exc).__name__}: {exc}'
        if changed:
            try:
                target.write_bytes(original)
                receipt['rolled_back'] = True
            except OSError as rollback:
                receipt['rollback_error'] = str(rollback)
    with db:
        db.execute('UPDATE jobs SET state=?,receipt=? WHERE id=?', (receipt['state'],json.dumps(receipt),job))
    return receipt


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dbfile = self.root/'jobs.db'
        self.db = connect(self.dbfile)
        self.addCleanup(self.db.close)
        (self.root/'maths.py').write_text('def add(a,b):\n    return a-b\n')
        (self.root/'test_maths.py').write_text('import unittest\nfrom maths import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(3,2),5)\n')
        self.spec = {'file':'maths.py','old':'return a-b','new':'return a+b'}
    def test_repair_and_restart(self):
        job = submit(self.db,self.spec)
        self.assertEqual(job,submit(self.db,self.spec))
        with connect(self.dbfile) as reopened:
            receipt = run(reopened,job,self.root)
            self.assertEqual(receipt['state'],'verified',receipt)
            self.assertEqual(run(reopened,job,self.root),receipt)
        self.assertIn('return a+b',(self.root/'maths.py').read_text())
        print('VERIFIED RECEIPT',json.dumps(receipt))
    def test_failed_repair_rolls_back(self):
        job = submit(self.db,{**self.spec,'new':'return a*b'})
        receipt = run(self.db,job,self.root)
        self.assertEqual(receipt['state'],'blocked')
        self.assertTrue(receipt['rolled_back'])
        self.assertIn('return a-b',(self.root/'maths.py').read_text())
    def test_path_escape(self):
        job = submit(self.db,{**self.spec,'file':'../outside.py'})
        self.assertEqual(run(self.db,job,self.root)['state'],'blocked')
    def test_zero_tests_fails(self):
        (self.root/'test_maths.py').unlink()
        job = submit(self.db,self.spec)
        self.assertEqual(run(self.db,job,self.root)['state'],'blocked')
    def test_interrupted_job_not_replayed(self):
        job = submit(self.db,self.spec)
        with self.db:
            self.db.execute("UPDATE jobs SET state='running' WHERE id=?",(job,))
        self.assertEqual(run(self.db,job,self.root)['state'],'running')
        self.assertIn('return a-b',(self.root/'maths.py').read_text())


if __name__ == '__main__':
    unittest.main(verbosity=2)
