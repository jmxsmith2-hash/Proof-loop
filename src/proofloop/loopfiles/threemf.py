"""Read and write Bambu Studio / OrcaSlicer ``.gcode.3mf`` plate files.

Everything ProofLoop knows about a plate comes from the file itself: the
printer it was sliced for (``printer_model_id`` in ``slice_info.config``), the
printable area and height (the slicer's own ``CONFIG_BLOCK``), filament types,
object names and per-object heights (``HEADER_BLOCK``). Nothing is assumed.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from proofloop.core import printers, zips

_PLATE_RE = re.compile(r"^Metadata/plate_(\d+)\.gcode$")
# One plate's own entries: G-code and checksum, pictures and plate settings (plate_2.png, top_2.png, ...)
_PLATE_FILE_RE = re.compile(
    r"^Metadata/(?:plate|plate_no_light|top|pick)_(\d+)(?:_small)?\.(?:gcode|gcode\.md5|png|json)$"
)
_HEADER_KV = re.compile(r"^;\s*([^:=]+?)\s*:\s*(.*?)\s*$")
_CONFIG_KV = re.compile(r"^;\s*([a-z0-9_]+)\s*=\s*(.*?)\s*$")

# Markers written by Bambu Studio and OrcaSlicer into every sliced plate.
EXEC_START = "; EXECUTABLE_BLOCK_START"
EXEC_END = "; EXECUTABLE_BLOCK_END"
START_GCODE_END = "; MACHINE_START_GCODE_END"
END_GCODE_START = "; MACHINE_END_GCODE_START"
# OrcaSlicer leaves out the two MACHINE_ markers; there the first layer change ends the start
# G-code and the last filament end G-code (written just before the machine end G-code) starts the end.
FIRST_LAYER = "; CHANGE_LAYER"
FILAMENT_END = "; filament end gcode"


class PlateFileError(ValueError):
    """The file is not something ProofLoop can safely work with. The message says why."""


@dataclass
class PlateInfo:
    slicer: str = ""
    printer_model_id: str = ""
    printer_model: str = ""
    bed_type: str = ""
    bed_x: float = 0.0
    bed_y: float = 0.0
    printable_height: float = 0.0
    filaments: list[str] = field(default_factory=list)
    filament_grams: float = 0.0
    print_seconds: float = 0.0
    chamber_temp: float = 0.0
    max_z_height: float = 0.0
    object_heights: dict[str, float] = field(default_factory=dict)  # label id -> height (slicer header)
    object_names: dict[str, str] = field(default_factory=dict)  # label id -> name (slice_info)
    filament_slots: list[tuple[str, str, str]] = field(default_factory=list)  # (slot id, type, colour)
    slot_grams: dict[str, float] = field(default_factory=dict)  # slot id -> grams, as the slicer reports
    # slot id -> the slicer's filament preset for that slot (name, vendor, density, drying...), from CONFIG_BLOCK
    presets: dict[str, dict] = field(default_factory=dict)
    nozzle: str = ""
    nozzle_flow: str = ""  # "Standard" or "High Flow": the nozzle flow the plate was sliced for

    def as_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class SlicedFile:
    """One plate's G-code plus everything needed to write the container back unchanged."""

    gcode: str
    plate: int
    info: PlateInfo
    name: str = ""
    _entries: dict[str, bytes] = field(default_factory=dict, repr=False)
    _order: list[str] = field(default_factory=list, repr=False)

    @property
    def gcode_name(self) -> str:
        return f"Metadata/plate_{self.plate}.gcode"

    @property
    def md5_ok(self) -> bool:
        stored = self._entries.get(self.gcode_name + ".md5", b"").decode(errors="replace").strip()
        return stored.lower() == hashlib.md5(self.gcode.encode()).hexdigest()

    def to_bytes(self, gcode: str, extra: dict[str, bytes] | None = None) -> bytes:
        """Write the plate back. Only the plate G-code, its checksum and ``extra`` entries change."""
        data = gcode.encode()
        entries = dict(self._entries)
        entries[self.gcode_name] = data
        # Bambu firmware checks this checksum before it starts the plate. Bambu Studio
        # and the FarmLoop app both write it as upper-case hex.
        entries[self.gcode_name + ".md5"] = hashlib.md5(data).hexdigest().upper().encode()
        for k, v in (extra or {}).items():
            entries[k] = v
        order = list(self._order)
        for k in entries:
            if k not in order:
                order.append(k)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name in order:
                z.writestr(name, entries[name])
        return buf.getvalue()


def load(path: str | Path, plate: int | None = None) -> SlicedFile:
    path = Path(path)
    return loads(path.read_bytes(), name=path.name, plate=plate)


