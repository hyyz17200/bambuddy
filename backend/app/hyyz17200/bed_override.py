"""One queue item's bed setpoints. Only recognize unambiguous sliced plates."""

import asyncio
import hashlib
import re
import tempfile
import zipfile
from pathlib import Path

from fastapi import HTTPException

from backend.app.utils.printer_models import normalize_printer_model_id

_LAYER = re.compile(rb"(?m)^; CHANGE_LAYER[ \t]*\r?$")
_COMMAND = re.compile(rb"(?im)^[ \t]*(?:N\d+\s*)?M0*(?:140|190)(?!\d)[^\r\n]*")
_SET = re.compile(rb"[ \t]*M(140|190)[ \t]+S(\d+)[ \t]*(?:;.*)?")
_PLATE = re.compile(r"Metadata/plate_[1-9]\d*\.gcode")


def limit(model: str | None) -> int:
    name = normalize_printer_model_id((model or "").strip().upper()) or ""
    key = name.upper().replace("BAMBU LAB", "").replace(" ", "").replace("-", "")
    if key.startswith("P1") and key != "P1S":
        raise ValueError("p1")
    if key in {"A1MINI", "A1M"}:
        return 80
    # The project's queue heater ceiling. Use the A1 ceiling for unknown models.
    return 110 if key in {"P2S", "H2D", "H2S", "H2C", "X1C", "X1CARBON", "X1E"} else 100


def validate_temperatures(values: dict, models, default: int = 100) -> None:
    if not isinstance(values, dict):
        raise ValueError("invalid record")
    maximum = min(map(limit, models), default=default)
    first, later = values.get("first"), values.get("later")
    if first is None or any(type(v) is not int or not 30 <= v <= maximum for v in (first, later) if v is not None):
        raise ValueError("range")


def validate_record(values, model):
    validate_temperatures(values, [model])
    if (
        values.keys() != {"first", "later", "original_first", "original_later"}
        or type(values["original_first"]) is not int
        or (values["original_later"] is None) != (values["later"] is None)
        or (values["original_later"] is not None and type(values["original_later"]) is not int)
    ):
        raise ValueError("invalid record")


def _matches(pattern, code):
    # A single regex search through 70 MB of motion commands can hold Python's
    # GIL for a second even in a worker thread. Break only at line boundaries.
    offset = 0
    while offset < len(code):
        end = code.find(b"\n", offset + 256 * 1024) + 1 or len(code)
        yield from pattern.finditer(code, offset, end)
        offset = end


