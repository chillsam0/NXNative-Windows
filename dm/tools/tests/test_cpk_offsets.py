"""CRI CPK file offsets (dm/gfx/tools/cpk.py files / read): FileOffset counts from the smaller of ContentOffset and TocOffset, TocOffset counted as at most 0x800, so a
CPK whose TOC follows the header and one whose TOC is at the end of the file (LUNAR Remastered Collection) both give each file its own bytes. Synthetic bytes only."""
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / 'dm/gfx/tools'))
import cpk  # noqa: E402

SIZE = {4: 4, 6: 8, 0xa: 4}   # u32, u64, string (an offset into the string pool)


def utf_table(name, cols, rows):
    """A CRI @UTF table: every column stored per row, (column name, type) in cols, one dict per row"""
    strings = bytearray(b'<NULL>\0')
    def string(s):
        o = len(strings); strings.extend(s.encode() + b'\0'); return o
    name_at = string(name)
    col_bytes = b''.join(bytes([0x50 | t]) + struct.pack('>I', string(c)) for c, t in cols)
    width = sum(SIZE[t] for _, t in cols)
    body = bytearray()
    for r in rows:
        for c, t in cols:
            body += struct.pack('>I', string(r[c])) if t == 0xa else struct.pack('>Q' if t == 6 else '>I', r[c])
    ro = 0x18 + len(col_bytes); so = ro + len(body)
    head = struct.pack('>HHIIIHHI', 1, ro, so, so + len(strings), name_at, len(cols), width, len(rows))
    t = head + col_bytes + bytes(body) + bytes(strings)
    return b'@UTF' + struct.pack('>I', len(t)) + t


def chunk(magic, table):
    return magic + b'\xff\0\0\0' + struct.pack('<I', len(table)) + bytes(4) + table


def cpk_file(files, toc_at_end):
    """A CPK holding files (name → bytes), stored; its TOC right after the header, or after the file data. Files are 0x800-aligned from ContentOffset"""
    content = 0x1800 if toc_at_end else 0x2000
    data, at = bytearray(), {}
    for nm, b in files.items():
        at[nm] = content + len(data); data += b + bytes(-len(b) % 0x800)
    toc = content + len(data) if toc_at_end else 0x800
    base = min(content, toc, 0x800)
    rows = [{'DirName': 'd', 'FileName': nm, 'FileSize': len(b), 'ExtractSize': len(b), 'FileOffset': at[nm] - base} for nm, b in files.items()]
    toc_chunk = chunk(b'TOC ', utf_table('CpkTocInfo', [('DirName', 0xa), ('FileName', 0xa), ('FileSize', 4), ('ExtractSize', 4), ('FileOffset', 6)], rows))
    head = chunk(b'CPK ', utf_table('CpkHeader', [('ContentOffset', 6), ('TocOffset', 6)], [{'ContentOffset': content, 'TocOffset': toc}]))
    out = bytearray(head.ljust(0x800, b'\0'))
    if not toc_at_end: out += toc_chunk
    out = out.ljust(content, b'\0') + data
    if toc_at_end: out += toc_chunk
    return bytes(out)


FILES = {'a.bnsh': b'BNSH\0\0\0\0' + bytes(range(56)), 'b.dat': b'second file ' * 300, 'c.usm': b'CRID' + bytes(100)}


class CpkOffsets(unittest.TestCase):
    def read_all(self, data):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / 'data.cpk'; p.write_bytes(data)
            return {e[0]: cpk.read(str(p), e) for e in cpk.files(str(p))}

    def test_toc_after_the_header(self):   # Bayonetta 2, Unicorn Overlord: TocOffset 0x800, as before
        self.assertEqual(self.read_all(cpk_file(FILES, toc_at_end=False)), {f'd/{k}': v for k, v in FILES.items()})

    def test_toc_at_the_end(self):   # LUNAR Remastered Collection: min(TocOffset, ContentOffset) was ContentOffset, 0x1000 too far in here
        self.assertEqual(self.read_all(cpk_file(FILES, toc_at_end=True)), {f'd/{k}': v for k, v in FILES.items()})


