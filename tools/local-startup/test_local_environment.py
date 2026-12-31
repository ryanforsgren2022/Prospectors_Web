"""The compatibility launcher and installed service must find the same backend data."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


class LocalEnvironmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        installation = (Path(os.environ.get('AEM_LOCAL_ROOT', Path.home() / 'AEM/local')) / 'env.sh').resolve().parent
        if not (installation / 'env.sh').is_file():
            raise unittest.SkipTest('Requires the existing local AEM installation')
        for name in ('env.sh', 'UNLOCK_AEM.sh'):
            if (installation / name).read_bytes().rstrip() != (Path(__file__).parent / name).read_bytes().rstrip():
                raise AssertionError(f'The installed {name} differs from the reviewed source copy')

    def test_locked_archive_reaches_the_supported_read_only_unlock_command(self):
        installation = (Path(os.environ.get('AEM_LOCAL_ROOT', Path.home() / 'AEM/local')) / 'env.sh').resolve().parent
        processing = Path(os.environ.get('AEM_PROCESS_ROOT',
            '/media/ryan/659a5ffc-7124-4da1-b7ab-873c8e97c14c/AEM/local/state')) / 'acquisition'
        if not processing.is_dir() or not os.access(processing, os.W_OK):
            self.skipTest('The AEM processing SSD is unavailable')
        with tempfile.TemporaryDirectory(prefix='aem-unlock-test-', dir=processing) as folder:
            fixture = Path(folder)
            (fixture / 'UNLOCK_AEM.sh').write_text((installation / 'UNLOCK_AEM.sh').read_text())
            (fixture / 'image').touch()
            (fixture / 'env.sh').write_text('''
set -euo pipefail
AEM_BACKUP_IMAGE="$PWD/image"
AEM_BACKUP_MOUNT="$PWD/mounted"
AEM_SECONDARY_UUID=test
losetup() { printf '/dev/loop99: []: (%s)\\n' "$AEM_BACKUP_IMAGE"; }
lsblk() {
  case "$*" in
    '-dn -o RO /dev/loop99'|'-dn -o RO /dev/mapper/aem-test') echo 1 ;;
    '-nrpo NAME,TYPE /dev/loop99')
      echo '/dev/loop99 loop'
      if [[ -f unlocked ]]; then echo '/dev/mapper/aem-test crypt'; fi ;;
    *) return 2 ;;
  esac
}
udisksctl() {
  [[ "$*" == 'unlock -b /dev/loop99 --read-only' ]] || return 2
  touch unlocked
}
findmnt() {
  case "$*" in
    '-n -o TARGET /dev/mapper/aem-test') echo "$AEM_BACKUP_MOUNT" ;;
    "-n -o OPTIONS $AEM_BACKUP_MOUNT") echo 'ro,nosuid,nodev' ;;
    *) return 2 ;;
  esac
}
''')
            subprocess.run(['bash', str(fixture / 'UNLOCK_AEM.sh')], cwd=fixture,
                           check=True, capture_output=True, text=True)
            self.assertTrue((fixture / 'unlocked').exists())

    def test_compatibility_and_canonical_paths_load_the_same_backend_environment(self):
        installation = (Path(os.environ.get('AEM_LOCAL_ROOT', Path.home() / 'AEM/local')) / 'env.sh').resolve().parent
        root = installation.parents[2]
        expected = {
            'AEM_ROOT': str(root),
            'AEM_LOCAL_ROOT': str(installation),
            'AEM_DATA_ROOT': str(root / 'data/archive/data'),
            'AEM_REQUIRED_MOUNT': str(root / 'data/archive'),
            'AEM_STATE': str(installation / 'state'),
        }
        probe = (
            'import json, os; from aem_data_root import DATA_ROOT; '
            f'print(json.dumps({{key: os.environ[key] for key in {list(expected)!r}}})); '
            'assert str(DATA_ROOT) == os.environ["AEM_DATA_ROOT"]'
        )
        for environment in (root / 'local/env.sh', installation / 'env.sh'):
            with self.subTest(environment=str(environment)):
                result = subprocess.run(
                    ['bash', '-c', f'source {shlex.quote(str(environment))}; python3 -c {shlex.quote(probe)}'],
                    cwd=root.parent,
                    env={key: value for key, value in os.environ.items()
                         if not key.startswith('AEM_') and key != 'PYTHONPATH'},
                    check=True, capture_output=True, text=True,
                )
                self.assertEqual(json.loads(result.stdout), expected)


if __name__ == '__main__':
    unittest.main()
