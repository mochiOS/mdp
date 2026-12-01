import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from mdp import workspace
from mdp.cli import Error


class LockedWorkspaceInputs(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / 'consumer'
        self.project.mkdir()
        self.git('init', '-q')
        command = ['python3', '-c', "import os; from pathlib import Path; base = Path(os.environ['MDP_INPUT_TEST_SDK']); "
                   "assert base == Path(os.environ['MDP_TEST_ROOT']); Path('../result').write_bytes((base/'version').read_bytes())"]
        (self.project / 'mdp.toml').write_text('format=1\n[build]\ncommand=' + json.dumps(command))
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'producer')
        self.config = self.root / 'mdp.workspace.toml'

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.project), *args], check=True)

    def declare(self, name='sdk/version', manifest_sha=None, version='one'):
        archive = self.root / 'sdk.tar.gz'
        data = b'build-ready'
        with tarfile.open(archive, 'w:gz') as tar:
            item = tarfile.TarInfo(name)
            item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest_sha = manifest_sha or hashlib.sha256(data).hexdigest()
        self.config.write_text(f'''format = 1
[[projects]]
name = "consumer"
path = "consumer"
[[dependencies]]
name = "test-sdk"
kind = "sdk"
version = "{version}"
path = "sdk.tar.gz"
sha256 = "{sha}"
[dependencies.prepare]
archive = "tar"
max_bytes = 1024
root = "sdk"
environment = "MDP_TEST_ROOT"
verify = {{version = "{manifest_sha}"}}
''')

    def test_build_from_empty_cache_and_reject_changed_lock_or_prepared_data(self):
        self.declare()
        with self.assertRaisesRegex(Error, 'workspace dependencies changed'):
            workspace.lock(self.config, keep_dependencies=True)
        workspace.lock(self.config)
        workspace.build(self.config, dry_run=True)
        self.assertFalse((self.root / '.mdp' / 'prepared').exists())
        workspace.build(self.config)
        self.assertEqual((self.root / 'result').read_bytes(), b'build-ready')
        (self.root / 'sdk.tar.gz').unlink()
        workspace.build(self.config)
        prepared = next((self.root / '.mdp/prepared').glob('*/tree/sdk/version'))
        prepared.write_text('tampered')
        with self.assertRaisesRegex(Error, 'cache changed'):
            workspace.build(self.config)

    def test_manifest_and_path_are_checked_before_running_a_producer(self):
        self.declare(manifest_sha='a' * 64)
        workspace.lock(self.config)
        with self.assertRaisesRegex(Error, 'prepared dependency file does not match'):
            workspace.build(self.config)
        self.declare(name='../escape')
        with self.assertRaisesRegex(Error, 'workspace dependencies changed'):
            workspace.lock(self.config, keep_dependencies=True)
        workspace.lock(self.config)
        with self.assertRaisesRegex(Error, 'unsafe relative path'):
            workspace.build(self.config)
        self.assertFalse((self.root / 'result').exists())
