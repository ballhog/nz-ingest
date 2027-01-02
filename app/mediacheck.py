"""
mediacheck.py - format detection, integrity verdict and EXIF identity for
photo/video files. Pure stdlib.

Extracted from photo-manifest.py after validation against fixtures in all
five supported families (TIFF/ARW, JPEG, PNG, ISO-BMFF, zero-byte).

The one rule this module exists to serve: a file is not damaged until
something opened it. Size and name are metadata; they generate candidates,
never conclusions.
"""

import datetime
import hashlib
import os
import re
import struct
import sys
from array import array

TYPE_SIZE = {1:1, 2:1, 3:2, 4:4, 5:8, 6:1, 7:1, 8:2, 9:4, 10:8, 11:4, 12:8, 13:4}
TYPE_FMT = {1:'B', 3:'H', 4:'I', 6:'b', 8:'h', 9:'i', 13:'I'}

EXTENT_PAIRS = ((273, 279), (324, 325), (513, 514))
SUBIFDS, EXIFIFD = 330, 34665

T_DATETIME_ORIG = 36867
T_DATETIME = 306
T_MODEL = 272
T_SERIAL = 42033
T_IMAGENUM = 37393

MAX_IFDS = 64
MAX_COUNT = 1000000
HASH_CHUNK = 1 << 20

TIFF_EXT = {'.arw', '.dng', '.nef', '.cr2', '.cr3', '.tif', '.tiff', '.orf',
            '.rw2', '.raf', '.pef', '.srw'}


# ---------------------------------------------------------------- TIFF core

class BadHeader(Exception):
    pass


def _tag_value(f, e, entry, size, base):
    """Decode one IFD entry's value. Returns [] / b'' on anything unsafe."""
    typ, cnt, raw = entry
    ts = TYPE_SIZE.get(typ)
    if ts is None or cnt == 0 or cnt > MAX_COUNT:
        return None
    total = ts * cnt
    if total <= 4:
        data = raw[:total]
    else:
        off = struct.unpack(e + 'I', raw)[0]
        if off <= 0 or base + off + total > size:
            return None
        f.seek(base + off)
        data = f.read(total)
        if len(data) < total:
            return None
    if typ in (2, 7):                     # ASCII / UNDEFINED
        return data
    fmt = TYPE_FMT.get(typ)
    if fmt is None:
        return None
    try:
        return list(struct.unpack(e + fmt * cnt, data))
    except struct.error:
        return None


def _read_ifd(f, e, off, size, base):
    if off <= 0 or base + off + 2 > size:
        raise BadHeader('ifd past eof')
    f.seek(base + off)
    r = f.read(2)
    if len(r) < 2:
        raise BadHeader('short ifd')
    n = struct.unpack(e + 'H', r)[0]
    if n > 4096:
        raise BadHeader('implausible ifd')
    need = n * 12 + 4
    buf = f.read(need)
    if len(buf) < need:
        raise BadHeader('ifd body past eof')
    entries = {}
    for i in range(n):
        x = buf[i * 12:i * 12 + 12]
        tag, typ, cnt = struct.unpack(e + 'HHI', x[:8])
        entries[tag] = (typ, cnt, x[8:12])
    nxt = struct.unpack(e + 'I', buf[n * 12:n * 12 + 4])[0]
    return entries, nxt


def _ascii(v):
    if not v:
        return ''
    if isinstance(v, bytes):
        return v.split(b'\x00')[0].decode('ascii', 'replace').strip()
    return str(v[0]) if v else ''


