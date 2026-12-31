"""Uniflac mirrors and optionally audits native FLACs, leaving the source untouched."""
import sys

sys.dont_write_bytecode = True
if sys.version_info < (3, 10):
    sys.exit("Python 3.10 or newer is required.")

import argparse
from contextlib import closing, contextmanager
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import threading
import tempfile
import time
import unicodedata
import uuid

try:
    from mutagen.flac import FLAC
except ImportError:
    FLAC = None

#=======================================================
#====================[State and audit cache]============
HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / ".uniflac_state.db"
LEGACY_DB = HERE / ".flac_sync_state.db"
AUDIT_VERSION = 2  # Bump this when the audit rules change.
WINDOWS = os.name == "nt"
#====================[Audio and artwork formats]============
DITHERS = ("none rectangular triangular triangular_hp lipshitz f_weighted "
           "modified_e_weighted improved_e_weighted shibata low_shibata high_shibata").split()
SIDECARS = {n + ext for n in ("cover", "folder", "front") for ext in (".jpg", ".png")}
# Keep playlists out of the probe list.
AUDIO_FORMATS = "flac,mp3,aac,mov,ogg,wav,aiff,asf,ape,wv,tta,mpc,mpc8,ac3,eac3,dts,dsf,matroska"
STOP = threading.Event()


#=======================================================
#====================[asciiii art]============
START_SCREEN = """╭────────────────────────────────────────────────────────────────╮
│                                                                │
│  ██╗   ██╗ ███╗   ██╗ ██╗ ███████╗ ██╗       █████╗   ██████╗  │
│  ██║   ██║ ████╗  ██║ ██║ ██╔════╝ ██║      ██╔══██╗ ██╔════╝  │
│  ██║   ██║ ██╔██╗ ██║ ██║ █████╗   ██║      ███████║ ██║       │
│  ██║   ██║ ██║╚██╗██║ ██║ ██╔══╝   ██║      ██╔══██║ ██║       │
│  ╚██████╔╝ ██║ ╚████║ ██║ ██║      ███████╗ ██║  ██║ ╚██████╗  │
│   ╚═════╝  ╚═╝  ╚═══╝ ╚═╝ ╚═╝      ╚══════╝ ╚═╝  ╚═╝  ╚═════╝  │
│                                                                │
╰────────────────────────────────────────────────────────────────╯

  [1] > convert folder of flacs to cd quality
  [2] > audit a folder
  [3] > about project
  [4] > exit"""

ABOUT = """╭─ ABOUT ────────────────────────────────────────────────────────╮
│  UNIFLAC - A small, no-frills script for one niche job:        │
│  keep untouched hi-res FLAC masters on a laptop (Folder A),    │
│  sync a lean CD-quality copy to a phone (Folder B).            │
│                                                                │
│  Cause god forbid my guy have the ears to hear them,           │
│  at least spiritually.                                         │
│                                                                │
│  DEFAULT RULES (Folder A stays strictly read-only)             │
│   - rate or depth below 16/44.1, or non-FLAC : rejected        │
│   - exactly 16-bit/44.1 kHz   : copied byte-for-byte           │
│   - higher rate or depth      : FLAC level 8 (libsoxr VHQ      │
│                                 + triangular_hp dither)        │
│   - Tags & cover art cloned via mutagen                        │
│   - SQLite state skips unchanged files on future runs          │
│                                                                │
│  AUDIT NOTE ([2] / --audit)                                    │
│   Report-only check for padded 24-bit audio, codec walls,      │
│   and intensity stereo. Always scans Folder A (dither in B     │
│   hides walls). Full-band encodes (MP3 V0, AAC 256+) can       │
│   still slip past any spectral check.                          │
│                                                                │
│  STACK                                                         │
│   Python 3.10+ | FFmpeg/ffprobe (libsoxr) | mutagen | SQLite   │
│   numpy (optional, loaded only for audits)                     │
│                                                                │
│  Tip: any argument skips this menu (try uniflac.py --help).    │
╰────────────────────────────────────────────────────────────────╯"""

ASCII_BOX = str.maketrans({
    **dict.fromkeys("╭╮╰╯╔╗╚╝", "+"),
    **dict.fromkeys("│║", "|"),
    **dict.fromkeys("─═", "-"),
    "█": "#",
})


def show_screen(text):
    try:
        # Catch unsupported characters before the terminal replaces them with '?'.
        text.encode(getattr(sys.stdout, "encoding", None) or "utf-8")
        print(text)
    except UnicodeEncodeError:
        print(text.translate(ASCII_BOX))


def start_screen():
    while True:
        show_screen(START_SCREEN)
        choice = input("\n  > ").strip()
        if choice in ("1", "2"):
            source = input("Folder A (source): ")
            if not source.strip():
                continue
            if choice == "2":
                return ["--audit-only", "--src=" + source]
            destination = input("Folder B (destination): ")
            if destination.strip():
                return ["--src=" + source, "--dst=" + destination]
        if choice == "3":
            show_screen(ABOUT)
        elif choice == "4":
            sys.exit(0)


#=======================================================
#====================[Command-line options]============
class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, "Error: " + message + "\n")


