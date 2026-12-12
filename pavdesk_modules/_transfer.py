"""Conflict-checked transfer of a child's regular files."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def inventory(root):
    result = {}
    for p in root.rglob('*'):
        if p.is_symlink():
            raise ValueError(f'symbolic links cannot be transferred: {p}')
        if p.is_file():
            result[p.relative_to(root).as_posix()] = digest(p)
        elif not p.is_dir():
            raise ValueError(f'unsupported file type: {p}')
    return result


def baseline(child, work):
    (child / 'baseline.json').write_text(json.dumps(inventory(work)))


def collect(parent, child, paths):
    work = child / 'work'
    try:
        original = json.loads((child / 'baseline.json').read_text())
        current = inventory(work)
    except (OSError, ValueError) as exc:
        raise ValueError(f'cannot inspect transfer: {exc}') from exc
    selected = set()
    for value in paths:
        p = Path(value)
        if p.is_absolute() or '..' in p.parts:
            raise ValueError('path must stay inside the workspace')
        key = p.as_posix().rstrip('/')
        matches = {name for name in original.keys() | current.keys()
                   if key in ('', '.') or name == key or name.startswith(key + '/')}
        if not matches:
            raise ValueError(f'no child files found for {value}')
        selected.update(matches)
    changed = sorted(k for k in selected if original.get(k) != current.get(k))
    live = {}
    for key in changed:
        dest = parent / key
        for part in (dest, *dest.parents):
            if part == parent.parent:
                break
            if part.is_symlink():
                raise ValueError(f'symbolic link in destination: {part}')
        if dest.is_file():
            live[key] = digest(dest)
        elif dest.exists():
            raise ValueError(f'destination is not a regular file: {dest}')
    conflicts = [k for k in changed if live.get(k) != original.get(k)]
    if conflicts:
        raise ValueError('transfer conflicts: ' + ', '.join(conflicts))
    # Stage both versions before touching the parent. Keep the backup on rollback failure.
    stage = Path(tempfile.mkdtemp(prefix='.pavlusha-transfer-', dir=parent))
    applied = []
    try:
        for key in changed:
            for root, label, entries in ((parent, 'before', live), (work, 'after', current)):
                if key in entries:
                    target = stage / label / key
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root / key, target)
        for key in changed:
            dest = parent / key
            # Reject symlinked ancestors and pre-existing directories at destinations.
            for part in [dest, *dest.parents]:
                if part == parent.parent:
                    break
                if part.is_symlink():
                    raise ValueError(f'symbolic link in destination: {part}')
            if dest.is_dir():
                raise ValueError(f'destination is a directory: {dest}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            if key in current:
                os.replace(stage / 'after' / key, dest)
            else:
                dest.unlink()
            applied.append(key)
    except Exception as exc:
        try:
            for key in reversed(applied):
                dest = parent / key
                if key in live:
                    os.replace(stage / 'before' / key, dest)
                else:
                    dest.unlink(missing_ok=True)
        except Exception as rollback:
            raise ValueError(f'transfer failed: {exc}; rollback failed: {rollback}; backups: {stage}') from exc
        shutil.rmtree(stage)
        raise ValueError(f'transfer failed and was rolled back: {exc}') from exc
    shutil.rmtree(stage)
    return changed


def seed(parent, child, paths):
    work = child / 'work'
    work.mkdir()
    for value in paths:
        path = Path(value)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError("Inputs must be relative to /work")
        source = parent / path
        if any(p.is_symlink() for p in (source, *source.parents)):
            raise ValueError("Symbolic links cannot be inputs")
        if source.is_dir():
            shutil.copytree(source, work / path, symlinks=True, dirs_exist_ok=True)
        elif source.is_file():
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, work / path)
        else:
            raise ValueError("Missing or unsupported input")
    baseline(child, work)


if __name__ == "__main__":
    try:
        operation = seed if sys.argv[1] == "seed" else collect
        result = {"copied": operation(Path("/work"), Path("/child"), json.load(sys.stdin))}
    except (OSError, ValueError) as exc:
        result = {"error": str(exc)[:800]}
    print(json.dumps(result))