def walk_tiff(f, size, base=0):
    """Return (verdict, expected_end, meta) for a TIFF structure at `base`."""
    meta = {}
    f.seek(base)
    hdr = f.read(8)
    if len(hdr) < 8:
        return ('HEADER_BAD', 0, meta)
    if hdr[:2] == b'II':
        e = '<'
    elif hdr[:2] == b'MM':
        e = '>'
    else:
        return ('HEADER_BAD', 0, meta)
    magic, first = struct.unpack(e + 'HI', hdr[2:8])
    if magic == 43:
        return ('NO_EXTENT', 0, meta)      # BigTIFF, different layout
    # 42 is standard TIFF. Several raw formats are TIFF-structured - same IFD
    # layout, same first-IFD offset at bytes 4-8 - but stamp their own magic:
    #   0x4F52 / 0x5352   Olympus ORF ("IIRO" / "IIRS")
    #   85                Panasonic RW2
    # Rejecting these as HEADER_BAD condemned 241 perfectly good Olympus files
    # on 2026-09-02. A format the checker cannot parse is not a damaged file.
    if magic not in (42, 85, 0x4F52, 0x5352):
        return ('HEADER_BAD', 0, meta)

    max_end = 0
    taken = {}
    seen = set()
    queue = [first]
    walked = 0
    try:
        while queue and walked < MAX_IFDS:
            off = queue.pop(0)
            if off == 0 or off in seen:
                continue
            seen.add(off)
            walked += 1
            entries, nxt = _read_ifd(f, e, off, size, base)
            if nxt and nxt not in seen:
                queue.append(nxt)

            for tag in (SUBIFDS, EXIFIFD):
                if tag in entries:
                    v = _tag_value(f, e, entries[tag], size, base)
                    if v:
                        for s in v:
                            if isinstance(s, int) and s and s not in seen:
                                queue.append(s)

            # When it was taken beats when it was last saved, wherever in
            # the file each of them turns up.
            if T_DATETIME_ORIG in entries and 'dt' not in taken:
                v = _ascii(_tag_value(f, e, entries[T_DATETIME_ORIG], size, base))
                if v:
                    taken['dt'] = meta['dt'] = v
                    meta.pop('saved', None)
            if T_DATETIME in entries and 'dt' not in meta:
                meta['dt'] = _ascii(_tag_value(f, e, entries[T_DATETIME], size, base))
                meta['saved'] = True        # not when it was taken
            if T_MODEL in entries and 'model' not in meta:
                meta['model'] = _ascii(_tag_value(f, e, entries[T_MODEL], size, base))
            if T_SERIAL in entries and 'serial' not in meta:
                meta['serial'] = _ascii(_tag_value(f, e, entries[T_SERIAL], size, base))
            if T_IMAGENUM in entries and 'imgnum' not in meta:
                v = _tag_value(f, e, entries[T_IMAGENUM], size, base)
                if v and isinstance(v[0], int):
                    meta['imgnum'] = str(v[0])

            for a, b in EXTENT_PAIRS:
                if a not in entries or b not in entries:
                    continue
                offs = _tag_value(f, e, entries[a], size, base)
                lens = _tag_value(f, e, entries[b], size, base)
                if not offs or not lens:
                    continue
                if len(lens) == 1 and len(offs) > 1:
                    lens = lens * len(offs)
                for o, l in zip(offs, lens):
                    if isinstance(o, int) and isinstance(l, int) and o > 0 and l > 0:
                        if base + o + l > max_end:
                            max_end = base + o + l
    except BadHeader:
        return ('HEADER_BAD', 0, meta)

    if max_end == 0:
        return ('NO_EXTENT', 0, meta)
    if max_end > size:
        return ('TRUNCATED', max_end, meta)
    return ('OK', max_end, meta)


# ---------------------------------------------------------------- JPEG