def arguments():
    p = Parser(description=__doc__, allow_abbrev=False,
               formatter_class=argparse.ArgumentDefaultsHelpFormatter, epilog=(
                   'Example: python uniflac.py --src "D:\\Music" --dst "E:\\CD" --dry-run. '
                   'To inspect sources only, run python uniflac.py --audit-only --src "D:\\Music". '
                   "A FLAC label confirms the format, not the recording's original quality. "
                   "FAKE FLAC means a .flac file contains a different audio codec. "
                   "NOT FLAC means the file is in a different format. "
                   "Processing or dither can hide zero padding. Audit results never change sync decisions. "
                   "The audit log is replaced on each run and includes cached results. "
                   "Try a dry run first. Keep the database and use one writer per destination. "
                   "Existing untracked files are conflicts. Directory links and file links are skipped. "
                   "Transcodes omit binary cue sheets. Copies preserve them. Text cue tags are retained. "
                   "A converted bit depth must be 16 or 24. No upsampling or bit padding. "
                   "Downmix uses FFmpeg's normalized stereo matrix and rejects detected overload. "
                   "Rejected paths append to rejected.log beside the database. "
                   "Exit codes are 0 for success including rejections, 1 for fatal errors, "
                   "and 2 for file errors."))
    add = p.add_argument
    add("--src", help="source folder (prompt if omitted)")
    add("--dst", help="destination folder (prompt if omitted)")
    add("--state-db", help=f"SQLite state file (otherwise {DEFAULT_DB})", default=argparse.SUPPRESS)
    add("--audit-log", help="UTF-8 audit report (otherwise audit.log beside the state file)")
    add("--log", help="append UTF-8 progress and summary to this file")
    add("--ffmpeg", help="FFmpeg executable, otherwise search PATH")
    add("--ffprobe", help="ffprobe executable, otherwise search PATH")
    #====================[Audio defaults]============
    add("--min-rate", type=int, default=44100, help="reject lower sample rates in Hz")
    add("--min-bits", type=int, default=16, help="reject lower bit depths")
    add("--target-rate", type=int, default=44100, help="maximum output rate in Hz")
    add("--target-bits", type=int, choices=(16, 24), default=16, help="maximum output depth")
    add("--compression", type=int, choices=range(9), default=8, help="FLAC compression level")
    add("--resampler", choices=("soxr", "swr"), default="soxr", help="rate converter")
    add("--precision", type=int, default=28, help="soxr precision in bits (15-33)")
    add("--dither", choices=DITHERS, default="triangular_hp", help="FFmpeg dither method")
    add("--workers", type=int, default=max(1, (os.cpu_count() or 1) - 1), help="parallel files")
    for name, desc in [
        ("setup", "check dependencies only and offer installation interactively"),
        ("audit", "check source FLACs for spectral cutoffs and exact bit padding during sync"),
        ("audit-only", "audit source FLACs without syncing or pruning, no --dst required"),
        ("re-audit", "ignore the audit cache, requires --audit or --audit-only"),
        ("dry-run", "show planned actions without writes, cleanup or deletion"),
        ("prune", "list orphans and ask before deleting tracked outputs (TTY only)"),
        ("retry-rejected", "inspect unchanged rejections again"),
        ("verify-hash", "compare source SHA-256 instead of size and timestamp"),
        ("verify-decode", "decode sources and outputs fully, including unchanged successes"),
        ("strip-replaygain", "remove ReplayGain comments even on copies"),
        ("downmix-stereo", "mix sources with more than two channels to stereo"),
        ("copy-sidecars", "mirror cover, folder and front JPG/PNG files"),
        ("quiet", "suppress routine file progress"),
    ]:
        add("--" + name, action="store_true", help=desc)
    args = sys.argv[1:]
    if not args:
        if not interactive():
            p.print_help()
            p.exit(1)
        try:
            args = start_screen()
        except (EOFError, KeyboardInterrupt):
            p.exit(0)
    a = p.parse_args(args)
    a.audit = a.audit or a.audit_only
    if a.audit_only and a.prune:
        p.error("--audit-only cannot be used with --prune")
    if a.re_audit and not a.audit:
        p.error("--re-audit requires --audit or --audit-only")
    if not (1 <= a.min_rate <= a.target_rate <= 655350 and
            4 <= a.min_bits <= a.target_bits and 15 <= a.precision <= 33 and a.workers > 0):
        p.error("Require 1 <= min-rate <= target-rate <= 655350, 4 <= min-bits <= "
                "target-bits, precision 15-33, workers >= 1.")
    return a


def interactive():
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if WINDOWS and sys.stdin is sys.__stdin__:
        # On Windows, isatty() can return True for NUL.
        import ctypes
        import msvcrt
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
        mode = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    return True


def yes(question):
    if interactive():
        try:
            return input(question + " [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            pass
    return False


def run(*args):
    env = os.environ.copy()
    env.pop("FFREPORT", None)
    proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          encoding="utf-8", errors="replace", env=env)
    if proc.returncode:
        raise ValueError(proc.stderr.strip()[-800:] or f"{args[0]} exited {proc.returncode}")
    return proc.stdout, proc.stderr


#====================[Dependency setup]============
def dependencies(a):
    a.ffmpeg = shutil.which(a.ffmpeg or "ffmpeg")
    a.ffprobe = shutil.which(a.ffprobe or "ffprobe")
    problems = []
    if not a.ffmpeg or not a.ffprobe:
        problems.append("Both ffmpeg and ffprobe are required.")
    if a.ffmpeg:
        line = run(a.ffmpeg, "-version")[0].splitlines()[0]
        print(line)
        version = re.match(r"ffmpeg version (\d+)\.(\d+)(?:\.\d+)?(?:[- ]|$)", line)
        if not version or tuple(map(int, version.groups())) < (9, 1):
            print("Warning: older or unknown FFmpeg version. Version 9.1 is recommended.")
        if "--enable-libsoxr" not in "".join(run(a.ffmpeg, "-buildconf")):
            if a.resampler == "soxr" and not a.audit_only:
                problems.append("libsoxr missing. Install a full build or use --resampler swr.")
            elif not a.audit_only:
                print("Warning: libsoxr missing, using swr.")
    if a.ffprobe:
        run(a.ffprobe, "-version")
    install = a.setup and not a.dry_run
    if problems and a.setup:
        if WINDOWS:
            cmd = ["winget", "install", "--id", "Gyan.FFmpeg", "-e"]
            print(" ".join(cmd))
            if install and shutil.which("winget") and yes("Install FFmpeg using winget?"):
                subprocess.run(cmd, check=True)
                print("Restart your terminal and run --setup again.")
        else:
            print("brew install ffmpeg-full" if sys.platform == "darwin"
                  else "sudo apt install ffmpeg")
    missing = ["Mutagen"] if FLAC is None else []
    if a.audit:
        global np
        try:
            import numpy as np
        except ImportError:
            missing.append("NumPy")
    elif a.setup:
        from importlib.util import find_spec
        if find_spec("numpy") is None:
            missing.append("NumPy")
    if missing:
        cmd = [sys.executable, "-m", "pip", "install", "-r", str(HERE / "requirements.txt")]
        if install and yes("Run " + subprocess.list2cmdline(cmd) + "?"):
            subprocess.run(cmd, check=True)
        else:
            problems.append(", ".join(missing) + " missing. Run python -m pip install -r requirements.txt")
    if problems:
        raise ValueError(" ".join(problems))
    if a.setup:
        print("Dependency checks complete.")


#=======================================================
#====================[Folder and file safety]============
def folder(value, label):
    if not value and interactive():
        value = input(label + " folder: ")
    value = (value or "").strip().strip("\"'").strip()
    if not value:
        raise ValueError(label + " folder is required.")
    return Path(value).expanduser().resolve()


def key(path):
    name = unicodedata.normalize("NFC", str(path)).casefold()
    if WINDOWS:
        if name.startswith("\\\\?\\unc\\"):
            return "\\\\" + name[8:]
        name = name.removeprefix("\\\\?\\")
    return name


def inside(path, root):
    return any(key(p) == key(root) for p in (path, *path.parents))


def linked(s):
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & 0x400)


def file_stat(path):
    try:
        s = path.lstat()
    except FileNotFoundError:
        return None
    if linked(s) or not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        raise ValueError(f"Unsafe link or non-regular file: {path}")
    return s


