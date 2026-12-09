"""Active job files: which named JSON in the config dir each role uses.

russ 12/9: 'I need it to use the last one loaded, so I can load config_MIX or
config_MVR and expressions_MIX or expressions_MVR ... rather than run into this
horrible issue of using the same named files for everything.'

Every job-specific config role (config, expressions, pid, radar, ...) used to
be a FIXED file name (config.json, expressions.json, ...), so loading a MIX
file overwrote the MVR one and vice versa. Now each role resolves through a
small machine-local pointer file, active_files.json, in the config dir:

    {"config": "config_MIX.json", "expressions": "expressions_MIX.json",
     "radar": null}

A role missing from the pointer (or pointing at a file that no longer exists)
uses its legacy fixed name, so an install that never switched behaves exactly
as before. Loading a file in the UI and saving it makes that file the role's
active file; every later Save writes back to it and every launch opens it.

A role set to null is NOT USED (russ 12/9: 'switching to "not used" so that I
don't copy a file into a job I don't want'): it runs with its empty default
(no radar, no drive instances, no scales ...), is never copied into a job, and
an editor Save for it is refused until a real file is picked. Its path points
into a scratch folder (_unused/) that is wiped at every launch, so whatever
lands there is never loaded back.

Machine-wide files (machineTotals, machineSite, ssl) are NOT roles: they
describe the box, not the job.
"""
__version__ = "1.4.0"
__updated__ = "2026-12-09"  # 1.4.0: check_import_name() for job import (russ 12/9 export/import a job to/from the PC). 1.3.0: JOB SHEETS -- job_<NAME>.json records exactly which file every role uses INCLUDING null = not used, and the pointer remembers the current job ("_job"); before this a job was only "files ending _NAME", so a not-used role came back ON as soon as a _NAME file existed (russ 12/9 'I switched a lot to not_used and it just comes back turned on'). Suffix-only jobs still list as files-only. 1.2.0: NOT USED roles (pointer null -> empty defaults, _unused/ scratch dir wiped at launch) + rename(). 1.1.0: case-aware names, launch-only missing-file fallback, no-path refusal. 1.0.0: first cut (russ 12/9 per-job active files)

import json
import os
import re
import shutil
import tempfile
from pathlib import Path

POINTER_NAME = "active_files.json"
UNUSED_TOKEN = "__unused__"     # what the UI sends as ?file= to turn a role off
UNUSED_DIR = "_unused"          # scratch folder an unused role's path points into

# role -> (legacy fixed file name, UI label). Order = apply order for a job
# switch: config first (the expression compile binds channel names from it),
# expressions LAST (its compile reads config, pid and scales).
ROLES = {
    "config":            ("config.json",            "Hardware config"),
    "pid":               ("pid.json",               "PID loops"),
    "scales":            ("scales.json",            "Serial scales"),
    "motors":            ("motor.json",             "Motors"),
    "pico":              ("pico_counters.json",     "Pico counters"),
    "radar":             ("radar_level.json",       "Radar level"),
    "logic":             ("logic_elements.json",    "Logic elements"),
    "math":              ("math_operators.json",    "Math operators"),
    "script":            ("script.json",            "Script"),
    "vfd_drives":        ("vfd_drives.json",        "VFD drives"),
    "vfd_motors":        ("vfd_motors.json",        "VFD motors"),
    "vfd_instances":     ("vfd_instances.json",     "VFD instances"),
    "stepper_configs":   ("stepper_configs.json",   "Stepper configs"),
    "stepper_instances": ("stepper_instances.json", "Stepper instances"),
    "brushed_motors":    ("brushed_motors.json",    "Brushed motor configs"),
    "brushed_instances": ("brushed_instances.json", "Brushed instances"),
    "expressions":       ("expressions.json",       "Expressions"),
}
# Every job needs these; they can never be "not used".
REQUIRED = ("config", "expressions")

# Never selectable as a role file: machine-wide state and the pointer itself.
_RESERVED = re.compile(r"^(active_files|machineTotals.*|machineSite|layout.*|job_.*|.*\.tmp)\.json$", re.I)
_JOB_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
JOB_SHEET_PREFIX = "job_"
_NAME_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()\-]*\.json$")


def _same(a: str, b: str) -> bool:
    """File-name equality as the OS sees it (Windows is case-insensitive)."""
    return os.path.normcase(a) == os.path.normcase(b)


def stem_of(role: str) -> str:
    return Path(ROLES[role][0]).stem