def cpk_file_entries(entries, toc_at_end=False):
    """A CPK holding [(dir_name, file_name, bytes)], stored; 0x800-aligned from ContentOffset"""
    content = 0x1800 if toc_at_end else 0x2000
    data, offsets = bytearray(), []
    for _, _, b in entries:
        offsets.append(content + len(data)); data += b + bytes(-len(b) % 0x800)
    toc = content + len(data) if toc_at_end else 0x800
    base = min(content, toc, 0x800)
    rows = [{'DirName': d, 'FileName': nm, 'FileSize': len(b), 'ExtractSize': len(b), 'FileOffset': off - base}
            for (d, nm, b), off in zip(entries, offsets)]
    toc_chunk = chunk(b'TOC ', utf_table('CpkTocInfo', [('DirName', 0xa), ('FileName', 0xa), ('FileSize', 4), ('ExtractSize', 4), ('FileOffset', 6)], rows))
    head = chunk(b'CPK ', utf_table('CpkHeader', [('ContentOffset', 6), ('TocOffset', 6)], [{'ContentOffset': content, 'TocOffset': toc}]))
    out = bytearray(head.ljust(0x800, b'\0'))
    if not toc_at_end: out += toc_chunk
    out = out.ljust(content, b'\0') + data
    if toc_at_end: out += toc_chunk
    return bytes(out)


class CpkExtractSafety(unittest.TestCase):
    def run_extract(self, cpk_path, out_dir, *extra_args):
        return subprocess.run(
            [sys.executable, str(REPO / 'dm/gfx/tools/cpk.py'), str(cpk_path), '--extract', str(out_dir), *extra_args],
            capture_output=True, text=True,
        )

    def test_safe_extract_path_accepts_valid_relative_paths(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / 'out'
            self.assertEqual(cpk.safe_extract_path(root, 'nested/dir/file.bin'), (root / 'nested/dir/file.bin').resolve())
            self.assertEqual(cpk.safe_extract_path(root, 'nested\\dir\\file.bin'), (root / 'nested/dir/file.bin').resolve())

    def test_safe_extract_path_rejects_unsafe_entries(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / 'out'
            bad_entries = [
                '../cpk_canary.txt',
                'a/../../cpk_canary.txt',
                '..\\cpk_canary.txt',
                'a\\..\\..\\cpk_canary.txt',
                '/abs/path.txt',
                '\\abs\\path.txt',
                'C:\\Windows\\win.ini',
                'C:/Windows/win.ini',
                'C:relative.txt',
                '\\\\server\\share\\file.txt',
                'foo\0bar.txt',
                '',
                '.',
                './',
            ]
            for entry in bad_entries:
                with self.subTest(entry=entry):
                    with self.assertRaises(ValueError) as cm:
                        cpk.safe_extract_path(root, entry)
                    self.assertIn(repr(entry), str(cm.exception))

    def test_extract_valid_nested_entries(self):
        with tempfile.TemporaryDirectory() as t:
            run_dir = Path(t)
            archive = run_dir / 'valid.cpk'
            out_dir = run_dir / 'out'
            archive.write_bytes(cpk_file_entries([
                ('sub/nested', 'a.txt', b'alpha'),
                ('', 'top.bin', b'\x01\x02\x03'),
            ]))
            res = self.run_extract(archive, out_dir)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((out_dir / 'sub/nested/a.txt').read_bytes(), b'alpha')
            self.assertEqual((out_dir / 'top.bin').read_bytes(), b'\x01\x02\x03')

    def test_extract_rejects_traversal_absolute_and_backslash_entries(self):
        cases = [
            ('parent_traversal', '..', 'cpk_canary.txt'),
            ('absolute_path', '', '/abs/path.txt'),
            ('backslash_traversal', '', '..\\cpk_canary.txt'),
        ]
        for label, dir_name, file_name in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as t:
                    run_dir = Path(t)
                    archive = run_dir / f'{label}.cpk'
                    out_dir = run_dir / 'out'
                    canary = run_dir / 'cpk_canary.txt'
                    archive.write_bytes(cpk_file_entries([(dir_name, file_name, b'owned')]))
                    res = self.run_extract(archive, out_dir)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertFalse(canary.exists())
                    self.assertFalse(out_dir.exists())

    def test_extract_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as t:
            run_dir = Path(t)
            outside = run_dir / 'outside'
            outside.mkdir()
            out_dir = run_dir / 'out'
            out_dir.mkdir()
            try:
                os.symlink(outside, out_dir / 'escape')
            except OSError:
                self.skipTest('symlinks unavailable')
            archive = run_dir / 'symlink.cpk'
            archive.write_bytes(cpk_file_entries([('escape', 'cpk_canary.txt', b'owned')]))
            res = self.run_extract(archive, out_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse((outside / 'cpk_canary.txt').exists())


if __name__ == '__main__':
    unittest.main()
