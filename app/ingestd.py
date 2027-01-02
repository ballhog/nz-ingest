#!/usr/bin/env python3
"""
nz-ingest - drop files in a folder, review the plan, then it sorts them.

  drop folder  ->  scan  ->  plan  ->  YOU APPROVE  ->  execute  ->  manifest

Pure stdlib. No pip install, no framework. Serves a small web UI for the
approval step.

THE FOUR RULES, all earned the hard way on 2026-09-02
  1. Verify before dedupe. A truncated file has a UNIQUE hash, so
     content-based dedupe treats it as a keeper and can delete the intact
     original in its favour. Integrity is established first, always.
  2. Identity is not the filename. Camera counters cycle; the same basename
     is several different photographs. Identity is
     serial|imagenumber|datetime, with the hash authoritative for exact
     duplicates.
  3. Nothing is ever deleted. Damaged files, duplicates and conflicts are
     moved into parked trees. Deletion is a separate human act.
  4. Nothing moves without a plan you approved, and every move is
     journalled so the whole batch can be put back.

CONFIG (environment)
  NZ_DROP      drop folder                      default /drop
  NZ_ARCHIVE   archive root to sort into        default /archive
  NZ_DB        sqlite manifest                  default /data/ingest.db
  NZ_PORT      web UI port                      default 8077
  NZ_SETTLE    seconds of no size change before a drop is considered
               finished copying                 default 20
  NZ_READONLY  set to 1 to refuse all execution (dry-run appliance)

CLI
  ingestd.py                       run the daemon + web UI
  ingestd.py --baseline PATH...    scan existing archive into the manifest
                                   (add --hash for exact-duplicate matching;
                                   slow, reads every byte)
  ingestd.py --import-manifest F   load a photo-manifest.py TSV instead
  ingestd.py --plan PATH           scan a folder, print the plan, exit
"""

import datetime
import hashlib
import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mediacheck                                            # noqa: E402
from store import Store, ident_of                            # noqa: E402

DROP = os.environ.get('NZ_DROP', '/drop')
ARCHIVE = os.environ.get('NZ_ARCHIVE', '/archive')
DB = os.environ.get('NZ_DB', '/data/ingest.db')
# A folder in the archive that is a second drop folder: whatever is put there
# gets sorted into the archive around it. Only used when it exists.
INCOMING = os.environ.get('NZ_INCOMING', '_Incoming').strip('/')
PORT = int(os.environ.get('NZ_PORT', '8077'))
SETTLE = int(os.environ.get('NZ_SETTLE', '20'))
READONLY = os.environ.get('NZ_READONLY', '') == '1'

VERSION = '1.8.2'
# Where the update button pulls from - a raw-file base URL, e.g.
#   https://raw.githubusercontent.com/<user>/nz-ingest/main/app
# Left empty the panel simply reports that no source is configured. Nothing
# is ever fetched unless you press the button.
UPDATE_BASE = os.environ.get('NZ_UPDATE_BASE', '').rstrip('/')
# Optional token for a PRIVATE repo. raw.githubusercontent.com will not serve
# private content at all, so when a token is present the raw URL is rewritten
# to GitHub's contents API, which does. A fine-grained token with read-only
# "Contents" on this one repo is all that is needed.
UPDATE_TOKEN = os.environ.get('NZ_UPDATE_TOKEN', '').strip()
CODE_DIR = os.path.dirname(os.path.abspath(__file__))
CODE_FILES = ('ingestd.py', 'mediacheck.py', 'store.py')

# Top-level names skipped when walking the ARCHIVE root: the app's own parked
# trees, its database, and any other application's storage that happens to
# live on the same dataset (Immich's library, for one). Never applied below
# the top level, and never to the drop folder.
EXCLUDE = set(x for x in os.environ.get(
    'NZ_EXCLUDE',
    'Documents,Favorites,photos,_audit,_ingest,_quarantine,_duplicates,_conflicts,_undated,'
    '.ix-apps,ix-applications').split(',') if x)

if INCOMING:
    EXCLUDE.add(INCOMING)

# What an app keeps as one thing. Taking such a folder apart would destroy
# it, so in a drop folder it is left where it is.
BUNDLES = ('.photoslibrary', '.aplibrary', '.photolibrary', '.migratedphotolibrary',
           '.lrlibrary', '.lrdata', '.lrcat-data', '.cocatalog', '.cosessiondb',
           '.fcpbundle', '.imovielibrary', '.tvlibrary', '.musiclibrary', '.app',
           '.bundle', '.sparsebundle', '.logicx', '.band', '.backupdb')

DAMAGED = ('ZERO', 'TRUNCATED', 'HEADER_BAD', 'NO_MOOV', 'SUSPECT')
PICTURES = {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.gif', '.tif', '.tiff', '.bmp', '.webp', '.dng', '.arw', '.sr2',
            '.cr2', '.cr3', '.crw', '.nef', '.nrw', '.orf', '.raf', '.rw2', '.srw', '.pef', '.raw', '.psd', '.mov',
            '.mp4', '.m4v', '.avi', '.mts', '.m2ts', '.mpg', '.mpeg', '.dv', '.3gp', '.insv', '.insp', '.wmv', '.mkv'}
# Small files next to a photo with its location, tags or edits.
SIDE = ('.xmp', '.aae')
MEDIA_FMTS = ('tiff', 'jpeg', 'png', 'bmff')

# Pictures shown on the page are taken from this year on.
SAMPLE_FROM = 2023

PARK = {
    'QUARANTINE': '_quarantine',
    'DUPLICATE': '_duplicates',
    'CONFLICT': '_conflicts',
    'UNDATED': '_undated',
    'OTHER': '_undated',
}

ACTION_HELP = {
    'FILE': 'Sorted into the archive by the day it was taken. Files with its '
            'location or edits (.xmp, .aae) stay with their photo.',
    'QUARANTINE': 'Damaged. Parked, never deleted — inspect before discarding.',
    'DUPLICATE': 'Byte-identical to a file already in the archive. Parked.',
    'CONFLICT': 'Same camera frame as an existing file but different bytes. '
                'One of them may be damaged or edited — needs your eyes.',
    'UNDATED': 'No date inside or in the name, or one that cannot be right, '
               'so it cannot be sorted. Parked.',
    'OTHER': 'Not a media format this tool checks, and no photo in the '
             'archive to go with. Parked, next to its photo if that is '
             'parked too.',
    'SKIP': 'Could not be read at all — usually permissions. Nothing done.',
}

VERDICT_HELP = {
    'ZERO': 'Zero bytes — the file holds nothing. For a photo that means it '
            'never arrived, and no copy or replica can bring it back. For '
            'source code and placeholders an empty file is often correct, so '
            'check what kind of file it is before reading anything into it. '
            'The empty files that photo and video apps keep inside their own '
            'libraries are left out, unless it is a photo or video.',
    'TRUNCATED': 'Shorter than its own metadata says it should be — read from '
                 'the file\'s header, not guessed from its size. The embedded '
                 'preview often still displays, which is how this hides in a '
                 'photo library.',
    'HEADER_BAD': 'The structure did not parse. Either the file is damaged '
                  'further in than a truncation, or it is a format this '
                  'checker does not know — which is a gap in the checker, not '
                  'a fault in the file.',
    'NO_MOOV': 'A video container with no moov box, so it carries no index '
               'and most players will refuse it. Still images in the same '
               'family (HEIC, AVIF) legitimately have none and are not '
               'counted here.',
    'ERROR': 'NOT damage — these could not be opened at all, almost always '
             'permissions. Their real condition is unknown. Any non-zero '
             'count here means the scan did not cover the archive and should '
             'be re-run as a user that can read all of it.',
}

store = None
lock = threading.Lock()
progress = {'batch': None, 'done': 0, 'total': 0, 'phase': ''}

# The baseline is a long job on a machine that reboots. Its state lives on
# disk beside the database so an interrupted scan can pick up where it left
# off - and so the daemon can resume one by itself after a restart, which is
# what three lost scans on 2026-09-02 argued for.
JOB = {'running': False, 'phase': 'idle', 'root': '', 'hash': False,
       'done': 0, 'skipped': 0, 'total': 0, 'started': 0, 'rate': 0.0,
       'note': '', 'file': '', 'cpu': 0.0, 'mem_mb': 0, 'io_mb': 0.0}
JOB_STATE = os.path.join(os.path.dirname(os.path.abspath(DB)),
                         'baseline.state')
_stop = threading.Event()

# System stats sampling for the status panel.
_last_stat = None
def sample_stats():
    """CPU %, memory (MB), disk I/O (MB/s). Pure /proc parsing, no psutil."""
    global _last_stat
    stats = {'cpu': 0.0, 'mem_mb': 0, 'io_mb': 0.0}
    try:
        # CPU: /proc/self/stat gives utime+stime in ticks. To get %, we need
        # to track the delta and divide by elapsed wall time.
        with open('/proc/self/stat') as f:
            parts = f.read().split()
            utime, stime = int(parts[13]), int(parts[14])
            cpu_ticks = utime + stime
        now = time.time()
        if _last_stat and _last_stat.get('cpu_ticks') is not None:
            delta_ticks = cpu_ticks - _last_stat['cpu_ticks']
            elapsed = now - _last_stat['time']
            if elapsed > 0:
                # Assume 100 ticks/sec (typical on Linux); compare to 1 core
                # at 100%. Divide by elapsed to get utilization percentage.
                cpu_pct = (delta_ticks / 100.0) / elapsed * 100.0
                stats['cpu'] = round(min(100.0, cpu_pct), 1)
        if _last_stat is None:
            _last_stat = {}
        _last_stat['cpu_ticks'] = cpu_ticks
        _last_stat['time'] = now
    except:
        pass
    try:
        # Memory: /proc/self/status has VmRSS
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    kb = int(line.split()[1])
                    stats['mem_mb'] = kb // 1024
                    break
    except:
        pass
    try:
        # Disk I/O: sample /proc/diskstats for read+write bytes.
        # This is a simple cumulative counter; calculate delta over time.
        with open('/proc/diskstats') as f:
            io_bytes = 0
            for line in f:
                # Only count the main data partition (usually sda or similar).
                # Format: major minor name reads_completed reads_merged reads_sectors
                #         reads_time writes_completed writes_merged writes_sectors...
                parts = line.split()
                if len(parts) >= 10 and parts[2] in ('sda', 'sdb', 'nvme0n1'):
                    # Sectors are 512 bytes each; sum reads + writes
                    reads = int(parts[5])  # read sectors
                    writes = int(parts[9])  # write sectors
                    io_bytes += (reads + writes) * 512
            if _last_stat and _last_stat.get('io_bytes') is not None:
                delta = max(0, io_bytes - _last_stat['io_bytes'])
                elapsed = time.time() - _last_stat['time']
                if elapsed > 0:
                    stats['io_mb'] = round(delta / (1024*1024*elapsed), 1)
        # Update shared state (don't overwrite, merge)
        if _last_stat is None:
            _last_stat = {}
        _last_stat['io_bytes'] = io_bytes
    except:
        pass
    return stats


def job_save():
    try:
        with open(JOB_STATE, 'w') as f:
            json.dump({'running': JOB['running'], 'root': JOB['root'],
                       'hash': JOB['hash']}, f)
    except OSError:
        pass


def job_load():
    try:
        with open(JOB_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def judged(rel, row):
    """Apps keep empty files inside their libraries: locks, logs that were
    written out, markers. Those are as they should be, a photo isn't."""
    parts = rel.lower().split('/')
    at = next((i for i, d in enumerate(parts[:-1]) if d.endswith(BUNDLES)), None)
    if (row['verdict'] == 'ZERO' and at is not None
            and os.path.splitext(parts[-1])[1] not in PICTURES
            and not any(d in ('originals', 'original media') or d.startswith('masters')
                        for d in parts[at + 1:-1])):
        row['verdict'] = 'EMPTY'
    return row


def recheck():
    """Look again at the files on the list of those that need a look, at every
    start: a newer version may know better, and a scan skips what is unchanged."""
    n = 0
    for r in store.damaged_files(limit=100000):
        p = archive_file(r['path'])
        now = p and judged(r['path'], mediacheck.inspect(p, False))
        if (now and now['verdict'] not in ('ERROR', r['verdict'])
                and (now['size'], now['mtime']) == (r['size'], str(r['mtime']))):
            store.add_file(r['path'], dict(now, sha256=r['sha256']))
            n += 1
    store.commit()
    if n:
        sys.stderr.write('%d files are off the list of those that need a look\n' % n)
    return n


def run_baseline(root, want_hash=False, resume=True):
    """Inspect every file under root into the manifest.

    resume=True skips files already recorded with the same size and mtime.
    That makes an interrupted scan cheap to continue instead of a full
    re-walk, which matters because this job outlives neither reboots nor
    container restarts.
    """
    if JOB['running']:
        raise RuntimeError('a scan is already running')
    _stop.clear()
    JOB.update({'running': True, 'phase': 'walking', 'root': root,
                'hash': bool(want_hash), 'done': 0, 'skipped': 0,
                'total': 0, 'started': time.time(), 'rate': 0.0, 'note': ''})
    job_save()
    try:
        paths = walk_files(root)
        JOB['total'] = len(paths)

        JOB['phase'] = 'reading manifest'
        known = {r['path']: (r['size'], str(r['mtime'])) for r in
                 store.db.execute('SELECT path, size, mtime FROM files')}
        whole = os.path.abspath(root) == os.path.abspath(ARCHIVE)
        gone, moved = [], {}
        if whole:
            JOB['phase'] = 'looking for moved files'
            here = {rel_to_archive(p) for p in paths}
            gone = [k for k in known if k not in here and not still_there(k)]
            for k in gone if resume else []:
                moved.setdefault((os.path.basename(k),) + known[k],
                                 []).append(k)
        carried = 0
        if not resume:
            known = {}

        JOB['phase'] = 'inspecting'
        t0 = time.time()
        n = 0
        for p in paths:
            if _stop.is_set():
                JOB['note'] = 'stopped at %d of %d' % (JOB['done'], JOB['total'])
                break
            # Track current file for the status readout panel.
            JOB['file'] = os.path.basename(p)
            rel = rel_to_archive(p)
            if rel in known:
                try:
                    st = os.stat(p)
                    if (known[rel][0] == st.st_size
                            and known[rel][1] == str(int(st.st_mtime))):
                        JOB['skipped'] += 1
                        JOB['done'] += 1
                        continue
                except OSError:
                    pass
            elif moved:
                # Same name, size and time as one file that is gone from
                # where it was: that file, so nothing has to be read again.
                try:
                    st = os.stat(p)
                    was = moved.get((os.path.basename(p), st.st_size,
                                     str(int(st.st_mtime))), ())
                except OSError:
                    was = ()
                if len(was) == 1 and store.rename_file(was[0], rel):
                    moved.pop((os.path.basename(p), st.st_size,
                               str(int(st.st_mtime))))
                    carried += 1
                    JOB['done'] += 1
                    if carried % 500 == 0:
                        store.commit()
                    continue
            r = judged(rel, mediacheck.inspect(p, want_hash))
            store.add_file(rel, r)
            n += 1
            JOB['done'] += 1
            # Sample system stats and commit every 500 files.
            if n % 500 == 0:
                store.commit()
                el = time.time() - t0
                JOB['rate'] = n / el if el else 0.0
                # Sample CPU, memory, disk I/O for the UI.
                s = sample_stats()
                JOB.update(s)
        if not _stop.is_set():
            for k in gone:
                store.drop_file(k)
        store.commit()
        # Final stats.
        s = sample_stats()
        JOB.update(s)
        if not _stop.is_set():
            JOB['note'] = ('%d files, %d inspected, %d unchanged'
                           % (JOB['total'], n, JOB['skipped']))
            if carried:
                JOB['note'] += ', %d moved' % carried
            if len(gone) > carried:
                JOB['note'] += ', %d gone' % (len(gone) - carried)
    finally:
        JOB.update({'running': False, 'phase': 'idle', 'rate': 0.0})
        job_save()
    return JOB['note']


def job_start(root=None, want_hash=False, resume=True):
    root = root or ARCHIVE
    t = threading.Thread(target=run_baseline, args=(root, want_hash, resume),
                         daemon=True)
    t.start()
    return t


# ----------------------------------------------------------------- firmware

def fw_local():
    """Short hash and size of each running source file."""
    out = {}
    for f in CODE_FILES:
        try:
            b = open(os.path.join(CODE_DIR, f), 'rb').read()
            out[f] = {'bytes': len(b),
                      'sha': hashlib.sha256(b).hexdigest()[:12]}
        except OSError:
            out[f] = {'bytes': 0, 'sha': '-'}
    return out


def _peek(b, n=60):
    """First few bytes as printable text, for error messages. Knowing what
    actually came back is the difference between a five-second fix and an
    hour of guessing."""
    try:
        t = b[:n].decode('utf-8', 'replace')
    except Exception:                                       # noqa: BLE001
        t = repr(b[:n])
    return t.replace('\n', ' ').replace('\r', ' ').strip() or '(empty)'


def fw_url(fname):
    """Resolve one file's URL, switching to the API form for private repos.

    raw.githubusercontent.com/OWNER/REPO/BRANCH/app/x.py
      -> api.github.com/repos/OWNER/REPO/contents/app/x.py?ref=BRANCH
    """
    base = '%s/%s' % (UPDATE_BASE, fname)
    if not UPDATE_TOKEN or 'raw.githubusercontent.com' not in base:
        return base
    tail = base.split('raw.githubusercontent.com/', 1)[1]
    bits = tail.split('/')
    if len(bits) < 4:
        return base
    owner, repo, branch = bits[0], bits[1], bits[2]
    path = '/'.join(bits[3:])
    return ('https://api.github.com/repos/%s/%s/contents/%s?ref=%s'
            % (owner, repo, path, branch))


def fw_repo():
    """(owner, repo, branch, subpath) from a raw.githubusercontent base, or
    None when the source is not GitHub."""
    parts = UPDATE_BASE.split('raw.githubusercontent.com/', 1)
    if len(parts) < 2:
        return None
    tail = parts[1]
    bits = [b for b in tail.split('/') if b]
    if len(bits) < 3:
        return None
    return (bits[0], bits[1], bits[2], '/'.join(bits[3:]))


def fw_commits():
    """Last commit per file: short sha, subject, date.

    Decoration, not function. It must NEVER raise: an update that works is
    worth more than knowing which commit it came from, and an early version
    of this let a metadata failure block the install entirely.
    """
    try:
        return _fw_commits()
    except Exception:                                       # noqa: BLE001
        return {}


def _fw_commits():
    info = {}
    r = fw_repo()
    if not r:
        return info
    import urllib.request
    import urllib.error
    owner, repo, branch, sub = r
    for f in CODE_FILES:
        path = ('%s/%s' % (sub, f)) if sub else f
        url = ('https://api.github.com/repos/%s/%s/commits'
               '?path=%s&sha=%s&per_page=1' % (owner, repo, path, branch))
        try:
            req = urllib.request.Request(url, headers=fw_headers())
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            if not data:
                continue
            c = data[0]
            msg = (c.get('commit', {}).get('message') or '').split('\n')[0]
            info[f] = {
                'rev': (c.get('sha') or '')[:7],
                'msg': msg[:90],
                'when': (c.get('commit', {}).get('committer', {})
                         .get('date') or ''),
                'who': (c.get('commit', {}).get('author', {})
                        .get('name') or ''),
            }
        except Exception:                                   # noqa: BLE001
            continue
    return info


def fw_record(commits):
    """Remember what was installed, so the panel can show installed revision
    against latest without another round trip."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(DB)),
                               'firmware.json'), 'w') as fh:
            json.dump({'at': int(time.time()), 'version': VERSION,
                       'commits': commits}, fh)
    except OSError:
        pass


def fw_installed():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(DB)),
                               'firmware.json')) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def fw_headers():
    h = {'User-Agent': 'nz-ingest'}
    if UPDATE_TOKEN:
        h['Authorization'] = 'Bearer ' + UPDATE_TOKEN
        h['Accept'] = 'application/vnd.github.raw'
        h['X-GitHub-Api-Version'] = '2022-11-28'
    return h


def fw_fetch():
    """Pull each source file and refuse anything that will not compile.

    The gate matters more than the fetch: a truncated download or a syntax
    error written over a running app is a brick, and nothing inside the
    container could then serve a page to fix it from.
    """
    if not UPDATE_BASE:
        raise RuntimeError('NZ_UPDATE_BASE is not set')
    import urllib.request
    import urllib.error
    got = {}
    for f in CODE_FILES:
        url = fw_url(f)
        req = urllib.request.Request(url, headers=fw_headers())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                b = r.read()
        except urllib.error.HTTPError as exc:
            hint = ''
            if exc.code == 404:
                hint = (' — repo/branch/path wrong, or the repo is private and '
                        'NZ_UPDATE_TOKEN is not set' if not UPDATE_TOKEN
                        else ' — path wrong, or the token cannot read this repo')
            elif exc.code in (401, 403):
                hint = ' — token rejected or lacks Contents:read on this repo'
            raise RuntimeError('%s: HTTP %s%s' % (f, exc.code, hint))
        if len(b) < 600:
            raise RuntimeError('%s came back only %d bytes - refusing (%s)'
                               % (f, len(b), _peek(b)))
        # utf-8-sig strips a BOM. Anything that has passed through a Windows
        # editor on its way to the repo may carry three invisible bytes at the
        # front, and Python rejects those as a syntax error on line 1.
        try:
            text = b.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise RuntimeError('%s is not text: %s (%s)'
                               % (f, exc, _peek(b)))
        if text.lstrip().startswith(('<!DOCTYPE', '<html', '<?xml')):
            raise RuntimeError(
                '%s came back as a web page, not code - the base URL is '
                'pointing at a GitHub page rather than raw content. It must '
                'start https://raw.githubusercontent.com/ (got: %s)'
                % (f, _peek(b)))
        try:
            compile(text, f, 'exec')
        except SyntaxError as exc:
            raise RuntimeError('%s does not compile: %s (starts: %s)'
                               % (f, exc, _peek(b)))
        got[f] = text.encode('utf-8')      # normalised, BOM removed
    return got


def fw_compare(got):
    loc = fw_local()
    out = {}
    for f, b in got.items():
        sha = hashlib.sha256(b).hexdigest()[:12]
        out[f] = {'bytes': len(b), 'sha': sha,
                  'changed': sha != loc[f]['sha']}
    return out


def fw_install(got, commits=None):
    """Write the verified files, keeping .bak copies, then exit so the
    container's restart policy brings the new code up."""
    for f, b in got.items():
        path = os.path.join(CODE_DIR, f)
        if os.path.exists(path):
            shutil.copy2(path, path + '.bak')
        tmp = path + '.new'
        with open(tmp, 'wb') as fh:
            fh.write(b)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    fw_record(commits or {})
    threading.Timer(1.2, lambda: os._exit(3)).start()


# ------------------------------------------------------------------ helpers

def rel_to_archive(p):
    p = os.path.abspath(p)
    a = os.path.abspath(ARCHIVE)
    return os.path.relpath(p, a) if p.startswith(a + os.sep) else p


def still_there(rel):
    """Is a file of the manifest where it was? Only a clear no counts: a
    folder that can't be read or a drive that isn't mounted proves nothing.
    Folders that no longer count as the archive do count as a no."""
    if rel.split('/')[0] in EXCLUDE and '/' in rel:
        return False
    if not os.path.isdir(ARCHIVE) or not os.listdir(ARCHIVE):
        return True
    try:
        os.lstat(os.path.join(ARCHIVE, rel))
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def present(row, want_hash=False):
    """A row of the manifest as the file is now, or None if it is gone. A
    file that moved must never stand in the way of its own copy."""
    rel = row['path']
    if not still_there(rel):
        store.drop_file(rel)
        return None
    p = archive_file(rel)
    if not p:
        return None
    try:
        st = os.stat(p)
    except OSError:
        return None
    if (st.st_size == row['size'] and str(int(st.st_mtime)) == str(row['mtime'])
            and (row['sha256'] or not want_hash)):
        return dict(row)
    now = mediacheck.inspect(p, True)
    if now['verdict'] == 'ERROR':
        return None
    store.add_file(rel, now)
    return dict(now, path=rel, ident=ident_of(now))


def same_bytes(r):
    """Where the archive has this very file, or ''."""
    for row in store.by_hash(r['sha256']):
        now = present(row, True)
        if now and now['sha256'] == r['sha256']:
            return now['path']
    for row in store.unhashed_like(r):
        now = present(row, True)
        if now and now['sha256'] == r['sha256']:
            return now['path']
    return ''


def same_frame(r):
    """The archive's version of this camera frame, or ''. The raw and the
    jpeg of one shot are two files that belong together, not a conflict."""
    ext = os.path.splitext(r['rel'])[1].lower()
    for row in store.by_ident(r['ident']):
        if os.path.splitext(row['path'])[1].lower() == ext:
            now = present(row)
            if now and now['ident'] == r['ident']:
                return now['path']
    return ''


def archive_file(rel):
    """Full path of a file in the manifest, or None if it is gone or if it
    is not (or no longer) inside the archive."""
    root = os.path.realpath(ARCHIVE)
    p = os.path.realpath(os.path.join(root, rel or ''))
    return p if p.startswith(root + os.sep) and os.path.isfile(p) else None


def sample_photos(store, first, last, n):
    """Up to n random photos from those years that are still where the last
    scan saw them. A time is used once, so the raw and the jpeg of one shot
    don't both show up."""
    out, seen = [], set()
    for r in store.photos_between(first, last):
        if r['dt'] not in seen and archive_file(r['path']):
            seen.add(r['dt'])
            out.append(dict(r))
            if len(out) >= n:
                break
    return out


def date_dir(dt):
    """'2021:07:03 14:22:31' -> '2021/07/03'. Empty if unusable."""
    if not dt or len(dt) < 10:
        return ''
    d = dt[:10].replace(':', '/').replace('-', '/')
    parts = d.split('/')
    if len(parts) != 3 or not all(x.isdigit() for x in parts):
        return ''
    y, m, day = parts
    if not (1970 <= int(y) <= 2100):
        return ''
    return '%s/%s/%s' % (y, m, day)


NAME_DATE = re.compile(r'(?<!\d)((?:19|20)\d\d)([-_. ]?)(0[1-9]|1[0-2])\2'
                       r'(0[1-9]|[12]\d|3[01])(?!\d)')
PLACE = re.compile(rb"""GPSLatitude\s*(?:=\s*["']|>)\s*-?\d""")


def day_of(r):
    """Which day a file is sorted into: when it was taken, else the date in
    its name, else when it was last saved. -> ('2021/07/03', why) or ('', '')
    The drive's own date never counts: often that is when it was copied."""
    inside = date_dir(r['dt'])
    if inside and not r.get('saved'):
        return inside, 'taken on %s' % r['dt'][:10]
    m = NAME_DATE.search(os.path.basename(r['src']))
    if m:
        try:
            d = datetime.date(int(m[1]), int(m[3]), int(m[4]))
            if d <= datetime.date.today() + datetime.timedelta(days=1):
                return d.strftime('%Y/%m/%d'), \
                    'no date taken inside, %s is in the name' % d
        except ValueError:
            pass
    if inside:
        return inside, ('no date taken inside, last saved on %s, so the day '
                        'may be wrong' % r['dt'][:10])
    return '', ''


def belongs(name, photo):
    """Does this file go with that photo? x.xmp and x.jpg.xmp do for x.jpg."""
    return os.path.splitext(name)[0] in (photo, os.path.splitext(photo)[0])


def beside(name, photo, home):
    """Where a file that goes with `photo` has to lie when the photo is at
    `home`, which may have another name by now."""
    stem, ext = os.path.splitext(name)
    return (home if stem == os.path.basename(photo)
            else os.path.splitext(home)[0]) + ext


def rival(home, name, to='', ours=()):
    """The file of the same kind as `name` that the photo at `home` already
    has, or ''. Both ways to name it count, and .XMP is .xmp. `ours`: files
    that came with it just now, which only count under the very same name."""
    folder, photo = os.path.split(home)
    ext = os.path.splitext(name)[1].lower()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return ''
    return next((os.path.join(folder, n) for n in names if belongs(n, photo)
                 and os.path.splitext(n)[1].lower() == ext
                 and (os.path.join(folder, n) not in ours or
                      os.path.join(folder, n) == to)), '')


def has_place(path):
    """Does this .xmp say where the photo was taken?"""
    try:
        with open(path, 'rb') as f:
            return bool(PLACE.search(f.read(1 << 20)))
    except OSError:
        return False


def unique_dest(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 1
    while os.path.exists('%s_%d%s' % (stem, n, ext)):
        n += 1
        if n > 9999:
            raise IOError('cannot find a free name for %s' % path)
    return '%s_%d%s' % (stem, n, ext)


def walk_files(root, exclude_top=True):
    """Walk root, skipping junk dirs and (at the top level only) anything in
    NZ_EXCLUDE. The excludes matter: /archive holds Immich's own library and
    the parked trees, and neither belongs in a manifest of archive photos."""
    root = os.path.abspath(root)
    out = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=None):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in ('.Trashes', '.Spotlight-V100',
                                          '@Recycle', '.@__thumb'))
        if exclude_top and os.path.abspath(dirpath) == root:
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE]
        for name in sorted(filenames):
            if name in ('.DS_Store', 'Thumbs.db') or name.startswith('._'):
                continue
            out.append(os.path.join(dirpath, name))
    return out


