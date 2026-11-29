#!/usr/bin/env python3
"""
WinISO GUI - browse winiso.pl, download an ISO, verify it, write it to USB.

Needs only the Python 3.9+ standard library.
Browsing and downloading work anywhere Tkinter does.
USB creation needs Windows 10/11 and administrator rights.

USB creation supports Windows Vista and newer setup images (UEFI and BIOS,
subject to what the image itself supports). Older Windows, MS-DOS and Office
images are refused before anything is erased.
"""

import base64
import ctypes
import hashlib
import http.cookiejar
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import unquote, urldefrag, urljoin, urlparse

BASE_URL = "https://winiso.pl/"
USER_AGENT = "WinISO-GUI/1.0 (personal download tool)"
TIMEOUT = 30
CHUNK = 1024 * 1024
IS_WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ELEVATED_FLAG = "--elevated"  # stops a relaunch loop

CATEGORIES = {
    "windows-desktop": "Windows Desktop",
    "windows-serwer": "Windows Server",
    "windows-office": "Microsoft Office",
}


class Cancelled(Exception):
    pass


class NotAnIso(Exception):
    """The server answered with a web page instead of the file."""


# --------------------------------------------------------------------------
# Scraping
# --------------------------------------------------------------------------

@dataclass
class IsoEntry:
    name: str
    url: str
    release: str = ""
    variant: str = ""
    hashes: dict = field(default_factory=dict)


# Cookies set by one download page are sent on the next step, as in a browser.
OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def http_open(url, headers=None):
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    return OPENER.open(req, timeout=TIMEOUT)


def fetch_html(url):
    with http_open(url) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read(8 * CHUNK).decode(charset, errors="replace")


