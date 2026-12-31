```text
╭────────────────────────────────────────────────────────────────╮
│                                                                │
│  ██╗   ██╗ ███╗   ██╗ ██╗ ███████╗ ██╗       █████╗   ██████╗  │
│  ██║   ██║ ████╗  ██║ ██║ ██╔════╝ ██║      ██╔══██╗ ██╔════╝  │
│  ██║   ██║ ██╔██╗ ██║ ██║ █████╗   ██║      ███████║ ██║       │
│  ██║   ██║ ██║╚██╗██║ ██║ ██╔══╝   ██║      ██╔══██║ ██║       │
│  ╚██████╔╝ ██║ ╚████║ ██║ ██║      ███████╗ ██║  ██║ ╚██████╗  │
│   ╚═════╝  ╚═╝  ╚═══╝ ╚═╝ ╚═╝      ╚══════╝ ╚═╝  ╚═╝  ╚═════╝  │
│                                                                │
╰────────────────────────────────────────────────────────────────╯
```

<div align="center">

<h3>FLAC SYNC AND AUDIT TOOL<br><sub>16-bit, 44.1 kHz copies with originals left untouched</sub></h3>

![Python](https://img.shields.io/badge/Python-3.10+-0038A8?style=for-the-badge)
![Output](https://img.shields.io/badge/FLAC-16--bit_44.1_kHz-FFB300?style=for-the-badge)
![FFmpeg](https://img.shields.io/badge/Powered_by-FFmpeg-2E7D32?style=for-the-badge)

</div>

---

Uniflac syncs FLACs from Folder A to Folder B and skips unchanged files. It can also audit Folder A for mislabeled files, zero padding, and signs of lossy conversion.

## Setup

You need **Python 3.10+**, FFmpeg, and ffprobe. From the project folder:

```sh
python -m pip install -r requirements.txt
python uniflac.py --setup
```

The default resampler uses libsoxr. If FFmpeg is missing, setup offers to install it on Windows or prints the install command on macOS and Linux.

## Usage

Run `python uniflac.py` to open the menu, then choose **1** to sync or **2** to audit the originals without writing to Folder B.

To preview a sync from the command line, use two separate folders. Remove `--dry-run` to write the copies.

```sh
python uniflac.py --src "D:\Music" --dst "E:\CD" --dry-run
```

Run `python uniflac.py --help` for all options.

> [!IMPORTANT]
> Keep `.uniflac_state.db` beside the script so Uniflac can recognize files it created.

The audit writes a shortlist of tracks worth checking to `audit.log` beside the database.