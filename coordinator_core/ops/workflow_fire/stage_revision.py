"""Protected compare-and-publish for the manifest of a running workflow."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.locked_write import held_lock
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT


_DIGEST = re.compile(r'[0-9a-f]{64}')
_SCOPE = ('has_request', 'issued_sizing', 'declared_paths', 'declared_prefixes', 'manifest_declared_paths')
_RECORD_LIMIT = 16 * 1024 * 1024


class StageRevisionRefused(RuntimeError):
    """The supplied transition or selected version cannot be used."""


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


@dataclass(frozen=True)
class StageVersion:
    """A detached snapshot of one engine-issued version and its manifest handle."""

    version: str
    predecessor_version: str | None
    contract: dict
    manifest: dict


class StageRevisionStore:
    """Open one run under its trusted fire artifact directory and verified grant digest.

    Only the host calls this API, after authenticating the active grant and stage
    actor. The artifact directory must come from the host fire record.
    """

    def __init__(self, artifact_dir: Path, *, fire_id: str, run_id: str, grant_id: str):
        if (not isinstance(fire_id, str) or not re.fullmatch(r'[0-9a-f]{32}', fire_id)
                or not isinstance(grant_id, str) or not _DIGEST.fullmatch(grant_id)):
            raise StageRevisionRefused('invalid fire or grant binding')
        if not isinstance(run_id, str) or not safe_id(run_id):
            raise StageRevisionRefused('invalid run binding')
        self._binding = {'fire_id': fire_id, 'run_id': run_id, 'grant_id': grant_id}
        key = hashlib.sha256(run_id.encode('utf-8')).hexdigest()
        self._path = Path(artifact_dir).resolve() / 'stage-revisions' / key / 'head.json'

    def _lock(self):
        return held_lock(self._path, lock_dir=self._path.parent / 'locks', timeout=0.1)

    def _issue(self, contract, manifest, predecessor):
        try:
            path, digest, length = (manifest[key] for key in ('path', 'sha256', 'bytes'))
            run = self._binding['run_id']
            if (set(manifest) != {'path', 'sha256', 'bytes'}
                    or path not in (f'{RECORD_DIR_ROOT}/{run}/manifest.json', f'{RUN_DIR_ROOT}/{run}/manifest.json')
                    or not _DIGEST.fullmatch(digest) or type(length) is not int or length <= 0
                    or contract['files'][path] != digest):
                raise StageRevisionRefused('invalid manifest handle for this run and contract')
            script = contract['script_path']
            if script == path or not _DIGEST.fullmatch(contract['files'][script]):
                raise StageRevisionRefused('invalid staged script binding')
            for field in _SCOPE:
                if field not in contract:
                    raise StageRevisionRefused('incomplete staged scope')
            if predecessor is not None and not _DIGEST.fullmatch(predecessor):
                raise StageRevisionRefused('invalid predecessor version')
            payload = [self._binding, predecessor, contract, manifest]
            version = hashlib.sha256(_encode(payload)).hexdigest()
            return StageVersion(version, predecessor, contract, manifest)
        except (KeyError, TypeError, ValueError) as exc:
            raise StageRevisionRefused('invalid manifest or staged contract') from exc

    def _read(self):
        with self._path.open('rb') as stream:
            raw = stream.read(_RECORD_LIMIT + 1)
        if len(raw) > _RECORD_LIMIT:
            raise StageRevisionRefused('protected stage revision exceeds its byte bound')
        try:
            state = json.loads(raw)
            if state['binding'] != self._binding:
                raise StageRevisionRefused('protected stage revision binding differs')
            initial, head = (StageVersion(**state[key]) for key in ('initial', 'head'))
            if (initial.predecessor_version is not None
                    or (head.predecessor_version is None and head != initial)
                    or any(v != self._issue(v.contract, v.manifest, v.predecessor_version) for v in (initial, head))):
                raise StageRevisionRefused('invalid protected stage version')
            self._check_successor(initial, head)
            return initial, head
        except (KeyError, TypeError, ValueError) as exc:
            raise StageRevisionRefused('invalid protected stage revision') from exc

    def _required(self):
        try:
            return self._read()
        except FileNotFoundError as exc:
            raise StageRevisionRefused('initial staged contract is missing') from exc

    def _write(self, initial, head):
        data = _encode({'binding': self._binding, 'initial': vars(initial), 'head': vars(head)})
        if len(data) > _RECORD_LIMIT:
            raise StageRevisionRefused('protected stage revision exceeds its byte bound')
        atomic_write_bytes(self._path, data)

    @staticmethod
    def _check_successor(initial, candidate):
        original, staged = initial.contract, candidate.contract
        if any(staged[key] != original[key] for key in _SCOPE):
            raise StageRevisionRefused('successor differs from original staged scope')
        script = original['script_path']
        if staged['script_path'] != script or staged['files'][script] != original['files'][script]:
            raise StageRevisionRefused('successor differs from original staged script')
        sizing = original['issued_sizing']
        if (staged['files'].keys() != original['files'].keys() or
                (sizing is not None and staged['files'].get(sizing) != original['files'].get(sizing))):
            raise StageRevisionRefused('successor differs from original staged file binding')
        if candidate.manifest['path'] != initial.manifest['path']:
            raise StageRevisionRefused('successor differs from original manifest path')

    def initialize(self, contract: dict, manifest: dict) -> StageVersion:
        """Persist the gate-issued contract once and return its initial version."""
        proposed = self._issue(contract, manifest, None)
        with self._lock():
            try:
                initial, _ = self._read()
            except FileNotFoundError:
                self._write(proposed, proposed)
                return proposed
            if initial != proposed:
                raise StageRevisionRefused('initial staged contract already differs')
            return initial

    def publish(self, predecessor_version: str, contract: dict, manifest: dict) -> StageVersion:
        """Compare the expected head and publish exactly one host-validated successor."""
        with self._lock():
            initial, head = self._required()
            proposed = self._issue(contract, manifest, predecessor_version)
            if predecessor_version != head.version:
                if proposed == head:
                    return head
                raise StageRevisionRefused('stale staged predecessor version')
            self._check_successor(initial, proposed)
            if manifest['sha256'] == head.manifest['sha256'] and manifest['bytes'] != head.manifest['bytes']:
                raise StageRevisionRefused('manifest length differs for the same digest')
            if contract == head.contract and manifest == head.manifest:
                return head
            self._write(initial, proposed)
            return proposed

    @contextmanager
    def pin(self, expected_version: str | None = None):
        """Hold the selected head stable through a terminal verification or write."""
        with self._lock():
            _, head = self._required()
            if expected_version is not None and head.version != expected_version:
                raise StageRevisionRefused('protected stage head changed')
            yield head

    def resolve(self) -> StageVersion:
        """Read the current head without consulting the workspace."""
        with self.pin() as head:
            return head