def drops():
    """The drop folders there are, as (folder, name for the page)."""
    out = [(DROP, os.path.basename(DROP.rstrip('/')) or DROP)]
    own = os.path.join(ARCHIVE, INCOMING)
    if INCOMING and os.path.isdir(own) and \
            os.path.realpath(own) != os.path.realpath(DROP):
        out.insert(0, (own, INCOMING))
    return out


def dropped(left=None):
    """(folder, file) of everything waiting. What belongs to an app as one
    thing stays out; `left` collects the names of those."""
    out = []
    for top, _ in drops():
        for d, dirs, names in os.walk(top):
            keep = []
            for x in sorted(dirs):
                if x.lower().endswith(BUNDLES):
                    if left is not None:
                        left.append(os.path.relpath(os.path.join(d, x), top))
                elif x not in ('.Trashes', '.Spotlight-V100', '@Recycle',
                               '.@__thumb', '.fseventsd', '.TemporaryItems'):
                    keep.append(x)
            dirs[:] = keep
            out += [(top, os.path.join(d, x)) for x in sorted(names)
                    if x not in ('.DS_Store', 'Thumbs.db')
                    and not x.startswith('._')]
    return out


def safe_move(src, dst, expect_sha=''):
    """Move src->dst. Verifies before removing the source. Returns method."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.rename(src, dst)
        return 'rename'
    except OSError:
        pass
    tmp = dst + '.part'
    src_size = os.path.getsize(src)
    with open(src, 'rb') as i, open(tmp, 'wb') as o:
        shutil.copyfileobj(i, o, 1 << 20)
        o.flush()
        os.fsync(o.fileno())
    if os.path.getsize(tmp) != src_size:
        os.unlink(tmp)
        raise IOError('size mismatch after copy')
    if expect_sha:
        import hashlib
        h = hashlib.sha256()
        with open(tmp, 'rb') as f:
            while True:
                c = f.read(1 << 20)
                if not c:
                    break
                h.update(c)
        if h.hexdigest() != expect_sha:
            os.unlink(tmp)
            raise IOError('hash mismatch after copy')
    os.rename(tmp, dst)
    os.unlink(src)
    return 'copy'


# ------------------------------------------------------------------ planner

def is_side(r):
    return os.path.splitext(r['src'])[1].lower() in SIDE


def photos_of(items, sides):
    """{.xmp or .aae: the photos in the same folder that it goes with, the
    ones that are filed first}"""
    at, out = {}, {}
    for it in items:
        if os.path.splitext(it['src'])[1].lower() in PICTURES:
            at.setdefault(os.path.dirname(it['src']), []).append(it)
    for s in sides:
        d, name = os.path.split(s['src'])
        out[s['src']] = sorted(
            (p for p in at.get(d, ()) if belongs(name, os.path.basename(p['src']))),
            key=lambda p: (p['action'] == 'SKIP', p['action'] != 'FILE'))
    return out


def plan_side(bid, r, photo, sides):
    """Where an .xmp or .aae goes: always with its photo.
    -> (action, dest, reason)"""
    name, was = os.path.basename(r['src']), os.path.basename(photo['src'])
    if photo['action'] == 'SKIP':
        return 'SKIP', '', 'waits here with %s' % was
    home = photo['dest']
    parked = os.path.join(ARCHIVE, PARK['CONFLICT'], 'batch-%d' % bid,
                          r['rel']) if photo['action'] == 'FILE' \
        else beside(name, was, home)
    if photo['action'] == 'DUPLICATE':
        home = photo['dup_of'] if os.path.isabs(photo['dup_of']) \
            else archive_file(photo['dup_of'])
    elif photo['action'] != 'FILE':
        return 'OTHER', parked, 'parked with %s' % was
    if not home:
        return 'OTHER', parked, 'parked with %s' % was
    to = beside(name, was, home)
    there = rival(home, name)
    if not there and to not in sides:
        sides[to] = r['sha256']
        return 'FILE', to, (
            'stays with %s' % was if photo['action'] == 'FILE' else
            'goes to the copy of %s in the archive, which has none' % was)
    if sides.get(to) == r['sha256'] or there and \
            mediacheck.inspect(there, True)['sha256'] == r['sha256']:
        return 'OTHER', parked, 'the copy of %s that stays has the same' % was
    why = 'the copy of %s that stays has another %s' % (
        was, os.path.splitext(name)[1].lower())
    if there and has_place(r['src']) and not has_place(there):
        why += ', and only this one says where it was taken'
    return 'OTHER', parked, why


def side_dest(it, photos, went, items):
    """The same once the photos have moved, and maybe by another choice or
    under another name. None: its photo stayed, so it stays too."""
    photos = [p for p in photos if p['src'] in went]
    if not photos:
        return None
    filed = lambda p: p['action'] == 'FILE' or p['choice'] in ('file', 'swap')
    photo = min(photos, key=lambda p: not filed(p))
    name, was = os.path.basename(it['src']), os.path.basename(photo['src'])
    home = went[photo['src']]
    if filed(photo):
        to = beside(name, was, home)
        if not rival(home, name, to, went.values()):
            return to
        parked = [os.path.join(ARCHIVE, d) + os.sep for d in PARK.values()]
        return it['dest'] if it['dest'].startswith(tuple(parked)) else \
            os.path.join(ARCHIVE, PARK['CONFLICT'],
                         'batch-%d' % it['batch_id'], it['rel'])
    if photo['action'] == 'DUPLICATE' and it['action'] == 'FILE':
        kept = next((went[p['src']] for p in items if p['src'] in went and
                     filed(p) and p['sha256'] == photo['sha256']), None) or \
            archive_file(photo['dup_of'])
        to = kept and beside(name, was, kept)
        if kept and not rival(kept, name, to, went.values()):
            return to
    return beside(name, was, home)


def plan_batch(bid, root=None, items_out=None):
    """Inspect every file that was dropped, or every file under root, and
    decide what should happen to it."""
    paths = [(root, p) for p in walk_files(root, exclude_top=False)] \
        if root else dropped()
    progress.update({'batch': bid, 'done': 0, 'total': len(paths),
                     'phase': 'inspecting'})

    rows = []
    for i, (top, p) in enumerate(paths):
        r = mediacheck.inspect(p, True)          # always hash incoming
        r['src'] = p
        r['rel'] = os.path.relpath(p, top)
        r['ident'] = ident_of(r)
        r['pieces'] = ''
        if p.lower().endswith('.arw') and r['verdict'] not in DAMAGED + ('ERROR',):
            try:
                bad, compared = mediacheck.raw_pieces(p)
            except OSError:
                bad, compared = 0, False
            if bad:
                r['verdict'], r['bad'] = 'SUSPECT', bad
            else:
                r['pieces'] = (', no damaged pieces found' if compared else
                               ', only searched for holes: another kind of raw')
        rows.append(r)
        progress['done'] = i + 1

    progress['phase'] = 'planning'

    # media first, so sidecars can follow a decided parent
    rows.sort(key=lambda r: (2 if is_side(r) else
                             0 if r['fmt'] in MEDIA_FMTS else 1, r['rel']))

    seen_hash = {}         # hash -> chosen dest within this batch
    decided = {}           # (dir, stem) -> dest of the media file
    planned = []
    sides = {}             # dest -> hash of an .xmp or .aae from this batch

    # Those of a photo that is filed come first: they have the first right
    # to the place next to it.
    n = next((i for i, r in enumerate(rows) if is_side(r)), len(rows))
    later = rows[n:]
    for r in rows[:n] + [None] + later:
        if r is None:
            mates = photos_of(planned, later)
            later.sort(key=lambda r: [p['action'] != 'FILE'
                                      for p in mates.get(r['src'], [])[:1]])
            continue
        act = reason = dup_of = grp = ''
        dest = ''
        v = r['verdict']

        photo = (mates.get(r['src']) or [None])[0] if is_side(r) else None

        if v == 'ERROR':
            act, reason = 'SKIP', 'unreadable (permissions?) — nothing done'

        elif photo:
            act, dest, reason = plan_side(bid, r, photo, sides)
            grp = 'side'

        elif v in DAMAGED:
            act = 'QUARANTINE'
            reason = {'ZERO': 'zero bytes — no image data at all',
                      'TRUNCATED': 'file is shorter than its own metadata '
                                   'requires (expected %s bytes)'
                                   % r.get('expected'),
                      'HEADER_BAD': 'structure unreadable or inconsistent',
                      'NO_MOOV': 'video container has no moov box',
                      'SUSPECT': '%d piece%s inside the picture that '
                                 'do%s not belong there. Copy it again while '
                                 'the card still has it'
                                 % (r.get('bad', 0), 's'[:r.get('bad', 0) != 1],
                                    '' if r.get('bad', 0) != 1 else 'es')}[v]
            grp = v

        else:
            existing = same_bytes(r)
            if existing:
                act, dup_of = 'DUPLICATE', existing
                reason = 'byte-identical to a file already in the archive'
                grp = 'archive'
            elif r['sha256'] in seen_hash:
                act, dup_of = 'DUPLICATE', seen_hash[r['sha256']]
                reason = 'byte-identical to another file in this same batch'
                grp = 'batch'
            else:
                other = same_frame(r)
                if other:
                    act, dup_of = 'CONFLICT', other
                    reason = ('same camera frame as a file in the archive, '
                              'but different bytes')
                    grp = 'ident'
                    if other.lower().endswith('.arw'):
                        try:
                            bad, _ = mediacheck.raw_pieces(archive_file(other))
                        except (OSError, TypeError):
                            bad = 0
                        if bad:
                            grp = 'better'
                            reason = ('the one in the archive has %d damaged '
                                      'piece%s, and this one has none that '
                                      'were found' % (bad, 's'[:bad != 1]))
                elif r['fmt'] in MEDIA_FMTS:
                    dd, why = day_of(r)
                    wrong = mediacheck.clock_wrong(r['dt'], r['model'])
                    if wrong and dd == date_dir(r['dt']):
                        act, grp, reason = 'UNDATED', 'clock', wrong
                    elif dd:
                        act = 'FILE'
                        dest = os.path.join(ARCHIVE, dd,
                                            os.path.basename(r['src']))
                        reason = why + r['pieces']
                    else:
                        act = 'UNDATED'
                        reason = 'no date inside or in the name'
                else:
                    key = (os.path.dirname(r['src']),
                           os.path.splitext(os.path.basename(r['src']))[0])
                    if key in decided:
                        act = 'FILE'
                        dest = os.path.join(
                            os.path.dirname(decided[key]),
                            os.path.basename(r['src']))
                        reason = 'sidecar — follows %s' % os.path.basename(
                            decided[key])
                    else:
                        act = 'OTHER'
                        reason = 'not a checked media format'

        if act != 'FILE' and act != 'SKIP' and not dest:
            dest = os.path.join(ARCHIVE, PARK[act], 'batch-%d' % bid, r['rel'])

        if dest:
            dest = unique_dest(dest)

        if act == 'FILE' and not photo:
            seen_hash[r['sha256']] = dest
            if r['fmt'] in MEDIA_FMTS:
                decided[(os.path.dirname(r['src']),
                         os.path.splitext(os.path.basename(r['src']))[0])] = dest

        it = dict(r, action=act, dest=dest, reason=reason, dup_of=dup_of,
                  grp=grp, approved=(act != 'SKIP'))
        planned.append(it)
        if items_out is None:
            store.add_item(bid, it)

    if items_out is not None:
        items_out.extend(planned)
        return planned

    blocked = 1 if any(p['action'] == 'SKIP' for p in planned) else 0
    store.set_batch(bid, state='review', blocked=blocked)
    store.commit()
    progress.update({'phase': 'review', 'batch': bid})
    return planned


# ----------------------------------------------------------------- executor

def execute_batch(bid):
    if READONLY:
        raise RuntimeError('NZ_READONLY=1 — execution disabled')
    b = store.batch(bid)
    if not b or b['state'] not in ('review', 'failed'):
        raise RuntimeError('batch %s is not awaiting execution' % bid)

    every = store.items(bid)
    went = {i['src']: i['result_msg'] for i in every if i['result'] == 'moved'}
    items = [i for i in every
             if i['approved'] and i['action'] != 'SKIP' and i['dest']
             and i['result'] != 'moved']
    items.sort(key=is_side)                     # after their photos
    mates = photos_of(every, [i for i in items if is_side(i)])
    store.set_batch(bid, state='executing')
    progress.update({'batch': bid, 'done': 0, 'total': len(items),
                     'phase': 'moving'})

    errors = 0
    for n, it in enumerate(items):
        try:
            dest, photos = it['dest'], mates.get(it['src'])
            if photos:
                dest = side_dest(it, photos, went, every)
                if not dest:                    # its photo stayed
                    progress['done'] = n + 1
                    continue
            st = os.stat(it['src'])
            if st.st_size != it['size'] or (it['mtime'] and
                                            str(int(st.st_mtime)) != it['mtime']):
                raise IOError('changed since it was checked - scan the drop '
                              'folder again')
            if it['choice'] == 'swap':
                dst = swap_in(bid, it)
            else:
                dst = unique_dest(dest)
                safe_move(it['src'], dst, it['sha256'] or '')
                store.journal_add(bid, it['src'], dst)
            store.set_result(it['id'], 'moved', dst)
            went[it['src']] = dst
            if (it['action'] == 'FILE' or it['choice'] in ('file', 'swap')) \
                    if not photos else \
                    rel_to_archive(dst).split(os.sep)[0] not in PARK.values():
                row = dict(it)
                if row['verdict'] == 'SUSPECT':  # looked at and found good
                    row['verdict'] = 'OK'
                store.add_file(rel_to_archive(dst), row)
        except Exception as exc:                        # noqa: BLE001
            errors += 1
            store.set_result(it['id'], 'error', str(exc))
        progress['done'] = n + 1
        if n % 25 == 0:
            store.commit()

    store.commit()
    for top, _ in drops():
        prune_empty(top)
    store.set_batch(bid, state='failed' if errors else 'done',
                    decided_at=int(time.time()),
                    note='%d error(s)' % errors if errors else '')
    progress['phase'] = 'done'
    return errors


def choices(it):
    """What can be picked for one file besides parking it."""
    out = []
    dated = bool(date_dir(it['dt']))
    if it['action'] == 'CONFLICT':
        out = ['swap', 'file']
    elif dated and (it['verdict'] == 'SUSPECT' or it['grp'] == 'clock'):
        out = ['file']
    return out


def choose(bid, item_id, choice):
    """One file: '' parks it as planned, 'file' puts it in the archive all
    the same, 'swap' puts it in place of the one there, 'leave' doesn't
    touch it."""
    it, b = store.item(item_id), store.batch(bid)
    if not it or not b or it['batch_id'] != bid or b['state'] != 'review':
        raise RuntimeError('that file is not waiting for a decision')
    if choice not in ['', 'leave'] + choices(it):
        raise RuntimeError('not possible for this file')
    dest = os.path.join(ARCHIVE, PARK[it['action']], 'batch-%d' % bid,
                        it['rel']) if it['action'] in PARK else it['dest']
    if choice == 'file':
        where = os.path.dirname(os.path.join(ARCHIVE, it['dup_of'])) \
            if it['action'] == 'CONFLICT' else \
            os.path.join(ARCHIVE, date_dir(it['dt']))
        dest = unique_dest(os.path.join(where, os.path.basename(it['src'])))
    elif choice == 'swap':
        dest = os.path.join(ARCHIVE, it['dup_of'])
    store.set_choice(item_id, choice, dest, choice != 'leave')


def swap_in(bid, it):
    """The new file takes the place of the one in the archive, which is
    parked. Both moves are in the journal, so undo turns them around."""
    old = archive_file(it['dup_of'])
    if not old:
        raise IOError('the file in the archive is gone')
    aside = unique_dest(os.path.join(ARCHIVE, PARK['CONFLICT'],
                                     'batch-%d' % bid, 'was in the archive',
                                     it['dup_of']))
    safe_move(old, aside)
    try:
        safe_move(it['src'], old, it['sha256'] or '')
    except Exception:
        safe_move(aside, old)
        raise
    store.journal_add(bid, old, aside)
    store.journal_add(bid, it['src'], old)
    store.drop_file(it['dup_of'])
    return old


def undo_batch(bid):
    if READONLY:
        raise RuntimeError('NZ_READONLY=1 — execution disabled')
    moved = store.journal(bid)
    back = 0
    for j in moved:
        try:
            if os.path.exists(j['dst']) and not os.path.exists(j['src']):
                safe_move(j['dst'], j['src'])
                store.drop_file(rel_to_archive(j['dst']))
                rel = rel_to_archive(j['src'])
                if rel != j['src'] and rel.split('/')[0] not in EXCLUDE:
                    # a swap: the archive has its own version back
                    store.add_file(rel, mediacheck.inspect(j['src'], True))
                back += 1
        except Exception:                               # noqa: BLE001
            pass
    store.journal_clear(bid)
    store.set_batch(bid, state='undone', note='%d file(s) put back' % back)
    store.commit()
    return back


def prune_empty(root):
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if os.path.abspath(dirpath) == os.path.abspath(root) or any(
                x.lower().endswith(BUNDLES) for x in dirpath.split(os.sep)):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass


# ------------------------------------------------------------------ watcher

def drop_signature():
    sig = []
    for _, p in dropped():
        try:
            # Finder gives a file its full size before it has copied it over
            # the network, so the size alone says too little.
            st = os.stat(p)
            sig.append((p, st.st_size, st.st_mtime_ns, st.st_blocks))
        except OSError:
            pass
    return sig


def watcher():
    last, stable_since = None, 0.0
    while True:
        time.sleep(5)
        try:
            open_batch = any(b['state'] in ('scanning', 'review', 'executing')
                             for b in store.batches(10))
            sig = drop_signature()
            if not sig:
                last, stable_since = None, 0.0
                continue
            if sig != last:
                last, stable_since = sig, time.time()
                continue
            if open_batch or not stable_since:
                continue
            if time.time() - stable_since < SETTLE:
                continue
            with lock:
                bid = store.new_batch(
                    time.strftime('%Y-%m-%d %H:%M') + ' (%d files)' % len(sig),
                    DROP)
                plan_batch(bid)
            last, stable_since = None, 0.0
        except Exception as exc:                        # noqa: BLE001
            sys.stderr.write('watcher: %s\n' % exc)


# ------------------------------------------------------------------- login

class Login:
    """One optional password for the page, the same way netrunner does it.

    Kept next to the database as a salted scrypt hash. A signed-in browser
    holds a random key in a cookie, and only that key's hash is stored, so
    the file can't be used to sign in. Forgotten: delete login.json there and
    restart the app.
    """
    KEEP_S, TRIES = 180 * 86400, 5

    def __init__(self):
        self.d, self.mu, self.miss = None, threading.Lock(), {}
        self.path = os.path.join(os.path.dirname(os.path.abspath(DB)),
                                 'login.json')

    def open(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = None
        if not (isinstance(d, dict) and isinstance(d.get('salt'), str)
                and isinstance(d.get('hash'), str)
                and isinstance(d.get('keys'), dict)):
            sys.stderr.write('login.json is damaged, so nobody can sign in. '
                             'Delete it to start over.\n')
            d = {'salt': '', 'hash': '', 'keys': {}}
        self.d = d

    @staticmethod
    def _hash(pw, salt):
        return hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt),
                              n=2 ** 14, r=8, p=1).hex()

    def _save(self):
        tmp = self.path + '.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(self.d, f)
        os.replace(tmp, self.path)

    def _key(self):
        k, now = os.urandom(32).hex(), time.time()
        keys = {h: t for h, t in self.d['keys'].items() if t > now}
        while len(keys) >= 200:
            keys.pop(min(keys, key=keys.get))
        keys[hashlib.sha256(k.encode()).hexdigest()] = now + self.KEEP_S
        self.d['keys'] = keys
        return k

    def known(self, key):
        d = self.d
        return d is None or d['keys'].get(
            hashlib.sha256((key or '').encode()).hexdigest(), 0) > time.time()

    def _wrong(self, pw, who):
        """'' when right, else what to say. Wrong tries lock that address
        out, longer each time."""
        now = time.time()
        n, until = self.miss.get(who, (0, 0))
        if now < until:
            return 'Too many wrong tries. Wait %d s.' % (until - now + 1)
        if self.d['hash'] and hmac.compare_digest(
                self._hash(pw, self.d['salt']), self.d['hash']):
            self.miss.pop(who, None)
            return ''
        if len(self.miss) > 1000:
            self.miss.clear()
        n += 1
        self.miss[who] = (n, now + min(3600, 60 * 2 ** (n - self.TRIES))
                          if n >= self.TRIES else 0)
        return 'Wrong password.'

    def enter(self, pw, who):
        with self.mu:
            if self.d is None:
                return '', 'No password is set.'
            bad = self._wrong(pw, who)
            if bad:
                return '', bad
            k = self._key()
            self._save()
            return k, ''

    def leave(self, key):
        with self.mu:
            if self.d and self.d['keys'].pop(
                    hashlib.sha256((key or '').encode()).hexdigest(), None):
                self._save()

    def change(self, old, new, who):
        """Set, change or (new is empty) remove it. Every other browser is
        signed out."""
        with self.mu:
            bad = self._wrong(old, who) if self.d is not None else ''
            if bad:
                return '', bad
            if not new:
                if self.d is not None:
                    os.remove(self.path)
                    self.d = None
                return '', ''
            if len(new) < 8:
                return '', 'Use at least 8 characters.'
            salt, was = os.urandom(16).hex(), self.d
            self.d = {'salt': salt, 'hash': self._hash(new, salt), 'keys': {}}
            k = self._key()
            try:
                self._save()
            except OSError as exc:
                self.d = was
                return '', 'It could not be saved: %s' % exc.strerror
            return k, ''


LOGIN = Login()

LOGIN_PAGE = r"""<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=theme-color content="#05040a"><title>NZ-INGEST</title>
<style>
*{box-sizing:border-box;margin:0}
body{min-height:100vh;min-height:100dvh;display:grid;place-items:center;padding:16px;color:#d7dcff;
  font:14px/1.5 "JetBrains Mono",ui-monospace,Menlo,Consolas,monospace;background:#05040a
  linear-gradient(rgba(0,240,255,.035) 1px,transparent 1px) 0 0/32px 32px}
