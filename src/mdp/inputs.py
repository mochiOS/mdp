"""Make locked workspace archives available to trusted producer commands."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

from .cli import SHA, atomic_json, cache_dependencies, dependencies, digest, encoded, read_json, relative, require


def environment_key(name):
    return re.sub(r'[^A-Za-z0-9]', '_', name).upper()


def locked_inputs(data):
    entries = dependencies(data)
    keys, bindings = set(), set()
    for entry in entries:
        name = entry['name']
        key = environment_key(name)
        require(key not in keys, f'{name}: dependency environment name collision')
        keys.add(key)
        fields = entry.get('prepare')
        if fields is None:
            continue
        require(isinstance(fields, dict) and not fields.keys() - {'archive', 'max_bytes', 'root', 'required', 'verify', 'environment'},
                f'{name}: invalid dependency preparation')
        require(fields.get('archive') in ('tar', 'tar-zstd') and type(fields.get('max_bytes')) is int
                and 0 < fields['max_bytes'] <= 16 * 1024**3, f'{name}: archive and bounded max_bytes are required')
        if 'root' in fields:
            relative(fields['root'])
        if 'environment' in fields:
            binding = fields['environment']
            require(isinstance(binding, str) and re.fullmatch(r'MDP_[A-Z][A-Z0-9_]*', binding)
                    and not binding.startswith(('MDP_DEP_', 'MDP_INPUT_', 'MDP_WORKSPACE'))
                    and binding not in {'MDP_CONTEXT', 'MDP_JOBS', 'MDP_PROJECT', 'MDP_REQUIRES', 'MDP_LOCK_FILE', 'MDP_SDK_DESCRIPTOR'}
                    and binding not in bindings, f'{name}: invalid or duplicate dependency environment binding')
            bindings.add(binding)
        required = fields.get('required', [])
        require(isinstance(required, list), f'{name}: required must be an array of paths')
        for path in required:
            relative(path)
        checks = fields.get('verify', {})
        require(isinstance(checks, dict), f'{name}: verify must map paths to SHA-256 values')
        for path, sha in checks.items():
            relative(path)
            require(isinstance(sha, str) and SHA.fullmatch(sha), f'{name}: invalid SHA-256 for {path}')
    return entries


@contextmanager
def open_archive(path, kind):
    if kind == 'tar':
        with tarfile.open(path, 'r:*') as archive:
            yield archive
        return
    with subprocess.Popen(['zstd', '-dc', '--', str(path)], stdout=subprocess.PIPE) as decoder:
        try:
            with tarfile.open(fileobj=decoder.stdout, mode='r|') as archive:
                yield archive
            while decoder.stdout.read(1024 * 1024):
                pass
            require(decoder.wait() == 0, 'zstd could not decode the locked archive')
        finally:
            if decoder.poll() is None:
                decoder.kill()


def extract_archive(path, destination, fields):
    """Reject unsafe paths, special files, duplicates and oversized archives."""
    total, members = 0, set()
    with open_archive(path, fields['archive']) as archive:
        for item in archive:
            name = item.name.removeprefix('./').rstrip('/')
            if item.name in ('.', './') and item.isdir():
                continue
            relative(name)
            require(name not in members and len(members) < 100_000, f'duplicate or excessive archive entry: {name}')
            members.add(name)
            require(item.isfile() or item.isdir() or item.issym(), f'unsupported archive entry: {name}')
            require(not item.sparse and item.size >= 0, f'invalid archive entry: {name}')
            total += item.size
            require(total <= fields['max_bytes'], 'extracted dependency exceeds max_bytes')
            target = destination / name
            require(not target.is_symlink() and target.resolve() == target, f'archive entry traverses a symbolic link: {name}')
            archive.extract(item, destination, filter='data')


def inventory(root):
    entries = {}
    for path in sorted(root.rglob('*')):
        name = path.relative_to(root).as_posix()
        require(path.resolve().is_relative_to(root), f'prepared dependency link escapes its tree: {name}')
        if path.is_symlink():
            entries[name] = {'link': os.readlink(path)}
        elif path.is_file():
            entries[name] = {'sha256': digest(path), 'mode': path.stat().st_mode & 0o777}
        else:
            require(path.is_dir(), f'unsupported prepared dependency entry: {name}')
            entries[name] = {'directory': True}
    return hashlib.sha256(encoded(entries)).hexdigest()


def check_tree(tree, fields):
    base = tree / fields['root'] if 'root' in fields else tree
    require(base.is_dir() and base.resolve() == base, 'prepared dependency root is missing or linked')
    for name in fields.get('required', []):
        require((base / name).exists(), f'prepared dependency entry is missing: {name}')
    for name, expected in fields.get('verify', {}).items():
        path = base / name
        require(path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(base)
                and digest(path) == expected, f'prepared dependency file does not match: {name}')
    return base


def materialize(cache, archive, fields):
    key = hashlib.sha256(encoded({'sha256': archive.name, 'prepare': fields, 'format': 1})).hexdigest()
    output = cache / key
    require(output.resolve() == output, 'prepared dependency cache escapes workspace')
    if output.is_dir():
        tree = output / 'tree'
        require(tree.is_dir() and tree.resolve() == tree and (output / 'receipt.json').is_file(),
                'prepared dependency cache is incomplete')
        require(read_json(output / 'receipt.json') == {'inventory_sha256': inventory(tree)},
                f'prepared dependency cache changed: {output}')
        return check_tree(tree, fields)
    with tempfile.TemporaryDirectory(dir=cache) as scratch:
        staged = Path(scratch) / 'dependency'
        tree = staged / 'tree'
        tree.mkdir(parents=True)
        extract_archive(archive, tree, fields)
        contents = inventory(tree)
        base = check_tree(tree, fields).relative_to(tree)
        atomic_json(staged / 'receipt.json', {'inventory_sha256': contents})
        staged.rename(output)
    return output / 'tree' / base


def prepare_inputs(root, entries):
    if not entries:
        return {}
    archives = cache_dependencies(root, entries)
    prepared = root / '.mdp' / 'prepared'
    require(prepared.resolve() == prepared, 'prepared dependency cache escapes workspace')
    prepared.mkdir(exist_ok=True)
    environment = {}
    for entry in entries:
        key = environment_key(entry['name'])
        archive = archives / entry['sha256']
        environment['MDP_DEP_' + key] = str(archive)
        if 'prepare' in entry:
            fields = entry['prepare']
            path = str(materialize(prepared, archive, fields))
            environment['MDP_INPUT_' + key] = path
            if 'environment' in fields:
                environment[fields['environment']] = path
    return environment
