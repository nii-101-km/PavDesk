"""Private helper executed inside Bubblewrap with /work mounted explicitly."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from xml.etree import ElementTree as ET

ROOT = Path("/work")
IGNORE = {".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__", ".cache", ".mypy_cache",
          ".pytest_cache", ".ruff_cache", ".tox", ".nox", "node_modules", "build", "dist", "bench-runs"}


def path(value, *, directory=False):
    relative = Path(value)
    if not value or relative.is_absolute() or ".." in relative.parts or (not directory and not relative.parts):
        raise ValueError("Use a relative workspace path without '..'.")
    current = ROOT
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError("Symlinks are unsupported.")
    return current


def read(source, limit=2_000_000):
    if not source.is_file() or source.stat().st_nlink != 1:
        raise ValueError("Expected an existing regular file without links.")
    with source.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("File exceeds size limit.")
    return data


def write(target, data, overwrite=False, limit=2_000_000):
    if len(data) > limit:
        raise ValueError("File exceeds size limit.")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            if overwrite and target.exists():
                if not target.is_file() or target.stat().st_nlink != 1:
                    raise ValueError("Refusing to overwrite a linked or special file.")
                temp.chmod(target.stat().st_mode & 0o777)
                temp.replace(target)
            else:
                os.link(temp, target)
        finally:
            temp.unlink(missing_ok=True)
    return dict(path=str(target.relative_to(ROOT)), bytes=len(data), revision=hashlib.sha256(data).hexdigest())


def project_map(args):
    ignored = IGNORE.union(args["ignore_dirs"])
    lines, size, files = [], 0, 0
    for directory, dirs, names in os.walk(ROOT):
        parent = Path(directory)
        dirs[:] = sorted(n for n in dirs if n not in ignored and not (parent / n).is_symlink()
                         and not (parent / n / "pyvenv.cfg").exists())
        for name in sorted(names):
            source = parent / name
            if not name.endswith(".py") or source.is_symlink():
                continue
            files += 1
            if files > 500:
                return {"text": "\n".join(lines + ["[file limit reached]"])}
            line = str(source.relative_to(ROOT))
            try:
                tree = ast.parse(read(source, 512000))
                symbols = []
                for item in ast.walk(tree):
                    if isinstance(item, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        symbols.append((item.lineno, f"{item.name}:{item.lineno}-{item.end_lineno}"))
                if symbols:
                    line += "  " + " ".join(text for _, text in sorted(symbols))
            except (OSError, ValueError, SyntaxError, RecursionError):
                line += " [not indexed]"
            size += len(line) + 1
            if size > 16000:
                return {"text": "\n".join(lines + ["[map truncated]"])}
            lines.append(line)
    return {"text": "\n".join(lines) or "(no Python files)"}


def _validate(content):
    if not isinstance(content, str) or len(content.encode('utf-8')) > 2_000_000:
        raise ValueError('XML must be text of at most 2 MB')
    if '<!DOCTYPE' in content.upper() or '<!ENTITY' in content.upper():
        raise ValueError('DTD and entities are not supported')
    try:
        doc = ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError('Invalid draw.io XML: ' + str(exc)) from exc
    if doc.tag != 'mxfile' or not doc.findall('diagram'):
        raise ValueError('Expected mxfile containing at least one diagram')
    if any(page.find('mxGraphModel/root') is None for page in doc.findall('diagram')):
        raise ValueError('Each diagram must contain an uncompressed mxGraphModel with root')
    return doc


def office(op, args):
    target = path(args["output_path"]) if "output_path" in args else None
    if target and target.suffix.lower() != "." + op[:3]:
        raise ValueError(f"Use an output_path ending in .{op[:3]}.")
    if target and target.exists():
        raise ValueError(f"File exists. Choose a new output_path such as {target.stem}_v2{target.suffix} "
                         "in the same directory and report the new path.")
    if op == "odt_create":
        program = "/opt/_writer.py"
        request = dict(output=args["output_path"], paragraphs=args["paragraphs"], font="Liberation Serif",
                       size=14, alignment="justify", paragraph_after_pt=0, first_line_indent_cm=1.25)
    else:
        program = "/opt/_calc.py"
        request = dict(soffice="/usr/bin/soffice", action=op[4:], sheet=args.get("sheet", "Sheet1"))
        if "path" in args:
            source = path(args["path"])
            if source.suffix.lower() != ".ods":
                raise ValueError("Expected an .ods file.")
            data = read(source, 25_000_000)
            revision = hashlib.sha256(data).hexdigest()
            if op == "ods_edit" and args["revision"] != revision:
                raise ValueError("Stale workbook revision.")
            snapshot = Path("/tmp/source.ods")
            snapshot.write_bytes(data)
            request["source"] = str(snapshot)
        if op == "ods_read":
            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})(?::([A-Z]{1,3})([1-9][0-9]{0,6}))?", args["range"])
            if not match:
                raise ValueError("Expected an A1 range.")
            def column(letters):
                result = 0
                for c in letters:
                    result = result * 26 + ord(c) - 64
                return result
            width = column(match[3] or match[1]) - column(match[1]) + 1
            height = int(match[4] or match[2]) - int(match[2]) + 1
            if min(width, height) < 1 or width * height > 256:
                raise ValueError("Use a range of up to 256 cells.")
            request["range"] = args["range"]
        if op == "ods_edit" or (op == "ods_create" and "edits" in args):
            request["edits"] = args["edits"]
            if any(len(set(edit) & {"value", "formula"}) != 1 for edit in args["edits"]):
                raise ValueError("Supply either value or formula for each edit.")
            for edit in request["edits"]:
                if "formula" in edit and not edit["formula"].startswith("="):
                    raise ValueError(f"{edit['cell']}: start a formula with '=' and separate arguments "
                                     "with ';', e.g. =ROUNDUP(A1/B1;0). Use value for plain text.")
        if target:
            request["output"] = "/tmp/result.ods"
    proc = subprocess.run(["/usr/bin/python3", "-I", program], input=json.dumps(request), text=True,
                          capture_output=True, timeout=45)
    if proc.returncode:
        raise ValueError("LibreOffice failed. Check input, system Python UNO and LibreOffice installation.")
    result = json.loads(proc.stdout)
    if "error" in result:
        return result
    if op != "odt_create":
        result["engine"] = "LibreOffice Calc (headless UNO)"
    if target:
        if op != "odt_create":
            write(target, read(Path(request["output"]), 25_000_000), limit=25_000_000)
        result["path"] = args["output_path"]
        revision = hashlib.sha256(read(target, 25_000_000)).hexdigest()
    result["revision"] = revision
    return result


def image(args):
    import base64
    from io import BytesIO
    from PIL import Image, ImageOps

    data = read(path(args["path"]), 12_000_000)
    with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as img:
        if img.width * img.height > 25_000_000:
            raise ValueError("Image too large.")
        result = dict(width=img.width, height=img.height, format=img.format)
        img.thumbnail((1280, 1280))
        thumb = ImageOps.exif_transpose(img).convert("RGB")
        output = BytesIO()
        thumb.save(output, "JPEG", quality=90)
        result["image"] = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode()
        return result


def execute(op, args):
    if op == "view_image":
        return image(args)
    if op == "project_map":
        return project_map(args)
    if op.startswith(("odt_", "ods_")):
        return office(op, args)
    if op == "list_directory":
        folder = path(args.get("path", "."), directory=True)
        entries = []
        for entry in folder.iterdir():
            if entry.is_symlink():
                continue
            if len(entries) == 200:
                return dict(entries=sorted(entries), truncated=True)
            entries.append(entry.name + ("/" if entry.is_dir() else ""))
        return dict(entries=sorted(entries), truncated=False)
    if op == "drawio_save":
        target = path(args["output_path"])
        if target.suffix.lower() != ".drawio":
            raise ValueError("Use a .drawio filename.")
        doc = _validate(args["xml"])
        return dict(write(target, args["xml"].encode()), pages=len(doc.findall("diagram")))
    target = path(args["path"])
    if op == "write_file":
        return write(target, args["text"].encode(), args.get("mode") == "overwrite")
    data = read(target)
    text = data.decode("utf-8")
    if op == "replace_text":
        if text.count(args["old"]) != 1:
            raise ValueError("Old text must match exactly once. File unchanged.")
        return write(target, text.replace(args["old"], args["new"], 1).encode(), True)
    lines = text.splitlines()
    if op == "read_file":
        start = args.get("start", 1) - 1
        rows = list(enumerate(lines[start:start + args.get("count", 100)], start + 1))
    elif op == "find_text":
        pattern = re.compile(args["pattern"])
        rows = []
        for index, line in enumerate(lines, 1):
            if pattern.search(line):
                rows.append((index, line))
            if len(rows) >= args.get("limit", 50):
                break
    else:
        raise ValueError("Unknown operation")
    return dict(lines=[f"{n}: {line}" for n, line in rows], total_lines=len(lines))


if __name__ == "__main__":
    try:
        result = execute(sys.argv[1], json.load(sys.stdin))
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if len(encoded) > 24000 and sys.argv[1] != "view_image":
            raise ValueError("Result too large. Request a smaller range.")
        print(encoded)
    except (OSError, ValueError, re.error, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)[:500]}))