form{width:min(380px,100%);padding:24px;background:#0c0a1b;border:1px solid #00f0ff}
h1{font:700 22px "Chakra Petch",ui-monospace,monospace;letter-spacing:.12em;color:#fff;
  text-shadow:-2px 0 #ff2a6d,2px 0 #00f0ff}
label{display:block;margin:18px 0 6px;color:#8a8eb3}
input{width:100%;font:16px ui-monospace,monospace;color:#fff;background:#05040a;border:1px solid #5b5887;padding:10px}
button{margin-top:14px;width:100%;font:700 14px "Chakra Petch",ui-monospace,monospace;letter-spacing:.14em;
  background:#f9f002;color:#0a0812;border:0;padding:12px;cursor:pointer}
:focus-visible{outline:2px solid #f9f002;outline-offset:2px}
p{min-height:1.5em;margin-top:12px;color:#ff2a6d}
</style>
<form id=f><h1>NZ&middot;INGEST</h1><label for=pw>Password</label>
<input id=pw type=password autocomplete=current-password autofocus>
<button>SIGN IN</button><p id=m role=alert></p></form>
<script>
document.getElementById('f').onsubmit=async e=>{
  e.preventDefault(); const m=document.getElementById('m'); m.textContent='';
  try{
    const r=await fetch('/api/login',{method:'POST',headers:{'X-Ingest':'1'},
      body:new URLSearchParams({password:document.getElementById('pw').value})}), d=await r.json();
    if(d.ok) return location.reload();
    m.textContent=d.error;
  }catch(x){ m.textContent="nz-ingest doesn't answer."; }
};
</script>"""


# ----------------------------------------------------------------- web UI

PAGE = r"""<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=theme-color content="#05040a">
<title>NZ-INGEST</title>
<link rel=icon href="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 16 16%22%3E%3Crect width=%2216%22 height=%2216%22 fill=%22%2300f0ff%22/%3E%3Cpath d=%22M8 2v8M4 7l4 4 4-4M3 14h10%22 fill=%22none%22 stroke=%22%2305040a%22 stroke-width=%222%22/%3E%3C/svg%3E">
<link rel=preconnect href="https://fonts.googleapis.com">
<link rel=stylesheet href="https://fonts.googleapis.com/css2?family=Chakra+Petch:wght@500;700&family=JetBrains+Mono:wght@400;600;800&display=swap">
<style>
/* ---------------------------------------------------------------------------
   The netrunner look: same palette, type, cut corners and strip as the panel
   this app sits next to. Dark-only on purpose. Colour is status: cyan is
   fine, yellow is running or waiting for you, magenta is damage.
   One screen that stands still on a computer; only lists scroll. Under
   960px the panels stack and the page scrolls like any other.
   --------------------------------------------------------------------------- */
:root{
  --bg:#05040a; --cyan:#00f0ff; --mag:#ff2a6d; --yel:#f9f002; --vio:#b967ff;
  --org:#ff9f1c; --txt:#d7dcff; --dim:#8a8eb3; --faint:#2a2744; --cut:10px;
  --mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --disp:"Chakra Petch","JetBrains Mono",ui-monospace,monospace;
  --st:env(safe-area-inset-top,0px); --sb:env(safe-area-inset-bottom,0px);
}
*{box-sizing:border-box;margin:0;padding:0}
[hidden]{display:none!important}
html{background:var(--bg)}
body{color:var(--txt);font:13px/1.5 var(--mono);height:100vh;height:calc(100dvh - var(--under,0px));
  display:flex;flex-direction:column;overflow:hidden;background:var(--bg);
  background-image:radial-gradient(ellipse at 20% -10%,rgba(185,103,255,.18),transparent 55%),
    linear-gradient(rgba(0,240,255,.035) 1px,transparent 1px),
    linear-gradient(90deg,rgba(0,240,255,.035) 1px,transparent 1px);
  background-size:auto,32px 32px,32px 32px}
body::after{content:"";position:fixed;inset:0;pointer-events:none;z-index:9;
  background:repeating-linear-gradient(rgba(0,0,0,.16) 0 1px,transparent 1px 3px)}
a{color:inherit;text-decoration:none}

/* ---- strip and foot ---- */
.strip{flex:none;display:flex;align-items:center;gap:14px;min-height:calc(24px + var(--st));
  padding:var(--st) 16px 0;background:var(--cyan);color:#021014;white-space:nowrap}
.strip b{font:700 13px/1 var(--disp);letter-spacing:.14em;text-transform:uppercase}
.strip span{font:600 11px/1.25 var(--mono);opacity:.85;overflow:hidden;text-overflow:ellipsis;min-width:0}
.strip em{margin-left:auto;font:700 11px/1 var(--disp);letter-spacing:.2em}
.strip.run{background:var(--yel)}
.strip.lost{background:#1a0010;color:var(--mag);box-shadow:inset 0 0 0 1px var(--mag)}
.strip i{position:relative;flex:0 1 220px;height:8px;background:rgba(2,16,20,.25)}
.strip i:before{content:"";position:absolute;inset:0;width:var(--w,0%);background:#021014;transition:width .4s}
.foot{flex:none;display:flex;gap:8px 14px;align-items:center;margin:0 14px;padding:5px 0 calc(6px + var(--sb));
  border-top:1px solid var(--faint);color:var(--dim);font-size:11px;white-space:nowrap;overflow:hidden}
.foot .ver{color:var(--yel);letter-spacing:.12em}
.foot .btns{display:flex;gap:6px}.foot button{padding:3px 10px;font-size:11px;letter-spacing:.08em}
.foot .where{overflow:hidden;text-overflow:ellipsis;min-width:0}
.foot .keys{margin-left:auto}
.foot a{color:var(--cyan)}.foot a:hover{color:var(--yel)}
kbd{font:inherit;color:var(--yel);border:1px solid var(--faint);padding:0 4px}

/* ---- panels ---- */
#app{flex:1;min-height:0;padding:10px 14px;display:flex;flex-direction:column}
.grid{flex:1;min-height:0;display:grid;gap:10px;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr) minmax(0,1fr)}
.col{display:flex;flex-direction:column;gap:10px;min-height:0;min-width:0}
.panel{flex:none;padding:1px;min-height:0;
  background:linear-gradient(135deg,rgba(0,240,255,.55),rgba(185,103,255,.25) 40%,rgba(255,42,109,.45));
  clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,var(--cut) 100%,0 calc(100% - var(--cut)))}
.panel>.in{height:100%;display:flex;flex-direction:column;background:#0c0a1b;padding:9px 14px 12px;
  clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,var(--cut) 100%,0 calc(100% - var(--cut)))}
.panel.grow{flex:1 1 0;min-height:120px}
.panel.fit{flex:0 1 auto}
.panel.hot{background:linear-gradient(135deg,var(--yel),rgba(185,103,255,.5) 50%,var(--yel))}
.panel.bad{background:linear-gradient(135deg,var(--mag),rgba(185,103,255,.4) 60%,var(--mag))}
.body{flex:1;min-height:0;overflow:auto;scrollbar-width:thin;scrollbar-color:#5b4a96 transparent}
h2{flex:none;display:flex;align-items:baseline;gap:9px;font:700 13px var(--disp);letter-spacing:.22em;
  color:var(--yel);text-transform:uppercase;margin-bottom:8px;white-space:nowrap}
h2 .n{color:var(--mag);font-size:11px}
h2 .jp{color:var(--dim);font-weight:500;letter-spacing:.1em;font-size:11px}
h2 .r{margin-left:auto;color:var(--dim);font:500 11px var(--mono);letter-spacing:0;text-transform:none;
  overflow:hidden;text-overflow:ellipsis}

/* ---- things in panels ---- */
.row{display:flex;gap:8px 12px;align-items:center;flex-wrap:wrap}
.grow{min-width:0}.row>.grow{flex:1 1 160px}
.num{font:700 30px/1.05 var(--disp);color:#fff}
.num.cy{color:var(--cyan)}.num.warn{color:var(--yel)}.num.bad{color:var(--mag)}
.lab,.d{color:var(--dim)}
.note,.rack p,.p0{color:var(--dim);font-size:12px;line-height:1.5}
button{font:700 12px var(--disp);letter-spacing:.12em;text-transform:uppercase;color:var(--cyan);
  background:none;border:1px solid var(--faint);padding:7px 13px;cursor:pointer}
button:hover{border-color:var(--cyan)}
button.go{background:var(--yel);border-color:var(--yel);color:#0a0812;
  clip-path:polygon(0 0,calc(100% - 8px) 0,100% 8px,100% 100%,8px 100%,0 calc(100% - 8px))}
button.go:hover{filter:brightness(1.1)}
button.hot{color:var(--mag);border-color:var(--mag)}
button.hot:hover{background:rgba(255,42,109,.16)}
button:disabled{opacity:.4;cursor:default}
:focus-visible{outline:2px solid var(--yel);outline-offset:2px}

/* archive: ring, cells, bars */
.arc{display:grid;grid-template-columns:minmax(0,190px) minmax(118px,1fr);gap:8px 16px;align-items:center;margin-bottom:12px}
.arc svg{display:block;width:100%}
.arc svg text{font:700 15px var(--disp);fill:#fff;text-anchor:middle}
.arc svg .s{font:500 7px var(--mono);fill:var(--dim);letter-spacing:.12em}
.kv{display:grid;gap:7px}.kv div{min-width:0}
.kv b{display:block;font:700 17px/1.15 var(--disp);color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.kv b.cy{color:var(--cyan)}
.kv span,.cap{font-size:10.5px;color:var(--dim);letter-spacing:.1em;text-transform:uppercase}
.cap{margin:12px 0 5px}
.bars{display:grid;gap:5px}
.bars div{display:grid;grid-template-columns:minmax(70px,.9fr) minmax(30px,1fr) auto;gap:10px;align-items:center;white-space:nowrap}
.bars span{overflow:hidden;text-overflow:ellipsis}
.bars i{height:9px;background:repeating-linear-gradient(90deg,rgba(0,240,255,.12) 0 5px,transparent 5px 7px)}
.bars i:before{content:"";display:block;height:100%;width:var(--w);
  background:repeating-linear-gradient(90deg,var(--c,var(--cyan)) 0 5px,transparent 5px 7px)}
.bars b{color:#fff;font-weight:600;text-align:right}

/* batches */
.bt{display:flex;gap:10px;align-items:center;border-top:1px dashed var(--faint);padding:7px 0}
.bt:first-child{border:0;padding-top:0}
.bt b{color:#fff}.bt .grow{flex:1;overflow-wrap:anywhere}

/* frames */
.exif{position:relative;flex:1;min-height:132px;overflow:hidden}
.exif-card{position:absolute;inset:0;opacity:0;transition:opacity .5s;display:flex;gap:14px;align-items:center}
.exif-card.on{opacity:1}
.shot{position:relative;flex:0 0 36%;max-width:190px;border:3px solid #e9ebff}.shot svg{display:block;width:100%}
.shot img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.exif-card .grow{flex:1}
.exif-card .p{color:var(--cyan);font-size:12px;line-height:1.4;overflow-wrap:anywhere;
  display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:3;overflow:hidden}
.exif-card dl{display:grid;grid-template-columns:auto minmax(0,1fr);gap:1px 10px;margin-top:7px;font-size:12px}
.exif-card dt{color:var(--dim)}.exif-card dd{color:#fff}
.exif-dots{position:absolute;right:0;bottom:0;display:flex;gap:4px}
.exif-dots i{width:9px;height:3px;background:var(--faint)}.exif-dots i.on{background:var(--cyan)}

/* scan running */
.panel.scan.hot{flex:1.4 0 330px}.panel.scan.hot .in>:not(.vp){flex:none}
.vp{position:relative;flex:1 1 90px;min-height:70px;overflow:hidden;border:1px solid var(--faint);margin-bottom:8px}
.vp canvas{position:absolute;inset:0;width:100%;height:100%}
.vp .ov{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;
  text-shadow:0 0 10px #05040a,0 0 4px #05040a;text-align:center}
.vp .ov b{font:700 38px/1 var(--disp);color:#fff}
.vp .act{position:absolute;right:8px;bottom:8px}
.prog{display:grid;grid-template-columns:repeat(5,auto);gap:2px 16px;justify-content:space-between}
.label{color:var(--dim);font-size:10.5px;letter-spacing:.1em;text-transform:uppercase}
.val{color:#fff;font-weight:600;white-space:nowrap}
.file-box{margin:8px 0;padding:4px 8px;border-left:3px solid var(--yel);background:rgba(249,240,2,.05);
  font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.trace{flex:none;border:1px solid var(--faint)}
.trace canvas{display:block;width:100%;height:96px}
.trlegend{display:flex;gap:2px 14px;flex-wrap:wrap;margin:6px 0 8px;font-size:11px;color:var(--dim)}
.trlegend b{color:var(--txt);font-weight:600}
.trlegend s{width:9px;height:3px;display:inline-block;margin-right:5px;vertical-align:3px}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.bar{height:7px;margin-top:3px;--w:0%;background:repeating-linear-gradient(90deg,rgba(0,240,255,.14) 0 5px,transparent 5px 7px)}
.bar:before{content:"";display:block;height:100%;width:var(--w);transition:width .3s;
  background:repeating-linear-gradient(90deg,var(--c,var(--cyan)) 0 5px,transparent 5px 7px)}

/* ---- full views: damage, one batch ---- */
.mods{display:flex;flex-wrap:wrap;gap:6px 30px;margin:4px 0 14px}
.mod b{font:700 26px/1.1 var(--disp);color:#fff;margin-right:7px}.mod span{color:var(--dim)}
.mod.warn b{color:var(--yel)}.mod.bad b{color:var(--mag)}.mod.cy b{color:var(--cyan)}
.top{flex:none;display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:10px}
.top .note{flex:1 1 300px}
h3{font:700 14px var(--disp);letter-spacing:.06em;color:#fff}
h2.sec{color:#fff;margin:20px 0 6px;letter-spacing:.1em}
.rack,.card{border:1px solid var(--faint);padding:10px 13px;margin:0 0 10px}
#fwrack{border:0;padding:0;margin:0}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:12px}
th{text-align:left;padding:4px 8px 4px 0;border-bottom:1px solid var(--faint);font-weight:500;color:var(--dim);white-space:nowrap}
td{padding:5px 8px 5px 0;border-bottom:1px dashed var(--faint);vertical-align:top}
.card tr:hover td{background:rgba(0,240,255,.05)}
code{font-family:var(--mono);color:var(--cyan);overflow-wrap:anywhere}
.pill{display:inline-block;padding:2px 9px;font:700 11px/1.5 var(--disp);letter-spacing:.12em;border:1px solid currentColor}
.FILE{color:var(--cyan)}.QUARANTINE,.SKIP,.ERROR,.ZERO{color:var(--mag)}
.CONFLICT,.UNDATED,.TRUNCATED,.HEADER_BAD,.NO_MOOV{color:var(--yel)}.DUPLICATE{color:var(--vio)}.OTHER{color:var(--dim)}
.alert{border-left:3px solid var(--mag)}
.duels{display:grid;gap:10px;margin-top:10px;grid-template-columns:repeat(auto-fill,minmax(min(560px,100%),1fr));margin-bottom:10px}
.duel{margin:0}.pair{display:flex;gap:10px;margin-bottom:8px}
.duel figure{flex:1 1 0;min-width:0}.duel img,.nopic{display:block;width:100%;height:250px;object-fit:contain;background:#05040a}
.nopic{display:grid;place-items:center;color:var(--dim)}
.duel figcaption{margin-top:5px;font-size:12px;line-height:1.4}.duel figcaption b{display:block;color:#fff}
.duel .row{margin-top:9px}.duel button{padding:6px 11px}button.on{background:var(--cyan);border-color:var(--cyan);color:#021014}button.on:disabled{opacity:.75}
.pw{max-width:460px;margin:14px 0}.pw label{display:block;margin:12px 0;color:var(--dim)}
.pw input{display:block;width:100%;margin-top:4px;font:16px var(--mono);color:#fff;background:#05040a;border:1px solid #5b5887;padding:9px}
#pwm{min-height:1.6em;margin:10px 0;color:var(--yel)}
#say{position:fixed;left:50%;bottom:44px;transform:translateX(-50%);z-index:20;max-width:min(620px,92vw);background:#1a0010;color:#fff;border:1px solid var(--mag);padding:10px 16px}
.spin{flex:1;display:grid;place-items:center;text-align:center;min-height:0}
.spin svg{width:min(200px,60%);max-height:220px}
/* checking for an update: the eye takes all the room its panel has */
.body:has(>#fwrack .imperial){position:relative;overflow:hidden}
#fwrack .spin{position:absolute;inset:0}
#fwrack .spin svg{position:absolute;inset:0;width:100%;height:100%;max-height:none}

@media (max-width:1250px){.foot .keys{display:none}}
@media (max-width:960px){
  body{height:auto;min-height:100vh;min-height:100dvh;overflow:auto}
  .grid{display:flex;flex-direction:column}.col{display:contents}
  .panel,.panel.grow,.panel.fit{flex:none}.panel .body{overflow:visible}
  .panel.scan{order:-3}.panel.drop{order:-2}.panel.batches{order:-1}
  .panel.batches .body{max-height:420px;overflow:auto}
  #fwrack .spin,#fwrack .spin svg{position:static}#fwrack .spin svg{height:auto;max-height:80vh}
  .vp{flex:none;height:150px}.exif{flex:none;height:150px}
  .strip{flex-wrap:wrap;gap:2px 12px;padding-bottom:3px;padding-top:calc(3px + var(--st))}
  .strip span{white-space:normal}.strip em{display:none}
  .foot{flex-wrap:wrap}.foot .where{flex:1 1 100%;order:9}
}
@media (max-width:560px){
  .prog{grid-template-columns:1fr 1fr 1fr}.stats{grid-template-columns:1fr 1fr}
  .foot .btns{flex:1 1 100%;flex-wrap:wrap;order:-1}.foot .btns button{flex:1 1 40%;padding:7px}
  .row>button{flex:1}
}
.still *{animation:none!important;transition:none!important}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style>
<body>
<div class=strip id=strip role=status><b id=state>Loading</b><i id=pbar hidden></i><span id=sub></span><em>NZ&middot;INGEST</em></div>
<main id=app></main>
<div id=say role=alert hidden></div>
<footer class=foot><span class=ver id=ver></span>
  <a id=back hidden>&#9666; netrunner</a>
  <div class=btns><button id=fsb hidden>&#x26F6; full screen</button><button id=savb>&#9673; screen saver</button>
  <button id=savt title="How long without a key or the mouse until the screen saver starts"></button><button id=mot></button><button id=pwb onclick="pwView()">password</button></div>
  <span class=where id=footlab></span>
  <span class=keys><span id=fskey hidden><kbd>f</kbd> full screen &middot; </span><kbd>s</kbd> screen saver</span></footer>
<script>
const E=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const $=id=>document.getElementById(id);
const num=n=>Number(n||0).toLocaleString('en-US');
let view={kind:'home'};
// Cached so a periodic re-render never flashes the loading placeholder, and
// a signature of the state so an idle panel is not rebuilt for no reason.
let fwCache=null, asCache=null, shCache=null, homeSig='', homeDrawn=false;
let DS=null, JS=null, lastOk=0;          // the last /api/state and /api/job
async function api(u,o){
  const r=await fetch(u,o), d=await r.json();
  if(r.status===401&&d.locked) location.reload();       // signed out elsewhere
  return d;
}

/* ---- settings, kept in this browser ----------------------------------- */
const SET=Object.assign({saver:10,motion:true},(()=>{
  try{return JSON.parse(localStorage.getItem('nz-view'))||{}}catch(e){return {}}})());
function setView(k,v){
  SET[k]=v; try{localStorage.setItem('nz-view',JSON.stringify(SET))}catch(e){}
  paintSet();
}
const still=()=>!SET.motion||matchMedia('(prefers-reduced-motion: reduce)').matches;
function paintSet(){
  document.documentElement.classList.toggle('still',!SET.motion);
  $('savt').textContent=SET.saver?`starts after ${SET.saver} min`:'saver off';
  $('mot').textContent='motion '+(SET.motion?'on':'off');
}

/* ---- the strip -------------------------------------------------------- */
function setHead(d,j){
  DS=d; JS=j; lastOk=Date.now();
  const st=$('strip'), run=j.running, bar=$('pbar');
  st.className='strip'+(run?' run':'');
  $('state').textContent=run?(j.phase||'scanning')
    :(d.batches||[]).some(b=>b.state==='review')?'Batch waiting for you'
    :d.waiting?'Files in the drop folder':d.manifest?'Ready':'No manifest yet';
  bar.hidden=!(run&&j.total); bar.style.setProperty('--w',(j.pct||0)+'%');
  $('sub').textContent=run
    ?(j.total?`${j.pct}% \u00b7 ${num(j.done)} of ${num(j.total)}${j.eta?' \u00b7 '+hms(j.eta)+' left':''}`:num(j.done)+' files so far')
    :`${num(d.manifest)} files indexed`+(d.damaged?` \u00b7 ${num(d.damaged)} need a look`:'')
      +(d.waiting?` \u00b7 ${num(d.waiting)} in the drop folder`:'');
  $('ver').textContent='nz-ingest '+(j.version||'');
  $('footlab').textContent=(d.readonly?'read-only \u00b7 ':'')+'drop '+d.drop;
  $('pwb').textContent=d.password?'password':'set a password'; $('pwb').classList.toggle('go',!d.password);
}
function setLost(){
  if(!lastOk||Date.now()-lastOk<12000) return;
  $('strip').className='strip lost'; $('state').textContent='Link lost';
  $('sub').textContent="nz-ingest doesn't answer. A scan on the NAS carries on without this page.";
  $('pbar').hidden=true;
}
const panel=(n,title,jp,body,{cls='',r='',grow=false}={})=>
  `<section class="panel ${cls}"><div class=in><h2><span class=n>${n}</span>${title}<span class=jp>${jp}</span>${
    r?`<span class=r>${r}</span>`:''}</h2>${grow?`<div class=body data-k="${n}">${body}</div>`:body}</div></section>`;
function mod(n,l,cls){
  return `<div class="mod ${cls||''}"><b>${typeof n==='number'?num(n):n}</b><span>${E(l)}</span></div>`;
}

/* ---- telemetry traces -------------------------------------------------- */
/* Channel order is paint order: the one you care about most is drawn last so
   the others cannot bury it. Each channel autoscales against its own rolling
   peak with a floor, because a scan that never exceeds 4 MB/s should still
   show its shape rather than a flat line along the bottom. */
const TR_CH=[
  {k:'mem',  col:'#8a8eb3', w:1.2, floor:128, fmt:v=>Math.round(v)+' mb'},
  {k:'io',   col:'#b967ff', w:1.3, floor:10,  fmt:v=>v.toFixed(1)+' mb/s'},
  {k:'cpu',  col:'#f9f002', w:1.3, floor:100, fmt:v=>v.toFixed(1)+'%'},
  {k:'rate', col:'#00f0ff', w:2.0, floor:10,  fmt:v=>Math.round(v)+'/s'},
];
const TR={cap:240, buf:[], on:false, dmg:null, found:0};
function traceSample(j,d){
  const tot=(d.damaged|0)+(d.unreadable|0);
  /* The first sample of a scan only establishes a baseline. The manifest
     already carries damage from previous runs, and counting all of it as
     found-now would stripe the panel red at t=0. */
  const hit=TR.dmg!==null&&tot>TR.dmg;
  if(hit) TR.found+=tot-TR.dmg;
  TR.dmg=tot;
  TR.buf.push({t:Date.now(), rate:j.rate||0, cpu:j.cpu||0,
               mem:j.mem_mb||0, io:j.io_mb||0, hit:hit});
  if(TR.buf.length>TR.cap) TR.buf.shift();
  traceLabels();
}
/* home() rebuilds the scan panel when the manifest grows, which
   resets these back to their placeholder markup. Repainting them from the
   buffer whenever the canvas is (re)created closes that gap - otherwise the
   readouts blank for up to a second on every redraw. */
function traceLabels(){
  if(!TR.buf.length) return;
  const last=TR.buf[TR.buf.length-1];
  for(const c of TR_CH){
    const el=document.getElementById('tr-'+c.k);
    if(el) el.textContent=c.fmt(last[c.k]);
  }
  const dm=document.getElementById('tr-dmg');
  if(dm) dm.textContent=TR.found.toLocaleString();
}
function startTrace(cv){
  if(!cv) return;
  traceLabels();
  if(cv.__on) return; cv.__on=true;
  const ctx=cv.getContext('2d');
  const dpr=Math.min(2,window.devicePixelRatio||1);
  let w,h;
  const size=()=>{w=cv.width=cv.clientWidth*dpr; h=cv.height=cv.clientHeight*dpr};
  size(); try{new ResizeObserver(size).observe(cv)}catch(e){}
  function frame(){
    if(!cv.isConnected){cv.__on=false;return}
    ctx.fillStyle='#05050a'; ctx.fillRect(0,0,w,h);
    const step=w/(TR.cap-1);
    /* The graticule stays put. Sliding it along with the traces looks right
       for a fraction of a second and then snaps back a whole division once a
       second, which reads as a stutter. */
    ctx.lineWidth=dpr; ctx.strokeStyle='rgba(0,240,255,.055)'; ctx.beginPath();
    for(let x=w;x>=0;x-=step*8){ ctx.moveTo(x,0); ctx.lineTo(x,h); }
    for(let i=1;i<6;i++){ const y=Math.round(h*i/6); ctx.moveTo(0,y); ctx.lineTo(w,y); }
    ctx.stroke();
    ctx.strokeStyle='rgba(0,240,255,.10)'; ctx.beginPath();
    ctx.moveTo(0,Math.round(h/2)); ctx.lineTo(w,Math.round(h/2)); ctx.stroke();

    const b=TR.buf, n=b.length;
    if(n<2){ requestAnimationFrame(frame); return; }
    /* Samples land at 1 Hz. Sliding by the fraction of a second elapsed since
       the last one turns a once-a-second jump into a continuous drift: when
       the next sample arrives n is unchanged and frac resets, so every point
       moves left by exactly one step. This only smooths where existing points
       are drawn - no values are invented between them. */
    const frac=still()?0:Math.max(0,Math.min(1,(Date.now()-b[n-1].t)/1000));
    const xOf=i=>w-(n-1-i+frac)*step;

    for(let i=0;i<n;i++){
      if(!b[i].hit) continue;
      const x=xOf(i);
      const g=ctx.createLinearGradient(0,0,0,h);
      g.addColorStop(0,'rgba(255,42,109,.05)'); g.addColorStop(1,'rgba(255,42,109,.45)');
      ctx.strokeStyle=g; ctx.lineWidth=dpr*1.3;
      ctx.beginPath(); ctx.moveTo(x,0); ctx.lineTo(x,h); ctx.stroke();
    }

    const pad=h*0.10;
    for(const c of TR_CH){
      let mx=c.floor;
      for(let i=0;i<n;i++) if(b[i][c.k]>mx) mx=b[i][c.k];
      const pts=[];
      for(let i=0;i<n;i++)
        pts.push([xOf(i), h-pad-(h-2*pad)*Math.min(1,b[i][c.k]/mx)]);
      /* Three cheap strokes rather than shadowBlur, which is applied per
         stroke and is the one thing here that would actually cost frames. */
      const draw=(lw,al)=>{
        ctx.beginPath(); ctx.moveTo(pts[0][0],pts[0][1]);
        for(let i=1;i<n-1;i++){
          const mxp=(pts[i][0]+pts[i+1][0])/2, myp=(pts[i][1]+pts[i+1][1])/2;
          ctx.quadraticCurveTo(pts[i][0],pts[i][1],mxp,myp);
        }
        ctx.lineTo(pts[n-1][0],pts[n-1][1]);
        ctx.strokeStyle=c.col; ctx.globalAlpha=al;
        ctx.lineWidth=dpr*lw; ctx.lineJoin='round'; ctx.lineCap='round'; ctx.stroke();
      };
      draw(c.w*3.4,0.09); draw(c.w*1.9,0.18); draw(c.w,1);
      ctx.globalAlpha=1;
      const p=pts[n-1];
      ctx.fillStyle=c.col; ctx.beginPath();
      ctx.arc(p[0],p[1],dpr*c.w*1.15,0,6.283); ctx.fill();
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
}

/* ---- accretion disc --------------------------------------------------- */
let warpRate=0, warpV=0;
function startWarp(cv){
  if(!cv||cv.__on) return; cv.__on=true;
  const ctx=cv.getContext('2d');
  const dpr=Math.min(2,window.devicePixelRatio||1);
  let w,h,cx,cy;
  const size=()=>{w=cv.width=cv.clientWidth*dpr;h=cv.height=cv.clientHeight*dpr;
                  cx=w/2;cy=h/2};
  size(); try{new ResizeObserver(size).observe(cv)}catch(e){}
  const st=[];
  for(let i=0;i<210;i++) st.push({a:Math.random()*6.283,r:Math.random(),
    z:0.25+Math.random()*0.75});
  function frame(){
    if(!cv.isConnected){cv.__on=false;return}
    const R=Math.hypot(cx,cy), v=warpV;
    ctx.fillStyle='#05050a'; ctx.fillRect(0,0,w,h);
    ctx.save(); ctx.translate(cx,cy); ctx.scale(1,0.24);
    for(let k=0;k<3;k++){
      ctx.beginPath(); ctx.arc(0,0,R*(0.30+k*0.11),0,6.283);
      ctx.strokeStyle='rgba(0,240,255,'+(0.20-k*0.05)+')';
      ctx.lineWidth=dpr*(2.4-k*0.6); ctx.stroke();
    }
    ctx.restore();
    for(const s of st){
      if(!still()) s.r+=(0.0015+v*0.055)*s.z;
      if(s.r>1){s.r=Math.random()*0.07;s.a=Math.random()*6.283}
      const r0=s.r*R, len=R*v*0.11*s.z;
      const c=Math.cos(s.a), n=Math.sin(s.a);
      ctx.beginPath(); ctx.moveTo(cx+c*r0,cy+n*r0);
      ctx.lineTo(cx+c*(r0+len),cy+n*(r0+len));
      ctx.strokeStyle='rgba(228,244,255,'+(0.18+0.7*s.z*(0.25+s.r))+')';
      ctx.lineWidth=dpr*s.z*1.15; ctx.stroke();
    }
    const g=ctx.createRadialGradient(cx,cy,0,cx,cy,R*0.24);
    g.addColorStop(0,'rgba(255,255,255,0.92)');
    g.addColorStop(0.36,'rgba(0,240,255,0.22)');
    g.addColorStop(1,'rgba(0,0,0,0)');
    ctx.fillStyle=g; ctx.beginPath(); ctx.arc(cx,cy,R*0.24,0,6.283); ctx.fill();
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
}
function ago(iso){
  if(!iso) return '';
  const t=Date.parse(iso); if(isNaN(t)) return '';
  const s=Math.max(0,(Date.now()-t)/1000|0);
  if(s<90) return s+'s ago';
  const m=s/60|0; if(m<90) return m+'m ago';
  const h=m/60|0; if(h<36) return h+'h ago';
  return (h/24|0)+'d ago';
}
function hms(s){s=Math.max(0,s|0);const h=s/3600|0,m=(s%3600)/60|0;
  return h?h+'h '+m+'m':(m?m+'m '+(s%60)+'s':s+'s')}

function vpanel(){
  return `<div class=vp><canvas id=warp></canvas>
    <div class=ov><b id=bigpc></b><span class=label id=phase>&mdash;</span></div>
    <div class=act><button class=hot onclick="act('scan_stop',0)">halt</button></div>
  </div>
  <div class=prog>
    <div><div class=label>Total</div><div class=val id=prog-total>&mdash;</div></div>
    <div><div class=label>Done</div><div class=val id=prog-done>&mdash;</div></div>
    <div><div class=label>Speed</div><div class=val id=prog-speed>&mdash;</div></div>
    <div><div class=label>Left</div><div class=val id=prog-eta>&mdash;</div></div>
    <div><div class=label>Damaged</div><div class=val id=tr-dmg>0</div></div>
  </div>
  <div class=file-box id=curfile></div>
  <div class=trace><canvas id=trace></canvas></div>
  <div class=trlegend>
    <span><s style="background:#00f0ff"></s>rate <b id=tr-rate>&mdash;</b></span>
    <span><s style="background:#f9f002"></s>cpu <b id=tr-cpu>&mdash;</b></span>
    <span><s style="background:#b967ff"></s>i/o <b id=tr-io>&mdash;</b></span>
    <span><s style="background:#8a8eb3"></s>mem <b id=tr-mem>&mdash;</b></span>
    <span><s style="background:#ff2a6d"></s>damage found</span>
  </div>
  <div class=stats>
    <div><div class=label>Speed</div><div class=bar id=speedbar></div></div>
    <div><div class=label>CPU</div><div class=bar id=cpubar style="--c:var(--yel)"></div></div>
    <div><div class=label>I/O</div><div class=bar id=iobar style="--c:var(--vio)"></div></div>
    <div><div class=label>Memory</div><div class=bar id=membar style="--c:var(--dim)"></div></div>
  </div>`;
}
async function jobTick(){
  let j,d; try{ j=await api('/api/job'); d=await api('/api/state'); }catch(e){ return setLost(); }
  warpRate=j.running?(j.rate||0):0;
  const walking=/walk|manifest/i.test(j.phase||'');
  warpV=!j.running?0:(walking?0:Math.max(0.14,Math.min(1,warpRate/600)));
  // A new scan starts a new trace. Carrying the previous run's history over
  // would splice two unrelated timelines into one curve.
  if(j.running&&!TR.on){ TR.on=true; TR.buf.length=0; TR.dmg=null; TR.found=0; }
  else if(!j.running){ TR.on=false; }
  setHead(d,j);
  if(j.running) traceSample(j,d);        // also while another view or the screen saver is up
  if(view.kind!=='home') return;
  const inflight=$('phase');
  if(j.running&&!inflight) return home();
  // A scan just finished: the manifest moved, so the snapshot's numbers are
  // stale by definition. Drop the cache and let home() refetch once.
  if(!j.running&&inflight){ asCache=null; shCache=null; return home(); }
  if(j.running){
    const put=(id,t)=>{const e=$(id); if(e) e.textContent=t;}, dash='\u2014';
    put('phase',j.phase||''); put('bigpc',j.total?j.pct+'%':num(j.done));
    put('prog-total',j.total?num(j.total):dash); put('prog-done',num(j.done));
    put('prog-speed',Math.round(j.rate||0)+' files/s'); put('prog-eta',j.eta?hms(j.eta):dash);
    put('curfile',j.file||'(scanning)');
    // Bar scales: 120 files/s, 100% cpu, 512 MB, 300 MB/s.
    setBarWidth('speedbar',(j.rate||0)/120*100); setBarWidth('cpubar',j.cpu||0);
    setBarWidth('membar',(j.mem_mb||0)/512*100); setBarWidth('iobar',(j.io_mb||0)/300*100);
    startTrace($('trace')); startWarp($('warp'));
  }
}
function setBarWidth(id,pct){
  const bar=$(id); if(bar) bar.style.setProperty('--w',Math.max(0,Math.min(100,pct))+'%');
}

/* ---- a small picture for a frame --------------------------------------
   The page has no thumbnails, so a frame is drawn from what is known about
   it: the sky and the sun are those of the hour it was taken, the hills
   come from its name, so the same photo always looks the same. */
const hashOf=s=>{let n=7;for(const c of String(s)) n=(n*31+c.charCodeAt(0))%99991;return n;};
const wob=n=>{const s=Math.sin(n*127.1)*43758.5453;return s-Math.floor(s);};
function skyOf(dt){
  const h=dt?+String(dt).slice(11,13)+(+String(dt).slice(14,16)||0)/60:12;
  const K=[[0,'#070a24','#1b1147'],[5,'#1a1550','#5b2a78'],[6.5,'#3a4a9c','#ff9a5c'],[9,'#3d8fe0','#bfe6ff'],
    [15,'#2f7fd8','#cdeaff'],[18,'#5a4aa8','#ffb45c'],[20,'#241a5c','#ff4f6d'],[22,'#0b0c30','#2a1458'],[24,'#070a24','#1b1147']];
  let i=0; while(i<K.length-2&&h>=K[i+1][0]) i++;
  const f=(h-K[i][0])/(K[i+1][0]-K[i][0]);
  const mix=(a,b)=>'#'+[1,3,5].map(k=>Math.round(parseInt(a.substr(k,2),16)*(1-f)+parseInt(b.substr(k,2),16)*f).toString(16).padStart(2,'0')).join('');
  return {h,day:h>=6&&h<20,top:mix(K[i][1],K[i+1][1]),low:mix(K[i][2],K[i+1][2]),
    sx:((h>=6&&h<20?(h-6)/14:((h+4)%24)/10))*.8+.1, sy:h>=6&&h<20?.62-.48*Math.sin((h-6)/14*Math.PI):.24};
}
const hill=(seed,k,x)=>.6+k*.13-.1*Math.sin(x*(3+k*2)+wob(seed+k)*6.3)-.05*Math.sin(x*(9+k*3)+wob(seed+k+5)*6.3);
function frameSvg(x){
  const s=skyOf(x.dt), n=hashOf(x.path), id='g'+n, W=120, H=80;
  const ridge=k=>`<path d="M0,${H} ${Array.from({length:21},(_,i)=>`L${i*W/20},${(hill(n,k,i/20)*H).toFixed(1)}`).join('')} L${W},${H}Z" fill="${['#1d2f55','#142040','#0a1026'][k]}"/>`;
  return `<svg viewBox="0 0 ${W} ${H}" aria-hidden=true><defs><linearGradient id=${id} x1=0 y1=0 x2=0 y2=1>
    <stop offset=0 stop-color="${s.top}"/><stop offset=.75 stop-color="${s.low}"/></linearGradient></defs>
    <rect width=${W} height=${H} fill="url(#${id})"/>
    <circle cx=${(s.sx*W).toFixed(1)} cy=${(s.sy*H).toFixed(1)} r=${s.day?8:5} fill="${s.day?'#fff3c4':'#dfe6ff'}"/>${[0,1,2].map(ridge).join('')}</svg>`;
}

/* ---- views ------------------------------------------------------------ */
async function home(){
  view={kind:'home'};
  const d=await api('/api/state'), j=await api('/api/job');
  // Re-rendering an idle panel every few seconds made the firmware rack
  // flash. Only redraw when something a person would notice has changed.
  const sig=JSON.stringify([d.manifest,d.hashed,d.damaged,d.unreadable,
    d.waiting,d.readonly,j.running,j.note,d.left,d.password,
    (d.batches||[]).map(b=>[b.id,b.state,b.note])]);
  if(homeDrawn&&sig===homeSig&&(!j.running||$('phase'))) return;
  // Resolve the fetches *before* building the page, so every panel enters
  // the DOM once, at its final height.
  if(!asCache){ try{ asCache=await api('/api/archive-stats'); }catch(e){ asCache=null; } }
  if(!fwCache){ try{ fwCache=await api('/api/firmware?check=1'); }catch(e){ fwCache=null; } }
  if(view.kind!=='home') return;         // another view was opened meanwhile
  homeSig=asCache&&fwCache?sig:''; homeDrawn=true;   // something didn't load: try again next time
  const bs=d.batches||[], hot=bs.some(b=>b.state==='review');

  const scan=j.running?panel('02','Scan','走査',vpanel(),{cls:'scan grow hot',r:'running'})
    :panel('02','Scan','走査',`<p class=p0>Builds the manifest that incoming cards are checked
      against. Scan skips files that have not changed.</p>
      <div class=row style="margin-top:10px"><button class=go onclick="act('scan_start',0)">scan</button>
      <button onclick="act('scan_start',0,'',1)">+ hashes</button>
      <button onclick="act('scan_fresh',0)">full rescan</button></div>
      ${j.note?`<p class=p0 style="margin-top:9px">Last scan: ${E(j.note)}</p>`:''}`,{cls:'scan'});
  const drop=panel('03','Drop folder','投入',`<div class=row><div class="num ${d.waiting?'warn':''}">${d.waiting?num(d.waiting):'Empty'}</div>
      <p class="p0 grow">${d.waiting?'waiting. A batch forms on its own once copying stops, or force it now.'
        :'Copy a card into '+E(d.drop)+' and a batch forms on its own.'}
      ${d.left&&d.left.length?`<br><b style="color:var(--yel)">Left alone: ${E(d.left.slice(0,3).join(', '))}${d.left.length>3?` and ${d.left.length-3} more`:''}.</b> A library is one thing and isn't taken apart.`:''}</p>
      ${d.waiting?`<button class=go onclick="act('drop_now',0)">scan drop</button>`:''}</div>`,{cls:'drop'+(d.waiting?' hot':''),r:d.readonly?'read-only, nothing moves':''});
  const batches=panel('04','Batches','一括',bs.map(b=>`<div class=bt><b>#${b.id}</b><div class=grow>${E(b.name)}
      <div class=d>${E(b.state)}${b.note?' &middot; '+E(b.note):''}</div></div>
      <button class="${b.state==='review'?'go':''}" onclick="show(${b.id})">${b.state==='review'?'review':'open'}</button></div>`).join('')
      ||`<div class=d>No batches yet.</div>`,{cls:'batches grow'+(hot?' hot':''),grow:true,r:bs.length?bs.length+(bs.length===25?' latest':''):''});
  const need=panel('05','Need a look','要確認',`<div class=row><div class="num ${d.damaged?'bad':'cy'}">${d.damaged?num(d.damaged):'None'}</div>
      <p class="p0 grow">${d.damaged?'files did not pass a structural check. Some of them will be fine.':'Every file passed its structural check.'}
      ${d.unreadable?`<br><b style="color:var(--yel)">${num(d.unreadable)} could not be read.</b>`:''}</p>
      ${d.damaged||d.unreadable?`<button onclick="dmg()">open list</button>`:''}</div>`,{cls:d.damaged?'bad':''});
  const h=`<div class=grid>
    <div class=col>${panel('01','Archive','保管庫',asCache?asHtml(asCache,d):'<div class=d>No numbers yet.</div>',{cls:'grow',grow:true,r:E(d.archive)})}</div>
    <div class=col>${scan}${drop}${batches}</div>
    <div class=col>${need}${panel('06','Sample frames','標本',exHtml(asCache),{r:'since 2023'})}
      ${panel('07','Firmware','更新',`<div id=fwrack>${fwCache?fwHtml(fwCache):'<div class=d>Version '+E(j.version||'')+'</div>'}</div>`,{cls:'grow',grow:true})}</div>
  </div>`;
  const at={}; document.querySelectorAll('.body[data-k]').forEach(e=>at[e.dataset.k]=e.scrollTop);
  $('app').innerHTML=h;
  document.querySelectorAll('.body[data-k]').forEach(e=>{e.scrollTop=at[e.dataset.k]||0});
  setHead(d,j); startExif(); startTrace($('trace')); startWarp($('warp'));
  if(j.running) jobTick();
}

/* ---- imperial spinner --------------------------------------------------
   This was pasted inline twice, and in both copies every arc had endpoints
   off its own declared radius - the worst claimed r=90 with endpoints at
   77.8 and 94.9. SVG answers an impossible arc by growing the radius until
   the chord fits and then re-centring it, so that path orbited a point
   nowhere near the core and read as a tilted blob rather than a ring. One
   orbit dot sat at r=75 among three at r=85 for the same reason: the
   coordinates were typed by hand instead of computed. They are computed
   here, from one centre, so concentricity is not something that can rot.

   The three orbits are spaced so the counter-rotating rings cannot cross:
   ring1 occupies 74-82, the dots 85-93, ring2 95-101, and the outermost
   glow lands at ~107 inside a 110 half-box. ring2 is the outer one - it
   used to share r=90 with ring1 and swept straight through it. */
const IMP={c:110, r1:78, rd:89, r2:98};
function impPt(r,deg){
  const t=deg*Math.PI/180;
  return [(IMP.c+r*Math.cos(t)).toFixed(2),(IMP.c+r*Math.sin(t)).toFixed(2)];
}
function impArc(r,a0,a1){
  const [x0,y0]=impPt(r,a0), [x1,y1]=impPt(r,a1);
  return `M${x0},${y0} A${r},${r} 0 ${Math.abs(a1-a0)>180?1:0},${a1>a0?1:0} ${x1},${y1}`;
}
function imperialSvg(){
  const arc=(r,a0,a1,w,col,op)=>`<path d="${impArc(r,a0,a1)}" stroke="${col}" stroke-width="${w}" fill="none" stroke-linecap="round"${op?` opacity="${op}"`:''} filter="url(#glow)"/>`;
  const dot=a=>{ const [x,y]=impPt(IMP.rd,a);
    return `<circle cx="${x}" cy="${y}" r="4" fill="#f9f002" filter="url(#glow)"/>`; };
  const tick=a=>{ const [x0,y0]=impPt(45,a), [x1,y1]=impPt(68,a);
    return `<line x1="${x0}" y1="${y0}" x2="${x1}" y2="${y1}" stroke="#ff2a6d" stroke-width="5" stroke-linecap="round" filter="url(#glow)"/>`; };
  return `<div class=spin>
    <svg class=imperial viewBox="0 0 220 220" >
      <defs>
        <!-- filterUnits is not decoration. The default is objectBoundingBox,
             and a horizontal or vertical line has a zero-area bbox, which
             makes the filter region empty and drops the element entirely.
             That is why four of the eight tick marks have never once been
             drawn. A user-space region is independent of the bbox. -->
        <filter id="glow" filterUnits="userSpaceOnUse"
                x="0" y="0" width="220" height="220">
          <feGaussianBlur stdDeviation="3" result="b"/>
          <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
        </filter>
        <style>
          @keyframes spin1{from{transform:rotate(0)}to{transform:rotate(360deg)}}
          @keyframes spin2{from{transform:rotate(0)}to{transform:rotate(-360deg)}}
          @keyframes spin3{from{transform:rotate(0)}to{transform:rotate(360deg)}}
          @keyframes pulse{0%,100%{r:16px;opacity:.6}50%{r:22px;opacity:1}}
          .ring1{animation:spin1 6s linear infinite;transform-origin:110px 110px}
          .ring2{animation:spin2 10s linear infinite;transform-origin:110px 110px}
          .ring3{animation:spin3 8s linear infinite;transform-origin:110px 110px}
          .pulse{animation:pulse 2s ease-in-out infinite}
          @media (prefers-reduced-motion:reduce){
            .ring1,.ring2,.ring3,.pulse{animation:none}}
        </style>
      </defs>
      <circle cx="110" cy="110" r="50" fill="none" stroke="#b967ff" stroke-width="2" opacity="0.5" filter="url(#glow)"/>
      <circle cx="110" cy="110" r="40" fill="none" stroke="#ff2a6d" stroke-width="1.5" opacity="0.6" filter="url(#glow)"/>
      ${[0,45,90,135,180,225,270,315].map(tick).join('')}
      <g class="ring1">${arc(IMP.r1,-90,-35,8,'#ff2a6d')}${arc(IMP.r1,90,145,8,'#ff2a6d')}</g>
      <g class="ring3">${dot(0)}${dot(90)}${dot(180)}${dot(270)}</g>
      <g class="ring2">${arc(IMP.r2,0,54,6,'#00f0ff','0.8')}${arc(IMP.r2,180,234,6,'#00f0ff','0.8')}</g>
      <circle cx="110" cy="110" r="18" class="pulse" fill="#ff2a6d" opacity="0.5" filter="url(#glow)"/>
      <circle cx="110" cy="110" r="10" fill="#000"/>
    </svg>
  </div>`;
}


async function fw(check){
  const el=document.getElementById('fwrack'); if(!el) return;
  if(!check&&fwCache) return fwRender(fwCache);
  if(check){
    el.innerHTML=`${imperialSvg()}`;
  }
  const start=Date.now();
  let f; try{ f=await api('/api/firmware'+(check?'?check=1':'')); }
  catch(e){ return; }
  // Enforce 5-second minimum display
  const elapsed=Date.now()-start;
  if(check&&elapsed<5000) await new Promise(r=>setTimeout(r,5000-elapsed));
  fwCache=f; fwRender(f);
}
// Pure string builder, no DOM access, so home() can lay the firmware panel
// into its own single innerHTML write.

/* ---- archive ---------------------------------------------------------- */
/* Binary units: these are file sizes on a ZFS pool, and the pool reports
   TiB. Showing decimal TB here and TiB in TrueNAS for the same bytes is how
   you end up not trusting either number. */
function fmtBytes(b){
  b=Number(b)||0;
  const u=['B','KiB','MiB','GiB','TiB','PiB'];
  let i=0; while(b>=1024&&i<u.length-1){ b/=1024; i++; }
  return (i===0?b:b.toFixed(b<10?2:1))+' '+u[i];
}
const FMT_COLOR={tiff:'#00f0ff',jpeg:'#f9f002',bmff:'#b967ff',png:'#ff9f1c',other:'#5d5a85'};
const FMT_NAME={tiff:'raw + tiff',bmff:'heic + video'};
const colOf=k=>FMT_COLOR[k]||FMT_COLOR.other, nameOf=k=>FMT_NAME[k]||k||'unknown';
function fmtDT(s){
  // EXIF DateTimeOriginal is "YYYY:MM:DD hh:mm:ss" - only the date half is
  // colon-separated in a way Date() misreads, so rewrite rather than parse.
  const m=/^(\d{4}):(\d{2}):(\d{2})[ T](.+)$/.exec(String(s||''));
  return m?`${m[1]}-${m[2]}-${m[3]} ${m[4]}`:(s||'\u2014');
}
const bars=(rows,max)=>`<div class=bars>${rows.map(([n,v,c])=>`<div><span title="${E(n)}">${E(n)}</span><i style="--w:${
  Math.max(1,100*v/max).toFixed(1)}%${c?';--c:'+c:''}"></i><b>${num(v)}</b></div>`).join('')}</div>`;
function asHtml(a,d){
  const named=(a.models||[]).filter(m=>m.model);
  const fmts=Object.entries(a.formats||{}).filter(([k,v])=>v>0).sort((x,y)=>y[1]-x[1]);
  const tot=fmts.reduce((s,[,v])=>s+v,0)||1, C=2*Math.PI*42;
  let at=0; const ring=fmts.map(([k,v])=>{ const z=v/tot*C, s=`<circle cx=50 cy=50 r=42 fill=none stroke="${colOf(k)}" stroke-width=7
    stroke-dasharray="${Math.max(.6,z-1.2).toFixed(2)} ${C.toFixed(2)}" stroke-dashoffset="${(-at).toFixed(2)}" transform="rotate(-90 50 50)"/>`; at+=z; return s; }).join('');
  return `<div class=arc><svg viewBox="0 0 100 100" role=img aria-label="${num(a.file_count)} files by type">
      <circle cx=50 cy=50 r=48.5 fill=none stroke="var(--faint)" stroke-width=.6 stroke-dasharray="1 2.05"/>${ring}
      <text x=50 y=52>${num(a.file_count)}</text><text class=s x=50 y=62>FILES</text></svg>
    <div class=kv><div><b class=cy>${fmtBytes(a.total_size)}</b><span>total size</span></div>
      <div><b>${a.file_count?fmtBytes(a.total_size/a.file_count):'\u2014'}</b><span>average file</span></div>
      <div><b>${num(d.hashed)}</b><span>with hashes</span></div>
      <div><b>${named.length?E(named[0].model):'\u2014'}</b><span>top camera</span></div></div></div>
    ${fmts.length?`<div class=cap>File types</div>${bars(fmts.map(([k,v])=>[nameOf(k),v,colOf(k)]),fmts[0][1])}`:''}
    ${named.length?`<div class=cap>Cameras</div>${bars(named.map(m=>[m.model,m.count]),named[0].count)}`:''}`;
}
function exHtml(a){
  const s=(a&&a.samples)||[];
  return `<div class=exif id=exif>${s.map((x,i)=>`<div class="exif-card${i?'':' on'}"><div class=shot>${frameSvg(x)}${x.id?`<img src="/api/photo/${+x.id}" alt="" onerror="this.remove()">`:''}</div><div class=grow>
    <div class=p>${E(x.path)}</div>
    <dl><dt>camera</dt><dd>${E(x.model||'\u2014')}</dd><dt>taken</dt><dd>${E(fmtDT(x.dt))}</dd>
    <dt>size</dt><dd>${fmtBytes(x.size)}${x.fmt?' &middot; '+E(x.fmt):''}</dd></dl></div></div>`).join('')
    ||`<div class=d>No photos from 2023 or later found. Run a scan to fill the manifest.</div>`}
    ${s.length>1?`<div class=exif-dots>${s.map((_,i)=>`<i class="${i?'':'on'}"></i>`).join('')}</div>`:''}</div>`;
}

/* One interval for the life of the page. It re-reads the DOM each tick, so a
   home() redraw that replaces the cards cannot leave a second timer behind
   driving elements that no longer exist. */
let exifTimer=null;
function startExif(){
  if(exifTimer) return;
  exifTimer=setInterval(()=>{
    const box=$('exif'); if(!box||still()) return;
    const cards=box.querySelectorAll('.exif-card');
    const dots=box.querySelectorAll('.exif-dots i');
    if(cards.length<2) return;
    let i=0; cards.forEach((c,n)=>{ if(c.classList.contains('on')) i=n; });
    const j=(i+1)%cards.length;
    cards[i].classList.remove('on'); cards[j].classList.add('on');
    if(dots.length===cards.length){
      dots[i].classList.remove('on'); dots[j].classList.add('on');
    }
  },4000);
}


function fwHtml(f){
  let h=`<div class=row><div class=grow>
    <h3>Version ${E(f.version)}</h3>
    <p class=p0>${f.base?'Source '+E(f.base):
      'No update source configured. Set <code>NZ_UPDATE_BASE</code> to a raw '+
      'file base URL — a GitHub repo <code>/app</code> folder, say.'}
    ${f.writable?'':' <b>Code directory is read-only</b> — remove the '+
      '<code>:ro</code> from the /app volume to allow updates.'}</p></div>
    ${f.base?`<button onclick="fw(true)">check</button>`:''}
    ${f.remote&&Object.values(f.remote).some(v=>v.changed)&&f.writable
      ?`<button class=go onclick="act('fw_install',0)">install &amp; restart</button>`:''}
  </div>`;
  if(f.error) h+=`<div class="card alert" style="margin-top:9px">
    ${E(f.error)}</div>`;
  const inst=(f.installed&&f.installed.commits)||{};
  h+=`<div class="scroll" style="margin-top:9px"><table>
    <tr><th>file</th><th>bytes</th><th>rev</th><th>last change</th>
    ${f.remote?'<th>state</th>':''}</tr>
    ${(f.remote?Object.entries(f.remote):Object.entries(f.local)).map(([k,v])=>{
      const c=(f.commits&&f.commits[k])||inst[k]||null;
      const stale=c&&inst[k]&&f.commits&&f.commits[k]
        &&inst[k].rev!==f.commits[k].rev;
      return `<tr><td><code>${E(k)}</code>
        <div class=d>${E(v.sha)}</div></td>
        <td>${v.bytes.toLocaleString()}</td>
        <td>${c?`<code>${E(c.rev)}</code>${stale
          ?`<div class=d>have ${E(inst[k].rev)}</div>`:''}`:'<span class=d>—</span>'}</td>
        <td>${c?`${E(c.msg||'')}<div class=d>${E(ago(c.when))}${
          c.who?' · '+E(c.who):''}</div>`:'<span class=d>press check</span>'}</td>
        ${f.remote?`<td>${v.changed
          ?'<span class=pill style="color:var(--amber)">NEW</span>'
          :'<span class=d>same</span>'}</td>`:''}</tr>`}).join('')}
    </table></div>`;
  if(f.installed&&f.installed.at) h+=`<p class="note d" style="margin:10px 0 0">
    Installed ${E(ago(new Date(f.installed.at*1000).toISOString()))} —
    version ${E(f.installed.version||'?')}</p>`;
  if(f.remote&&!Object.values(f.remote).some(v=>v.changed))
    h+=`<p class="note d" style="margin:12px 0 0">Already up to date.</p>`;
  return h;
}
function fwRender(f){
  const el=document.getElementById('fwrack'); if(!el) return;
  el.innerHTML=fwHtml(f);
}

async function dmg(){
  const d=await api('/api/damaged'); view={kind:'damaged'}; homeDrawn=false;
  let h=`<div class=top><button onclick=home()>&larr; back</button>
  <a href="/api/damaged.tsv"><button tabindex=-1>export tsv</button></a><p class=note>Archive files that did not pass a structural check. A check is
  a judgement, not a fact &mdash; some of these will be fine, and the verdict
  tells you what to weigh.</p></div><div class=body>`;
  if(!d.groups.length) h+=`<div class="card d">Nothing flagged.</div>`;
  if(d.unreadable) h+=`<div class="card alert"><b>${d.unreadable.toLocaleString()}
  file(s) could not be read.</b> That is not damage &mdash; their condition is
  <i>unknown</i>. A scan that silently skips files and reports success is worse
  than no scan: re-run as a user that can read the whole archive.</div>`;
  if(d.folders&&d.folders.length){
    h+=`<h2 class=sec>Distribution</h2><div class="card scroll"><table>
    <tr><th>top-level folder</th><th>flagged</th></tr>`;
    for(const f of d.folders)
      h+=`<tr><td><code>${E(f[0])}</code></td><td>${f[1]}</td></tr>`;
    h+=`</table></div>`;
  }
  for(const g of d.groups){
    h+=`<h2 class=sec><span class="pill ${g.verdict}">${g.verdict}</span>
      ${g.count.toLocaleString()}</h2>
      <p class=note>${E(d.help[g.verdict]||'')}</p>`;
    if(!g.items.length){h+=`<div class="card d">not listed</div>`;continue}
    h+=`<div class="card scroll"><table><tr><th>path</th><th>bytes</th>
      <th>fmt</th><th>camera</th></tr>`;
    for(const it of g.items)
      h+=`<tr><td><code>${E(it.path)}</code></td>
      <td>${(it.size||0).toLocaleString()}</td><td>${E(it.fmt||'')}</td>
      <td>${E(it.model||'')}${it.dt?`<div class=d>${E(it.dt)}</div>`:''}</td></tr>`;
    h+=`</table></div>`;
    if(g.items.length<g.count) h+=`<p class="note d">showing ${g.items.length}
      of ${g.count.toLocaleString()} &mdash; export the TSV for all of them</p>`;
  }
  full('05','Files that need a look','要確認',h+'</div>');
}

async function show(id){
  const d=await api('/api/batch/'+id); view={kind:'batch',id}; homeDrawn=false;
  let h=`<div class=top><button onclick=home()>&larr; back</button>
  <p class=note>${E(d.name)} &middot; ${E(d.state)}</p></div><div class=body>`;
  if(d.blocked) h+=`<div class="card alert"><b>${d.counts.SKIP||0} file(s) could
  not be read.</b> Usually permissions. Fix that before trusting this batch.</div>`;
  h+=`<div class=mods>`;
  for(const k of ['FILE','QUARANTINE','CONFLICT','DUPLICATE','UNDATED','OTHER','SKIP'])
    if(d.counts[k]) h+=mod(d.counts[k],k.toLowerCase(),
      k==='FILE'?'cy':(k==='SKIP'?'bad':(k==='QUARANTINE'?'bad':'warn')));
  h+=`</div>`;
  if(d.state==='review') h+=`<div class=rack><div class=row>
    <div class=grow><h3>Authorise</h3><p>Damaged files, duplicates and conflicts
    are parked, never deleted. Every move is journalled and reversible.</p></div>
    <button onclick="act('approve_all',${d.id})">approve all</button>
    <button class=go onclick="act('execute',${d.id})">execute</button></div></div>`;
  if(d.state==='done'||d.state==='failed') h+=`<div class=rack><div class=row>
    <div class=grow><h3>Executed</h3><p>${d.journal} move(s) journalled.</p></div>
    <button class=hot onclick="act('undo',${d.id})">undo batch</button></div></div>`;
  const asks=g=>g.action==='CONFLICT'?0:g.items.some(it=>it.can.length)?1:2;          // what needs a decision first
  for(const g of [...d.groups].sort((a,b)=>asks(a)-asks(b))){
    h+=`<h2 class=sec><span class="pill ${g.action}">${g.action}</span>
      ${num(g.count)}</h2><p class=note>${E(g.help)}</p>`;
    if(g.action!=='SKIP'&&d.state==='review') h+=`<p>
      <button onclick="act('approve',${d.id},'${g.action}',1)">approve group</button>
      <button onclick="act('approve',${d.id},'${g.action}',0)">skip group</button></p>`;
    const look=g.items.filter(it=>it.action==='CONFLICT'||it.can.length), rest=g.items.filter(it=>!look.includes(it));
    if(look.length) h+=`<div class=duels>${look.map(it=>duel(it,d)).join('')}</div>`;
    if(g.items.length<g.count) h+=`<p class="note d">showing ${num(g.items.length)} of ${num(g.count)}</p>`;
    if(!rest.length) continue;
    h+=`<div class="card scroll"><table><tr><th>from</th><th>to</th>
      <th>why</th><th>on</th></tr>`;
    for(const it of rest)
      h+=`<tr><td><code>${E(it.rel)}</code>
      <div class=d>${(it.size||0).toLocaleString()} B${it.model?' · '+E(it.model):''}${it.dt?' · '+E(it.dt):''}</div></td>
      <td><code>${E(it.dest_short)}</code></td>
      <td>${E(it.reason)}${it.dup_of?`<div class=d><code>${E(it.dup_of)}</code></div>`:''}</td>
      <td>${it.approved?'yes':'<span class=d>no</span>'}</td></tr>`;
    h+=`</table></div>`;
  }
  full('04','Batch #'+d.id,'一括',h+'</div>');
}
/* ---- one file that needs eyes: the picture, or both of them, and what to do with it ---- */
const CHOICE={
  CONFLICT:{'':['park the new one','The archive stays as it is.'],
    swap:['use the new one','It takes the place of the one in the archive, which is parked.'],
    file:['keep both','The new one goes next to the one in the archive.']},
  QUARANTINE:{'':['park it','It goes to _quarantine.'],file:['file it anyway','It goes to its date folder.']},
  UNDATED:{'':['park it','It goes to _undated.'],file:['file it anyway','It goes to the folder of that date.']}};
function duel(it,d){
  const pic=(side,cap,sub)=>`<figure><a href="/api/item/${it.id}/${side}" target=_blank rel=noopener><img loading=lazy src="/api/item/${it.id}/${side}"
    alt="${E(cap)}" onerror="this.parentNode.outerHTML='<div class=nopic>no picture to show</div>'"></a>
    <figcaption><b>${cap}</b><code>${E(sub)}</code></figcaption></figure>`;
  const now=it.approved?(it.choice||''):'leave', set={...CHOICE[it.action],leave:['leave it','It stays in the drop folder.']};
  const best=it.grp==='better'?'swap':null, open=d.state==='review';
  return `<div class="card duel"><div class=pair>${pic('new',it.action==='CONFLICT'?'New':'This file',it.rel)}${
    it.action==='CONFLICT'?pic('old','In the archive',it.dup_of):''}</div>
    <p>${E(it.reason)}<span class=d> &middot; ${fmtBytes(it.size)}${it.model?' &middot; '+E(it.model):''}${it.dt?' &middot; '+E(fmtDT(it.dt)):''}</span></p>
    <div class=row role=group aria-label="What to do with ${E(it.rel)}">${Object.entries(set).filter(([k])=>!k||k==='leave'||it.can.includes(k)).map(([k,[t]])=>
      `<button class="${k===now?'on':''}${k===best&&k!==now?' go':''}" aria-pressed=${k===now} ${open?'':'disabled'} onclick="pick(${d.id},${it.id},'${k}')">${t}</button>`).join('')}
      <span class="note grow">${set[now][1]}</span></div></div>`;
}
async function pick(id,item,choice){
  const r=await send('/api/act',{what:'choose',id,item,choice});
  if(r.error) say(r.error);
  show(id);
}
const send=(u,o)=>api(u,{method:'POST',headers:{'X-Ingest':'1'},body:new URLSearchParams(o)});
let sayT=0;
function say(t){ const e=$('say'); e.textContent=t; e.hidden=false; clearTimeout(sayT); sayT=setTimeout(()=>{e.hidden=true},9000); }

/* ---- the password ---- */
function pwView(msg){
  view={kind:'password'}; homeDrawn=false;
  const has=DS&&DS.password;
  full('08','Password','合言葉',`<div class=body><button onclick=home()>&larr; back</button>
    <form id=pwf class=pw><p class=note>${has?'This page asks for a password.':'Anyone on your network can open this page, approve moves and see your photos. A password stops that.'}
      The numbers on netrunner keep working either way.</p>
    ${has?'<label>Password now<input name=password type=password autocomplete=current-password required></label>':''}
    <label>New password<input name=new type=password autocomplete=new-password minlength=8 ${has?'':'required'}></label>
    <label>The same again<input name=again type=password autocomplete=new-password></label>
    <div class=row><button class=go>${has?'change it':'set it'}</button>
    ${has?'<button type=button class=hot id=pwx>remove it</button><button type=button id=pwo>sign out</button>':''}</div>
    <p id=pwm role=alert>${E(msg||'')}</p>
    <p class=note>Forgotten? Delete <code>login.json</code> next to the app's database and restart the app.</p></form></div>`);
  const f=$('pwf'), put=t=>{$('pwm').textContent=t};
  const go=async(o)=>{ const r=await send('/api/password',o); if(r.error) return put(r.error); DS=await api('/api/state'); setHead(DS,JS||{}); pwView(o.new?'Done. Every other browser has to sign in.':'The password is gone.'); };
  f.onsubmit=e=>{ e.preventDefault();
    if(!f.new.value) return put('Type a new password first.');
    if(f.new.value!==f.again.value) return put('The two are not the same.');
    go({password:has?f.password.value:'',new:f.new.value}); };
  if(has){ $('pwx').onclick=()=>go({password:f.password.value,new:''});
    $('pwo').onclick=async()=>{ await send('/api/logout',{}); location.reload(); }; }
}

// One view over the whole screen. Its scroll position survives a reload of the same view.
let fullAt='';
function full(n,title,jp,h){
  const b=document.querySelector('.panel.whole .body'), y=b&&fullAt===title?b.scrollTop:0;
  $('app').innerHTML=panel(n,title,jp,h,{cls:'grow whole'}); fullAt=title;
  $('app').querySelector('.body').scrollTop=y;
}

async function act(what,id,action,val){
  const body=new URLSearchParams({what,id,action:action||'',approved:val??'',
    hash:(what==='scan_start'||what==='scan_fresh')&&val?'1':''});
  if(what==='fw_install'){
    $('app').innerHTML=`<div class=spin><div>${imperialSvg()}<p class=note>Installing the update and restarting. The page comes back by itself.</p></div></div>`;
  }
  const r=await api('/api/act',{method:'POST',headers:{'X-Ingest':'1'},body});
  if(r.error) say(r.error);
  if(what==='fw_install'){ return comeBack(); }
  setTimeout(()=>view.kind==='batch'?show(view.id)
    :(view.kind==='damaged'?dmg():home()),350);
}

// After an update the page itself is new as well, so wait for the restart and load it.
async function comeBack(){
  await new Promise(r=>setTimeout(r,3500));
  for(let i=0;i<60;i++){
    try{ if((await fetch('/api/job',{cache:'no-store'})).ok) return location.reload(); }catch(e){}
    await new Promise(r=>setTimeout(r,1500));
  }
  location.reload();
}


/* ---- screen saver engine ----------------------------------------------
   netrunner's saver.js, pasted in as it is: the updater fetches three
   files, so everything the page needs has to be in this one. Change it
   there and copy it over. This page's own scenes follow below. */
// The screen saver engine, used by the main page (saver-main.js), the duplicates page (saver-dupes.js) and nz-ingest's page, which has
// this file pasted in as it is. It knows nothing about the page: Saver(cfg) gets
//   scenes(kit)   the drawing helpers in, {id: scene} out. A scene is draw(m, f): m is what it wants to remember, f = {w, h, u, c, fonts}
//                 is this frame: the screen, u = a hundredth of it, c.t the seconds since the scene began, c.dt since the last frame
//   plan()        the scenes to show now, as {id, n, title}, in order. Each gets a minute.
//   hud()         {right, level, bad: [texts], lost, gone} for the line at the top
//   ready(), motion(), minutes(), blocked(), busy(), after()    see where they are used
// It starts after minutes() without input, with the key S, or by start(true). Any key, mouse or touch ends it, and that first press does
// nothing else.
function Saver(cfg) {
  const SECS = 60, CY = "#00f0ff", MA = "#ff2a6d", YE = "#f9f002", VI = "#b967ff", WH = "#ffffff", TX = "#d7dcff", DI = "#7d82ab", FA = "#2a2744", T = Math.PI * 2;
  const box = document.createElement("div"), cv = document.createElement("canvas"), x = cv.getContext("2d");
  const css = document.createElement("style");
  css.textContent = `#sav{position:fixed;inset:0;z-index:80;background:#05040a;opacity:0;transition:opacity .35s;cursor:none}#sav[hidden]{display:none}#sav.on{opacity:1}
#sav canvas{display:block;width:100%;height:100%;transition:opacity 2s}body.dim #sav canvas{opacity:.1}
#sav::after{content:"";position:absolute;inset:0;background:repeating-linear-gradient(0deg,rgba(0,0,0,.24) 0 1px,transparent 1px 3px)}.flat #sav::after{display:none}`;
  document.head.append(css); box.id = "sav"; box.hidden = true; box.append(cv); document.body.append(box);
  let w = 0, h = 0, u = 1, on = false, began = 0, sceneAt = 0, list = [], at = 0, c = null, last = 0, res = 1.5, slow = 0, input = Date.now(), from = null, full = false, fonts = ["", ""], dead = 0;

  // ---- drawing helpers ------------------------------------------------------------------------------------------
  const rnd = (a = 1, b = 0) => b + Math.random() * (a - b), clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v)), ease = v => 1 - (1 - clamp(v)) ** 3;
  const noise = n => { const s = Math.sin(n * 127.1) * 43758.5453; return s - Math.floor(s); };                 // always the same for the same n
  const hue = l => l === "crit" ? MA : l === "warn" ? YE : CY, many = n => Math.round(n || 0).toLocaleString("en-US");
  function text(s, px, py, em, color = TX, { a = "left", d = false, b = 600, o = 1, sp = 0, max } = {}) {
    x.globalAlpha = o; x.fillStyle = color; x.textAlign = a; x.font = `${b} ${em * u}px ${fonts[d ? 0 : 1]}`;
    if ("letterSpacing" in x) x.letterSpacing = sp * u + "px";
    max ? x.fillText(s, px, py, max) : x.fillText(s, px, py);
    if ("letterSpacing" in x) x.letterSpacing = "0px";
    x.globalAlpha = 1;
  }
  const typed = (s, t, rate = 28) => String(s).slice(0, Math.max(0, Math.floor(t * rate)));
  /** A stroke with a halo; path() draws it. */
  function glow(color, wide, path, o = 1) {
    x.strokeStyle = color; x.lineCap = "round"; x.lineJoin = "round";
    for (const [k, a] of [[5, .1], [2.4, .22], [1, 1]]) { x.globalAlpha = a * o; x.lineWidth = wide * k; x.beginPath(); path(); x.stroke(); }
    x.globalAlpha = 1;
  }
  const arcs = (px, py, r, a, b, wide, color, o = 1) => b > a && glow(color, wide, () => x.arc(px, py, r, a - T / 4, b - T / 4), o);
  function ring(px, py, r, a, b, wide, color, o = 1) { x.globalAlpha = o; x.strokeStyle = color; x.lineCap = "butt"; x.lineWidth = wide; x.beginPath(); x.arc(px, py, r, a - T / 4, b - T / 4); x.stroke(); x.globalAlpha = 1; }
  function dot(px, py, r, color, o = 1) { x.fillStyle = color; x.globalAlpha = o * .2; x.beginPath(); x.arc(px, py, r * 2.6, 0, T); x.fill(); x.globalAlpha = o; x.beginPath(); x.arc(px, py, r, 0, T); x.fill(); x.globalAlpha = 1; }
  function graph(v, px, py, gw, gh, color, { show = 1, top, low = 0 } = {}) {
    const n = v.length, live = v.filter(y => y != null), hi = top || Math.max(...live, 1e-9) * 1.1, X = i => px + gw * i / (n - 1), Y = y => py + gh - gh * clamp((y - low) / (hi - low || 1));
    if (live.length < 2) return;
    const end = Math.max(2, Math.floor(n * clamp(show)));
    const path = () => { let pen = false; for (let i = 0; i < end; i++) { if (v[i] == null) { pen = false; continue; } pen ? x.lineTo(X(i), Y(v[i])) : x.moveTo(X(i), Y(v[i])); pen = true; } };
    x.beginPath(); path(); x.lineTo(X(end - 1), py + gh); x.lineTo(px, py + gh); x.closePath();
    const g = x.createLinearGradient(0, py, 0, py + gh); g.addColorStop(0, color + "55"); g.addColorStop(1, color + "00"); x.fillStyle = g; x.fill();
    glow(color, u * .16, path);
    if (v[end - 1] != null) dot(X(end - 1), Y(v[end - 1]), u * .4, WH);
  }
  function stars(m, speed) {                                 // flying through them
    m.stars = m.stars || Array.from({ length: 420 }, () => [rnd(1, -1), rnd(1, -1), rnd()]);
    x.lineCap = "round";
    m.stars.forEach(s => {
      const z0 = s[2]; s[2] -= speed * c.dt;
      if (s[2] <= .02) { s[0] = rnd(1, -1); s[1] = rnd(1, -1); s[2] = 1; return; }
      const X = z => w / 2 + s[0] / z * w * .3, Y = z => h / 2 + s[1] / z * h * .3;
      x.globalAlpha = clamp(1.1 - s[2]); x.strokeStyle = s[0] > .6 ? VI : s[1] > .7 ? CY : WH; x.lineWidth = u * .14 * (1.3 - s[2]);
      x.beginPath(); x.moveTo(X(z0 + speed * .02), Y(z0 + speed * .02)); x.lineTo(X(s[2]), Y(s[2])); x.stroke();
    });
    x.globalAlpha = 1;
  }
  function floor(top, o = .3) {                              // a grid that runs towards you
    x.strokeStyle = VI; x.lineWidth = Math.max(1, u * .08);
    for (let i = 0; i < 16; i++) { const z = (i + 1 - c.t * .5 % 1) / 16, y = top + (h - top) * z * z; x.globalAlpha = o * z; x.beginPath(); x.moveTo(0, y); x.lineTo(w, y); x.stroke(); }
    for (let i = -14; i <= 14; i++) { x.globalAlpha = o * .6; x.beginPath(); x.moveTo(w / 2 + i * w * .03, top); x.lineTo(w / 2 + i * w * .22, h); x.stroke(); }
    x.globalAlpha = 1;
  }
  /** Things that fly: each call moves them one frame on. make() gives a new one, step(p) draws it and says whether it lives on. */
  function swarm(m, key, n, make, step) { const l = m[key] = m[key] || []; while (l.length < n) l.push(make(!l.length || c.t < 1)); m[key] = l.filter(step); }
  const facts = (rows, px, py, { em = 1.7, gap = 4.1, a = 0 } = {}) => rows.filter(r => r[1] != null && r[1] !== "").forEach(([k, v, color], i) => {
    const t = c.t - a - i * .25;
    text(typed(k.toUpperCase(), t), px, py + i * gap * u, em * .62, DI, { sp: .14 });
    text(typed(v, t - .15), px, py + (i * gap + em * 1.05) * u, em, color || WH, { b: 800, max: w - px - 2 * u });
  });

  // ---- the frame around every scene -----------------------------------------------------------------------------
  function hud(p) {
    const s = cfg.hud(), dx = Math.sin(c.now / 47) * u * .5, dy = Math.cos(c.now / 61) * u * .35, e = 3 * u, bad = s.bad || [], lost = s.lost, col = lost ? MA : hue(s.level);     // drifts, so nothing burns in
    x.save(); x.translate(dx, dy);
    x.fillStyle = MA; text(p.n, e, 4.6 * u, 1.5, MA, { d: true, b: 700, sp: .3 }); text(typed(p.title, c.t, 22), e + 3.4 * u, 4.6 * u, 2.4, YE, { d: true, b: 700, sp: .55 });
    text(lost ? "LINK LOST" : s.right, w - e, 4.6 * u, 1.7, col, { a: "right", d: true, b: 700, sp: .25 });
    if (bad.length || lost) text(lost ? s.gone : bad.length > 1 ? `▲ ${bad[Math.floor(c.now / 5) % bad.length]}   (${bad.length} problems)` : `▲ ${bad[0]}`, w - e, 7 * u, 1.35, col, { a: "right", max: w * .5 });
    glow(col, u * .1, () => { const k = 2.2 * u, L = 1.4 * u, B = h - 1.4 * u, W = w - 1.4 * u; x.moveTo(L, L + k); x.lineTo(L, L); x.lineTo(L + k, L); x.moveTo(W - k, L); x.lineTo(W, L); x.lineTo(W, L + k); x.moveTo(W, B - k); x.lineTo(W, B); x.lineTo(W - k, B); x.moveTo(L + k, B); x.lineTo(L, B); x.lineTo(L, B - k); }, .8);
    const bw = w - 2 * e, by = h - 2.5 * u;
    x.fillStyle = FA; x.fillRect(e, by, bw, u * .16); x.fillStyle = col; x.fillRect(e, by, bw * clamp(c.t / SECS), u * .16);
    if (list.length > 1) text(`NEXT  ${list[(at + 1) % list.length].title}`, w - e, by - u, 1.05, DI, { a: "right", d: true, sp: .25 });
    x.restore();
  }
  function tear(k) {                                         // the cut between two scenes
    const dpr = cv.width / w;
    for (let i = 0; i < 14; i++) { const y = rnd(h), b = rnd(h * .07, h * .01), dx = rnd(1, -1) * 16 * u * k; x.drawImage(cv, 0, y * dpr, cv.width, b * dpr, dx, y, w, b); }
    x.globalAlpha = k * .35; x.fillStyle = noise(Math.floor(c.t * 30)) > .5 ? CY : MA; x.fillRect(0, rnd(h), w, u * rnd(3, .5)); x.globalAlpha = 1;
  }

  const SCENES = cfg.scenes({ SECS, CY, MA, YE, VI, WH, TX, DI, FA, T, x, rnd, clamp, ease, noise, hue, many, text, typed, glow, arcs, ring, dot, graph, stars, floor, swarm, facts });

  // ---- running --------------------------------------------------------------------------------------------------
  function fit() {
    const k = Math.min(res, devicePixelRatio || 1), W = innerWidth, H = innerHeight;
    if (w === W && h === H && cv.width === Math.round(W * k)) return;
    w = W; h = H; cv.width = Math.round(w * k); cv.height = Math.round(h * k); u = Math.min(w / 100, h / 56);
  }
  const plan = () => cfg.plan().filter(p => SCENES[p.id]);
  function next(i) { at = i; sceneAt = performance.now(); c = { m: {}, t: 0, dt: 0 }; last = sceneAt; }
  function frame(ts) {
    if (!on) return;
    requestAnimationFrame(frame);
    const calm = !cfg.motion() || matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (calm && ts - last < 1000) return;                    // animations off: a still picture that is renewed every second
    if (ts - sceneAt > SECS * 1000) { const id = list[at].id; list = plan(); if (!list.length) return stop(); next((list.findIndex(p => p.id === id) + 1) % list.length); }
    fit();
    c.dt = clamp((ts - last) / 1000, 0, .1); if (!calm) { slow = slow * .97 + (ts - last) * .03; if (slow > 45 && res > .6 && c.t > 4) { res = Math.min(res, devicePixelRatio || 1) * .8; slow = 16; } }      // a slow screen gets fewer pixels
    last = ts; c.t = Math.max(0, (ts - sceneAt) / 1000); c.now = ts / 1000;
    const k = cv.width / w;
    x.setTransform(k, 0, 0, k, 0, 0); x.globalAlpha = 1; x.fillStyle = "#05040a"; x.fillRect(0, 0, w, h);
    try { SCENES[list[at].id](c.m, { w, h, u, c, fonts }); } catch (e) { console.error("saver", list[at].id, e); sceneAt = -1e9; if (++dead > 20) return stop(); }     // skip a scene that can't be drawn
    x.setTransform(k, 0, 0, k, 0, 0); hud(list[at]);
    if (!calm && c.t < .55) tear(1 - c.t / .55); else if (!calm && c.t > SECS - .4) tear((c.t - SECS + .4) / .4);
  }
  function start(byHand, id) {
    if (on || !cfg.ready()) return;
    list = plan();
    if (!list.length) return;
    const css = getComputedStyle(document.documentElement); fonts = [css.getPropertyValue("--disp"), css.getPropertyValue("--mono")];
    on = true; began = Date.now(); from = null; dead = 0; box.hidden = false; void box.offsetWidth; box.classList.add("on");
    if (byHand && document.documentElement.requestFullscreen && !document.fullscreenElement) document.documentElement.requestFullscreen().then(() => { full = true; if (!on) leave(); }).catch(() => {});
    next(Math.max(0, id ? list.findIndex(p => p.id === id) : at % list.length));
    requestAnimationFrame(frame);
  }
  function leave() { if (full && document.fullscreenElement) document.exitFullscreen().catch(() => {}); full = false; }
  function stop() {
    if (!on) return;
    on = false; input = Date.now(); at++;                    // the next time goes on with the next panel
    box.classList.remove("on"); setTimeout(() => { if (!on) box.hidden = true; }, 400);
    leave(); if (cfg.after) cfg.after();
  }
  ["keydown", "mousemove", "pointerdown", "click", "wheel", "touchstart"].forEach(ev => addEventListener(ev, e => {
    input = Date.now();
    if (!on) return;
    e.stopPropagation(); if (ev === "keydown" || ev === "click") e.preventDefault();
    if (Date.now() - began < 900 || e.repeat) return;        // the press that started it, and the mouse coming to rest
    if (ev === "mousemove") { from = from || [e.screenX, e.screenY]; if (Math.hypot(e.screenX - from[0], e.screenY - from[1]) < 8) return; }
    stop();
  }, { capture: true, passive: false }));
  document.addEventListener("fullscreenchange", () => { if (on && !document.fullscreenElement) stop(); });
  addEventListener("keydown", e => { if (e.key === "s" && !e.repeat && !e.metaKey && !e.ctrlKey && !e.altKey && !e.target.closest("input,textarea") && !(cfg.blocked && cfg.blocked())) start(true); });
  setInterval(() => { const min = cfg.minutes(); if (!on && min > 0 && Date.now() - input > min * 60000 && !document.hidden && !(cfg.busy && cfg.busy())) start(false); }, 1000);

  return { start, stop, on: () => on };
}

/* ---- screen saver scenes ----------------------------------------------
   One minute each, all drawn from what this app knows about the archive:
   /api/shape (the whole archive, renewed every ten minutes), the snapshot
   on the page, and the live scan. A scene without data is left out. */
let shAt=0;
async function loadShape(){
  if(Date.now()-shAt<600000&&shCache) return;
  shAt=Date.now(); try{ const r=await fetch('/api/shape'); if(r.ok) shCache=await r.json(); }catch(e){}
}
setTimeout(loadShape,4000);
/* Real photos, as small canvases: PH of this year for the archive scene, SF
   since 2023 with their facts for the others. Loaded one after the other once
   the saver runs, renewed every hour, and only the preview inside each file
   is read. What can't be shown is passed over. */
let PH=[], SF=[], phAt=0, phBusy=false;
async function loadPhotos(){
  if(phBusy||Date.now()-phAt<3600000) return;
  phBusy=true; phAt=Date.now(); let whole=false;
  const get=async(l,n,side,each)=>{
    const got=[];
    for(const q of l){
      if(got.length>=n) break;
      if(!SAVER.on()) throw 0;
      const im=new Image(); im.src='/api/photo/'+q.id;
      try{ await im.decode(); }catch(e){ continue; }
      const k=Math.min(1,side/Math.max(im.naturalWidth,im.naturalHeight)), cv=document.createElement('canvas');
      cv.width=Math.max(1,im.naturalWidth*k); cv.height=Math.max(1,im.naturalHeight*k);
      const g=cv.getContext('2d'); g.imageSmoothingQuality='high'; g.drawImage(im,0,0,cv.width,cv.height);
      got.push({...q,cv}); if(each) each(got);
    }
    return got;
  };
  try{
    const l=await api('/api/photos'), first=!PH.length;
    const a=await get(l.year,36,480,g=>{ if(first) PH=g; }); if(a.length) PH=a;
    const b=await get(l.recent,24,1000); if(b.length) SF=b;
    whole=true;
  }catch(e){}
  if(!whole) phAt=Date.now()-3590000;            // cut short: again in ten seconds, if the saver runs
  phBusy=false;
}
setInterval(()=>{ if(SAVER.on()) loadPhotos(); },1000);
const SAVER=Saver({
  ready:()=>DS&&JS, motion:()=>SET.motion, minutes:()=>SET.saver,
  after:()=>{ if(view.kind==='home') home().catch(()=>{}); },
  hud:()=>({right:JS.running?`SCAN ${JS.total?Math.floor(JS.pct)+'%':''}`:(DS.batches||[]).some(b=>b.state==='review')?'BATCH WAITING':DS.waiting?`${num(DS.waiting)} IN DROP`:'READY',
    level:!JS.running&&((DS.batches||[]).some(b=>b.state==='review')||DS.waiting)?'warn':'ok',lost:lastOk&&Date.now()-lastOk>15000,gone:"nz-ingest doesn't answer"}),
  plan(){
    const s=shCache||{}, v=k=>(s[k]||[]).length, a=asCache||{};
    return [[JS.running,'scan','02','LIVE SCAN'],[DS.manifest,'archive','01','ARCHIVE'],[v('months')>1,'years','08','EVERY YEAR'],[SF.length||(a.samples||[]).length,'frames','06','SAMPLE FRAMES'],
      [v('models'),'cameras','09','CAMERAS'],[v('hours')>1,'clock','10','AROUND THE CLOCK'],[v('verdicts'),'check','05','INTEGRITY'],[v('folders')>1,'folders','11','WHERE IT LIVES'],[v('actions'),'sort','04','SORTED SO FAR']]
      .filter(q=>q[0]).map(([,id,n,title])=>({id,n,title}));
  },
  scenes({SECS,CY,MA,YE,VI,WH,TX,DI,FA,T,x,rnd,clamp,ease,noise,many,text,typed,glow,arcs,ring,dot,graph,stars,floor,swarm,facts}){
    const size=fmtBytes, code=hashOf, HUES=[CY,VI,YE,MA,'#ff9f1c','#5cff9d'];
    /** A frame as a picture: the photo itself, or until it is loaded a sky and sun of its hour and hills from its name. */
    const scape=(X,Y,W,H,f,o=1,rich=true)=>{
      if(f.cv){ const a=f.cv, k=Math.max(W/a.width,H/a.height), sw=W/k, sh=H/k; x.globalAlpha=o; x.drawImage(a,(a.width-sw)/2,(a.height-sh)/2,sw,sh,X,Y,W,H); x.globalAlpha=1; return; }
      const s=skyOf(f.dt), n=code(f.path);
      x.save(); x.globalAlpha=o; x.beginPath(); x.rect(X,Y,W,H); x.clip();
      const g=x.createLinearGradient(0,Y,0,Y+H); g.addColorStop(0,s.top); g.addColorStop(.75,s.low); x.fillStyle=g; x.fillRect(X,Y,W,H);
      if(rich&&!s.day) for(let k=0;k<24;k++){ x.fillStyle=WH; x.globalAlpha=o*.7*noise(k+n); x.fillRect(X+W*noise(n+k*3),Y+H*.55*noise(n+k*7),Math.max(1,W*.004),Math.max(1,W*.004)); }
      x.globalAlpha=o; x.fillStyle=s.day?'#fff3c4':'#dfe6ff'; x.beginPath(); x.arc(X+s.sx*W,Y+s.sy*H,H*(s.day?.1:.06),0,T); x.fill();
      for(let k=0;k<3;k++){ x.fillStyle=['#1d2f55','#142040','#0a1026'][k]; x.beginPath(); x.moveTo(X,Y+H); const m=rich?28:8; for(let i=0;i<=m;i++) x.lineTo(X+W*i/m,Y+H*hill(n,k,i/m)); x.lineTo(X+W,Y+H); x.fill(); }
      x.restore(); x.globalAlpha=1;
    };
    const pool=()=>SF.length?SF:asCache&&asCache.samples||[];
    const none={path:'x',dt:''};
    /** A real photo in its white frame, all of them about the same area. */
    const print=(X,Y,z,q,o)=>{ const r=Math.sqrt(q.width/q.height/1.5), W=z*2*r, H=W*q.height/q.width, b=z*.08; x.globalAlpha=o; x.fillStyle='#e9ebff'; x.fillRect(X-W/2-b,Y-H/2-b,W+2*b,H+2*b); x.drawImage(q,X-W/2,Y-H/2,W,H); x.globalAlpha=1; };
    return {
      scan(m,{w,h,u,c}){                                     // flying along the read head
        const j=JS, v=j.rate||0; stars(m,.06+Math.min(.5,v/900));
        text(j.total?`${j.pct}%`:many(j.done),w/2,h*.36,11,WH,{a:'center',d:true,b:700}); text((j.phase||'scanning').toUpperCase(),w/2,h*.36+3.4*u,1.7,YE,{a:'center',d:true,sp:.4});
        const bw=w*.7, bx=w*.15, by=h*.5; x.fillStyle=FA; x.fillRect(bx,by,bw,u*1.2); x.fillStyle=CY; x.fillRect(bx,by,bw*clamp((j.pct||0)/100),u*1.2);
        text(j.file||'',w/2,by+4*u,1.4,TX,{a:'center',max:w*.86});
        const b=TR.buf.slice(-180); if(b.length>2){ graph(b.map(q=>q.io),bx,h*.64,bw,h*.2,VI); graph(b.map(q=>q.rate),bx,h*.64,bw,h*.2,CY); }
        [['Done',`${many(j.done)}${j.total?' of '+many(j.total):''}`],['Speed',`${Math.round(v)} files/s`],['Reading',`${(j.io_mb||0).toFixed(0)} MB/s`],['Left',j.eta?hms(j.eta):'\u2014'],['Damage found',many(TR.found)]].forEach(([k,q],i)=>{ const X=w*(.1+.2*i); text(k.toUpperCase(),X,h*.845,1.05,DI,{a:'center',sp:.14}); text(q,X,h*.845+2.1*u,1.6,i===4&&TR.found?MA:WH,{a:'center',b:800,max:w*.18}); });
      },

      archive(m,{w,h,u,c}){                                  // frames fall into the archive, which is a ring of file types
        const a=asCache||{formats:{},file_count:DS.manifest}, p=pool(), px=w/2, py=h*.5, R=15*u, f=Object.entries(a.formats||{}).sort((q,r)=>r[1]-q[1]), all=f.reduce((s,q)=>s+q[1],0)||1;
        swarm(m,'p',44,first=>({a:rnd(T),d:first?rnd(5,1.2):rnd(5,3.8),v:rnd(.42,.18),s:rnd(3.4,1.8),r:rnd(.5,-.5),f:p[Math.floor(rnd(p.length))]||none}),q=>{
          q.d-=q.v*c.dt*(.5+2/q.d); q.a+=c.dt*.5/q.d; const X=px+Math.cos(q.a)*R*q.d, Y=py+Math.sin(q.a)*R*q.d*.8, z=q.s*u*clamp(q.d/3,.15,1.25), o=clamp((q.d-1)*1.6,0,1);
          x.save(); x.translate(X,Y); x.rotate(q.r+c.t*.12*Math.sign(q.r));
          if(!q.im&&PH.length) q.im=PH[(m.k=(m.k||0)+1)%PH.length].cv;
          if(q.im) print(0,0,z*1.3,q.im,o); else { x.globalAlpha=o; x.fillStyle='#e9ebff'; x.fillRect(-z*1.08,-z*.75,z*2.16,z*1.5); scape(-z,-z*.67,z*2,z*1.34,q.f,o,false); }
          x.restore(); return q.d>1;
        });
        const hole=x.createRadialGradient(px,py,R*.5,px,py,R*1.25); hole.addColorStop(0,'#05040a'); hole.addColorStop(.75,'rgba(5,4,10,.95)'); hole.addColorStop(1,'rgba(5,4,10,0)'); x.fillStyle=hole; x.beginPath(); x.arc(px,py,R*1.25,0,T); x.fill();
        let g=c.t*.1; f.forEach(([k,q])=>{ const z=q/all*T*ease(c.t/2); arcs(px,py,R,g+.02,g+Math.max(.03,z-.02),u*1.1,colOf(k)); g+=z; });
        for(let k=0;k<60;k++) ring(px,py,R*.86,k*T/60-c.t*.2,k*T/60-c.t*.2+.03,u*.8,k%5?FA:CY);
        text(many(a.file_count*ease(c.t/4)),px,py+1.2*u,5,WH,{a:'center',d:true,b:700,max:R*1.5}); text('FILES IN THE ARCHIVE',px,py+4.4*u,1.2,DI,{a:'center',sp:.25}); if(a.total_size) text(size(a.total_size),px,py-5*u,2,CY,{a:'center'});
        [[0,11*u],[h,h-9*u]].forEach(([p0,p1])=>{ const e=x.createLinearGradient(0,p0,0,p1); e.addColorStop(0,'rgba(5,4,10,.9)'); e.addColorStop(.6,'rgba(5,4,10,.72)'); e.addColorStop(1,'rgba(5,4,10,0)'); x.fillStyle=e; x.fillRect(0,Math.min(p0,p1),w,Math.abs(p1-p0)); });   // the title stays readable over the photos
        x.globalAlpha=.72; x.fillStyle='#05040a'; x.fillRect(3*u,h*.2,21*u,Math.min(h*.46,24*u)); x.fillRect(w-29*u,h*.2,27*u,(f.length*3+3)*u); x.globalAlpha=1;
        facts([['With hashes',many(DS.hashed)],['Need a look',many(DS.damaged),DS.damaged?MA:WH],['Drop folder',DS.waiting?`${many(DS.waiting)} waiting`:'empty',DS.waiting?YE:WH],['Mode',DS.readonly?'read-only':'filing']],5*u,h*.26,{gap:5});
        f.forEach(([k,q],i)=>text(typed(`${nameOf(k)}  ${many(q)}`,c.t-.5-i*.3),w-5*u,h*.26+i*3*u,1.7,colOf(k),{a:'right',b:800}));
      },

      years(m,{w,h,u,c}){                                    // every year is a ridge, its months the peaks; the newest is in front
        const s=shCache; if(m.of!==s){ m.of=s; const y={}; s.months.forEach(([k,n])=>{ const [a,b]=k.split(':').map(Number); if(b<1||b>12) return; (y[a]=y[a]||Array(12).fill(0))[b-1]+=n; });
          const now=new Date().getFullYear(); m.y=Object.entries(y).map(([a,v])=>[+a,v,v.reduce((p,q)=>p+q,0)]).filter(q=>q[0]<=now+1).sort((p,q)=>p[0]-q[0]).slice(-26); m.top=Math.max(1,...m.y.flatMap(q=>q[1])); }
        const n=m.y.length, pick=Math.floor(c.t/3)%n, at=n-1-pick, N=72, Y1=h*.86, Y0=h*.36, X0=w*.17, W=w*.7;
        m.lift=(m.lift||m.y.map(()=>0)).map((q,i)=>q+((i===at?1:0)-q)*Math.min(1,c.dt*5));
        m.y.forEach(([yr,v,sum],i)=>{
          const f=n>1?i/(n-1):1, base=Y0+(Y1-Y0)*f, sc=.72+.28*f, L=m.lift[i], H=h*(.24+.06*L)*ease(c.t/2-i*.05), xs=X0+W*(1-sc)/2, ww=W*sc, col=L>.5?YE:i%2?VI:CY;
          const Y=k=>{ const p=k/N*12-.5; let q=0; for(let j=0;j<12;j++) q+=Math.sqrt(v[j]/m.top)*Math.exp(-((p-j)**2)/.34); return base-q*H-noise(k+yr*9)*u*.22-Math.sin(c.t*1.6+k*.4+i)*u*.07; };
          x.beginPath(); x.moveTo(xs,base+u*.4); for(let k=0;k<=N;k++) x.lineTo(xs+ww*k/N,Y(k)); x.lineTo(xs+ww,base+u*.4); x.closePath();
          const g=x.createLinearGradient(0,base-H,0,base); g.addColorStop(0,L>.5?'#4a4300':'#1a1440'); g.addColorStop(1,'#05040a'); x.fillStyle=g; x.globalAlpha=.94; x.fill(); x.globalAlpha=1;
          x.strokeStyle=col; x.lineJoin='round'; for(const [wd,o] of L>.3?[[.55,.2],[.17,1]]:[[.13,.45+.5*f]]){ x.globalAlpha=o; x.lineWidth=u*wd; x.beginPath(); for(let k=0;k<=N;k++) k?x.lineTo(xs+ww*k/N,Y(k)):x.moveTo(xs,Y(0)); x.stroke(); } x.globalAlpha=1;
          if(L>.5||n<14||i%2===n%2) text(String(yr),xs-u,base+.3*u,1.1+.7*L,L>.5?YE:DI,{a:'right',b:L>.5?800:600});
          if(L>.5) text(many(sum),xs+ww+u,base+.3*u,1.7,YE,{b:800});
        });
        'JFMAMJJASOND'.split('').forEach((q,i)=>text(q,X0+W*(i+.5)/12,Y1+2.6*u,1.2,DI,{a:'center'}));
        const [yr,v,sum]=m.y[at], b=v.indexOf(Math.max(...v)); text(String(yr),5*u,h*.24,7,WH,{d:true,b:700}); text(`${many(sum)} photos, most of them in ${new Date(2000,b,1).toLocaleDateString('en-US',{month:'long'})}`,24*u,h*.24,1.7,TX,{max:w-30*u});
      },

      frames(m,{w,h,u,c}){                                   // film strips run past, one frame is up on the screen
        const p=pool(), each=6, i=Math.floor(c.t/each), f=p[i%p.length], t=c.t%each;
        [[.2,-1,.8],[.8,1,.8]].forEach(([cy,dir,o],r)=>{ const H=9.5*u, W=H*1.5, gap=1.2*u, Y=h*(r?.82:.235)-H/2, off=c.t*3.2*u*dir, n=Math.ceil(w/(W+gap))+2, first=Math.floor(-off/(W+gap))-1; x.globalAlpha=.9; x.fillStyle='#0e0b1f'; x.fillRect(0,Y-1.7*u,w,H+3.4*u); x.globalAlpha=1;
          for(let k=first;k<first+n;k++){ const X=k*(W+gap)+off, q=p[((k*(r?3:1)+r*5)%p.length+p.length)%p.length]; scape(X,Y,W,H,q,o*.75,false); for(let s=0;s<6;s++){ x.fillStyle='#3a3563'; x.fillRect(X+W*(s+.3)/6,Y-1.25*u,W/14,.8*u); x.fillRect(X+W*(s+.3)/6,Y+H+.45*u,W/14,.8*u); } } });
        const H=Math.min(h*.36,24*u), F=H*1.5, W=f.cv?Math.min(F,H*f.cv.width/f.cv.height):F, X=w/2-F*.98+F-W, Y=h*.525-H/2, k=ease(t/.8); x.fillStyle='#05040a'; x.fillRect(X-u,Y-u,F*2+16*u>w?w:F*.96+W+2*u,H+2*u);
        x.save(); x.beginPath(); x.rect(X,Y+H*(1-k)/2,W,H*k); x.clip(); scape(X,Y,W,H,f); x.restore(); glow(WH,u*.15,()=>x.rect(X,Y,W,H),.8);
        const sweep=clamp(t/1.6); if(sweep<1){ x.fillStyle=CY; x.globalAlpha=.7; x.fillRect(X,Y+H*sweep,W,u*.25); x.globalAlpha=1; }
        const tx=X+W+3*u, d=fmtDT(f.dt).split(' '), mw=w-tx-3*u; text(typed(d[0],t-.3),tx,Y+4*u,3.4,WH,{d:true,b:700,max:mw}); text(typed(d[1]||'',t-.6),tx,Y+6.8*u,1.9,YE,{b:800});
        text(typed((f.model||'').toUpperCase(),t-.8),tx,Y+10.6*u,1.9,CY,{b:800,max:mw}); text(typed(`${size(f.size)} \u00b7 ${nameOf(f.fmt)}`,t-1),tx,Y+13.2*u,1.4,TX,{max:mw});
        const seg=String(f.path).split('/'), file=seg.pop(); text(typed(file,t-1.2,40),tx,Y+16.6*u,1.4,WH,{max:mw}); text(typed(seg.join('/'),t-1.3,60),tx,Y+18.8*u,1.15,DI,{max:mw});
      },

      cameras(m,{w,h,u,c}){                                  // the blades of a lens close, and open on the next camera
        const l=shCache.models, all=l.reduce((s,q)=>s+q[1],0), each=6, i=Math.floor(c.t/each)%l.length, q=l[i], t=c.t%each, px=w*.35, py=h*.52, R=Math.min(w*.27,20*u), col=HUES[i%HUES.length];
        const open=.12+.62*Math.min(ease(t/1.1),ease((each-t)/.7)), n=8, r=R*open, tw=c.t*.05+(1-open)*1.1;
        for(let k=0;k<3;k++) ring(px,py,R*(1.08+k*.09),0,T,u*(k===1?1.5:.2),k===1?'#17132f':FA);
        for(let k=0;k<72;k++) ring(px,py,R*1.17,k*T/72+c.t*.05,k*T/72+c.t*.05+.02,u*1.1,k%6?'#453d78':col);
        const g=x.createRadialGradient(px,py,0,px,py,r*1.2); g.addColorStop(0,'#ffffff'); g.addColorStop(.12,col); g.addColorStop(.6,'#1a1046'); g.addColorStop(1,'#05040a'); x.fillStyle=g; x.beginPath(); x.arc(px,py,R*.98,0,T); x.fill();
        for(let k=0;k<5;k++){ const e=k/5; x.globalAlpha=.16; x.fillStyle=k%2?col:WH; x.beginPath(); x.arc(px-r*(.55-e*1.1),py-r*(.45-e*.9),r*(.1+.12*noise(k+3)),0,T); x.fill(); } x.globalAlpha=1;
        for(let k=0;k<n;k++){ const a=k/n*T+tw, b=a+T/n, P=(an,d)=>[px+Math.cos(an)*d,py+Math.sin(an)*d], [ax,ay]=P(a,r), [bx,by]=P(b,r); const ex=bx-ax, ey=by-ay, L=Math.hypot(ex,ey)||1, S=R*1.5;
          x.save(); x.beginPath(); x.arc(px,py,R,0,T); x.clip(); x.beginPath(); x.moveTo(ax,ay); x.lineTo(ax+ex/L*S,ay+ey/L*S); x.lineTo(px+Math.cos(b+.9)*S*1.4,py+Math.sin(b+.9)*S*1.4); x.lineTo(px+Math.cos(b)*S*1.4,py+Math.sin(b)*S*1.4); x.lineTo(px+Math.cos(a)*S*1.4,py+Math.sin(a)*S*1.4); x.closePath();
          const e=x.createLinearGradient(ax,ay,px+Math.cos(a+.4)*R,py+Math.sin(a+.4)*R); e.addColorStop(0,'#3a3368'); e.addColorStop(1,'#0c0a1c'); x.fillStyle=e; x.fill(); x.strokeStyle=col; x.globalAlpha=.55; x.lineWidth=u*.1; x.beginPath(); x.moveTo(ax,ay); x.lineTo(ax+ex/L*S,ay+ey/L*S); x.stroke(); x.restore(); }
        const X=w*.66, mw=w-X-4*u; text(typed(q[0],t),X,h*.28,3.4,WH,{d:true,b:700,max:mw}); text(many(q[1]*ease(t/1.5)),X,h*.28+6*u,4.6,col,{d:true,b:700}); text(`PHOTOS, ${Math.max(1,Math.round(100*q[1]/all))}% OF THE TOP ${l.length}`,X,h*.28+8.4*u,1.1,DI,{sp:.12,max:mw}); text(q[2]===q[3]?`taken in ${q[2]}`:`${q[2]} to ${q[3]}`,X,h*.28+11.4*u,1.7,YE,{b:800});
        const y0=h*.28+15*u; l.forEach((b,k)=>{ const Y=y0+k*1.9*u; if(Y>h-6*u) return; x.fillStyle=k===i?HUES[k%6]:FA; x.fillRect(X,Y,Math.max(u*.3,mw*b[1]/l[0][1]),u*.7); });
      },

      clock(m,{w,h,u,c}){                                    // 24 hours round the dial, long where most photos were taken
        const v=Array(24).fill(0); shCache.hours.forEach(([k,n])=>{ if(k>=0&&k<24) v[k]=n; }); const top=Math.max(1,...v), px=w/2, py=h*.52, r=9*u, R=12*u, hh=c.t*24/SECS%24, now=Math.floor(hh), best=v.indexOf(top), sky=skyOf(`2000:01:01 ${String(now).padStart(2,'0')}:${String(Math.floor(hh%1*60)).padStart(2,'0')}`);
        const g=x.createRadialGradient(px,py,r,px,py,Math.max(w,h)*.7); g.addColorStop(0,sky.low); g.addColorStop(.6,sky.top); g.addColorStop(1,'#05040a'); x.globalAlpha=.42; x.fillStyle=g; x.fillRect(0,0,w,h); x.globalAlpha=1;
        for(let k=0;k<24;k++){ const a=(k+.5)/24*T, len=R*Math.sqrt(v[k]/top)*ease(c.t/1.5-k*.03), on=k===now, col=on?YE:k>=6&&k<20?CY:VI; ring(px,py,r+len/2+u*.6,a-T/24*.4,a+T/24*.4,Math.max(u*.3,len),col,on?1:.6); const d=r+R+2.6*u; if(k%3===0||on) text(String(k).padStart(2,'0'),px+Math.sin(k/24*T)*d,py-Math.cos(k/24*T)*d+.5*u,1.3,on?YE:DI,{a:'center',b:800}); }
        ring(px,py,r,0,T,u*.12,WH,.6); const a=hh/24*T, X=px+Math.sin(a)*(r-1.7*u), Y=py-Math.cos(a)*(r-1.7*u); dot(X,Y,u*.75,sky.day?'#ffe28a':'#dfe6ff'); glow(WH,u*.08,()=>{ x.moveTo(px+Math.sin(a)*r,py-Math.cos(a)*r); x.lineTo(px+Math.sin(a)*(r+R+u),py-Math.cos(a)*(r+R+u)); },.6);
        const late=v.slice(0,5).reduce((s,q)=>s+q,0), all=v.reduce((s,q)=>s+q,0)||1; text(`${String(now).padStart(2,'0')}:${String(Math.floor(hh%1*60)).padStart(2,'0')}`,px,py+.4*u,3.6,WH,{a:'center',d:true,b:700}); text(many(v[now]),px,py+3*u,1.6,YE,{a:'center',b:800}); text('PHOTOS THIS HOUR',px,py+4.6*u,.8,DI,{a:'center',sp:.1});
        facts([['Busiest hour',`${String(best).padStart(2,'0')}:00 to ${String((best+1)%24).padStart(2,'0')}:00`,CY],['Taken in it',many(top)],['Midnight to five',`${many(late)} (${(100*late/all).toFixed(late/all<.1?1:0)}%)`,VI],['With a time',many(all)]],5*u,h*.24,{gap:5});
      },

      check(m,{w,h,u,c}){                                    // the archive as cells; a beam reads them, the damaged ones stay lit
        const l=shCache.verdicts.map(([k,n])=>[k||'OTHER',n]), all=l.reduce((s,q)=>s+q[1],0)||1, bad=l.filter(q=>['ZERO','TRUNCATED','HEADER_BAD','NO_MOOV','ERROR'].includes(q[0])), nb=bad.reduce((s,q)=>s+q[1],0), C={ZERO:MA,TRUNCATED:YE,HEADER_BAD:'#ff9f1c',NO_MOOV:VI,ERROR:WH}, z=1.75*u, X0=4*u, W=w>h?w*.7:w-8*u, Y0=h*.17, H=h*.7, cols=Math.floor(W/z), rows=Math.floor(H/z), N=cols*rows, each=all/N, cyc=9, k=c.t%cyc/cyc*1.25;
        if(m.n!==N||m.of!==shCache){ m.n=N; m.of=shCache; m.c=Array(N).fill(null); let s=0; bad.forEach(([v,n])=>{ for(let i=0;i<Math.max(1,Math.round(n/each));i++) m.c[Math.floor(noise(++s*3.3)*N)]=v; }); }
        for(let i=0;i<N;i++){ const a=i%cols, b=Math.floor(i/cols), d=k-(a/cols+.12*Math.sin(b*.35)*.2), lit=d>0?Math.exp(-d*7):0, v=m.c[i], X=X0+a*z, Y=Y0+b*z;
          if(v){ x.globalAlpha=.55+.45*Math.sin(c.t*4+i); x.fillStyle=C[v]; x.fillRect(X,Y,z*.78,z*.78); } else { x.globalAlpha=.13+.1*noise(i)+lit*.8; x.fillStyle=lit>.5?WH:CY; x.fillRect(X,Y,z*.78,z*.78); } }
        x.globalAlpha=1; if(k<1) glow(CY,u*.2,()=>{ x.moveTo(X0+k*cols*z,Y0-u); x.lineTo(X0+k*cols*z,Y0+rows*z+u); });
        const X=w>h?w*.75:5*u, y=w>h?h*.24:h*.9; text(`${(100*(1-nb/all)).toFixed(nb/all<.01?2:1)}%`,X,y,5,WH,{d:true,b:700}); text('PASSED THE CHECK',X,y+2.4*u,1.2,CY,{sp:.2});
        if(w>h){ facts(bad.map(([v,n])=>[({ZERO:'Empty',TRUNCATED:'Cut short',HEADER_BAD:'Structure unknown',NO_MOOV:'Video without index',ERROR:'Could not be read'})[v],many(n),C[v]]),X,y+7*u,{em:2,gap:5.2}); text(`ONE CELL IS ${many(each)} FILES`,X0,h-6.6*u,1.05,DI,{sp:.15}); }
      },

      folders(m,{w,h,u,c}){                                  // the top folders as planets, bigger with more files
        const l=shCache.folders, px=w*.5, py=h*.5, max=l[0][1]; stars(m,.006); const sun=x.createRadialGradient(px,py,0,px,py,9*u); sun.addColorStop(0,'#fff'); sun.addColorStop(.2,YE); sun.addColorStop(.45,'rgba(255,42,109,.45)'); sun.addColorStop(1,'rgba(0,0,0,0)'); x.fillStyle=sun; x.beginPath(); x.arc(px,py,9*u,0,T); x.fill();
        const spot=l.map((q,i)=>{ const e=(i+1)/l.length, rx=9*u+e*(Math.min(w*.46,64*u)-12*u), ry=rx*.36+e*2*u, a=c.t*.32/Math.sqrt(i+1)+i*2.4; return {q,i,rx,ry,a,X:px+Math.cos(a)*rx,Y:py+Math.sin(a)*ry,z:(Math.sin(a)+1)/2,r:u*(.7+3.4*Math.sqrt(q[1]/max))}; });
        spot.forEach(s=>{ x.strokeStyle=HUES[s.i%6]; x.globalAlpha=.2; x.lineWidth=u*.08; x.beginPath(); x.ellipse(px,py,s.rx,s.ry,0,0,T); x.stroke(); }); x.globalAlpha=1;
        spot.sort((p,q)=>p.z-q.z).forEach(({q,i,X,Y,z,r})=>{ const e=.65+.5*z, R=r*e, col=HUES[i%6], g=x.createRadialGradient(X-R*.4,Y-R*.4,0,X,Y,R); g.addColorStop(0,WH); g.addColorStop(.3,col); g.addColorStop(1,'#0a0718'); x.fillStyle=g; x.beginPath(); x.arc(X,Y,R,0,T); x.fill(); if(i<2){ x.strokeStyle=col; x.globalAlpha=.7; x.lineWidth=u*.16; x.beginPath(); x.ellipse(X,Y,R*1.7,R*.4,-.3,0,T); x.stroke(); x.globalAlpha=1; }
          const side=X<w*.82; text(q[0],X+(side?1:-1)*(R*1.2+.8*u),Y,1.45*e,WH,{a:side?'left':'right',b:800,o:.55+.45*z,max:24*u}); text(`${many(q[1])} \u00b7 ${size(q[2])}`,X+(side?1:-1)*(R*1.2+.8*u),Y+1.9*u*e,1.1*e,col,{a:side?'left':'right',o:.55+.45*z}); });
        text(`${many(shCache.files)} files, by top folder`,5*u,h*.2,1.7,TX);
      },

      sort(m,{w,h,u,c}){                                     // frames come down the chute and drop into the bin they were sorted to
        const N={FILE:'filed',DUPLICATE:'duplicates',QUARANTINE:'damaged',CONFLICT:'conflicts',UNDATED:'no date',OTHER:'other files',SKIP:'unreadable'}, C={FILE:CY,DUPLICATE:VI,QUARANTINE:MA,CONFLICT:YE,UNDATED:YE,OTHER:DI,SKIP:MA}, l=shCache.actions.filter(q=>N[q[0]]), p=pool(), all=l.reduce((s,q)=>s+q[1],0)||1, bw=(w-10*u)/l.length, Y1=h*.68, H=h*.12; floor(h*.72,.2);
        const bin=()=>{ let r=rnd(all); for(let i=0;i<l.length;i++){ r-=l[i][1]; if(r<=0) return i; } return 0; };
        swarm(m,'f',26,first=>({t:first?rnd():-rnd(.15),b:bin(),v:rnd(.3,.2),f:p[Math.floor(rnd(p.length))]||none,r:rnd(1,-1)}),q=>{ q.t+=q.v*c.dt; if(!q.f.cv&&SF.length) q.f=SF[Math.floor(rnd(SF.length))]; if(q.t<0) return true; const X1=5*u+bw*(q.b+.5), k=clamp((q.t-.35)/.65), X=w/2+(X1-w/2)*ease(k), Y=h*.12+(Y1+H*.4-h*.12)*q.t**1.5, z=2.1*u; x.save(); x.translate(X,Y); x.rotate(q.r*q.t*2); x.fillStyle='#e9ebff'; x.fillRect(-z*1.08,-z*.75,z*2.16,z*1.5); scape(-z,-z*.67,z*2,z*1.34,q.f,1,false); x.restore(); return q.t<1; });
        l.forEach(([k,n],i)=>{ const X=5*u+bw*i+bw*.1, W=bw*.8, col=C[k]; x.fillStyle='#0b0920'; x.fillRect(X,Y1,W,H); x.globalAlpha=.35; x.fillStyle=col; const f=H*(.08+.9*Math.sqrt(n/all)); x.fillRect(X,Y1+H-f,W,f); x.globalAlpha=1; glow(col,u*.16,()=>{ x.moveTo(X,Y1-1.5*u); x.lineTo(X,Y1+H); x.lineTo(X+W,Y1+H); x.lineTo(X+W,Y1-1.5*u); }); text(many(n*ease(c.t/3)),X+W/2,Y1+H*.62,Math.min(3.4,bw/u/6),WH,{a:'center',d:true,b:700,max:W*.9}); text(N[k].toUpperCase(),X+W/2,Y1+H+2.6*u,1.25,col,{a:'center',d:true,sp:.12,max:bw}); });
        text(`${many(all)} files from ${DS.batches.length===25?'the drop folder':DS.batches.length+(DS.batches.length===1?' batch':' batches')}`,5*u,h*.2,1.7,TX);
      },
    };
  },
});

/* ---- full screen, buttons, start -------------------------------------- */
const canFull=!!(document.fullscreenEnabled&&document.documentElement.requestFullscreen);
function fullScreen(){ (document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen()).catch(()=>{}); }
$('fsb').hidden=$('fskey').hidden=!canFull;
$('fsb').onclick=()=>{ fullScreen(); $('fsb').blur(); };
$('savb').onclick=()=>{ $('savb').blur(); SAVER.start(true); };
$('savt').onclick=()=>{ const v=[0,5,10,30]; setView('saver',v[(v.indexOf(SET.saver)+1)%v.length]); };
$('mot').onclick=()=>setView('motion',!SET.motion);
document.addEventListener('fullscreenchange',()=>{ $('fsb').textContent=document.fullscreenElement?'\u26f6 exit full screen':'\u26f6 full screen'; });
addEventListener('keydown',e=>{
  if(e.repeat||e.metaKey||e.ctrlKey||e.altKey) return;
  if(canFull&&e.key.toLowerCase()==='f') fullScreen();
  if(e.key==='Escape'&&view.kind!=='home') home();
});
paintSet();
/* Chrome on Windows can end up with its window reaching behind the taskbar.
   The page then keeps that much room free at its lower edge. */
if(/^Win/.test(navigator.platform)){
  const clear=()=>{
    const s=screen, over=screenY+outerHeight-((s.availTop||0)+s.availHeight), bar=s.height-s.availHeight;
    const toolbar=outerHeight-innerHeight*(outerWidth/innerWidth)>30;
    const px=toolbar&&!document.fullscreenElement&&bar>=20&&over>=20&&over<=bar+20?Math.min(over,bar)*innerWidth/outerWidth:0;
    document.documentElement.style.setProperty('--under',px.toFixed(1)+'px');
  };
  addEventListener('resize',clear); setInterval(clear,1500); clear();
}
/* netrunner on the same NAS: link back to it when it answers. */
{ const u=`http://${location.hostname}:8078/`;
  fetch(u+'manifest.json',{mode:'no-cors'}).then(()=>{ $('back').href=u; $('back').hidden=false; }).catch(()=>{}); }

home().catch(setLost);
setInterval(jobTick,1000);
setInterval(()=>{ if(view.kind==='home'&&!SAVER.on()) home().catch(()=>{}); },7000);
</script>
"""

class Handler(BaseHTTPRequestHandler):
    server_version = 'nz-ingest'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='application/json', keep=0):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        if keep:
            self.send_header('Cache-Control', 'private, max-age=%d' % keep)
        self.end_headers()
        self.wfile.write(raw)

    def _cookie(self):
        for part in self.headers.get('Cookie', '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == 'nzingest':           # cookies don't tell ports apart
                return v
        return ''

    # Numbers for the netrunner panel, which has no login here.
    OPEN = ('/api/login', '/api/state', '/api/job', '/api/archive-stats')

    def do_GET(self):
        path = urlparse(self.path).path
        self.known = LOGIN.known(self._cookie())
        if not self.known and path not in self.OPEN:
            if path == '/':
                return self._send(200, LOGIN_PAGE, 'text/html; charset=utf-8')
            return self._send(401, '{"error":"sign in first","locked":true}')
        own = store.reader()
        try:
            self._get(own)
        finally:
            own.db.close()

    def _get(self, store):
        u = urlparse(self.path)
        if u.path == '/':
            return self._send(200, PAGE, 'text/html; charset=utf-8')
        if u.path == '/api/login':
            return self._send(200, json.dumps(
                {'set': LOGIN.d is not None, 'in': self.known}))
        if u.path == '/api/state':
            left = []
            waiting = len(dropped(left))
            return self._send(200, json.dumps({
                'drop': ' or '.join(n for _, n in drops()),
                'left': left[:20] if self.known else [],
                'password': LOGIN.d is not None,
                'archive': ARCHIVE, 'readonly': READONLY,
                'manifest': store.file_count(),
                'hashed': store.hashed_count(),
                'damaged': store.damaged_count(),
                'unreadable': store.unreadable_count(),
                'waiting': waiting,
                'progress': progress,
                'batches': [dict(b) for b in store.batches(25)],
            }))
        if u.path == '/api/archive-stats':
            stats = store.archive_stats()
            stats['samples'] = sample_photos(
                store, SAMPLE_FROM, time.localtime().tm_year, 12) \
                if self.known else []
            return self._send(200, json.dumps(stats))
        if u.path == '/api/shape':
            return self._send(200, json.dumps(store.shape()))
        if u.path == '/api/photos':
            # For the screen saver. Early in January the new year has next to
            # nothing yet; then the year before stands in for it.
            y = time.localtime().tm_year
            this = sample_photos(store, y, y, 48)
            if len(this) < 12:
                this = sample_photos(store, y - 1, y - 1, 48) or this
            return self._send(200, json.dumps({
                'year': this,
                'recent': sample_photos(store, SAMPLE_FROM, y, 36)}))
        if u.path.startswith('/api/photo/'):
            # By number, never by path: only files in the manifest can be
            # asked for.
            n = u.path.rsplit('/', 1)[1]
            p = archive_file(store.path_of(int(n))) if n.isdecimal() and \
                len(n) < 16 else None
            pic = mediacheck.preview(p) if p else None
            if not pic:
                return self._send(404, '{"error":"no picture"}')
            return self._send(200, pic, 'image/jpeg', 3600)
        if u.path.startswith('/api/item/'):
            # The two sides of a decision: the new file and the archive's.
            n, _, side = u.path[len('/api/item/'):].partition('/')
            it = store.item(int(n)) if n.isdecimal() and len(n) < 16 else None
            p = None
            if it and side == 'new':
                p = next((x for x in (it['src'], it['result_msg']) if x and
                          os.path.isfile(x)), None)
            elif it and side == 'old' and it['dup_of']:
                p = archive_file(it['dup_of'])
            pic = mediacheck.preview(p, 1400) if p else None
            if pic:
                return self._send(200, pic, 'image/jpeg')
            if p and p.lower().endswith(('.heic', '.heif')) and \
                    os.path.getsize(p) < 30 << 20:
                with open(p, 'rb') as f:      # Safari can show these
                    return self._send(200, f.read(), 'image/heic')
            return self._send(404, '{"error":"no picture"}')
        if u.path == '/api/firmware':
            want = parse_qs(u.query).get('check')
            info = {'version': VERSION, 'base': UPDATE_BASE,
                    'token': bool(UPDATE_TOKEN),
                    'writable': os.access(CODE_DIR, os.W_OK),
                    'local': fw_local(), 'remote': None, 'error': None,
                    'commits': {}, 'installed': fw_installed()}
            if want:
                try:
                    info['remote'] = fw_compare(fw_fetch())
                except Exception as exc:                    # noqa: BLE001
                    info['error'] = str(exc)
                info['commits'] = fw_commits()
            return self._send(200, json.dumps(info))
        if u.path == '/api/job':
            el = time.time() - JOB['started'] if JOB['started'] else 0
            left = max(0, JOB['total'] - JOB['done'])
            eta = int(left / JOB['rate']) if JOB['rate'] > 0.01 else 0
            return self._send(200, json.dumps(dict(
                JOB, elapsed=int(el), eta=eta, version=VERSION,
                file=JOB['file'] if self.known else '',
                pct=round(100.0 * JOB['done'] / JOB['total'], 1)
                if JOB['total'] else 0.0)))
        if u.path == '/api/damaged':
            want = (parse_qs(u.query).get('verdict') or [''])[0]
            counts = store.verdict_counts()
            groups = []
            order = list(Store.DAMAGE) + ['ERROR']
            for v in order:
                if not counts.get(v):
                    continue
                if want and v != want:
                    groups.append({'verdict': v, 'count': counts[v],
                                   'items': []})
                    continue
                rows = [dict(r) for r in store.damaged_files(verdict=v,
                                                             limit=2000)]
                groups.append({'verdict': v, 'count': counts[v],
                               'items': rows})
            return self._send(200, json.dumps({
                'groups': groups,
                'damaged': store.damaged_count(),
                'unreadable': store.unreadable_count(),
                'folders': store.damage_by_folder(),
                'help': VERDICT_HELP,
            }))
        if u.path == '/api/damaged.tsv':
            lines = ['verdict\tfmt\tsize\tdt\tmodel\tpath']
            for v in list(Store.DAMAGE) + ['ERROR']:
                for r in store.damaged_files(verdict=v, limit=100000):
                    lines.append('\t'.join(str(r[c] if r[c] is not None else '')
                                           for c in ('verdict', 'fmt', 'size',
                                                     'dt', 'model', 'path')))
            body = '\n'.join(lines) + '\n'
            raw = body.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/tab-separated-values')
            self.send_header('Content-Disposition',
                             'attachment; filename="damaged.tsv"')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            return self.wfile.write(raw)
        if u.path.startswith('/api/batch/'):
            try:
                bid = int(u.path.rsplit('/', 1)[1])
            except ValueError:
                return self._send(400, '{"error":"bad batch id"}')
            b = store.batch(bid)
            if not b:
                return self._send(404, '{"error":"no such batch"}')
            groups = []
            items = [dict(i) for i in store.items(bid)]
            for it in items:
                it['dest_short'] = rel_to_archive(it['dest']) if it['dest'] else '—'
                it['can'] = choices(it)
            for act in ('FILE', 'QUARANTINE', 'CONFLICT', 'DUPLICATE',
                        'UNDATED', 'OTHER', 'SKIP'):
                sel = [i for i in items if i['action'] == act]
                if sel:
                    groups.append({'action': act, 'help': ACTION_HELP[act],
                                   'count': len(sel), 'items': sel[:400]})
            return self._send(200, json.dumps({
                'id': b['id'], 'name': b['name'], 'state': b['state'],
                'blocked': b['blocked'], 'note': b['note'] or '',
                'counts': store.counts(bid), 'groups': groups,
                'journal': len(store.journal(bid)),
            }))
        return self._send(404, '{"error":"not found"}')

    def _login_post(self, path, g):
        who, old, new = self.client_address[0], g('password')[:200], g('new')[:200]
        try:
            if path == '/api/logout':
                LOGIN.leave(self._cookie())
                key, bad = '', ''
            elif path == '/api/password':
                key, bad = LOGIN.change(old, new, who)
            else:
                key, bad = LOGIN.enter(old, who)
        except OSError as exc:
            key, bad = '', 'It could not be saved: %s' % exc.strerror
        if bad:
            return self._send(403, json.dumps({'error': bad}))
        self.send_response(200)
        # Not marked Secure: the page is plain http on the home network.
        self.send_header('Set-Cookie', 'nzingest=%s; Path=/; HttpOnly; '
                         'SameSite=Lax; Max-Age=%d'
                         % (key, LOGIN.KEEP_S if key else 0))
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', '11')
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        if not 0 <= length <= 100000:
            return self._send(413, '{"error":"too long"}')
        form = parse_qs(self.rfile.read(length).decode('utf-8', 'replace'))
        g = lambda k: (form.get(k) or [''])[0]                # noqa: E731
        # A page on another site can't send this header.
        if self.headers.get('X-Ingest') != '1':
            return self._send(403, '{"error":"reload this page first"}')
        path = urlparse(self.path).path
        if path in ('/api/login', '/api/logout', '/api/password'):
            return self._login_post(path, g)
        if not LOGIN.known(self._cookie()):
            return self._send(401, '{"error":"sign in first","locked":true}')
        what, bid = g('what'), g('id')
        try:
            bid = int(bid)
        except ValueError:
            return self._send(400, '{"error":"bad id"}')
        try:
            with lock:
                if what == 'approve_all':
                    store.set_approval(bid, approved=True)
                    store.db.execute(
                        "UPDATE items SET approved=0 WHERE batch_id=? AND"
                        " action='SKIP'", (bid,))
                    store.commit()
                elif what == 'approve':
                    store.set_approval(bid, action=g('action'),
                                       approved=g('approved') == '1')
                elif what == 'choose':
                    choose(bid, int(g('item') or 0), g('choice'))
                elif what == 'execute':
                    threading.Thread(target=execute_batch, args=(bid,),
                                     daemon=True).start()
                elif what == 'undo':
                    undo_batch(bid)
                elif what == 'scan_start':
                    job_start(ARCHIVE, g('hash') == '1', True)
                elif what == 'scan_fresh':
                    job_start(ARCHIVE, g('hash') == '1', False)
                elif what == 'scan_stop':
                    _stop.set()
                elif what == 'fw_install':
                    if not os.access(CODE_DIR, os.W_OK):
                        raise RuntimeError(
                            'the code directory is mounted read-only - drop '
                            'the ":ro" from the /app volume to allow updates')
                    fw_install(fw_fetch(), fw_commits())
                elif what == 'drop_now':
                    if dropped() and not any(
                            b['state'] in ('scanning', 'review', 'executing')
                            for b in store.batches(10)):
                        nb = store.new_batch(
                            time.strftime('%Y-%m-%d %H:%M') + ' (manual)', DROP)
                        threading.Thread(target=plan_batch, args=(nb,),
                                         daemon=True).start()
                else:
                    return self._send(400, '{"error":"unknown action"}')
            return self._send(200, '{"ok":true}')
        except Exception as exc:                            # noqa: BLE001
            return self._send(500, json.dumps({'error': str(exc)}))


# --------------------------------------------------------------------- CLI

def cmd_baseline(roots, want_hash, resume):
    for root in roots or [ARCHIVE]:
        def tick():
            last = -1
            while JOB['running']:
                if JOB['done'] != last and JOB['done'] % 500 == 0:
                    sys.stderr.write('  %s %d/%d (%d unchanged)\n' % (
                        JOB['phase'], JOB['done'], JOB['total'], JOB['skipped']))
                    last = JOB['done']
                time.sleep(1)
        threading.Thread(target=tick, daemon=True).start()
        run_baseline(root, want_hash, resume)
        sys.stderr.write('baseline: %s | manifest %d files, %d hashed, '
                         '%d need review, %d unreadable\n'
                         % (JOB['note'], store.file_count(),
                            store.hashed_count(), store.damaged_count(),
                            store.unreadable_count()))


def cmd_import(tsv):
    n = 0
    with open(tsv) as f:
        cols = f.readline().rstrip('\n').split('\t')
        for line in f:
            v = line.rstrip('\n').split('\t')
            if len(v) != len(cols):
                continue
            r = dict(zip(cols, v))
            r['size'] = int(r.get('size') or 0)
            store.add_file(rel_to_archive(r.get('path', '')), r)
            n += 1
            if n % 2000 == 0:
                store.commit()
    store.commit()
    sys.stderr.write('imported %d rows; manifest now %d files, %d hashed\n'
                     % (n, store.file_count(), store.hashed_count()))


def cmd_plan(root):
    out = []
    plan_batch(0, root, items_out=out)
    print('%-11s %-46s %s' % ('ACTION', 'DEST', 'SRC'))
    for it in out:
        print('%-11s %-46s %s  (%s)' % (
            it['action'], rel_to_archive(it['dest']) if it['dest'] else '-',
            it['rel'], it['reason']))
    tally = {}
    for it in out:
        tally[it['action']] = tally.get(it['action'], 0) + 1
    sys.stderr.write('\n' + '  '.join('%s=%d' % kv for kv in
                                      sorted(tally.items())) + '\n')


def main(argv):
    global store
    args = argv[1:]
    store = Store(DB)

    if '--baseline' in args:
        i = args.index('--baseline')
        roots = [a for a in args[i + 1:] if not a.startswith('--')]
        return cmd_baseline(roots, '--hash' in args, '--fresh' not in args)
    if '--import-manifest' in args:
        return cmd_import(args[args.index('--import-manifest') + 1])
    if '--plan' in args:
        return cmd_plan(args[args.index('--plan') + 1])

    LOGIN.open()
    for d in (DROP, ARCHIVE):
        os.makedirs(d, exist_ok=True)
    threading.Thread(target=watcher, daemon=True).start()
    threading.Thread(target=recheck, daemon=True).start()

    # A scan that was running when this process last died resumes itself.
    prev = job_load()
    if prev.get('running'):
        sys.stderr.write('resuming interrupted scan of %s\n'
                         % prev.get('root', ARCHIVE))
        job_start(prev.get('root') or ARCHIVE, prev.get('hash', False), True)
    sys.stderr.write('nz-ingest on :%d  drop=%s archive=%s manifest=%d files%s\n'
                     % (PORT, DROP, ARCHIVE, store.file_count(),
                        '  [READ-ONLY]' if READONLY else ''))
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()


if __name__ == '__main__':
    sys.exit(main(sys.argv) or 0)