def validate(a):
    a.src = folder(a.src, "Source")
    a.dst = folder(a.dst, "Destination") if a.dst or not a.audit_only else None
    if not a.src.is_dir() or not os.access(a.src, os.R_OK):
        raise ValueError("Source must be an existing readable directory.")
    with os.scandir(a.src):
        pass
    if not a.audit_only and a.dst.exists() and not a.dst.is_dir():
        raise ValueError("Destination must be a directory.")
    if a.dst and (inside(a.src, a.dst) or inside(a.dst, a.src)):
        raise ValueError("Source and destination must be separate, non-nested directories.")
    a.db = Path(getattr(a, "state_db", DEFAULT_DB)).expanduser().resolve()
    a.migrate = not hasattr(a, "state_db") and not a.db.exists() and LEGACY_DB.exists()
    a.reject = a.db.with_name("rejected.log")
    a.log = Path(a.log).expanduser().resolve() if a.log else None
    a.audit_log = (Path(a.audit_log).expanduser().resolve() if a.audit_log
                   else a.db.with_name("audit.log") if a.audit else None)
    if a.audit_log and (key(a.audit_log) in (key(LEGACY_DB), key(DEFAULT_DB)) or
                        a.audit_log.suffix.lower() == ".flac" or a.audit_log.name.lower() in SIDECARS):
        raise ValueError("Audit report would overwrite media or state.")
    a.reserved = set()
    paths = [a.db, a.reject, a.log, a.audit_log]
    if a.migrate:
        paths.append(LEGACY_DB)
    for path in [*paths, *(Path(str(a.db) + s) for s in ("-journal", "-wal", "-shm"))]:
        if path is None:
            continue
        if inside(path.resolve(), a.src) or key(path) in a.reserved or path == a.dst:
            raise ValueError(f"Unsafe or overlapping database/log path: {path}")
        if a.dst and inside(path, a.dst) and (a.audit_only or path.suffix.lower() == ".flac"
                                              or path.name.lower() in SIDECARS):
            raise ValueError(f"Database/log would overlap media: {path}")
        file_stat(path)
        a.reserved.add(key(path))
    a.roots = tuple(os.path.normcase(str(p)) for p in (a.src, a.dst) if p is not None)
    fields = ("min_rate", "min_bits", "target_rate", "target_bits", "compression",
              "resampler", "precision", "dither", "strip_replaygain", "downmix_stereo")
    a.fingerprint = hashlib.sha256(json.dumps([getattr(a, k) for k in fields]).encode()).hexdigest()


#=======================================================
#====================[SQLite state and migration]============
def readonly(path):
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("Cannot safely read an active or unrecovered database.")
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def migrate(a):
    # Finish the backup before putting the new database in place.
    with tempfile.NamedTemporaryFile(dir=a.db.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        with closing(readonly(LEGACY_DB)) as old, closing(sqlite3.connect(temp)) as new:
            old.backup(new)
        if WINDOWS:
            temp.rename(a.db)
        else:
            os.link(temp, a.db)
    finally:
        temp.unlink(missing_ok=True)
    print(f"Copied {LEGACY_DB} to {a.db}. Kept the original database.")


def database(a):
    if a.migrate and not a.dry_run:
        migrate(a)
    if a.dry_run and (a.migrate or a.db.exists()):
        db = readonly(LEGACY_DB if a.migrate else a.db)
    elif a.dry_run:
        db = sqlite3.connect(":memory:")
    else:
        a.db.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(a.db)
    db.row_factory = sqlite3.Row
    if not a.dry_run and not a.audit_only:
        db.execute("""CREATE TABLE IF NOT EXISTS files (
            src TEXT, dst TEXT, path TEXT, size INTEGER, mtime_ns INTEGER, sha256 TEXT,
            rate INTEGER, bits INTEGER, status TEXT, reason TEXT, dest_size INTEGER,
            dest_id TEXT, fingerprint TEXT, updated_at TEXT, PRIMARY KEY(src,dst,path))""")
        db.execute("CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY, token TEXT)")
        db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (uuid.uuid4().hex,))
        db.commit()
        token = db.execute("SELECT token FROM identity").fetchone()[0]
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValueError("Invalid database identity.")
        a.prefix = ".uniflac-" + token + "-"
    if a.audit and not a.dry_run:
        db.execute("""CREATE TABLE IF NOT EXISTS audit (
            src TEXT, path TEXT, size INTEGER, mtime_ns INTEGER, sha256 TEXT,
            audit_version INTEGER, audit_verdict TEXT, audit_cutoff_hz INTEGER,
            audit_padded_24bit INTEGER, audit_reasons TEXT, audit_at TEXT,
            PRIMARY KEY(src,path))""")
    a.tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return db


@dataclass
class Result:
    status: str = "ERROR"
    reason: str = ""
    size: int = 0
    mtime: int = 0
    sha: str | None = None
    rate: int | None = None
    bits: int | None = None
    dest_size: int | None = None
    dest_id: str | None = None
    replaygain: bool = False
    surround: bool = False
    warning: str = ""
    overload: bool = False


class OverloadError(ValueError):
    pass