def loads(raw: bytes, name: str = "", plate: int | None = None) -> SlicedFile:
    if raw[:2] != b"PK":
        raise PlateFileError(
            "this is not a .gcode.3mf file. In Bambu Studio or OrcaSlicer, slice the plate and use "
            "'Export plate sliced file' (.gcode.3mf)."
        )
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if zips.too_big(z):
                raise PlateFileError("this 3MF unpacks to more than 2 GB, so it isn't opened")
            order = z.namelist()
            entries = {n: z.read(n) for n in order}
    except PlateFileError:
        raise
    except (zipfile.BadZipFile, ValueError, OSError, EOFError) as e:
        raise PlateFileError(f"the file is damaged or not a complete 3MF ({e}); export it again") from e
    plates = sorted(int(m.group(1)) for n in order if (m := _PLATE_RE.match(n)))
    if not plates:
        raise PlateFileError(
            "this 3MF has no sliced G-code. It is a project file; slice it and export the plate "
            "as a sliced file (.gcode.3mf)."
        )
    if plate is None:
        plate = plates[0]
    elif plate not in plates:
        raise PlateFileError(f"plate {plate} is not sliced in this file; sliced plates: {plates}")
    gcode = entries[f"Metadata/plate_{plate}.gcode"].decode("utf-8", errors="replace")
    info = read_info(gcode, entries, plate)
    return SlicedFile(gcode=gcode, plate=plate, info=info, name=name, _entries=entries, _order=order)