class ActiveFiles:
    def __init__(self, cfg_dir):
        self.cfg_dir = Path(cfg_dir)
        self._map = {}          # role -> file name, or None = not used
        self.job = None         # the current job's name (its sheet is job_<NAME>.json)
        self._load()

    # ---- pointer persistence -------------------------------------------
    def _pointer(self) -> Path:
        return self.cfg_dir / POINTER_NAME

    def _load(self):
        p = self._pointer()
        try:
            data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except Exception as e:
            print(f"[ACTIVE-FILES] {POINTER_NAME} unreadable ({e}); using fixed names")
            data = {}
        self._map = {}
        j = data.get("_job")
        self.job = j if isinstance(j, str) and _JOB_OK.match(j) else None
        for r, v in data.items():
            if r not in ROLES:
                continue
            if v is None and r not in REQUIRED:
                self._map[r] = None
            elif isinstance(v, str):
                self._map[r] = v
        # A pointed-at file that has gone missing falls back to the fixed name
        # HERE, at load (launch) only -- never at runtime, where a Save to a
        # brand-new name must land in that new file, not the fixed one.
        for r in list(self._map):
            n = self._map[r]
            if n is not None and not (self.cfg_dir / n).exists():
                print(f"[ACTIVE-FILES] {r}: {n} is missing -> using {ROLES[r][0]}")
                del self._map[r]

    def _save(self):
        d = {"_job": self.job} if self.job else {}
        d.update({r: self._map[r] for r in ROLES if r in self._map})
        out = json.dumps(d, indent=2)
        fd, tmp = tempfile.mkstemp(dir=str(self.cfg_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(out)
        os.replace(tmp, self._pointer())

    def reset_unused_dir(self):
        """Launch: empty the scratch folder so a not-used role always starts
        from its empty default (nothing saved there is ever loaded back)."""
        d = self.cfg_dir / UNUSED_DIR
        try:
            if d.exists():
                shutil.rmtree(d)
            d.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            print(f"[ACTIVE-FILES] could not reset {d}: {e}")

    # ---- resolution ------------------------------------------------------
    def is_unused(self, role: str) -> bool:
        return role in self._map and self._map[role] is None

    def name(self, role: str) -> str:
        """Active file name (relative to the config dir) for a role; the fixed
        legacy name if unset; the scratch _unused/<fixed name> if not used."""
        if self.is_unused(role):
            return f"{UNUSED_DIR}/{ROLES[role][0]}"
        return self._map.get(role) or ROLES[role][0]

    def path(self, role: str) -> Path:
        return self.cfg_dir / self.name(role)

    def validate(self, role: str, name: str) -> str:
        """Clean + check a requested file name for a role. Raises ValueError."""
        if role not in ROLES:
            raise ValueError(f"unknown role '{role}'")
        name = str(name or "").strip()
        if "/" in name or "\\" in name or ".." in name:
            raise ValueError(f"'{name}' must be a bare file name in the config folder (no paths)")
        if not _NAME_OK.match(name):
            raise ValueError(f"'{name}' is not a plain .json file name")
        if _RESERVED.match(name):
            raise ValueError(f"'{name}' is reserved and cannot be a {role} file")
        for other in ROLES:
            if other != role and (_same(name, ROLES[other][0]) or _same(name, self.name(other))):
                raise ValueError(f"'{name}' is the {other} file; pick a {role} file")
        return name

    def set(self, role: str, name: str) -> bool:
        """Make `name` the active file for `role` (UNUSED_TOKEN = not used).
        Returns True if it changed."""
        if name == UNUSED_TOKEN:
            return self.set_unused(role)
        name = self.validate(role, name)
        changed = self.is_unused(role) or not _same(name, self.name(role))
        if _same(name, ROLES[role][0]):
            self._map.pop(role, None)
        else:
            self._map[role] = name
        self._save()
        if changed:
            print(f"[ACTIVE-FILES] {role} -> {name}")
        return changed

    def set_unused(self, role: str) -> bool:
        if role not in ROLES:
            raise ValueError(f"unknown role '{role}'")
        if role in REQUIRED:
            raise ValueError(f"{ROLES[role][1]} is required -- it cannot be 'not used'")
        changed = not self.is_unused(role)
        self._map[role] = None
        self._save()
        (self.cfg_dir / UNUSED_DIR).mkdir(parents=True, exist_ok=True)
        if changed:
            print(f"[ACTIVE-FILES] {role} -> not used")
        return changed

    def rename(self, role: str, src: str, dst: str) -> bool:
        """Rename one of this role's files on disk. If it is the active file,
        the pointer follows (content unchanged, nothing to re-apply). Returns
        True if the active file was the one renamed."""
        if role not in ROLES:
            raise ValueError(f"unknown role '{role}'")
        cands = self.candidates(role)
        match = [c for c in cands if _same(c, src)]
        if not match or not (self.cfg_dir / match[0]).exists():
            raise ValueError(f"'{src}' is not a {ROLES[role][1].lower()} file in the config folder")
        src = match[0]
        dst = self.validate(role, dst)
        if not dst.lower().startswith(stem_of(role).lower()):
            raise ValueError(f"'{dst}' must start with '{stem_of(role)}' so it stays a "
                             f"{ROLES[role][1].lower()} file (e.g. {stem_of(role)}_mixer.json)")
        if _same(src, dst):
            raise ValueError("that is the same name")
        if (self.cfg_dir / dst).exists():
            raise ValueError(f"'{dst}' already exists -- pick another name")
        was_active = (not self.is_unused(role)) and _same(src, self.name(role))
        os.rename(self.cfg_dir / src, self.cfg_dir / dst)
        print(f"[ACTIVE-FILES] {role}: renamed {src} -> {dst}")
        if was_active:
            self.set(role, dst)
        return was_active

    # ---- job sheets --------------------------------------------------------
    @staticmethod
    def valid_job(name: str) -> str:
        name = str(name or "").strip()
        if not _JOB_OK.match(name):
            raise ValueError(f"'{name}' is not a job name (letters, digits, _ or -, up to 32)")
        return name

    def _sheet_path(self, job: str) -> Path:
        return self.cfg_dir / f"{JOB_SHEET_PREFIX}{job}.json"

    def sheets(self) -> dict:
        """{job: {role: file name or None}} from every job_<NAME>.json."""
        out = {}
        for p in sorted(self.cfg_dir.glob(f"{JOB_SHEET_PREFIX}*.json"), key=lambda x: x.name.lower()):
            name = p.stem[len(JOB_SHEET_PREFIX):]
            if not _JOB_OK.match(name):
                continue
            try:
                files = json.loads(p.read_text(encoding="utf-8")).get("files", {})
            except Exception as e:
                print(f"[ACTIVE-FILES] {p.name} unreadable: {e}")
                continue
            out[name] = {r: (v if isinstance(v, str) else None)
                         for r, v in files.items() if r in ROLES}
        return out

    def write_sheet(self, job: str, files: dict):
        job = self.valid_job(job)
        import datetime as _dt
        body = {"job": job, "saved": _dt.datetime.now().isoformat(timespec="seconds"),
                "files": {r: files.get(r) for r in ROLES}}
        fd, tmp = tempfile.mkstemp(dir=str(self.cfg_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(body, indent=2))
        os.replace(tmp, self._sheet_path(job))

    def check_import_name(self, role: str, name: str) -> str:
        """1.4.0: a file name arriving in an imported job: a bare .json name in
        the config folder that starts with the role's stem (so it can never
        land on another role's file or a machine-wide file). Raises ValueError."""
        name = str(name or "").strip()
        if "/" in name or "\\" in name or ".." in name:
            raise ValueError(f"'{name}' must be a bare file name (no paths)")
        if not _NAME_OK.match(name) or _RESERVED.match(name):
            raise ValueError(f"'{name}' is not an allowed {role} file name")
        if not name.lower().startswith(stem_of(role).lower()):
            raise ValueError(f"'{name}' must start with '{stem_of(role)}' to be a {ROLES[role][1].lower()} file")
        return name

    def set_job(self, job):
        self.job = self.valid_job(job) if job else None
        self._save()

    def current_files(self) -> dict:
        """{role: active file name or None (not used)} -- what a job sheet records."""
        return {r: (None if self.is_unused(r) else self.display_name(r)) for r in ROLES}

    # ---- UI support ------------------------------------------------------
    def candidates(self, role: str):
        """Files in the config dir that look like this role's files: the
        fixed name's stem as a prefix (config.json, config_MIX.json, ...),
        plus the active file even if it is named otherwise."""
        stem = stem_of(role).lower()
        out = {}   # normcase -> on-disk spelling (Windows: pid.json IS PID.json)
        for p in self.cfg_dir.glob("*.json"):
            n = p.name
            if _RESERVED.match(n):
                continue
            if n.lower().startswith(stem):
                out[os.path.normcase(n)] = n
        if not self.is_unused(role):
            out.setdefault(os.path.normcase(self.name(role)), self.name(role))
        return sorted(out.values(), key=str.lower)

    def display_name(self, role: str) -> str:
        """The active file as spelled on disk ('' when not used)."""
        if self.is_unused(role):
            return ""
        n = self.name(role)
        for c in self.candidates(role):
            if os.path.normcase(c) == os.path.normcase(n):
                return c
        return n

    def jobs(self):
        """{job: {role: file or None}}: every job SHEET (exact, incl. not-used =
        None), plus files-only jobs found by suffix (config_MIX.json -> 'MIX')
        that have no sheet yet."""
        found = {}
        for role in ROLES:
            stem = stem_of(role)
            for n in self.candidates(role):
                s = Path(n).stem
                if s.lower().startswith(stem.lower() + "_"):
                    found.setdefault(s[len(stem) + 1:], {})[role] = n
        sheets = self.sheets()
        low = {k.lower() for k in sheets}
        for k in list(found):
            # files-only jobs: only a real setup (has a hardware config file),
            # so a renamed motor_mixer.json is not its own "job"
            if k.lower() in low or "config" not in found[k]:
                del found[k]
        found.update(sheets)
        return {k: found[k] for k in sorted(found, key=str.lower)}

    def snapshot(self):
        return {
            "roles": [
                {"role": r, "label": lbl, "default": d, "file": self.display_name(r),
                 "unused": self.is_unused(r), "required": r in REQUIRED,
                 "exists": (not self.is_unused(r)) and self.path(r).exists(),
                 "candidates": self.candidates(r)}
                for r, (d, lbl) in ROLES.items()
            ],
            "jobs": self.jobs(),
            "sheets": sorted(self.sheets().keys(), key=str.lower),
            "job": self.job,
        }