def _plan(code):
    start = b"; EXECUTABLE_BLOCK_START"
    end = b"; EXECUTABLE_BLOCK_END"
    starts, ends = code.count(start), code.count(end)
    if starts > 1 or ends > 1:
        raise ValueError("packed")
    if not starts or not ends:
        raise ValueError("structure")
    header = code[: code.index(start)]
    if re.search(rb"(?m)^; print_sequence = by object\r?$", header):
        raise ValueError("sequence")
    if not re.search(rb"(?m)^; print_sequence = by layer\r?$", header):
        raise ValueError("structure")
    # The plate lists spool IDs (e.g. "2" or "2,4"), not a count.
    # filament_type lists every spool configured in the whole project.
    used = re.findall(rb"(?m)^; filament:[ \t]*([^\r\n]*)", header)
    if used:
        if len(used) != 1 or not re.fullmatch(rb"\d+(?:\s*,\s*\d+)*", used[0].strip()):
            raise ValueError("filaments")
    elif not re.search(rb"(?m)^; filament_type = [^;\r\n]+\r?$", header):
        raise ValueError("filaments")
    model = re.search(rb"(?m)^; printer_model = ([^\r\n]+)", header)
    maximum = limit(model[1].decode() if model else "")
    count = re.search(rb"(?m)^; total layer number: (\d+)\r?$", header)
    layers = [m.start() for m in _matches(_LAYER, code)]
    if not count or not layers or len(layers) != int(count[1]) or layers[0] < len(header):
        raise ValueError("layers")

    commands = []
    for line in _matches(_COMMAND, code):
        match = _SET.fullmatch(line[0])
        if not match:
            raise ValueError("structure")
        commands.append(
            (line.start(), match[1], int(match[2]), line.start() + match.start(2), line.start() + match.end(2))
        )
    if not commands or commands[-1][1:3] != (b"140", 0) or not layers[-1] < commands[-1][0] < code.index(end):
        raise ValueError("structure")
    commands.pop()
    if any(c[1:3] == (b"140", 0) for c in commands):
        raise ValueError("packed")
    later = None
    insert = None
    if len(layers) > 1:
        # A change block can start with a wipe. Insert after the layer-change
        # macro and before printing resumes, beside the slicer's nozzle setting.
        stop = layers[2] if len(layers) > 2 else code.index(end)
        marker = code.find(b"\n;_SET_FAN_SPEED_CHANGING_LAYER", layers[1], stop)
        if marker < 0:
            # OrcaSlicer 2.6 omits the fan marker but reports layer progress.
            marker = code.find(b"\nM991 S0 P1 ;notify layer change", layers[1], stop)
            if marker < 0:
                raise ValueError("layers")
        insert = code.index(b"\n", marker + 1) + 1
        while code.startswith((b"\n", b"\r\n", b"M1003 ", b"M204 ", b"M205 ", b"M104 "), insert):
            insert = code.index(b"\n", insert) + 1
        if insert >= stop:
            raise ValueError("layers")
        if commands and commands[-1][0] == insert and commands[-1][1] == b"140" and commands[-1][2]:
            later = commands.pop()
    if (
        not commands  # Older profiles heat with one M140 and never wait with M190.
        or commands[0][0] < len(header)
        or commands[0][1] != b"140"
        or any(c[1] != b"190" for c in commands[1:])
        or commands[-1][0] >= layers[0]
    ):
        raise ValueError("structure")
    first = commands[0][2]
    if not first or any(c[2] != first for c in commands):
        raise ValueError("mismatch")
    info = {"first": first, "later": (later[2] if later else first) if insert else None, "maximum": maximum}
    return info, commands, later, insert


def process(path, plate=None, values=None, models=(), *, write=False):
    """Inspect or rewrite the same bytes, never fall back to another plate."""
    if not path or Path(path).suffix.lower() != ".3mf":
        raise ValueError("format")
    with zipfile.ZipFile(path) as src:
        names = src.namelist()
        plates = [n for n in names if _PLATE.fullmatch(n)]
        name = f"Metadata/plate_{plate}.gcode" if plate else (plates[0] if len(plates) == 1 else None)
        if name not in plates or names.count(name) != 1 or names.count(name + ".md5") != 1:
            raise ValueError("plate")
        code = src.read(name)
        info, initial, other, pos = _plan(code)
        if values is None:
            return info
        first, later = values["first"], values.get("later")
        validate_temperatures(values, models, info["maximum"])
        if (later is None) != (pos is None):
            raise ValueError("layers")
        record = {"first": first, "later": later, "original_first": info["first"], "original_later": info["later"]}
        if not write:
            return record
        if record != values:
            raise ValueError("source changed")
        edits = [(c[3], c[4], str(first).encode()) for c in initial]
        if other:
            edits.append((other[3], other[4], str(later).encode()))
        elif pos and later != first:
            newline = b"\r\n" if code[pos - 2 : pos] == b"\r\n" else b"\n"
            edits.append((pos, pos, f"M140 S{later} ; set bed temperature".encode() + newline))
        view = memoryview(code)
        parts = []
        offset = 0
        for a, b, replacement in edits:
            parts.extend((view[offset:a], replacement))
            offset = b
        code = b"".join([*parts, view[offset:]])
        del parts, view
        digest = hashlib.md5(code, usedforsecurity=False).hexdigest().upper().encode()
        with tempfile.NamedTemporaryFile(delete=False, suffix=".3mf") as tmp:
            target = Path(tmp.name)
        try:
            with zipfile.ZipFile(target, "w") as dst:
                dst.comment = src.comment
                for entry in src.infolist():
                    data = (
                        code
                        if entry.filename == name
                        else digest
                        if entry.filename == name + ".md5"
                        else src.read(entry)
                    )
                    dst.writestr(entry, data)
            return target
        except Exception:
            target.unlink(missing_ok=True)
            raise


async def checked(path, plate, values, models):
    try:
        return await asyncio.to_thread(process, path, plate, values, models)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "format"
        raise HTTPException(400, f"Bed override rejected ({reason})") from exc