def record(db, a, rel, r):
    # A rejected source can still have an old output to prune.
    db.execute("""INSERT OR REPLACE INTO files VALUES
               (?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
               (*a.roots, rel, r.size, r.mtime, r.sha, r.rate, r.bits, r.status, r.reason,
                r.dest_size, r.dest_id, a.fingerprint))
    db.commit()


#=======================================================
#====================[File discovery and cleanup]============
def walk(root, errors):
    todo = [root]
    while todo:
        directory = todo.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        s = entry.stat(follow_symlinks=False)
                        if linked(s):
                            continue
                        if stat.S_ISDIR(s.st_mode):
                            todo.append(Path(entry.path))
                        elif stat.S_ISREG(s.st_mode):
                            yield Path(entry.path), s
                    except OSError as exc:
                        errors.append(str(exc))
        except OSError as exc:
            errors.append(str(exc))


def clean_stale(a, report):
    if not a.dst.exists():
        return
    errors = []
    pattern = re.compile(r"\.(uniflac|flacsync)" + re.escape(a.prefix.removeprefix(".uniflac"))
                         + r"[0-9a-f]{32}\.\1\.tmp\.flac")
    cutoff = time.time() - 86400  # Leave the last 24 hours alone.
    for p, s in walk(a.dst, errors):
        if pattern.fullmatch(p.name) and s.st_mtime < cutoff:
            try:
                if (current := file_stat(p)) and current.st_mtime < cutoff:
                    remove_temp(p)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
    for msg in errors:
        report("Warning during temporary file cleanup: " + msg)


def destination(a, rel):
    # Even a saved path can now point through a directory link.
    path = Path(rel)
    if path.anchor or ".." in path.parts or not path.name:
        raise ValueError("Invalid relative path")
    if WINDOWS and any(re.search(r'[<>:"|?*\x00-\x1f]|[. ]$', n) or
                       (os.path.isreserved(n) if hasattr(os.path, "isreserved") else Path(n).is_reserved())
                       for n in path.parts):
        raise ValueError("Invalid Windows filename")
    out = a.dst / path
    if key(out) in a.reserved:
        raise ValueError("Reserved database/log path")
    directory = a.dst
    for part in ("", *path.parts[:-1]):
        directory /= part
        try:
            s = directory.lstat()
        except FileNotFoundError:
            break
        if linked(s) or not stat.S_ISDIR(s.st_mode):
            raise ValueError(f"Unsafe destination directory: {directory}")
    if not inside(out.parent.resolve(), a.dst):
        raise ValueError("Destination escapes its root")
    return out


def identity(s):
    return f"{s.st_dev}:{s.st_ino}"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def media_path(path):
    name = str(path)
    if not WINDOWS or name.startswith("\\\\?\\"):
        return name
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


#=======================================================
#====================[Audio format checks]============
class FormatMismatch(ValueError):
    def __init__(self, verdict, reason):
        super().__init__(reason)
        self.verdict = verdict


def inspect(a, path):
    try:
        stdout, _ = run(a.ffprobe, "-v", "error", "-protocol_whitelist", "file",
                        "-format_whitelist", AUDIO_FORMATS, "-select_streams", "a:0",
                        "-show_entries", "format=format_name:stream=codec_name,sample_rate,"
                        "bits_per_raw_sample,channels,duration", "-of", "json", media_path(path))
        probe = json.loads(stdout)
    except ValueError as exc:
        raise ValueError("Could not identify the file. It may be damaged or unsupported.") from exc

    container = probe.get("format", {}).get("format_name", "").split(",")[0]
    streams = probe.get("streams", [])
    stream = streams[0] if streams else {}
    codec = stream.get("codec_name")
    name = {"mov": "MP4/M4A", "ogg": "Ogg", "matroska": "Matroska"}.get(container, container.upper())
    if codec and codec != "flac" and stream.get("channels", 0) > 0:
        kind = "PCM" if codec.startswith("pcm_") else codec.upper()
        detail = f" ({name})" if name and name != kind else ""
        raise FormatMismatch("FAKE_FLAC", f"This file contains {kind} audio{detail}, not FLAC.")
    if container and container != "flac":
        if codec == "flac":
            raise FormatMismatch("NOT_FLAC", f"This {name} file contains FLAC audio, but is not a native FLAC file.")
        raise FormatMismatch("NOT_FLAC", f"This is a {name} file with no identifiable FLAC audio.")
    if codec != "flac":
        raise ValueError("No readable audio stream was found.")
    audio = FLAC(path)
    def number(field, fallback):
        value = stream.get(field)
        return int(value) if str(value).isdigit() and int(value) else fallback
    rate = number("sample_rate", audio.info.sample_rate)
    bits = number("bits_per_raw_sample", audio.info.bits_per_sample)
    channels = number("channels", audio.info.channels)
    duration = float(stream.get("duration") or audio.info.length)
    if min(rate, bits, channels, duration) <= 0:
        raise ValueError("Missing audio properties or duration")
    return audio, rate, bits, channels, duration


def decode(a, path):
    run(a.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
        "-f", "flac", "-i", media_path(path), "-map", "0:a:0", "-vn", "-f", "null", "-")


#====================[Resampling and downmixing]============
def transcode(a, source, tmp, rate, bits, change_rate, downmix):
    if bits not in (16, 24):
        raise ValueError(f"Cannot encode {bits}-bit FLAC without changing bit depth")
    convert = []
    if change_rate:
        convert.append(str(rate))
        if a.resampler == "soxr":
            convert += ["resampler=soxr", f"precision={a.precision}"]
    filters = []
    if downmix:
        # Measure peaks before integer conversion can hide clipping.
        convert += ["ochl=stereo", "rematrix_maxval=1", "osf=dblp"]
        filters += ["aresample=" + ":".join(convert),
                    "astats=measure_perchannel=none:measure_overall=Peak_level"]
        convert = []
    convert += ["osf=s16"] if bits == 16 else ["osf=s32", "output_sample_bits=24"]
    convert.append("dither_method=" + ("0" if a.dither == "none" else a.dither))
    filters.append("aresample=" + ":".join(convert))
    _, log = run(a.ffmpeg, "-nostdin", "-y", "-nostats", "-v", "info" if downmix else "error",
                 "-xerror", "-f", "flac", "-i", media_path(source), "-map", "0:a:0", "-vn",
                 "-map_metadata", "-1", "-af", ",".join(filters), "-c:a", "flac",
                 "-bits_per_raw_sample", str(bits), "-compression_level", str(a.compression),
                 media_path(tmp))
    if downmix:
        peaks = [float(x) for x in re.findall(r"\[Parsed_astats_[^\]]+\] Peak level dB: (\S+)", log)]
        if not peaks or any(map(math.isnan, peaks)):
            raise ValueError("Could not verify stereo peak")
        if max(peaks) > 0:
            raise OverloadError("Stereo peak exceeds full scale")


def replay(key):
    return key.upper().startswith("REPLAYGAIN_")


#====================[Metadata and output checks]============
def render(a, source, tmp, r, info, plan):
    audio, _, _, channels, duration = info
    rate, bits, downmix = plan
    tags = [(k, v) for k, v in (audio.tags or [])
            if not (a.strip_replaygain and replay(k))
            and not (downmix and k.upper() == "WAVEFORMATEXTENSIBLE_CHANNEL_MASK")]
    if r.status == "COPIED":
        shutil.copy2(source, tmp)
    else:
        transcode(a, source, tmp, rate, bits, rate != r.rate, downmix)
    if r.status == "TRANSCODED" or tags != list(audio.tags or []):
        tmp.chmod(tmp.stat().st_mode | stat.S_IWUSR)
        output = FLAC(tmp)
        if output.tags is None:
            output.add_tags()
        output.tags[:] = tags
        output.clear_pictures()
        for pic in audio.pictures:
            output.add_picture(pic)
        output.save()
    out, hz, depth, count, seconds = inspect(a, tmp)
    if (hz, depth, count) != (rate, bits, 2 if downmix else channels) or abs(seconds - duration) > 0.1:
        raise ValueError(f"Output verification failed: {hz} Hz, {depth} bits, {count} ch, {seconds}s")
    if list(out.tags or []) != tags or [p.write() for p in out.pictures] != [p.write() for p in audio.pictures]:
        raise ValueError("Output tags or artwork differ")
    if a.verify_decode:
        decode(a, tmp)


def remove_temp(path):
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if WINDOWS and file_stat(path):
            path.chmod(stat.S_IWRITE)
            path.unlink()
        else:
            raise


#====================[Safe output replacement]============
def publish(a, rel, tmp, previous):
    out = destination(a, rel)
    current = file_stat(out)
    if previous is None:
        # Fail if another file appeared while we were converting.
        with out.open("xb") as f:
            reservation = os.fstat(f.fileno())
        try:
            os.replace(tmp, out)
        except BaseException:
            if (s := file_stat(out)) and os.path.samestat(s, reservation):
                out.unlink()
            raise
    else:
        if not current or not os.path.samestat(previous, current):
            raise ValueError("Destination changed while processing")
        os.replace(tmp, out)
    return out.stat()


#=======================================================
#====================[Incremental sync]============
def process(a, rel, old, collision):
    r = Result()
    if old:
        r.dest_size, r.dest_id = old["dest_size"], old["dest_id"]
    try:
        if STOP.is_set():
            raise InterruptedError()
        if collision:
            raise ValueError("Destination name collision")
        source = a.src / rel
        sidecar = source.suffix.lower() != ".flac"
        out = destination(a, rel)
        previous = file_stat(out)
        if previous and (r.dest_id is None or r.dest_id != identity(previous)):
            raise ValueError("Conflict: existing output not owned by this library")
        if not previous:
            r.dest_size = r.dest_id = None
        s = source.lstat()
        if linked(s) or not stat.S_ISREG(s.st_mode):
            raise ValueError("Source is no longer a regular file")
        r.size, r.mtime = s.st_size, s.st_mtime_ns
        if a.verify_hash:
            r.sha = digest(source)
        if old and (sidecar or old["fingerprint"] == a.fingerprint):
            same = (old["sha256"] == r.sha if a.verify_hash else
                    (old["size"], old["mtime_ns"]) == (r.size, r.mtime))
            if same and old["status"] == "REJECTED" and not a.retry_rejected:
                r.status = "SKIPPED"
                return r
            if (same and old["status"] in ("COPIED", "TRANSCODED")
                    and previous and previous.st_size == r.dest_size):
                if not a.verify_decode or sidecar:
                    r.status = "SKIPPED"
                    return r
                try:
                    decode(a, source)
                except ValueError as exc:
                    r.status, r.reason = "REJECTED", str(exc)
                    r.rate, r.bits = old["rate"], old["bits"]
                    return r
                try:
                    decode(a, out)
                    r.status = "SKIPPED"
                    return r
                except ValueError:
                    pass  # Rebuild the damaged copy below.
        r.status = "COPIED"
        if not sidecar:
            try:
                info = inspect(a, source)
                audio, r.rate, r.bits, channels, _ = info
                if r.rate < a.min_rate or r.bits < a.min_bits:
                    raise ValueError(f"Below minimum: {r.rate} Hz / {r.bits} bits")
                if a.verify_decode:
                    decode(a, source)
            except Exception as exc:
                r.status, r.reason = "REJECTED", str(exc)
                return r
            r.surround = channels > 2
            r.replaygain = not a.strip_replaygain and any(replay(k) for k, _ in audio.tags or [])
            downmix = r.surround and a.downmix_stereo
            rate, bits = min(r.rate, a.target_rate), min(r.bits, a.target_bits)
            if downmix or (rate, bits) != (r.rate, r.bits):
                r.status = "TRANSCODED"
                if audio.cuesheet is not None:
                    r.warning = "Embedded binary CUESHEET omitted on transcode"
                if bits not in (16, 24):
                    raise ValueError(f"Cannot transcode at {bits} bits without padding or extra reduction")
        if STOP.is_set():
            raise InterruptedError()
        if a.dry_run:
            return r
        out.parent.mkdir(parents=True, exist_ok=True)
        destination(a, rel)
        tmp = out.with_name(a.prefix + uuid.uuid4().hex + ".uniflac.tmp.flac")
        tmp.touch(exist_ok=False)
        try:
            if sidecar:
                shutil.copy2(source, tmp)
                if tmp.stat().st_size != r.size:
                    raise ValueError("Incomplete sidecar copy")
            else:
                render(a, source, tmp, r, info, (rate, bits, downmix))
            now = source.stat()
            if not os.path.samestat(s, now) or (r.size, r.mtime) != (now.st_size, now.st_mtime_ns):
                raise ValueError("Source changed during processing")
            if STOP.is_set():
                raise InterruptedError()
            final = publish(a, rel, tmp, previous)
            r.dest_size, r.dest_id = final.st_size, identity(final)
        finally:
            remove_temp(tmp)
    except Exception as exc:
        r.overload = isinstance(exc, OverloadError)
        r.status, r.reason = "ERROR", str(exc) or type(exc).__name__
    return r


#=======================================================
#====================[Audit window and overlap]============
NFFT = 8192
HOP = NFFT // 2


@contextmanager
def pcm(a, path, fmt, *seek):
    cmd = [a.ffmpeg, "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
           *seek, "-f", "flac", "-i", media_path(path), "-map", "0:a:0", "-vn",
           "-f", fmt, "pipe:1"]
    env = os.environ.copy()
    env.pop("FFREPORT", None)
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, env=env) as proc:
        try:
            yield proc
        finally:
            # The padding check can stop before FFmpeg finishes.
            if proc.poll() is None:
                proc.terminate()


#====================[Bit depth and zero padding]============
def padding(a, path, bits, channels, samples):
    if bits <= 16:
        return None
    combined = total = 0
    with pcm(a, path, "s32le") as proc:
        while block := proc.stdout.read(256 * 1024):
            if STOP.is_set():
                raise InterruptedError()
            total += len(block)
            # FFmpeg puts the original bits at the high end of each 32-bit sample.
            combined |= int(np.bitwise_or.reduce(np.frombuffer(block, "<u4")))
            if combined & (0xff if bits == 32 else 0xffff):
                return None
        if proc.wait() or total != samples * channels * 4:
            raise ValueError("Incomplete integer decode")
        if not combined:
            return None
    return 24 if combined & 0xffff else 16


#====================[Sample positions and duration]============
def chunks(a, path, rate, channels, samples):
    full = samples < 60 * rate
    length = samples if full else 20 * rate
    starts = [0] if full else [round(samples * f) - 10 * rate for f in (.2, .5, .8)]
    for start in starts:
        seek = () if full else ("-ss", f"{start / rate:.9f}", "-t", "20")
        data = np.empty((length, min(channels, 2)), dtype=np.float32)
        pos = 0
        with pcm(a, path, "f32le", *seek) as proc:
            while block := proc.stdout.read(32768 * channels * 4):
                if STOP.is_set():
                    raise InterruptedError()
                x = np.frombuffer(block, "<f4").reshape(-1, channels)
                data[pos:pos + len(x)] = x[:, :2]
                pos += len(x)
            if proc.wait() or pos != length:
                raise ValueError(f"Incomplete spectral decode ({pos}/{length} samples)")
        yield data


#====================[Active audio frames]============
def spectrum(parts):
    window = np.hanning(NFFT)
    frames = []
    peak = 0
    for x in parts:
        if len(x) < NFFT:
            continue
        view = np.lib.stride_tricks.sliding_window_view(x, NFFT, axis=0)[::HOP]
        # Measure channels separately so opposite phases don't cancel out.
        power = np.einsum("ijk,ijk->i", view, view, dtype=np.float64) / (NFFT * x.shape[1])
        peak = max(peak, power.max())
        frames.append((view, power))
    threshold = max(10 ** (-55 / 10), peak * 1e-4)  # Above -55 dBFS and within 40 dB of peak.
    sums = np.zeros((3, NFFT // 2 + 1))
    count = 0
    for view, power in frames:
        active = np.flatnonzero(power > threshold)
        count += len(active)
        for i in range(0, len(active), 32):
            if STOP.is_set():
                raise InterruptedError()
            batch = view[active[i:i + 32]]
            fft = np.fft.rfft(batch * window, axis=-1) * (2 / window.sum())
            left, right = fft[:, 0], fft[:, -1]
            for acc, z in zip(sums, ((left + right) / 2, left, right)):
                acc += (np.abs(z) ** 2).sum(axis=0)
    return sums / max(1, count), count


#====================[Stereo width]============
def stereo_note(freq, powers, cutoff):
    def width(lo, hi):
        mid, left, right = powers[:, (freq >= lo) & (freq < hi)].sum(axis=1)
        side = (left + right) / 2 - mid
        corr = (2 * mid - (left + right) / 2) / max(math.sqrt(left * right), 1e-25)
        return corr, side / max(mid, 1e-25), mid

    corr, ratio, energy = width(1000, 6000)
    if corr > .9 or ratio < .05 or energy < 1e-8:
        return ""
    limit = min(cutoff, 20000)
    for low in range(12000, limit - 999, 2000):
        c, r, level = width(low, min(low + 2000, limit))
        if level > 1e-9 and c > .98 and r < min(.01, ratio / 10):
            return f". Stereo width collapses above {low / 1000:g} kHz (supporting evidence only)"
    return ""


#====================[Cutoff detection]============
def spectral_verdict(rate, bits, powers, count):
    if not count:
        return "NO_VERDICT", None, "No complete active frames"
    freq = np.fft.rfftfreq(NFFT, 1 / rate)
    db = 10 * np.log10(np.maximum(powers[0], 1e-30))
    nyq = rate / 2
    audible = max(-95, np.percentile(db[1:], 90) - 45)
    reaches = np.median(db[(freq >= .95 * nyq) & (freq < .995 * nyq)]) > audible
    high = np.flatnonzero((freq >= 21000) & (db > audible))
    if count < 20 and len(high) < 10:
        return "NO_VERDICT", None, f"Too little signal ({count} active frames)"

    # Compare 250 Hz bands centered 500 Hz apart.
    span = max(1, round(125 * NFFT / rate))
    start = 8 * span
    end = len(db) - max(5 * span, math.ceil(750 * NFFT / rate))
    if end <= start:
        return "NO_VERDICT", None, "Insufficient bandwidth to measure a cutoff"
    med = np.median(np.lib.stride_tricks.sliding_window_view(db, 2 * span + 1), axis=1)
    idx = np.arange(end - 1, start - 1, -1)
    before = med[idx - 3 * span]
    drops = before - med[idx + span]
    # Check farther below the cutoff to rule out isolated tones.
    walls = np.flatnonzero((drops > 20) & (before > audible) & (med[idx - 7 * span] > audible))
    if len(walls):
        first = walls[0]
        nearby = walls[walls < first + 4 * span]
        j = nearby[np.argmax(drops[nearby])]
        i = idx[j]
        cutoff = round(float(freq[i]))
        floor = np.median(db[(freq >= cutoff + 500) & (freq < nyq - 25)])
        # With an 8192-sample Hann window, 16-bit dither measured about
        # -128 dB/bin in mono and -131 in stereo. Float32 limits the 32-bit check.
        silence = max(-201, -132 - 6.02 * (bits - 16))
        reason = f"{drops[j]:.1f} dB drop near {cutoff} Hz, upper median {floor:.1f} dB/bin"
        if floor > silence:
            return "NO_VERDICT", cutoff, reason + ". Noise or dither above cutoff"
        if any(abs(cutoff - hz) < 850 and nyq >= hz + 1000 for hz in (22050, 24000)):
            reason += ". Possible upsampling from a lower sample rate"
        elif any(abs(cutoff - hz) < 850 for hz in (16000, 19000, 20000)):
            reason += ". Possible lossy low-pass cutoff"
        else:
            reason += ". Possible bandwidth limitation"
        return "SUSPECT", cutoff, reason + stereo_note(freq, powers, cutoff)
    if reaches:
        return "NO_TRANSCODE_FOUND", None, "Content near Nyquist, no sharp wall. Authenticity unverified"
    return "NO_VERDICT", None, "Ambiguous bandwidth or gradual roll-off"


#=======================================================
#====================[Audit results and cache]============
@dataclass
class Audit:
    verdict: str
    cutoff: int | None
    padded: bool
    reasons: str
    cached: bool = False
    size: int = 0
    mtime: int = 0
    sha: str | None = None


def audit_file(a, rel, old):
    problem = "Could not read this file. Check that it is accessible."
    try:
        if STOP.is_set():
            raise InterruptedError()
        path = a.src / rel
        s = path.lstat()
        if linked(s) or not stat.S_ISREG(s.st_mode):
            raise ValueError("Source is no longer a regular file")
        sha = digest(path) if a.verify_hash else None
        if old and not a.re_audit and old["audit_version"] == AUDIT_VERSION:
            same = (old["sha256"] == sha if a.verify_hash else
                    (s.st_size, s.st_mtime_ns) == (old["size"], old["mtime_ns"]))
            if same:
                return Audit(old["audit_verdict"], old["audit_cutoff_hz"],
                             bool(old["audit_padded_24bit"]), old["audit_reasons"], True)
        problem = "Could not identify the format. The file may be damaged or unsupported."
        try:
            audio, rate, bits, channels, duration = inspect(a, path)
        except FormatMismatch as exc:
            verdict, cutoff, depth, why = exc.verdict, None, None, str(exc)
        else:
            problem = "The file has a FLAC header, but the audio could not be decoded completely."
            samples = audio.info.total_samples or round(duration * rate)
            depth = padding(a, path, bits, channels, samples)
            powers, count = spectrum(chunks(a, path, rate, channels, samples))
            problem = "Could not finish analyzing this recording."
            verdict, cutoff, why = spectral_verdict(rate, depth or bits, powers, count)
            if depth:
                why += f". EXACT_PADDED_BIT_DEPTH: {depth} effective bits in {bits}-bit source"
        problem = "The file changed during the audit. Run the audit again."
        now = path.lstat()
        if not os.path.samestat(s, now) or (s.st_size, s.st_mtime_ns) != (now.st_size, now.st_mtime_ns):
            raise ValueError("Source changed during audit")
        return Audit(verdict, cutoff, bool(depth), why, False, s.st_size, s.st_mtime_ns, sha)
    except PermissionError:
        return Audit("ERROR", None, False, "Permission denied. Check that you can open this file.")
    except Exception:
        return Audit("ERROR", None, False, problem)


def record_audit(db, a, rel, result):
    if a.dry_run or result.cached:
        return
    with db:
        if result.verdict == "ERROR":
            # Retry next time instead of showing the old verdict.
            db.execute("DELETE FROM audit WHERE src=? AND path=?", (a.roots[0], rel))
        else:
            db.execute("""INSERT OR REPLACE INTO audit
                (src,path,size,mtime_ns,sha256,audit_version,audit_verdict,audit_cutoff_hz,
                 audit_padded_24bit,audit_reasons,audit_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                (a.roots[0], rel, result.size, result.mtime, result.sha, AUDIT_VERSION,
                 result.verdict, result.cutoff, result.padded, result.reasons))


#====================[Audit report]============
def quality_reason(result):
    """Use the same categories for individual tracks and the folder totals."""
    if result.verdict == "SUSPECT":
        if "upsampling" in result.reasons:
            return "Possible upsampling"
        if "lossy" in result.reasons:
            return "Possible lossy source"
        return "Other sharp cutoff"
    if result.verdict == "NO_VERDICT":
        if result.cutoff:
            return "Noise above the cutoff"
        if "frames" in result.reasons:
            return "Too little audible material"
        return "Ambiguous frequency range"
    return None


def audit_line(rel, result):
    label = {"FAKE_FLAC": "FAKE FLAC", "NOT_FLAC": "NOT FLAC",
             "ERROR": "UNREADABLE"}.get(result.verdict, "FLAC")
    detail, _, padding_info = result.reasons.partition(". EXACT_PADDED_BIT_DEPTH: ")
    category = quality_reason(result)
    if result.verdict == "NO_TRANSCODE_FOUND":
        detail = "No obvious signs of a lossy source."
    elif result.verdict == "SUSPECT":
        if category == "Possible upsampling":
            reason = "The original recording may have had a lower sample rate."
        elif category == "Possible lossy source":
            reason = "The original may have been a lossy file such as MP3 or AAC."
        else:
            reason = "The original recording may have had limited high frequencies."
        if "Stereo width collapses" in detail:
            reason += " The high frequencies also sound nearly mono."
        detail = f"Sharp cutoff near {result.cutoff:,} Hz. {reason}"
    elif result.verdict == "NO_VERDICT":
        if category == "Noise above the cutoff":
            detail = f"Noise above {result.cutoff:,} Hz makes the cutoff inconclusive."
        elif category == "Too little audible material":
            detail = "Too little audible material to judge the original quality."
        else:
            detail = "The original quality is unclear."
    if result.padded:
        match = re.match(r"(\d+) effective bits in (\d+)-bit", padding_info)
        message = (f"{match[1]}-bit audio stored as {match[2]}-bit with zero padding."
                   if match else "Zero padding detected.")
        detail = message if result.verdict == "NO_TRANSCODE_FOUND" else message + " " + detail
    return f"[{label}] {rel} | {detail}".replace("\t", " ").replace("\r", " ").replace("\n", " ")


def audit_summary(results):
    totals = Counter(r.verdict for r in results.values())
    native = totals["SUSPECT"] + totals["NO_TRANSCODE_FOUND"] + totals["NO_VERDICT"]
    count = len(results)
    lines = [
        f"Audit totals ({count} {'file' if count == 1 else 'files'} checked)",
        f"  FLAC: {native} | Fake FLAC: {totals['FAKE_FLAC']} | "
        f"Not FLAC: {totals['NOT_FLAC']} | Unreadable: {totals['ERROR']}",
    ]
    if native:
        lines += ["", "Original quality of FLAC files",
                  f"  No obvious signs of a lossy source: {totals['NO_TRANSCODE_FOUND']}"]
        for verdict, title in (("SUSPECT", "Suspicious cutoffs"),
                               ("NO_VERDICT", "Original quality unclear")):
            lines.append(f"  {title}: {totals[verdict]}")
            reasons = Counter(quality_reason(r) for r in results.values() if r.verdict == verdict)
            for reason, number in sorted(reasons.items()):
                lines.append(f"    - {reason}: {number}")
        padded = sum(r.padded for r in results.values())
        lines.append(f"  Zero padding: {padded} (counted separately, can overlap)")

    for verdict, title in (("FAKE_FLAC", "Fake FLACs"), ("SUSPECT", "Suspicious FLACs")):
        if not totals[verdict]:
            continue
        lines += ["", f"{title} ({totals[verdict]})"]
        paths = (rel for rel, r in results.items() if r.verdict == verdict)
        for rel in sorted(paths, key=str.casefold):
            result = results[rel]
            if verdict == "FAKE_FLAC":
                reason = result.reasons
            else:
                reason = f"{quality_reason(result)}, cutoff near {result.cutoff:,} Hz"
                if result.padded:
                    reason += ", zero padding"
            name = rel.replace("\t", " ").replace("\r", " ").replace("\n", " ")
            lines.append(f"  - {name} | {reason}")
    if not (totals["FAKE_FLAC"] or totals["SUSPECT"]):
        lines += ["", "No fake or suspicious FLACs flagged."]

    lines += [
        "",
        "This checker can miss things and flag perfectly good FLACs.",
        "Use it to narrow down a big folder, then check the flagged tracks",
        "in a spectrogram or whatever. Apparently we listen with our eyes now.",
    ]
    return "\n".join(lines)


def audit_report(path, results):
    path.parent.mkdir(parents=True, exist_ok=True)
    file_stat(path)
    f = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    tmp = Path(f.name)
    try:
        with f:
            print(audit_summary(results), file=f)
            print(file=f)
            for rel in sorted(results):
                print(audit_line(rel, results[rel]), file=f)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)