def check_jpeg(f, size):
    meta = {}
    f.seek(0)
    if f.read(3) != b'\xff\xd8\xff':
        return ('HEADER_BAD', 0, meta)

    # EXIF lives in an APP1 segment holding a complete TIFF structure
    pos, picture = 2, 0
    while pos + 4 <= size:
        f.seek(pos)
        b = f.read(4)
        if len(b) < 4 or b[0] != 0xFF:
            break
        marker = b[1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        seglen = struct.unpack('>H', b[2:4])[0]
        if seglen < 2 or pos + 2 + seglen > size:
            break
        if marker == 0xE1:
            f.seek(pos + 4)
            if f.read(6) == b'Exif\x00\x00':
                _, _, m = walk_tiff(f, size, base=pos + 10)
                meta.update(m)
        if marker == 0xDA:                 # start of scan; metadata is behind us
            picture = pos + 2 + seglen
            break
        pos += 2 + seglen

    # Cameras and editors append thumbnails, maker notes and XMP after the
    # EOI marker. A 4 KB window called such files TRUNCATED; 64 KB covers
    # real-world trailers. Kept as a bounded search rather than a full scan
    # because FFD9 also occurs by chance inside entropy-coded scan data, and
    # a wider window trades false alarms for missed damage.
    tail = 65536 if size > 65536 else size
    f.seek(size - tail)
    buf = f.read(tail)
    if buf.endswith(b'\xff\xd9'):
        return ('OK', size, meta)
    if b'\xff\xd9' in buf:
        return ('TRAILING', size - (len(buf) - buf.rfind(b'\xff\xd9') - 2), meta)
    # Some phones round a large picture up with zeros, further than the search
    # above looks. It is whole if the last thing before those zeros is EOI,
    # and not the one of the small picture in the metadata.
    end = size
    while end and not buf.strip(b'\0'):
        end = max(0, end - HASH_CHUNK)
        f.seek(end)
        buf = f.read(HASH_CHUNK)
    end = max(0, end - 1)                      # FF D9 may be split in two
    f.seek(end)
    buf = f.read(HASH_CHUNK + 1)
    end += len(buf.rstrip(b'\0'))
    if buf.rstrip(b'\0').endswith(b'\xff\xd9') and 0 < picture < end:
        return ('TRAILING', end, meta)
    return ('TRUNCATED', 0, meta)


# ---------------------------------------------------------------- PNG

def check_png(f, size):
    if size < 20:
        return ('TRUNCATED', 0, {})
    f.seek(size - 12)
    if f.read(12)[4:8] == b'IEND':
        return ('OK', size, {})
    f.seek(max(0, size - 4096))
    if b'IEND' in f.read(4096):
        return ('TRAILING', size, {})
    return ('TRUNCATED', 0, {})


# ---------------------------------------------------------------- ISO-BMFF

BMFF_CONTAINERS = {b'moov', b'trak', b'mdia', b'minf', b'stbl', b'udta', b'edts'}


def _bmff_boxes(f, start, end, depth=0):
    """Yield (type, payload_start, payload_end, declared_end). Shallow walk."""
    pos = start
    guard = 0
    while pos + 8 <= end and guard < 4096:
        guard += 1
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            return
        bsize = struct.unpack('>I', hdr[:4])[0]
        btype = hdr[4:8]
        body = pos + 8
        if bsize == 1:
            ext = f.read(8)
            if len(ext) < 8:
                return
            bsize = struct.unpack('>Q', ext)[0]
            body = pos + 16
        elif bsize == 0:
            bsize = end - pos
        if bsize < 8:
            return
        yield (btype, body, min(pos + bsize, end), pos + bsize)
        if depth < 4 and btype in BMFF_CONTAINERS:
            for sub in _bmff_boxes(f, body, min(pos + bsize, end), depth + 1):
                yield sub
        pos += bsize


# ISO-BMFF covers both video (moov) and still images (meta). A HEIC photo has
# no moov box and never should - demanding one flagged 1,946 iPhone photos as
# damaged on 2026-09-02. The ftyp brand says which rule applies.
STILL_BRANDS = {b'heic', b'heix', b'heim', b'heis', b'hevc', b'hevx',
                b'mif1', b'msf1', b'avif', b'avis', b'mia1', b'miaf'}


def _heif_exif(f, start, end, size):
    """Where the Exif block of a HEIC photo starts, or 0. `start` is the body
    of its meta box: iinf says which item is the Exif one, iloc where it is."""
    items, places = {}, {}
    for btype, body, stop, _ in _bmff_boxes(f, start + 4, end, 9):
        if btype not in (b'iinf', b'iloc') or stop - body > 4 << 20:
            continue
        f.seek(body)
        b = f.read(stop - body)
        if btype == b'iinf':
            pos = 6 if b[0] == 0 else 8
            while pos + 20 <= len(b):
                n, kind, ver = struct.unpack('>I4sB', b[pos:pos + 9])
                if n < 12:
                    break
                if kind == b'infe' and ver in (2, 3):
                    at = pos + 12
                    w = 2 if ver == 2 else 4
                    num = int.from_bytes(b[at:at + w], 'big')
                    items[num] = b[at + w + 2:at + w + 6]
                pos += n
        else:
            ver, x, y = b[0], b[4], b[5]
            osz, lsz, bsz = x >> 4, x & 15, y >> 4
            isz = y & 15 if ver in (1, 2) else 0
            w = 4 if ver == 2 else 2
            pos = 6
            num = lambda k: int.from_bytes(b[pos:pos + k], 'big')  # noqa: E731
            count = num(w)
            pos += w
            for _ in range(min(count, 20000)):
                item = num(w)
                pos += w
                how = 0
                if ver in (1, 2):
                    how = num(2) & 15
                    pos += 2
                pos += 2
                base = num(bsz)
                pos += bsz
                parts = num(2)
                pos += 2
                for k in range(parts):
                    pos += isz
                    off = num(osz)
                    pos += osz + lsz
                    if k == 0 and how == 0:
                        places[item] = base + off
                if pos > len(b):
                    break
    for item, kind in items.items():
        at = places.get(item, 0)
        if kind == b'Exif' and 0 < at < size - 16:
            f.seek(at)
            skip = struct.unpack('>I', f.read(4))[0]
            if skip < 64:
                return at + 4 + skip
    return 0


# What phones and Sony cameras write into a video next to the bare UTC time
# of the header: the local time, and which camera it was.
LOCAL_DT = re.compile(rb'((?:19|20)\d\d)-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)')
SONY_DT = re.compile(rb'CreationDate value="([^"]{19,30})"')
SONY_MODEL = re.compile(rb'modelName="([^"]{2,40})"')


INSTA360 = b'8db42d694ccc418790edff439fe026bf'


def _movie_end(f, size):
    """Where the boxes of a video end. Insta360 cameras write their motion
    data behind the last box, outside the format: it ends in a fixed mark,
    with its own length 40 bytes before that."""
    if size > 78:
        f.seek(size - 78)
        b = f.read(78)
        n = struct.unpack('<I', b[38:42])[0]
        if b.endswith(INSTA360) and 78 <= n < size:
            return size - n
    return size


def check_bmff(f, size):
    meta = {}
    end = _movie_end(f, size)
    local = ''
    saw_moov = False
    saw_meta = False
    still = False
    overrun = False
    for btype, body, _stop, declared_end in _bmff_boxes(f, 0, end):
        if declared_end > end:
            overrun = True
        if btype == b'moov':
            saw_moov = True
        if btype == b'meta':
            saw_meta = True
            if still:
                try:
                    at = _heif_exif(f, body, _stop, size)
                    if at:
                        meta.update(walk_tiff(f, size, base=at)[2])
                except (struct.error, IndexError, OSError):
                    pass                       # no date then; not damage
            else:
                f.seek(body)
                b = f.read(min(_stop - body, 256 << 10))
                x = SONY_DT.search(b)
                m = LOCAL_DT.search(x.group(1) if x else b) if (
                    x or b'com.apple.quicktime.creationdate' in b) else None
                if m:
                    local = '%s:%s:%s %s:%s:%s' % tuple(
                        g.decode() for g in m.groups())
                m = SONY_MODEL.search(b)
                if m:
                    meta['model'] = m.group(1).decode('ascii', 'replace')
        if btype == b'ftyp':
            f.seek(body)
            brands = f.read(min(64, max(0, _stop - body)))
            if brands[:4] in STILL_BRANDS:
                still = True
            for i in range(8, len(brands) - 3, 4):
                if brands[i:i + 4] in STILL_BRANDS:
                    still = True
        if btype == b'mvhd' and 'dt' not in meta:
            f.seek(body)
            v = f.read(20)
            if len(v) >= 20:
                ver = v[0]
                try:
                    if ver == 1:
                        secs = struct.unpack('>Q', v[4:12])[0]
                    else:
                        secs = struct.unpack('>I', v[4:8])[0]
                    if secs:
                        base = datetime.datetime(1904, 1, 1)
                        meta['dt'] = (base + datetime.timedelta(seconds=secs)) \
                            .strftime('%Y:%m:%d %H:%M:%S')
                except (struct.error, OverflowError, ValueError):
                    pass
    if local:
        meta['dt'] = local
        meta.pop('saved', None)
    if overrun:
        return ('TRUNCATED', 0, meta)
    if still:
        # A still image: meta is the index, moov is irrelevant.
        return ('OK', size, meta) if saw_meta else ('HEADER_BAD', 0, meta)
    if not saw_moov:
        return ('NO_MOOV', 0, meta)
    return ('OK', size, meta)


# ---------------------------------------------------------------- dispatch

def detect(f, size, ext):
    f.seek(0)
    head = f.read(12)
    if len(head) >= 8 and head[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if len(head) >= 3 and head[:3] == b'\xff\xd8\xff':
        return 'jpeg'
    if len(head) >= 4 and head[:4] in (b'II*\x00', b'MM\x00*'):
        return 'tiff'
    if len(head) >= 8 and head[4:8] == b'ftyp':
        return 'bmff'
    if ext in TIFF_EXT:
        return 'tiff'
    return None


# ---------------------------------------------------------------- previews
#
# Cameras put small JPEGs inside their files. Cutting one of those out is how
# a photo gets on the page: the standard library cannot decode a picture, and
# a 60-megapixel original is far too much to send for something thumb-sized.
# Files are only ever opened for reading.

T_ORIENT = 274
T_COMPRESSION = 259
T_MPF_ENTRIES = 0xB002
PREVIEW_MIN = 600            # long side that is plenty for the page
PREVIEW_POOR = 320           # below this a JPEG is better sent whole
PREVIEW_MAX_BYTES = 40 << 20


def _segments(f, start, end):
    """Yield (marker, position, length with marker) up to the picture data."""
    pos = start + 2
    while pos + 4 <= end:
        f.seek(pos)
        b = f.read(4)
        if len(b) < 4 or b[0] != 0xFF:
            return
        if b[1] == 0xFF:                       # padding
            pos += 1
            continue
        n = struct.unpack('>H', b[2:4])[0] + 2
        if n < 4 or pos + n > end:
            return
        yield b[1], pos, n
        if b[1] == 0xDA:
            return
        pos += n


def _long_side(f, off, n):
    """Long side of the JPEG at `off`, 0 if a browser could not show it."""
    f.seek(off)
    if f.read(3) != b'\xff\xd8\xff':
        return 0
    for marker, pos, _ in _segments(f, off, off + n):
        if marker in (0xC0, 0xC1, 0xC2):
            f.seek(pos + 4)
            b = f.read(6)
            if len(b) < 6 or b[0] != 8 or b[5] not in (1, 3):
                return 0
            return max(struct.unpack('>HH', b[1:5]))
        if 0xC3 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return 0                           # lossless raw data and the like
    return 0


def _tiff_jpegs(f, size, base):
    """(orientation, [(offset, length)]) of the JPEGs a TIFF structure holds."""
    f.seek(base)
    hdr = f.read(8)
    e = {b'II': '<', b'MM': '>'}.get(hdr[:2])
    if len(hdr) < 8 or not e:
        return 1, []
    orient, found, seen = 0, [], set()
    queue = [struct.unpack(e + 'I', hdr[4:8])[0]]
    while queue and len(seen) < MAX_IFDS:
        off = queue.pop(0)
        if not off or off in seen:
            continue
        seen.add(off)
        try:
            entries, nxt = _read_ifd(f, e, off, size, base)
        except BadHeader:
            continue
        val = lambda t: (_tag_value(f, e, entries[t], size, base)     # noqa: E731
                         if t in entries else None) or []
        queue.append(nxt)
        queue.extend(s for s in val(SUBIFDS) if isinstance(s, int))
        orient = orient or (list(val(T_ORIENT)) or [0])[0]
        pairs = [(513, 514)]
        if list(val(T_COMPRESSION))[:1] in ([6], [7]):
            pairs.append((273, 279))
        for a, b in pairs:
            o, n = val(a), val(b)
            if len(o) == 1 and len(n) == 1 and o[0] and n[0]:
                found.append((base + o[0], n[0]))
    return orient or 1, found


def _mpf_jpegs(f, size, base):
    """Large thumbnails from the multi-picture index some cameras add."""
    f.seek(base)
    hdr = f.read(8)
    e = {b'II': '<', b'MM': '>'}.get(hdr[:2])
    if len(hdr) < 8 or not e:
        return []
    try:
        entries, _ = _read_ifd(f, e, struct.unpack(e + 'I', hdr[4:8])[0],
                               size, base)
    except BadHeader:
        return []
    raw = (_tag_value(f, e, entries[T_MPF_ENTRIES], size, base)
           if T_MPF_ENTRIES in entries else None) or b''
    if not isinstance(raw, bytes):
        return []
    out = []
    for i in range(0, len(raw) - 15, 16):
        attr, n, off = struct.unpack(e + 'III', raw[i:i + 12])
        # Only the "large thumbnail" types. A phone lists its brightness
        # map here as well, which is a grey picture nobody wants to see.
        if off and (attr & 0xFF0000) == 0x010000:
            out.append((base + off, n))
    return out


def _cut_jpeg(f, off, n, orient):
    """The JPEG at `off` as bytes, with its metadata (place, serial number)
    left out and only which way is up put back in."""
    head = b'\xff\xd8'
    if 1 < orient < 9:
        head += (b'\xff\xe1\x00\x22Exif\x00\x00MM\x00*\x00\x00\x00\x08\x00\x01'
                 + struct.pack('>HHIHH', T_ORIENT, 3, 1, orient, 0)
                 + b'\x00\x00\x00\x00')
    out, rest = [head], off + 2
    for marker, pos, k in list(_segments(f, off, off + n)):
        if marker in (0xE1, 0xED, 0xFE):       # Exif and XMP, IPTC, comment
            rest = pos + k
            continue
        f.seek(pos)
        if marker == 0xDA:
            rest = pos
            break
        out.append(f.read(k))
        rest = pos + k
    f.seek(rest)
    out.append(f.read(off + n - rest))
    return b''.join(out)


def preview(path, want=PREVIEW_MIN):
    """A small JPEG of a photo as bytes, or None if there is none to be had.
    `want` is the long side that is enough."""
    try:
        with open(path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            fmt = detect(f, size, os.path.splitext(path)[1].lower())
            orient, found = 1, []
            if fmt == 'tiff':
                orient, found = _tiff_jpegs(f, size, 0)
            elif fmt == 'jpeg':
                for marker, pos, n in list(_segments(f, 0, size)):
                    f.seek(pos + 4)
                    tag = f.read(6)
                    if marker == 0xE1 and tag == b'Exif\x00\x00':
                        orient, more = _tiff_jpegs(f, size, pos + 10)
                        found += more
                    elif marker == 0xE2 and tag[:4] == b'MPF\x00':
                        found += _mpf_jpegs(f, size, pos + 8)
            else:
                return None
            sized = sorted((_long_side(f, o, n), o, n) for o, n in found
                           if 0 < n <= PREVIEW_MAX_BYTES and o + n <= size)
            sized = [s for s in sized if s[0]]
            best = next((s for s in sized if s[0] >= want),
                        sized[-1] if sized else (0, 0, 0))
            if best[0] < PREVIEW_POOR:
                if (fmt != 'jpeg' or size > PREVIEW_MAX_BYTES
                        or not _long_side(f, 0, size)):
                    return None
                best = (0, 0, size)
            return _cut_jpeg(f, best[1], best[2], orient)
    except (OSError, struct.error, TypeError, ValueError):   # damaged file
        return None


# ------------------------------------------------ damaged pieces in Sony raws
#
# A file copied by a failing card reader or drive can have the right size and
# a perfect header, with a 64 KB piece of something else in the middle. Name,
# size and structure all look fine; that is how such photos stayed unnoticed
# for six years. In Sony's compressed raw every row takes the same number of
# bytes, so the brightness of a piece can be held against the rows above and
# below it. It misses about one damaged piece in thirty. Other kinds of raw
# (lossless, uncompressed) can only be searched for holes full of zeros.

PIECE = 65536
MISFIT = 4.0


def _sony_part(b):
    """(start, end, bytes in a row) of the compressed picture, or None."""
    try:
        e = {b'II': '<', b'MM': '>'}[b[:2]]
        todo, seen = [struct.unpack_from(e + 'I', b, 4)[0]], set()
        while todo and len(seen) < 20:
            at = todo.pop()
            if not at or at in seen:
                continue
            seen.add(at)
            t = {}
            for i in range(struct.unpack_from(e + 'H', b, at)[0]):
                tag, kind, cnt, v = struct.unpack_from(e + 'HHII', b, at + 2 + 12 * i)
                if kind == 3 and cnt == 1:
                    v = struct.unpack_from(e + 'H', b, at + 10 + 12 * i)[0]
                t[tag] = (cnt, v)
            if SUBIFDS in t:
                cnt, v = t[SUBIFDS]
                todo += [v] if cnt == 1 else list(
                    struct.unpack_from('%s%dI' % (e, min(cnt, 9)), b, v))
            if t.get(T_COMPRESSION, (0, 0))[1] == 32767 and t.get(273, (0,))[0] == 1:
                a, n, w, h = t[273][1], t[279][1], t[256][1], t[257][1]
                if n == w * h and w % 16 == 0 and a + n <= len(b):
                    return a, a + n, w
    except (struct.error, KeyError, IndexError):
        pass
    return None


def _apart(b, at, other, n):
    """How much n groups of 16 pixels differ from those at `other`."""
    def level(p):
        x = array('I', b[p:p + 16 * n])[::4]
        if sys.byteorder == 'big':
            x.byteswap()
        return [(v & 0x7FF) + (v >> 11 & 0x7FF) for v in x]
    d = sorted(abs(x - y) for x, y in zip(level(at), level(other)))
    d = d[:len(d) * 9 // 10]                   # one bright edge doesn't count
    return sum(d) / max(1, len(d))


def _misfit(b, part, p, size):
    """How badly a piece fits what is above and below it. 1 is normal."""
    a, z, w = part
    s, t, n = p + (a - p) % 16, p + size, w // 16
    t -= (t - a) % 16
    if s - 4 * w < a or t + 4 * w > z:
        return 0
    n = min(n, (t - s) // 32)
    up = (_apart(b, s, s - 2 * w, n)
          / (_apart(b, s - 16 * n, s - 16 * n - 2 * w, n) + 4))
    down = (_apart(b, t - 16 * n, t - 16 * n + 2 * w, n)
            / (_apart(b, t, t + 2 * w, n) + 4))
    return min(up, down)


def raw_pieces(path):
    """(number of pieces that don't belong, was the picture itself compared?)
    Reads the whole file, about a second for a 60 MB raw."""
    with open(path, 'rb') as f:
        b = f.read()
    part, zero = _sony_part(b), bytes(PIECE)
    if not part:
        return sum(b[p:p + PIECE] == zero for p in range(
            PIECE * 32, len(b) - PIECE * 32, PIECE)), False
    bad = 0
    for p in range(0, len(b) - PIECE, PIECE):
        if b[p:p + PIECE] == zero or _misfit(b, part, p, PIECE) > MISFIT \
                or _misfit(b, part, p, 2 * PIECE) > MISFIT:
            bad += 1
    return bad, True


# ------------------------------------------------------------- camera clocks
#
# A camera whose battery ran flat starts over at some date in the past, and
# every photo after that is filed years off. A date from before the camera
# existed gives that away. Days on which each was announced; a month of slack
# below, so a day or two either way makes no difference. netrunner's
# dupe_runner.py has the same list.

CAME_OUT = {
    'ILCE-7': '2013-10-16', 'ILCE-7R': '2013-10-16', 'ILCE-7S': '2014-04-06',
    'ILCE-7M2': '2014-11-20', 'ILCE-7RM2': '2015-06-10', 'ILCE-7SM2': '2015-09-11',
    'ILCE-7RM3': '2017-10-25', 'ILCE-7M3': '2018-02-26', 'ILCE-7RM4': '2019-07-16',
    'ILCE-7SM3': '2020-07-28', 'ILCE-7C': '2020-09-14', 'ILCE-7M4': '2021-10-21',
    'ILCE-7RM5': '2022-10-26', 'ILCE-7CM2': '2023-08-29', 'ILCE-7CR': '2023-08-29',
    'ILCE-9': '2017-04-19', 'ILCE-9M2': '2019-10-03', 'ILCE-9M3': '2023-11-07',
    'ILCE-1': '2021-01-26', 'ILCE-1M2': '2024-11-19', 'ILCE-6000': '2014-02-12',
    'ILCE-6300': '2016-02-03', 'ILCE-6500': '2016-10-06', 'ILCE-6400': '2019-01-15',
    'ILCE-6100': '2019-08-28', 'ILCE-6600': '2019-08-28', 'ILCE-6700': '2023-07-12',
    'DSC-RX100': '2012-06-06', 'DSC-RX100M2': '2013-06-27', 'DSC-RX100M3': '2014-05-16',
    'DSC-RX100M4': '2015-06-10', 'DSC-RX100M5': '2016-10-06', 'DSC-RX100M6': '2018-06-05',
    'DSC-RX100M7': '2019-07-25', 'ZV-1': '2020-05-26', 'ZV-E10': '2021-07-27',
    'iPhone': '2007-01-09', 'iPhone 3G': '2008-06-09', 'iPhone 3GS': '2009-06-08',
    'iPhone 4': '2010-06-07', 'iPhone 4S': '2011-10-04', 'iPhone 5': '2012-09-12',
    'iPhone 5c': '2013-09-10', 'iPhone 5s': '2013-09-10', 'iPhone 6': '2014-09-09',
    'iPhone 6 Plus': '2014-09-09', 'iPhone 6s': '2015-09-09', 'iPhone 6s Plus': '2015-09-09',
    'iPhone 7': '2016-09-07', 'iPhone 7 Plus': '2016-09-07', 'iPhone 8': '2017-09-12',
    'iPhone 8 Plus': '2017-09-12', 'iPhone X': '2017-09-12', 'iPhone XS': '2018-09-12',
    'iPhone XS Max': '2018-09-12', 'iPhone XR': '2018-09-12', 'iPhone 11': '2019-09-10',
    'iPhone 11 Pro': '2019-09-10', 'iPhone 11 Pro Max': '2019-09-10',
    'iPhone 12': '2020-10-13', 'iPhone 12 mini': '2020-10-13', 'iPhone 12 Pro': '2020-10-13',
    'iPhone 12 Pro Max': '2020-10-13', 'iPhone 13': '2021-09-14', 'iPhone 13 mini': '2021-09-14',
    'iPhone 13 Pro': '2021-09-14', 'iPhone 13 Pro Max': '2021-09-14', 'iPhone 14': '2022-09-07',
    'iPhone 14 Plus': '2022-09-07', 'iPhone 14 Pro': '2022-09-07', 'iPhone 14 Pro Max': '2022-09-07',
    'iPhone 15': '2023-09-12', 'iPhone 15 Plus': '2023-09-12', 'iPhone 15 Pro': '2023-09-12',
    'iPhone 15 Pro Max': '2023-09-12', 'iPhone 16': '2024-09-09', 'iPhone 16 Plus': '2024-09-09',
    'iPhone 16 Pro': '2024-09-09', 'iPhone 16 Pro Max': '2024-09-09', 'iPhone 16e': '2025-02-19',
    'FC220': '2016-09-27', 'L1D-20c': '2018-08-23', 'FC7203': '2019-10-30', 'FC3170': '2020-04-27',
    'FC7303': '2020-11-04', 'FC3411': '2021-04-15', 'L2D-20c': '2021-11-04', 'FC3582': '2022-05-10',
    'FC8482': '2023-09-25',
}
FACTORY = {(y, 1, 1) for y in (1970, 1980, 1990, 2000, 2001)}


def clock_wrong(dt, model):
    """Why this date can't be right, in words, or '' when it can."""
    m = re.match(r'(\d{4})[:/-](\d\d)[:/-](\d\d)', dt or '')
    try:
        d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except (AttributeError, ValueError):
        return ''
    if d > datetime.date.today() + datetime.timedelta(days=1):
        return 'the date inside, %s, is in the future' % d
    if model and (d.year, d.month, d.day) in FACTORY:
        return 'the date inside, %s, is where a camera starts when its clock was never set' % d
    out = CAME_OUT.get((model or '').strip())
    if out and d < datetime.date.fromisoformat(out) - datetime.timedelta(days=30):
        return ('the date inside is %s, but the %s only came out on %s, so its '
                'clock was wrong' % (d, model.strip(), out))
    return ''


def inspect(path, want_hash):
    row = {'verdict': 'ERROR', 'size': -1, 'expected': 0, 'mtime': '',
           'fmt': '', 'dt': '', 'model': '', 'serial': '', 'imgnum': '',
           'sha256': '', 'saved': False}
    try:
        st = os.stat(path)
    except OSError:
        return row
    row['size'] = st.st_size
    row['mtime'] = str(int(st.st_mtime))
    if st.st_size == 0:
        row['verdict'] = 'ZERO'
        return row

    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, 'rb') as f:
            fmt = detect(f, st.st_size, ext)
            row['fmt'] = fmt or 'other'
            if fmt == 'tiff':
                v, exp, meta = walk_tiff(f, st.st_size)
            elif fmt == 'jpeg':
                v, exp, meta = check_jpeg(f, st.st_size)
            elif fmt == 'png':
                v, exp, meta = check_png(f, st.st_size)
            elif fmt == 'bmff':
                v, exp, meta = check_bmff(f, st.st_size)
            else:
                v, exp, meta = ('UNKNOWN_FMT', 0, {})
            row['verdict'] = v
            row['expected'] = exp
            for k in ('dt', 'model', 'serial', 'imgnum', 'saved'):
                if meta.get(k):
                    row[k] = meta[k]
            if want_hash:
                h = hashlib.sha256()
                f.seek(0)
                while True:
                    chunk = f.read(HASH_CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                row['sha256'] = h.hexdigest()
    except (OSError, struct.error):
        row['verdict'] = 'ERROR'
    return row