def is_winiso_host(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "winiso.pl" or host.endswith(".winiso.pl")


class LinkCollector(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.links = []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.links.append(urljoin(self.base, href))


def collect_links(html, base):
    parser = LinkCollector(base)
    parser.feed(html)
    return parser.links


def pretty_name(slug):
    special = {"xp": "XP", "me": "ME", "nt": "NT", "r2": "R2", "ms": "MS", "dos": "DOS"}
    return " ".join(special.get(w, w[:1].upper() + w[1:]) for w in slug.split("-"))


def parse_catalog(html, base=BASE_URL):
    """Return {category: {product name: page url}} from the home page."""
    catalog = {label: {} for label in CATEGORIES.values()}
    for link in collect_links(html, base):
        link = urldefrag(link)[0]
        parsed = urlparse(link)
        if parsed.hostname not in ("winiso.pl", "www.winiso.pl") or parsed.query:
            continue
        parts = parsed.path.strip("/").split("/")
        if len(parts) != 2 or parts[0] not in CATEGORIES or parts[1] == "start":
            continue
        catalog[CATEGORIES[parts[0]]].setdefault(pretty_name(parts[1]), link)
    return {k: v for k, v in catalog.items() if v}


class ProductParser(HTMLParser):
    """Collect ISO links plus the headings above and checksums below them."""

    FILE_LINK = re.compile(r"^https?://link\.winiso\.pl/out/[^/?#]+\.file$", re.I)
    HASHES = {
        "md5": re.compile(r"MD5\W{0,12}([0-9a-f]{32})\b", re.I),
        "sha1": re.compile(r"SHA-?1\W{0,12}([0-9a-f]{40})\b", re.I),
        "sha256": re.compile(r"SHA-?256\W{0,12}([0-9a-f]{64})\b", re.I),
    }

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.entries = []
        self.release = ""
        self.variant = ""
        self._heading = None
        self._anchor = None
        self._current = None
        self._tail = []
        self._skip = 0

    def _finish_entry(self):
        if self._current:
            text = " ".join(self._tail)
            for algo, rx in self.HASHES.items():
                m = rx.search(text)
                if m:
                    self._current.hashes[algo] = m.group(1).lower()
        self._current, self._tail = None, []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("h1", "h2", "h3", "h4", "h5"):
            self._finish_entry()
            self._heading = (tag, [])
        elif tag == "a":
            href = urljoin(self.base, dict(attrs).get("href") or "")
            direct = is_winiso_host(href) and urlparse(href).path.lower().endswith((".iso", ".img"))
            if self.FILE_LINK.match(href) or direct:
                self._finish_entry()
                self._anchor = (href, [])

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif self._heading and tag == self._heading[0]:
            text = " ".join("".join(self._heading[1]).split())
            if tag in ("h4", "h5"):
                self.variant = text
            else:
                self.release, self.variant = text, ""
            self._heading = None
        elif tag == "a" and self._anchor:
            href, parts = self._anchor
            self._anchor = None
            label = " ".join("".join(parts).split())
            link_id = Path(urlparse(href).path).stem
            name = label
            if not name.lower().endswith((".iso", ".img")):
                # Some links have a title instead of a file name.
                name = (label or link_id) + ".iso"
                if any(e.name == name for e in self.entries):
                    name = f"{label} [{link_id}].iso"
            if all(e.url != href for e in self.entries):
                self._current = IsoEntry(name, href, self.release, self.variant)
                self.entries.append(self._current)

    def handle_data(self, data):
        if self._skip:
            return
        if self._anchor:
            self._anchor[1].append(data)
        elif self._heading:
            self._heading[1].append(data)
        elif self._current:
            self._tail.append(data)

    def close(self):
        super().close()
        self._finish_entry()


def parse_product(html, base):
    parser = ProductParser(base)
    parser.feed(html)
    parser.close()
    return parser.entries


class PageLinks(HTMLParser):
    """Download links and meta-refresh targets found on a page.

    <link> tags are deliberately ignored: they are icons and stylesheets.
    """

    def __init__(self):
        super().__init__()
        self.links = []
        self.refresh = []

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "meta" and a.get("http-equiv", "").lower() == "refresh":
            m = re.search(r"url\s*=\s*['\"]?([^'\"]+)", a.get("content", ""), re.I)
            if m:
                self.refresh.append(m.group(1).strip())
        if tag == "a":
            for key in ("href", "data-href", "data-url"):
                if a.get(key):
                    self.links.append(a[key])
        if tag == "input" and a.get("id") == "downloadURL" and a.get("value"):
            self.links.insert(0, a["value"])


JS_REDIRECT = re.compile(
    r"""location(?:\.href)?\s*=\s*["']([^"']+)["']"""
    r"""|location\.(?:replace|assign)\(\s*["']([^"']+)["']""")
QUOTED_ISO = re.compile(r"""["'](https?://[^"'\s<>]+\.(?:iso|img)(?:\?[^"'\s<>]*)?)["']""", re.I)
# Nextcloud public share, the software used by winiso.pl's file server.
SHARE_PATH = re.compile(r"^(?:/index\.php)?/s/[A-Za-z0-9_-]+/?$")
SHARE_URL = re.compile(
    r"https://nc\d+\.winiso\.pl(?:/index\.php)?/s/[A-Za-z0-9_-]+(?:/download)?")
ASSETS = (".torrent", ".ico", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
          ".css", ".js", ".json", ".woff", ".woff2")


def share_download(url):
    """Return the download address of a share page, or None."""
    parsed = urlparse(url)
    if is_winiso_host(url) and SHARE_PATH.match(parsed.path):
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}/download"
    return None


def find_next_link(html, page_url, visited):
    """Pick the next step from a download page, or None if there is none."""
    page = PageLinks()
    page.feed(html)
    links = [urljoin(page_url, u) for u in page.links]
    candidates = []
    # 1. '/out/ID.file' page -> its '/out/ID' HTTP download button
    if page_url.lower().endswith(".file"):
        candidates += [u for u in links if u == page_url[:-5]]
    # 2. we are on a file-server share page -> its download address
    candidates.append(share_download(page_url))
    # 3. an automatic redirect written into the page
    candidates += [urljoin(page_url, u) for u in page.refresh]
    # 4. a link to the image itself
    candidates += [u for u in links if urlparse(u).path.lower().endswith((".iso", ".img"))]
    candidates += QUOTED_ISO.findall(html)
    candidates += [urljoin(page_url, a or b) for a, b in JS_REDIRECT.findall(html)]
    # 5. a share mentioned anywhere on the page (also inside escaped JSON)
    for u in SHARE_URL.findall(html.replace("\\/", "/")):
        candidates.append(u if u.endswith("/download") else u + "/download")
    candidates += [share_download(u) for u in links]
    for url in filter(None, candidates):
        url = urldefrag(url)[0]
        if (url not in visited and is_winiso_host(url)
                and not urlparse(url).path.lower().endswith(ASSETS)):
            return url
    return None


# --------------------------------------------------------------------------
# Download and verification
# --------------------------------------------------------------------------

def safe_filename(name):
    name = re.sub(r"[^A-Za-z0-9._()\[\] +-]", "_", name).strip(" .")
    return name or "download.iso"


def verify_file(path, expected, progress, cancel, log=lambda message: None):
    """True = all published hashes match, False = mismatch, None = no hashes."""
    if not expected:
        return None
    hashers = {algo: hashlib.new(algo) for algo in expected}
    total, done = os.path.getsize(path), 0
    with open(path, "rb") as fh:
        while chunk := fh.read(4 * CHUNK):
            if cancel.is_set():
                raise Cancelled()
            for h in hashers.values():
                h.update(chunk)
            done += len(chunk)
            progress("Verifying", done, total)
    matches = True
    for algo, value in expected.items():
        actual = hashers[algo].hexdigest()
        if actual != value.lower():
            matches = False
            log(f"{algo.upper()} expected {value.lower()}")
            log(f"{algo.upper()} received {actual}")
    return matches


def looks_like_html(data):
    start = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return start.startswith((b"<!doctype", b"<html", b"<head", b"<meta", b"<script", b"<!--"))


def describe_file(path):
    """Short summary used to explain why a download is wrong."""
    with open(path, "rb") as fh:
        start = fh.read(16)
        fh.seek(0x8001)
        signature = fh.read(5)
    kind = ("has an ISO header" if signature in (b"CD001", b"BEA01")
            else "has NO ISO header")
    return f"Size: {os.path.getsize(path):,} bytes, {kind}, starts with {start!r}"


def open_download(url, headers, debug_file, log, cancel, max_steps=6):
    """Follow download pages until the server sends the file itself.

    Returns (response, first block of data).
    """
    visited, referer, body = set(), None, b""
    for step in range(1, max_steps + 1):
        if cancel.is_set():
            raise Cancelled()
        visited.add(url)
        log(f"Step {step}: {url}")
        extra = {"Referer": referer} if referer else {}
        resp = http_open(url, {**headers, **extra})
        ctype = resp.headers.get_content_type()
        length = resp.headers.get("Content-Length")
        log(f"Server sent {ctype}, "
            f"{human(int(length)) if length else 'unknown size'} (HTTP {resp.status})")
        head = resp.read(CHUNK)
        resumed = resp.status == 206
        # Check the content too: pages are not always labelled as text.
        is_page = ctype.startswith("text/") or (not resumed and looks_like_html(head))
        if not is_page:
            tiny = (not resumed and len(head) < CHUNK
                    and (not length or int(length) < CHUNK))
            if not tiny:
                return resp, head
            resp.close()
            debug_file.write_bytes(body or head)  # prefer the page that led here
            raise NotAnIso(f"The server sent only {len(head):,} bytes ({ctype}), "
                           "which is not an ISO image.\n"
                           f"Address: {url}\n"
                           f"The last page was saved to:\n{debug_file}")
        with resp:
            page_url = resp.geturl()
            body = head + resp.read(CHUNK)
        visited.add(page_url)
        html = body.decode("utf-8", errors="replace")
        referer, url = page_url, find_next_link(html, page_url, visited)
        if not url:
            break
    debug_file.write_bytes(body)
    raise NotAnIso("Could not find the ISO file behind the download page.\n"
                   f"The last page was saved to:\n{debug_file}")


def download_file(url, dest, progress, cancel, log=lambda message: None):
    """Download url to dest, resuming from dest.part if present."""
    part = dest.with_name(dest.name + ".part")
    debug_file = dest.with_name("winiso_last_page.html")
    for _attempt in range(2):
        offset = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        try:
            resp, head = open_download(url, headers, debug_file, log, cancel)
        except urllib.error.HTTPError as err:
            if err.code == 416 and offset:
                if err.headers.get("Content-Range", "").endswith(f"/{offset}"):
                    os.replace(part, dest)  # already complete
                    return
                part.unlink()
                continue
            raise
        break
    else:
        raise OSError("The server refused to resume the download.")

    with resp:
        content_range = resp.headers.get("Content-Range", "")
        if resp.status == 206:
            if not content_range.startswith(f"bytes {offset}-"):
                raise OSError("The server resumed at the wrong position. "
                              "Delete the .part file and retry.")
        else:
            offset = 0  # server ignored Range: start again
        length = resp.headers.get("Content-Length")
        total = offset + int(length) if length else 0
        if total and total - offset > shutil.disk_usage(dest.parent).free:
            raise OSError("Not enough free space in the destination folder.")

        done = offset
        started, last = time.monotonic(), 0.0
        with open(part, "ab" if offset else "wb") as out:
            chunk = head
            while chunk:
                if cancel.is_set():
                    raise Cancelled()
                out.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                if now - last > 0.25:
                    last = now
                    speed = (done - offset) / max(now - started, 0.001)
                    progress("Downloading", done, total, speed)
                chunk = resp.read(CHUNK // 4)
    if total and done < total:
        raise OSError("Connection closed early. Click Download again to resume.")
    os.replace(part, dest)


ARCHIVE_MAGIC = {b"Rar!\x1a\x07": ".rar", b"7z\xbc\xaf\x27\x1c": ".7z",
                 b"PK\x03\x04": ".zip"}


def archive_type(path):
    """Return '.rar', '.7z' or '.zip' if the file is really an archive."""
    if not path.is_file():
        return None
    with open(path, "rb") as fh:
        start = fh.read(8)
    return next((ext for magic, ext in ARCHIVE_MAGIC.items() if start.startswith(magic)), None)


def extractor_commands(archive, work, kind):
    """Commands that can unpack the archive, best first."""
    commands = []
    if IS_WINDOWS:
        # Fixed locations only: never run a program found next to downloads.
        roots = [os.environ.get(v) for v in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")]
        roots = list(dict.fromkeys(r for r in roots if r))
        seven = [os.path.join(r, "7-Zip", "7z.exe") for r in roots]
        unrar = [os.path.join(r, "WinRAR", "UnRAR.exe") for r in roots]
        windir = os.environ.get("SystemRoot", r"C:\Windows")
        tar = [os.path.join(windir, f, "tar.exe") for f in ("Sysnative", "System32")]
    else:
        seven = [shutil.which(n) for n in ("7z", "7zz")]
        unrar = [shutil.which("unrar")]
        tar = [shutil.which("bsdtar")]

    def first(paths):
        return next((p for p in paths if p and os.path.isfile(p)), None)

    if exe := first(seven):
        commands.append([exe, "e", "-y", "-p", f"-o{work}", str(archive),
                         "*.iso", "*.img", "-r"])
    if kind == ".rar" and (exe := first(unrar)):
        commands.append([exe, "e", "-y", "-p-", str(archive), "*.iso", "*.img",
                         str(work) + os.sep])
    if exe := first(tar):
        commands.append([exe, "-xf", str(archive), "-C", str(work)])
    return commands


def extract_iso(archive, dest, progress, cancel, log):
    """Unpack the disc image inside the archive to dest."""
    kind = archive_type(archive)
    # A fresh empty folder on the same drive, removed afterwards.
    with tempfile.TemporaryDirectory(prefix="winiso_x_", dir=dest.parent) as temp:
        for number, _ in enumerate(extractor_commands(archive, temp, kind)):
            work = Path(temp) / str(number)
            work.mkdir()
            command = extractor_commands(archive, work, kind)[number]
            log(f"Extracting with {Path(command[0]).name}...")
            with tempfile.TemporaryFile() as errors:
                proc = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=errors, creationflags=NO_WINDOW)
                try:
                    while proc.poll() is None:
                        if cancel.is_set():
                            raise Cancelled()
                        size = sum(f.stat().st_size for f in work.rglob("*") if f.is_file())
                        progress("Extracting", size, 0)
                        time.sleep(0.3)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                errors.seek(0)
                message = errors.read()[-600:].decode(errors="replace").strip()
            images = [f for f in work.rglob("*") if f.is_file() and not f.is_symlink()
                      and f.suffix.lower() in (".iso", ".img")]
            if proc.returncode == 0 and images:
                os.replace(max(images, key=lambda f: f.stat().st_size), dest)
                return
            log(f"Extraction failed (code {proc.returncode}). {message}")
    raise OSError(f"The download is a {kind} archive and could not be unpacked.\n"
                  "Install 7-Zip (7-zip.org), then click Download again; the file "
                  f"will not be downloaded twice.\nKept as: {archive.name}\n"
                  "If 7-Zip also fails, delete that file and download again.")


def find_saved_archive(dest):
    """An archive left by an earlier attempt, including one renamed to .bad."""
    for suffix in (*ARCHIVE_MAGIC.values(), ".bad"):
        path = dest.with_name(dest.name + suffix)
        kind = archive_type(path)
        if kind:
            return path
    return None


def fetch_iso(entry, folder, progress, cancel, log):
    """Full pipeline. Returns (path, verified: True or None)."""
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / safe_filename(entry.name)

    if dest.exists():
        log(f"{dest.name} already exists, checking it...")
        result = verify_file(dest, entry.hashes, progress, cancel)
        if result is not False:
            return dest, result
        os.replace(dest, dest.with_name(dest.name + ".bad"))
        log("Existing file failed the checksum; renamed to .bad.")

    archive = find_saved_archive(dest)
    if archive:
        log(f"Using the archive already downloaded: {archive.name}")
    else:
        download_file(entry.url, dest, progress, cancel, log)
        if archive_type(dest):
            archive = dest
    if archive:
        # Name it after its real type so the ISO can take the .iso name.
        renamed = dest.with_name(dest.name + archive_type(archive))
        os.replace(archive, renamed)
        log(f"The server sent an archive, saved as {renamed.name}")
        extract_iso(renamed, dest, progress, cancel, log)

    log(describe_file(dest))
    result = verify_file(dest, entry.hashes, progress, cancel, log)
    if result is False:
        details = describe_file(dest)
        bad = dest.with_name(dest.name + ".bad")
        os.replace(dest, bad)
        hint = (f"\nTo download again, first delete {renamed.name}" if archive else "")
        raise OSError(f"CHECKSUM MISMATCH. Do not use this file.\n{details}\n"
                      f"Renamed to {bad.name}{hint}")
    return dest, result


# --------------------------------------------------------------------------
# USB (Windows)
# --------------------------------------------------------------------------

LIST_DISKS_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$list = @(Get-Disk | Where-Object { $_.BusType -eq 'USB' -and -not $_.IsSystem -and -not $_.IsBoot -and $_.Size -gt 0 } | ForEach-Object {
    $letters = @(Get-Partition -DiskNumber $_.Number -ErrorAction SilentlyContinue |
        Where-Object { $_.DriveLetter } | ForEach-Object { "$($_.DriveLetter):" })
    [pscustomobject]@{ Number = $_.Number; Name = $_.FriendlyName; Size = $_.Size;
                       Id = $_.UniqueId; Letters = ($letters -join ' ') }
})
if ($list.Count) { ConvertTo-Json -InputObject $list -Compress }
"""

# Everything that can reasonably fail (mount, checks, image conversion and
# splitting) happens BEFORE the USB drive is erased.
FLASH_PS = r"""
param(
    [Parameter(Mandatory)][string]$Iso,
    [Parameter(Mandatory)][int]$DiskNumber,
    [Parameter(Mandatory)][AllowEmptyString()][string]$DiskId,
    [Parameter(Mandatory)][long]$DiskSize
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Step($pct, $msg) { [Console]::WriteLine("STEP|$pct|$msg") }

function Get-TargetDisk {
    $d = Get-Disk -Number $DiskNumber
    if ($d.BusType -ne 'USB' -or $d.IsSystem -or $d.IsBoot) { throw 'Target is not a safe USB disk.' }
    if ($d.UniqueId -ne $DiskId -or $d.Size -ne $DiskSize) { throw 'The disk changed. Refresh the list and retry.' }
    if ($d.IsReadOnly) { throw 'The USB drive is write protected.' }
    $letters = @(Get-Partition -DiskNumber $DiskNumber -ErrorAction SilentlyContinue |
        Where-Object { $_.DriveLetter } | ForEach-Object { "$($_.DriveLetter)" })
    foreach ($p in @($Iso, $env:TEMP)) {
        if ($letters -contains $p.Substring(0, 1)) { throw "$p is on the target USB drive." }
    }
    return $d
}

$mountedHere = $false
$work = $null
$code = 0
try {
    Step 2 'Checking the USB drive'
    $null = Get-TargetDisk

    Step 5 'Mounting ISO'
    if (-not (Get-DiskImage -ImagePath $Iso).Attached) {
        $null = Mount-DiskImage -ImagePath $Iso
        $mountedHere = $true
    }
    $vol = $null
    for ($i = 0; $i -lt 20 -and -not $vol.DriveLetter; $i++) {
        Start-Sleep -Milliseconds 500
        $vol = Get-DiskImage -ImagePath $Iso | Get-Volume
    }
    if (-not $vol.DriveLetter) { throw 'Could not get a drive letter for the ISO.' }
    $src = "$($vol.DriveLetter):\"

    if (-not (Test-Path "${src}sources\boot.wim") -or
        -not ((Test-Path "${src}bootmgr") -or (Test-Path "${src}efi"))) {
        throw 'Not a Vista-or-newer Windows setup ISO. Nothing was erased. For XP, 2000 or 2003 use the "XP / 2003 USB" button.'
    }

    $files = @(Get-ChildItem -LiteralPath $src -Recurse -File -Force)
    $limit = 4294967295
    $big = @($files | Where-Object { $_.Length -gt $limit })
    foreach ($f in $big) {
        if ($f.DirectoryName -ne "${src}sources" -or $f.Name -notmatch '^install\.(wim|esd)$') {
            throw "$($f.Name) is over 4 GB and cannot be stored on FAT32. Nothing was erased."
        }
    }

    $split = @()
    if ($big.Count) {
        $work = Join-Path $env:TEMP ("winiso_" + [guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $work
        $drive = New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($work))
        $bytes = ($big | Measure-Object Length -Sum).Sum
        if ($drive.AvailableFreeSpace -lt ($bytes * 4)) {
            throw "Need about $([math]::Ceiling($bytes * 4 / 1GB)) GB free in TEMP. Nothing was erased."
        }
        foreach ($f in $big) {
            $wim = $f.FullName
            if ($f.Extension -ieq '.esd') {
                $wim = Join-Path $work 'install.wim'
                $images = @(Get-WindowsImage -ImagePath $f.FullName)
                $n = 0
                foreach ($img in $images) {
                    $n++
                    Step (10 + [int](20 * $n / $images.Count)) "Converting edition $n of $($images.Count) (slow)"
                    & dism.exe /English /Quiet /Export-Image "/SourceImageFile:$($f.FullName)" "/SourceIndex:$($img.ImageIndex)" "/DestinationImageFile:$wim" /Compress:max /CheckIntegrity
                    if ($LASTEXITCODE -ne 0) { throw "DISM export failed ($LASTEXITCODE). Nothing was erased." }
                }
            }
            Step 35 'Splitting the install image (slow)'
            & dism.exe /English /Quiet /Split-Image "/ImageFile:$wim" "/SWMFile:$work\install.swm" /FileSize:3800
            if ($LASTEXITCODE -ne 0) { throw "DISM split failed ($LASTEXITCODE). Nothing was erased." }
        }
        $split = @(Get-ChildItem -LiteralPath $work -Filter '*.swm')
    }

    $copy = @($files | Where-Object { $_.Length -le $limit })
    $total = [long](($copy | Measure-Object Length -Sum).Sum)
    if ($split.Count) { $total += [long](($split | Measure-Object Length -Sum).Sum) }
    $capacity = [math]::Min([long]$DiskSize, [long](32000MB))
    if ($total + 200MB -gt $capacity) {
        throw "USB drive is too small: need $([math]::Ceiling(($total + 200MB) / 1GB)) GB. Nothing was erased."
    }

    $used = [IO.DriveInfo]::GetDrives() | ForEach-Object { $_.Name.Substring(0, 1) }
    $letter = [string[]][char[]](90..68) | Where-Object { $used -notcontains $_ } | Select-Object -First 1
    if (-not $letter) { throw 'No free drive letter.' }

    Step 40 'Erasing and formatting the USB drive'
    $null = Get-TargetDisk
    $size = ''
    if ($DiskSize -gt 32000MB) { $size = 'size=32000' }
    $dpFile = [IO.Path]::GetTempFileName()
    @(
        "select disk $DiskNumber",
        'clean',
        'convert mbr noerr',
        "create partition primary $size",
        'format fs=fat32 quick label=WINSETUP',
        'active',
        "assign letter=$letter"
    ) | Set-Content -LiteralPath $dpFile -Encoding ASCII
    $output = & diskpart.exe /s $dpFile
    $exit = $LASTEXITCODE
    Remove-Item -LiteralPath $dpFile -Force
    if ($exit -ne 0) { throw "diskpart failed ($exit): $($output -join ' ')" }

    $dst = "${letter}:\"
    for ($i = 0; $i -lt 20 -and -not (Test-Path $dst); $i++) { Start-Sleep -Milliseconds 500 }
    if (-not (Test-Path $dst)) { throw 'The new USB partition did not appear.' }

    $items = @()
    foreach ($f in $copy) {
        $items += [pscustomobject]@{ From = $f.FullName; Rel = $f.FullName.Substring($src.Length); Len = $f.Length }
    }
    foreach ($f in $split) {
        $items += [pscustomobject]@{ From = $f.FullName; Rel = "sources\$($f.Name)"; Len = $f.Length }
    }
    $done = [long]0
    foreach ($item in $items) {
        $target = Join-Path $dst $item.Rel
        $null = [IO.Directory]::CreateDirectory((Split-Path $target -Parent))
        Step (45 + [int](50 * $done / $total)) "Copying $($item.Rel)"
        Copy-Item -LiteralPath $item.From -Destination $target -Force
        if ((Get-Item -LiteralPath $target -Force).Length -ne $item.Len) { throw "Copy check failed: $($item.Rel)" }
        $done += $item.Len
    }

    Step 96 'Writing BIOS boot code'
    $bootsect = "${src}boot\bootsect.exe"
    if (Test-Path $bootsect) {
        try {
            & $bootsect /nt60 "${letter}:" /mbr
            if ($LASTEXITCODE -ne 0) { throw "exit code $LASTEXITCODE" }
        } catch {
            [Console]::WriteLine("WARNING: bootsect failed ($_). Legacy BIOS boot may not work.")
        }
    }

    Step 98 'Flushing data to the drive'
    try { Write-VolumeCache -DriveLetter $letter } catch { [Console]::WriteLine("WARNING: flush failed: $_") }
    Step 100 "USB drive ${letter}: is ready. Eject it safely before unplugging."
}
catch {
    [Console]::WriteLine("ERROR: $($_.Exception.Message)")
    $code = 1
}
finally {
    if ($mountedHere) { Dismount-DiskImage -ImagePath $Iso -ErrorAction SilentlyContinue | Out-Null }
    if ($work) { Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue }
}
exit $code
"""


def powershell_exe():
    root = os.environ.get("SystemRoot", r"C:\Windows")
    # "Sysnative" lets a 32-bit Python reach the 64-bit PowerShell and DISM.
    for folder in ("Sysnative", "System32"):
        path = os.path.join(root, folder, "WindowsPowerShell", "v1.0", "powershell.exe")
        if os.path.exists(path):
            break
    return path


def list_usb_disks():
    encoded = base64.b64encode(LIST_DISKS_PS.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        [powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        stdin=subprocess.DEVNULL,  # windowed .exe builds have no console input
        capture_output=True, encoding="utf-8", errors="replace",
        timeout=60, creationflags=NO_WINDOW)
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or "Could not list disks.")
    data = json.loads(result.stdout) if result.stdout.strip() else []
    return data if isinstance(data, list) else [data]


def flash_usb(iso, disk, on_step, log):
    fd, script = tempfile.mkstemp(suffix=".ps1")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
            fh.write(FLASH_PS)
        proc = subprocess.Popen(
            [powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", script, "-Iso", str(iso), "-DiskNumber", str(disk["Number"]),
             "-DiskId", str(disk["Id"]), "-DiskSize", str(disk["Size"])],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        last_error = ""
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith("STEP|"):
                _, pct, msg = line.split("|", 2)
                on_step(int(pct), msg)
                if not msg.startswith("Copying "):
                    log(msg)
            else:
                log(line)
                if line.startswith("ERROR:"):
                    last_error = line[7:]
        if proc.wait() != 0:
            raise OSError(last_error or "USB creation failed. See the log.")
    finally:
        os.unlink(script)


# XP-era setup cannot be made bootable by copying files, so WinSetupFromUSB
# (winsetupfromusb.com) does that part. This script only mounts the ISO.
LEGACY_PS = r"""
param([Parameter(Mandatory)][string]$Iso)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$mountedHere = $false
try {
    if (-not (Get-DiskImage -ImagePath $Iso).Attached) {
        $null = Mount-DiskImage -ImagePath $Iso
        $mountedHere = $true
    }
    $vol = $null
    for ($i = 0; $i -lt 20 -and -not $vol.DriveLetter; $i++) {
        Start-Sleep -Milliseconds 500
        $vol = Get-DiskImage -ImagePath $Iso | Get-Volume
    }
    if (-not $vol.DriveLetter) { throw 'Could not get a drive letter for the ISO.' }
    $src = "$($vol.DriveLetter):\"
    if (-not ((Test-Path "${src}i386\txtsetup.sif") -or (Test-Path "${src}amd64\txtsetup.sif"))) {
        throw 'This is not an x86 or x64 Windows 2000/XP/2003 setup ISO.'
    }
    [Console]::WriteLine("DRIVE|$src")
}
catch {
    if ($mountedHere) { Dismount-DiskImage -ImagePath $Iso | Out-Null }
    [Console]::WriteLine("ERROR: $($_.Exception.Message)")
    exit 1
}
"""


def mount_legacy_iso(iso):
    """Mount an XP-era setup ISO and return its drive, for example 'F:\\'."""
    fd, script = tempfile.mkstemp(suffix=".ps1")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
            fh.write(LEGACY_PS)
        result = subprocess.run(
            [powershell_exe(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", script, "-Iso", str(iso)],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
            errors="replace", timeout=120, creationflags=NO_WINDOW)
    finally:
        os.unlink(script)
    for line in result.stdout.splitlines():
        if line.startswith("DRIVE|"):
            return line[6:].strip()
    raise OSError(result.stdout.strip() or result.stderr.strip() or "Could not mount the ISO.")


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_as_admin():
    """Start an elevated copy of this program. False if the user declines."""
    script = [] if getattr(sys, "frozen", False) else [os.path.abspath(sys.argv[0])]
    args = [a for a in sys.argv[1:] if a != ELEVATED_FLAG]
    params = subprocess.list2cmdline(script + args + [ELEVATED_FLAG])
    program = sys.executable
    # pythonw.exe avoids an extra console window for the elevated copy.
    windowless = Path(program).with_name("pythonw.exe")
    if script and windowless.exists():
        program = str(windowless)
    folder = os.path.dirname(os.path.abspath(sys.argv[0]))
    return ctypes.windll.shell32.ShellExecuteW(
        None, "runas", program, params, folder, 1) > 32


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def human(size):
    size = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("WinISO Downloader & USB Creator")
        self.geometry("1100x820")
        self.minsize(900, 700)

        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = None  # None, "download" or "flash"
        self.pages = {}   # tree item id -> product page url
        self.entries = {}  # tree item id -> IsoEntry
        self.disks = []
        self.page_request = 0
        self.winsetup_path = ""

        self.folder_var = tk.StringVar(value=str(Path.home() / "Downloads"))
        self.iso_var = tk.StringVar()
        self.disk_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Ready")
        self.link_var = tk.StringVar()
        self.usb_status_var = tk.StringVar()
        self.auto_flash = tk.BooleanVar(value=False)

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll)
        self.load_catalog()
        if IS_WINDOWS:
            self.refresh_disks()

    # ---- layout ----------------------------------------------------------
    def _build(self):
        style = ttk.Style(self)
        if not IS_WINDOWS and "clam" in style.theme_names():
            style.theme_use("clam")

        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        panes = ttk.PanedWindow(root, orient="horizontal")
        panes.grid(row=0, column=0, sticky="nsew")

        left = ttk.LabelFrame(panes, text="1. Product", padding=6)
        panes.add(left, weight=1)
        self.catalog = ttk.Treeview(left, show="tree", selectmode="browse")
        self._scrolled(left, self.catalog)
        self.catalog.bind("<<TreeviewSelect>>", self._on_product)
        self.reload_btn = ttk.Button(left, text="Reload list", command=self.load_catalog)
        self.reload_btn.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        right = ttk.LabelFrame(panes, text="2. Image", padding=6)
        panes.add(right, weight=4)
        cols = ("name", "release", "variant")
        self.files = ttk.Treeview(right, columns=cols, show="headings", selectmode="browse")
        for col, title, width in (("name", "File name", 380), ("release", "Release", 220),
                                  ("variant", "Variant", 110)):
            self.files.heading(col, text=title)
            self.files.column(col, width=width, minwidth=80)
        self._scrolled(right, self.files)
        self.files.bind("<<TreeviewSelect>>", self._on_file)
        self.details = tk.Text(right, height=4, wrap="none", relief="flat")
        self.details.grid(row=1, column=0, columnspan=2, sticky="ew", pady=6)
        self.details.configure(state="disabled")
        ttk.Button(right, text="Open download page in browser",
                   command=self.open_page).grid(row=2, column=0, sticky="w")

        down = ttk.LabelFrame(root, text="3. Download", padding=6)
        down.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        down.columnconfigure(1, weight=1)
        ttk.Label(down, text="Save to:").grid(row=0, column=0, sticky="w")
        ttk.Entry(down, textvariable=self.folder_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(down, text="Browse...", command=self.pick_folder).grid(row=0, column=2)
        self.download_btn = ttk.Button(down, text="Download", command=self.start_download)
        self.download_btn.grid(row=0, column=3, padx=(6, 0))
        # Download progress sits directly below "Save to".
        self.progress = ttk.Progressbar(down, maximum=100)
        self.progress.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.cancel_btn = ttk.Button(down, text="Cancel", command=self.cancel.set)
        self.cancel_btn.grid(row=1, column=3, padx=(6, 0), pady=(8, 0))
        self.cancel_btn.state(["disabled"])
        ttk.Label(down, textvariable=self.status_var).grid(
            row=2, column=0, columnspan=4, sticky="w")
        ttk.Label(down, text="Direct link:").grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(down, textvariable=self.link_var).grid(
            row=3, column=1, sticky="ew", padx=6, pady=(6, 0))
        ttk.Label(down, text="optional").grid(row=3, column=2, pady=(6, 0))
        ttk.Checkbutton(down, text="Create USB after a verified download",
                        variable=self.auto_flash,
                        state="normal" if IS_WINDOWS else "disabled"
                        ).grid(row=4, column=1, sticky="w", padx=6, pady=(4, 0))

        usb = ttk.LabelFrame(root, text="4. Bootable USB", padding=6)
        usb.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        usb.columnconfigure(1, weight=1)
        ttk.Label(usb, text="ISO file:").grid(row=0, column=0, sticky="w")
        ttk.Entry(usb, textvariable=self.iso_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(usb, text="Browse...", command=self.pick_iso).grid(row=0, column=2)
        ttk.Label(usb, text="USB drive:").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.disk_box = ttk.Combobox(usb, textvariable=self.disk_var, state="readonly")
        self.disk_box.grid(row=1, column=1, sticky="ew", padx=6, pady=(6, 0))
        self.refresh_btn = ttk.Button(usb, text="Refresh", command=self.refresh_disks)
        self.refresh_btn.grid(row=1, column=2, pady=(6, 0))
        self.flash_btn = ttk.Button(usb, text="ERASE & CREATE USB", command=self.start_flash)
        self.flash_btn.grid(row=1, column=3, padx=(6, 0), pady=(6, 0))
        self.legacy_btn = ttk.Button(usb, text="XP / 2003 USB...", command=self.start_legacy)
        self.legacy_btn.grid(row=2, column=3, padx=(6, 0), pady=(6, 0), sticky="ew")
        self.usb_progress = ttk.Progressbar(usb, maximum=100)
        self.usb_progress.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        ttk.Label(usb, textvariable=self.usb_status_var).grid(
            row=4, column=0, columnspan=4, sticky="w")
        if not IS_WINDOWS:
            self.disk_var.set("USB creation is available on Windows only")
            self.flash_btn.state(["disabled"])
            self.refresh_btn.state(["disabled"])
            self.legacy_btn.state(["disabled"])
        elif not is_admin():
            ttk.Button(usb, text="Restart as administrator", command=self.elevate
                       ).grid(row=2, column=1, sticky="w", padx=6, pady=(6, 0))

        self.logbox = tk.Text(root, height=4, wrap="word")
        self.logbox.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self.logbox.configure(state="disabled")

    def _scrolled(self, parent, widget):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        scroll = ttk.Scrollbar(parent, orient="vertical", command=widget.yview)
        widget.configure(yscrollcommand=scroll.set)
        widget.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

    # ---- thread helpers --------------------------------------------------
    def ui(self, func, *args):
        """Safe to call from any thread."""
        self.events.put((func, args))

    def _poll(self):
        try:
            while True:
                func, args = self.events.get_nowait()
                func(*args)
        except queue.Empty:
            pass
        finally:
            self.after(100, self._poll)

    def run_bg(self, work, on_ok, on_error):
        def runner():
            try:
                result = work()
            except Exception as exc:  # reported in the GUI
                self.ui(on_error, exc)
            else:
                self.ui(on_ok, result)
        threading.Thread(target=runner, daemon=True).start()

    def log(self, text):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", f"[{time.strftime('%H:%M:%S')}] {text}\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def fail(self, title, exc):
        self.status_var.set(title)
        self.log(f"{title}: {exc}")
        messagebox.showerror(title, str(exc), parent=self)

    def report_callback_exception(self, exc_type, value, trace):
        # pythonw has no console, so show unexpected errors in the window.
        self.log(f"Unexpected error: {exc_type.__name__}: {value}")

    # ---- catalogue -------------------------------------------------------
    def load_catalog(self):
        self.status_var.set("Loading product list from winiso.pl...")
        self.reload_btn.state(["disabled"])

        def work():
            catalog = parse_catalog(fetch_html(BASE_URL))
            if not catalog:
                raise OSError("No products found. The website layout may have changed.")
            return catalog

        def ok(catalog):
            self.reload_btn.state(["!disabled"])
            self.catalog.delete(*self.catalog.get_children())
            self.pages.clear()
            for category, products in catalog.items():
                parent = self.catalog.insert("", "end", text=category,
                                             open=category == "Windows Desktop")
                for name, url in products.items():
                    self.pages[self.catalog.insert(parent, "end", text=name)] = url
            self.status_var.set("Pick a product on the left.")

        def error(exc):
            self.reload_btn.state(["!disabled"])
            self.fail("Could not load the product list", exc)

        self.run_bg(work, ok, error)

    def _on_product(self, _event=None):
        selection = self.catalog.selection()
        url = self.pages.get(selection[0]) if selection else None
        if not url:
            return
        self.page_request += 1
        request = self.page_request
        self.files.delete(*self.files.get_children())
        self.entries.clear()
        self._show_details("")
        self.status_var.set(f"Loading {url} ...")

        def ok(entries):
            if request != self.page_request:
                return  # user already clicked something else
            for entry in entries:
                item = self.files.insert("", "end",
                                         values=(entry.name, entry.release, entry.variant))
                self.entries[item] = entry
            self.status_var.set(f"{len(entries)} image(s) found." if entries
                                else "No downloadable images found on this page.")

        def error(exc):
            if request == self.page_request:
                self.fail("Could not load the page", exc)

        self.run_bg(lambda: parse_product(fetch_html(url), url), ok, error)

    def selected_entry(self):
        selection = self.files.selection()
        return self.entries.get(selection[0]) if selection else None

    def _show_details(self, text):
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("end", text)
        self.details.configure(state="disabled")

    def _on_file(self, _event=None):
        entry = self.selected_entry()
        if not entry:
            return
        self.link_var.set("")  # a pasted link belongs to the previous image
        lines = [entry.name]
        lines += [f"{a.upper()}: {v}" for a, v in entry.hashes.items()]
        if not entry.hashes:
            lines.append("No checksum found: this download cannot be verified.")
        self._show_details("\n".join(lines))

    def open_page(self):
        entry = self.selected_entry()
        selection = self.catalog.selection()
        url = entry.url if entry else (self.pages.get(selection[0]) if selection else None)
        webbrowser.open(url or BASE_URL)

    # ---- pickers ---------------------------------------------------------
    def pick_folder(self):
        path = filedialog.askdirectory(initialdir=self.folder_var.get(), parent=self)
        if path:
            self.folder_var.set(path)

    def pick_iso(self):
        path = filedialog.askopenfilename(
            parent=self, filetypes=[("ISO images", "*.iso"), ("All files", "*.*")])
        if path:
            self.iso_var.set(path)

    # ---- busy state ------------------------------------------------------
    def set_busy(self, kind):
        self.busy = kind
        flag = ["disabled"] if kind else ["!disabled"]
        self.download_btn.state(flag)
        if IS_WINDOWS:
            self.flash_btn.state(flag)
            self.refresh_btn.state(flag)
            self.legacy_btn.state(flag)
        self.cancel_btn.state(["!disabled"] if kind == "download" else ["disabled"])

    # ---- download --------------------------------------------------------
    def start_download(self):
        entry = self.selected_entry()
        folder = self.folder_var.get().strip()
        link = self.link_var.get().strip()
        if self.busy:
            return
        if link:
            if urlparse(link).scheme not in ("http", "https"):
                messagebox.showinfo("Download", "The direct link must start with http.",
                                    parent=self)
                return
            if entry:  # keep the selected image's name and checksums
                entry = replace(entry, url=link)
            else:
                entry = IsoEntry(Path(unquote(urlparse(link).path)).name, link)
        if not entry:
            messagebox.showinfo("Download", "Select an image first.", parent=self)
            return
        if not folder:
            messagebox.showinfo("Download", "Choose a destination folder.", parent=self)
            return
        self.cancel.clear()
        self.set_busy("download")
        self.progress["value"] = 0
        self.status_var.set("Starting...")

        def progress(stage, done, total, speed=None):
            self.ui(self._show_progress, stage, done, total, speed)

        def work():
            return fetch_iso(entry, Path(folder).expanduser().resolve(), progress,
                             self.cancel, lambda m: self.ui(self.log, m))

        def ok(result):
            path, verified = result
            self.set_busy(None)
            self.progress["value"] = 100
            self.iso_var.set(str(path))
            note = "checksum OK" if verified else "NOT verified (no checksum published)"
            self.status_var.set(f"Saved {path.name} - {note}")
            self.log(f"Saved to {path} ({note})")
            if self.auto_flash.get() and verified:
                self.start_flash()
            else:
                messagebox.showinfo("Download finished", f"{path}\n\n{note}", parent=self)

        def error(exc):
            self.set_busy(None)
            if isinstance(exc, Cancelled):
                self.status_var.set("Cancelled. Click Download again to resume.")
                self.log("Download cancelled.")
            elif isinstance(exc, (NotAnIso, urllib.error.HTTPError)):
                self.status_var.set("Automatic download failed. See the log.")
                self.log(str(exc))
                if messagebox.askyesno(
                        "Automatic download failed",
                        f"{exc}\n\nOpen the download page in your browser? You can then "
                        "copy the file's link into 'Direct link' and click Download.",
                        parent=self):
                    webbrowser.open(entry.url)
            else:
                self.fail("Download failed", exc)

        self.run_bg(work, ok, error)

    def _show_progress(self, stage, done, total, speed):
        text = f"{stage}: {human(done)}"
        if total:
            self.progress["value"] = done * 100 / total
            text += f" of {human(total)} ({done * 100 / total:.1f}%)"
        if speed:
            text += f" at {human(speed)}/s"
            if total:
                left = int((total - done) / speed)
                text += f", {left // 60}m {left % 60:02d}s left"
        self.status_var.set(text)

    # ---- USB -------------------------------------------------------------
    def refresh_disks(self):
        if self.busy:
            return
        self.disks = []
        self.disk_box["values"] = []
        self.disk_var.set("Searching...")

        def ok(disks):
            self.disks = disks
            self.disk_box["values"] = [
                f"Disk {d['Number']}: {d['Name']} - {human(d['Size'])} {d['Letters']}"
                for d in disks]
            # Never preselect a drive: the user must choose what gets erased.
            self.disk_var.set("Choose a USB drive" if disks else "No USB drive found")

        def error(exc):
            self.disk_var.set("Could not list drives")
            self.log(f"Drive listing failed: {exc}")

        self.run_bg(list_usb_disks, ok, error)

    def elevate(self):
        if self.busy:
            messagebox.showinfo("Busy", "Wait for the current task to finish.", parent=self)
        elif relaunch_as_admin():
            self.destroy()

    def start_flash(self):
        if self.busy or not IS_WINDOWS:
            return
        if not is_admin():
            messagebox.showwarning(
                "Administrator needed",
                "Click 'Restart as administrator', then choose the ISO and USB drive.",
                parent=self)
            return
        iso = Path(self.iso_var.get().strip())
        if not iso.is_file() or iso.suffix.lower() != ".iso":
            messagebox.showinfo("USB", "Choose an existing .iso file.", parent=self)
            return
        index = self.disk_box.current()
        if index < 0 or index >= len(self.disks):
            messagebox.showinfo("USB", "Choose a USB drive, then click ERASE & CREATE USB.",
                                parent=self)
            return
        disk = self.disks[index]
        answer = simpledialog.askstring(
            "Confirm erase",
            f"EVERY partition and file on this drive will be destroyed:\n\n"
            f"{self.disk_var.get()}\n\nType ERASE to continue.", parent=self)
        if answer != "ERASE":
            self.log("USB creation not confirmed.")
            return
        self.set_busy("flash")
        self.usb_progress["value"] = 0
        self.usb_status_var.set("Starting...")

        def step(pct, msg):
            self.usb_progress["value"] = pct
            self.usb_status_var.set(msg)

        def ok(_):
            self.usb_status_var.set("USB drive ready.")
            self.set_busy(None)
            self.refresh_disks()
            messagebox.showinfo("USB ready", "Done. Eject the drive safely.", parent=self)

        def error(exc):
            self.usb_status_var.set("USB creation failed. See the log.")
            self.set_busy(None)
            self.refresh_disks()
            if "Vista-or-newer" in str(exc):
                self.log(str(exc))
                if messagebox.askyesno(
                        "Different method needed",
                        "Nothing was erased. If this is an XP, 2000 or 2003 image, "
                        "prepare it with WinSetupFromUSB now?", parent=self):
                    self.start_legacy()
            else:
                self.fail("USB creation failed", exc)

        self.run_bg(lambda: flash_usb(iso.resolve(), disk,
                                      lambda p, m: self.ui(step, p, m),
                                      lambda m: self.ui(self.log, m)), ok, error)

    # ---- XP / 2000 / 2003 --------------------------------------------
    def start_legacy(self):
        if self.busy or not IS_WINDOWS:
            return
        if not is_admin():
            messagebox.showwarning("Administrator needed",
                                   "Click 'Restart as administrator' first.", parent=self)
            return
        iso = Path(self.iso_var.get().strip())
        if not iso.is_file() or iso.suffix.lower() != ".iso":
            messagebox.showinfo("USB", "Choose an existing .iso file.", parent=self)
            return
        if not os.path.isfile(self.winsetup_path):
            messagebox.showinfo(
                "WinSetupFromUSB needed",
                "XP-era Windows needs the free tool WinSetupFromUSB.\n\n"
                "Download it from winsetupfromusb.com, unpack it, then select "
                "WinSetupFromUSB_x64.exe (64-bit Windows) in the next window.",
                parent=self)
            path = filedialog.askopenfilename(
                parent=self, title="Select WinSetupFromUSB",
                filetypes=[("WinSetupFromUSB", "WinSetupFromUSB*.exe")])
            if not path:
                if messagebox.askyesno("WinSetupFromUSB", "Open the download website?",
                                       parent=self):
                    webbrowser.open("https://www.winsetupfromusb.com/downloads/")
                return
            self.winsetup_path = os.path.normpath(path)
        self.set_busy("prepare")
        self.usb_status_var.set("Mounting ISO...")

        def ok(drive):
            self.set_busy(None)
            self.clipboard_clear()
            self.clipboard_append(drive)
            try:
                subprocess.Popen([self.winsetup_path],
                                 cwd=os.path.dirname(self.winsetup_path))
            except OSError as exc:
                self.fail("Could not start WinSetupFromUSB", exc)
                return
            self.usb_status_var.set(f"ISO mounted at {drive} - continue in WinSetupFromUSB.")
            self.log(f"ISO mounted at {drive}. Eject it after WinSetupFromUSB finishes.")
            messagebox.showinfo(
                "Finish in WinSetupFromUSB",
                "1. Select your USB drive. CHECK IT CAREFULLY.\n"
                "2. Tick 'Auto format it with FBinst' and choose NTFS. "
                "This ERASES the drive.\n"
                "3. Tick 'Windows 2000/XP/2003 Setup', click '...' and choose "
                f"{drive} (copied to your clipboard).\n"
                "4. Click GO and wait until it reports that the job is done.\n"
                f"5. Eject drive {drive} in File Explorer.", parent=self)

        def error(exc):
            self.set_busy(None)
            self.usb_status_var.set("Could not prepare the ISO.")
            self.fail("XP USB preparation failed", exc)

        self.run_bg(lambda: mount_legacy_iso(iso.resolve()), ok, error)

    def _on_close(self):
        if self.busy == "flash":
            messagebox.showwarning("Busy", "The USB drive is being written. Please wait.",
                                   parent=self)
            return
        if self.busy == "download":
            if not messagebox.askyesno("Quit", "Stop the download and quit?", parent=self):
                return
            self.cancel.set()
        self.destroy()


def main():
    # Ask for administrator rights (needed for USB creation) right at launch.
    # If the prompt is declined, the app still opens for browsing and downloads.
    if IS_WINDOWS and not is_admin() and ELEVATED_FLAG not in sys.argv:
        if relaunch_as_admin():
            return
    if IS_WINDOWS:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