#=======================================================
#====================[Orphan checks and pruning]============
def prune(db, a, seen, unsafe, report, counts):
    orphans = {}
    rows = db.execute("SELECT * FROM files WHERE src=? AND dst=? AND dest_id IS NOT NULL", a.roots)
    for row in rows:
        rel = row["path"]
        if rel in seen and seen[rel] != "REJECTED":
            continue
        if not a.copy_sidecars and Path(rel).suffix.lower() != ".flac":
            continue
        try:
            out = destination(a, rel)
            s = file_stat(out)
            if not s:
                if not a.dry_run:
                    db.execute("UPDATE files SET dest_id=NULL,dest_size=NULL WHERE src=? AND dst=? AND path=?",
                               (*a.roots, rel))
                continue
            if identity(s) != row["dest_id"] or s.st_size != row["dest_size"]:
                raise ValueError("Orphan has been replaced or modified")
            orphans[rel] = s
        except (OSError, ValueError) as exc:
            report(f"ERROR {rel}: {exc}")
            counts["ERROR"] += 1
    db.commit()
    counts["ORPHANS"] = len(orphans)
    if orphans or a.prune:
        report(f"Orphans ({len(orphans)})")
        for rel in sorted(orphans):
            report("  " + rel)
    if not a.prune:
        return
    if unsafe:
        report("Warning: skipping prune because the source scan failed or found no FLAC files.")
        return
    if a.dry_run or not orphans or not yes("Delete these tracked files?"):
        return
    for rel, old in orphans.items():
        if STOP.is_set():
            break
        try:
            out = destination(a, rel)
            current = file_stat(out)
            if not current or not os.path.samestat(current, old) or current.st_size != old.st_size:
                raise ValueError("Orphan changed before deletion")
            out.unlink()
            db.execute("UPDATE files SET dest_id=NULL,dest_size=NULL WHERE src=? AND dst=? AND path=?",
                       (*a.roots, rel))
            db.commit()
            report("Deleted " + rel)
        except (OSError, ValueError) as exc:
            counts["ERROR"] += 1
            report(f"ERROR {rel}: {exc}")