def sliced_plates(raw: bytes) -> list[int]:
    """The plates sliced in a file: one for 'Export plate sliced file', several for 'Export all sliced file'."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            return sorted(int(m.group(1)) for n in z.namelist() if (m := _PLATE_RE.match(n)))
    except (zipfile.BadZipFile, ValueError, OSError, EOFError):
        return []


def only_plate(raw: bytes, plate: int) -> bytes:
    """The file with just one of its sliced plates, the way Bambu Studio exports a single plate.

    The plate keeps its number (the printer is told to start ``Metadata/plate_<n>.gcode``); the other
    plates' G-code, checksums, pictures and plate settings are left out, everything else is kept as it is.
    """
    def other(name: str) -> bool:
        m = _PLATE_FILE_RE.match(name)
        return m is not None and int(m.group(1)) != plate

    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if f"Metadata/plate_{plate}.gcode" not in z.namelist():
            raise PlateFileError(f"plate {plate} is not sliced in this file")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as out:
            for info in z.infolist():
                if not other(info.filename):
                    out.writestr(info.filename, z.read(info))
    return buf.getvalue()


def _plate_element(sf: SlicedFile) -> tuple[ET.Element, ET.Element] | None:
    """(slice_info root, this plate's <plate>) of a file, or None when it has no readable slice_info."""
    raw = sf._entries.get("Metadata/slice_info.config")
    try:
        root = ET.fromstring(raw) if raw else None
    except ET.ParseError:
        return None
    if root is None:
        return None
    for p in root.iter("plate"):
        if {m.get("key"): m.get("value") for m in p.findall("metadata")}.get("index", "1") == str(sf.plate):
            return root, p
    return None


def with_filaments(first: SlicedFile, plates: list[SlicedFile]) -> bytes:
    """``first``'s slice_info listing every filament slot the ``plates`` use, each as its own plate lists it.

    The printer and Bambu Studio take a file's filaments (to map to AMS trays) from slice_info, so a
    batch whose later plates use slots the first plate doesn't must list them there too.
    """
    target = _plate_element(first)
    if target is None:
        return first._entries.get("Metadata/slice_info.config", b"")
    root, plate = target
    slots: dict[str, ET.Element] = {}
    for sf in plates:
        found = target if sf is first else _plate_element(sf)
        for f in found[1].findall("filament") if found else []:
            slots.setdefault(f.get("id", ""), f)
    for f in list(plate.findall("filament")):
        plate.remove(f)
    at = next((i for i, el in enumerate(plate) if el.tag not in ("metadata", "object")), len(plate))
    order = sorted(slots, key=lambda s: (not s.isdigit(), int(s) if s.isdigit() else 0, s))
    for i, sid in enumerate(order):
        plate.insert(at + i, slots[sid])
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def plate_name(name: str, plate: int) -> str:
    """``widget.gcode.3mf`` -> ``widget-plate2.gcode.3mf``: each plate of a multi-plate file gets its own name."""
    for ext in (".gcode.3mf", ".3mf"):
        if name.lower().endswith(ext):
            return f"{name[: -len(ext)]}-plate{plate}{name[-len(ext):]}"
    return f"{name}-plate{plate}"


def read_info(gcode: str, entries: dict[str, bytes], plate: int) -> PlateInfo:
    info = PlateInfo()
    header = _header_block(gcode)
    config = _config_block(gcode)

    info.slicer = header.get("_first", "")
    info.max_z_height = _num(header.get("max_z_height"))
    ids = [s.strip() for s in header.get("model label id", "").split(",") if s.strip()]
    heights = [_num(s) for s in header.get("object max height", "").split(",") if s.strip()]
    if ids and len(ids) == len(heights):
        info.object_heights = dict(zip(ids, heights, strict=True))
    m = re.search(
        r"total estimated time: (?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(\d+)s", header.get("_raw", "")
    )
    if m:
        d, h, mi, s = (int(x) if x else 0 for x in m.groups())
        info.print_seconds = ((d * 24 + h) * 60 + mi) * 60 + s

    info.printer_model = config.get("printer_model", "")
    info.bed_type = config.get("curr_bed_type", "")
    area = config.get("printable_area", "")
    pts = [p.split("x") for p in area.split(",") if "x" in p]
    if pts:
        info.bed_x = max(_num(p[0]) for p in pts)
        info.bed_y = max(_num(p[1]) for p in pts)
    info.printable_height = _num(config.get("printable_height"))
    chamber = [_num(c) for c in re.split(r"[;,]", config.get("chamber_temperatures", "")) if c.strip()]
    info.chamber_temp = max(chamber, default=0.0)
    cfg_filaments = [f.strip() for f in re.split(r"[;,]", config.get("filament_type", "")) if f.strip()]

    sinfo = entries.get("Metadata/slice_info.config")
    used: list[str] = []
    idx_by_slot: dict[str, int] = {}
    if sinfo:
        try:
            root = ET.fromstring(sinfo)
        except ET.ParseError:
            root = None
        for p in root.iter("plate") if root is not None else []:
            meta = {m.get("key"): m.get("value") for m in p.findall("metadata")}
            if str(meta.get("index", "1")) != str(plate):
                continue
            info.printer_model_id = meta.get("printer_model_id", "") or info.printer_model_id
            info.nozzle = meta.get("nozzle_diameters", "") or info.nozzle
            if not info.print_seconds and meta.get("prediction"):
                info.print_seconds = _num(meta["prediction"])
            for o in p.findall("object"):
                oid = o.get("identify_id")
                if oid:
                    info.object_names[oid] = o.get("name", "")
            for f in p.findall("filament"):
                fid = f.get("id", "")
                ftype = f.get("type")
                if fid.isdigit():
                    idx_by_slot[fid] = int(fid) - 1  # slice_info ids are 1-based
                if ftype:
                    used.append(ftype)
                    info.filament_slots.append((fid, ftype, (f.get("color") or "").upper()))
                info.filament_grams += _num(f.get("used_g"))
                if fid:
                    info.slot_grams[fid] = info.slot_grams.get(fid, 0.0) + _num(f.get("used_g"))
    plate_json = entries.get(f"Metadata/plate_{plate}.json")
    if plate_json and not info.bed_type:
        try:
            info.bed_type = str(json.loads(plate_json).get("bed_type", ""))
        except ValueError:
            pass
    # Bambu Studio 2: each extruder's flow ("Standard", "High Flow"); one extruder on a P2S
    flow = [f.strip().strip('"') for f in re.split(r"[;,]", config.get("nozzle_volume_type", "")) if f.strip()]
    info.nozzle_flow = flow[0] if flow else ""
    info.filaments = sorted(set(used or cfg_filaments))
    info.presets = _presets(config, info.filament_slots, idx_by_slot)
    if not info.printer_model_id and info.printer_model:
        # The slicers' command line (and OrcaSlicer) leave printer_model_id out of slice_info; the
        # project settings still name the printer the way Bambu Studio lists it ("Bambu Lab P2S").
        info.printer_model_id = printers.model_id_for(info.printer_model)
    return info


# CONFIG_BLOCK keys copied per filament slot. Values are the user's own slicer preset.
_PRESET_KEYS = {
    "filament_settings_id": "preset",
    "filament_vendor": "vendor",
    "filament_type": "type",
    "filament_ids": "filament_id",
    "filament_density": "density",
    "filament_diameter": "diameter",
    "filament_cost": "slicer_cost_per_kg",
    "nozzle_temperature": "nozzle_temp",
    "nozzle_temperature_range_low": "nozzle_temp_low",
    "nozzle_temperature_range_high": "nozzle_temp_high",
    "temperature_vitrification": "softening_temp",
}
_PRESET_NUM = {
    "density",
    "diameter",
    "slicer_cost_per_kg",
    "nozzle_temp",
    "nozzle_temp_low",
    "nozzle_temp_high",
    "softening_temp",
}


def _cfg_list(v: str) -> list[str]:
    """One value per project filament: quoted names are ';'-separated, numbers ','-separated."""
    v = v.strip()
    parts = v.split(";") if ";" in v else v.split(",")
    return [x.strip().strip('"') for x in parts]


def _presets(config: dict, slots, idx_by_slot: dict[str, int]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for sid, _t, _c in slots:
        i = idx_by_slot.get(sid)
        if i is None:
            continue
        p: dict = {}
        for key, name in _PRESET_KEYS.items():
            vals = _cfg_list(config.get(key, ""))
            if i < len(vals) and vals[i] != "":
                p[name] = _num(vals[i]) if name in _PRESET_NUM else vals[i]
        # Drying values from Bambu Studio's preset. Only taken when the file has one filament (one
        # unambiguous list) and every value in the list agrees, so nothing is read into it.
        if len(idx_by_slot) == 1:
            for key, name in (
                ("filament_dev_ams_drying_temperature", "ams_drying_temp"),
                ("filament_dev_ams_drying_time", "ams_drying_hours"),
            ):
                agreed = {x.strip() for x in config.get(key, "").split(",") if x.strip()}
                if len(agreed) == 1:
                    p[name] = _num(agreed.pop())
        out[sid] = p
    return out


def _header_block(gcode: str) -> dict[str, str]:
    out: dict[str, str] = {}
    start = gcode.find("; HEADER_BLOCK_START")
    end = gcode.find("; HEADER_BLOCK_END")
    if start < 0 or end < 0:
        return out
    block = gcode[start:end]
    out["_raw"] = block
    lines = block.splitlines()[1:]
    if lines:
        out["_first"] = lines[0].lstrip("; ").strip()
    for line in lines:
        # "; total estimated time" shares a line with "model printing time"; keep the raw block for it.
        m = _HEADER_KV.match(line)
        if m:
            key = re.sub(r"\s*\[.*?\]\s*", "", m.group(1)).strip().lower()
            out.setdefault(key, m.group(2))
    return out


def _config_block(gcode: str) -> dict[str, str]:
    out: dict[str, str] = {}
    start = gcode.find("; CONFIG_BLOCK_START")
    end = gcode.find("; CONFIG_BLOCK_END")
    if start < 0 or end < 0:
        return out
    for line in gcode[start:end].splitlines():
        m = _CONFIG_KV.match(line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class Layout:
    """Line indexes of the structural markers inside one plate's G-code."""

    lines: list[str]
    exec_start: int
    exec_end: int
    start_gcode_end: int
    end_gcode_start: int

    @property
    def ok(self) -> bool:
        return min(self.exec_start, self.exec_end, self.start_gcode_end, self.end_gcode_start) >= 0 and (
            self.exec_start < self.start_gcode_end < self.end_gcode_start < self.exec_end
        )

    def missing(self) -> list[str]:
        names = {
            EXEC_START: self.exec_start,
            START_GCODE_END: self.start_gcode_end,
            END_GCODE_START: self.end_gcode_start,
            EXEC_END: self.exec_end,
        }
        return [k for k, v in names.items() if v < 0]


def start_gcode_end(lines: list[str], a: int, b: int | None = None) -> int:
    """Index of the line that ends the machine start G-code, at or after line ``a`` (-1 if none)."""
    b = len(lines) if b is None else b
    first_layer = -1
    for i in range(max(0, a), b):
        s = lines[i].rstrip("\r\n")
        if s == START_GCODE_END:
            return i
        if s == EXEC_END:
            break
        if first_layer < 0 and s == FIRST_LAYER:
            first_layer = i
    return first_layer


def end_gcode_start(lines: list[str], a: int, b: int) -> int:
    """Index of the line that starts the machine end G-code, between lines ``a`` and ``b`` (-1 if none)."""
    last_filament_end = -1
    for i in range(max(0, a), b):
        s = lines[i].rstrip("\r\n")
        if s == END_GCODE_START:
            return i
        if s.rstrip() == FILAMENT_END:
            last_filament_end = i
    return last_filament_end


def layout(gcode: str) -> Layout:
    """Find the markers of the first loop in a plate (FarmLoop files repeat the whole plate per loop)."""
    lines = gcode.splitlines(keepends=True)

    def find(marker: str, after: int = 0) -> int:
        for i in range(max(0, after), len(lines)):
            if lines[i].rstrip("\r\n") == marker:
                return i
        return -1

    es = find(EXEC_START)
    ee = find(EXEC_END, es)
    sge = start_gcode_end(lines, es, ee if ee >= 0 else None) if es >= 0 else -1
    egs = end_gcode_start(lines, sge, ee) if sge >= 0 and ee >= 0 else -1
    return Layout(lines, es, ee, sge, egs)
