"""Job-local state for one PR controller, never a cross-PR capacity ledger.

The controller's select, wait and cleanup steps run sequentially on the same
GitHub Actions job. A stopped job cannot leave a global reservation behind.
"""
import hashlib
import os
from pathlib import Path
import tempfile

from race_cas_state import Conflict


class LocalState:
    def __init__(self, path):
        self.path = Path(path)

    def read(self):
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return None, None
        return data, hashlib.sha256(data).hexdigest()

    def write(self, data, expected_etag):
        current, etag = self.read()
        if etag != expected_etag:
            raise Conflict('local controller state changed')
        if not isinstance(data, bytes) or len(data) > 1024 * 1024:
            raise ValueError('invalid local state size')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix='.race-state-', dir=self.path.parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(data)
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