def append(path, line):
    file_stat(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        print(line, file=f)


#=======================================================
#====================[Workers and run summary]============
def sync(a, db):
    start = time.monotonic()
    counts = Counter()
    saved = 0

    def report(line, routine=False):
        if not a.quiet or not routine or a.dry_run:
            print(line)
        if a.log and not a.dry_run:
            append(a.log, line)

    if a.dry_run:
        report("DRY RUN: planned actions only")
    elif not a.audit_only:
        clean_stale(a, report)
    errors = []
    files = [str(p.relative_to(a.src)) for p, _ in walk(a.src, errors)
             if p.suffix.lower() == ".flac" or (not a.audit_only and a.copy_sidecars
                                                 and p.name.lower() in SIDECARS)]
    for msg in errors:
        report("ERROR scanning source: " + msg)
        counts["ERROR"] += 1
    names = Counter(map(key, files))
    old, cache, results = {}, {}, {}
    if not a.audit_only and "files" in a.tables:
        old = {r["path"]: r for r in db.execute("SELECT * FROM files WHERE src=? AND dst=?", a.roots)}
    if a.audit and "audit" in a.tables:
        cache = {r["path"]: r for r in db.execute("SELECT * FROM audit WHERE src=?", (a.roots[0],))}
    seen = {}
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        tasks = {}
        if not a.audit_only:
            tasks = {pool.submit(process, a, rel, old.get(rel), names[key(rel)] > 1): rel for rel in files}
        if a.audit:
            tasks.update({pool.submit(audit_file, a, rel, cache.get(rel)): rel
                          for rel in files if rel.lower().endswith(".flac")})
        for task in as_completed(tasks):
            rel = tasks[task]
            r = task.result()
            if isinstance(r, Audit):
                if not STOP.is_set():
                    record_audit(db, a, rel, r)
                    results[rel] = r
                    report(audit_line(rel, r), r.verdict != "ERROR")
                continue
            if STOP.is_set() and r.status not in ("COPIED", "TRANSCODED"):
                continue
            seen[rel] = old[rel]["status"] if r.status == "SKIPPED" else r.status
            if r.status != "SKIPPED" and not a.dry_run:
                record(db, a, rel, r)
            counts[r.status] += 1
            counts["OVERLOAD"] += r.overload
            if r.status in ("COPIED", "TRANSCODED"):
                counts["REPLAYGAIN"] += r.replaygain
                counts["SURROUND"] += r.surround
                if not a.dry_run:
                    saved += r.size - r.dest_size
            if r.warning:
                report(f"Warning: {rel}: {r.warning}")
            line = f"{r.status} {rel}" + (": " + r.reason if r.reason else "")
            if r.status == "REJECTED" and not a.dry_run:
                append(a.reject, line)
            report(line, r.status not in ("ERROR", "REJECTED"))
    if STOP.is_set():
        raise KeyboardInterrupt
    unsafe = errors or not any(p.lower().endswith(".flac") for p in files)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if not a.audit_only and "files" in a.tables:
        prune(db, a, seen, unsafe, report, counts)
    if a.audit:
        if not a.dry_run:
            audit_report(a.audit_log, results)
        counts["ERROR"] += sum(r.verdict == "ERROR" for r in results.values())
        cached = sum(r.cached for r in results.values())
        if cached:
            report(f"Cached results: {cached}")
        if not a.dry_run:
            report(f"Report saved to {a.audit_log}")
        report("\n" + audit_summary(results))
        if a.audit_only:
            return 2 if counts["ERROR"] else 0
    if counts["REPLAYGAIN"]:
        report(f"Kept ReplayGain on {counts['REPLAYGAIN']} files. Peak values may now be inaccurate.")
    if counts["SURROUND"]:
        report(f"Sources with more than 2 channels: {counts['SURROUND']}")
    if counts["OVERLOAD"]:
        report(f"Downmixes blocked for clipping risk: {counts['OVERLOAD']}")
    summary = ", ".join(f"{label}: {counts[k]}" for k, label in [
        ("COPIED", "Copied"), ("TRANSCODED", "Transcoded"), ("SKIPPED", "Skipped"),
        ("REJECTED", "Rejected"), ("ERROR", "Errors"), ("ORPHANS", "Orphans")])
    space = "unknown (dry run)" if a.dry_run else f"{saved:,} bytes"
    report(f"{summary}, runtime: {time.monotonic() - start:.2f}s, size saved: {space}")
    return 2 if counts["ERROR"] else 0


#====================[Startup and shutdown]============
def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                # Some terminals have a fixed encoding.
                pass
    a = arguments()
    if not a.setup:
        validate(a)
    dependencies(a)
    if a.setup:
        return 0
    db = database(a)
    try:
        # Give workers time to clean up and the main thread time to save progress.
        signal.signal(signal.SIGINT, lambda *_: STOP.set())
        return sync(a, db)
    finally:
        db.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("Interrupted.")
    except Exception as exc:
        sys.exit(f"Error: {exc}")
