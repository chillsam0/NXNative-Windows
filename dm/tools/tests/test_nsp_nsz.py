"""NSP script: NSZ / XCZ files in the NSP folder are listed by their content metas like NSPs (scan_nsps) and converted once with nsz -D into <build folder>/nsp/ (decompress_nsz):
a conversion is moved in only when nsz exits 0 and made the file, and reused while its source is unchanged. nsz itself is stood in for (no game files, keys or nsz needed)."""
import importlib.util
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('build_ipa_from_nsp', REPO / 'scripts/build_ipa_from_nsp.py')
nsp = importlib.util.module_from_spec(spec); spec.loader.exec_module(nsp)
REAL_RUN_PARALLEL = nsp.proc_group.run_parallel

APP = 0x010020D01AD24000


def pfs0(path, names):   # a PFS0 holding empty files with these names
    strs = b''.join(n.encode() + b'\0' for n in names); ent, o = b'', 0
    for n in names: ent += struct.pack('<QQII', 0, 0, o, 0); o += len(n) + 1
    path.write_bytes(b'PFS0' + struct.pack('<III', len(names), len(strs), 0) + ent + strs)

def meta(tid, ver=0):   # the name of a stand-in meta NCA that says what the package's content meta says: fake_contents reads it back
    kind = 'Application' if tid & 0xFFF == 0 else 'Patch' if tid & 0xFFF == 0x800 else 'AddOnContent'
    return f'{kind}-{tid:016x}-{ver}.cnmt.nca'


def fake_contents(paths):   # stands in for package_reader's contents (nx_extract --contents): the content metas its stand-in meta NCAs name
    return {p: [(k, int(t, 16), int(v)) for k, t, v in re.findall(r'(\w+)-([0-9a-f]{16})-(\d+)\.cnmt\.nca', p.read_bytes().decode('latin-1'))] for p in paths}



class Nsz(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.tmp)
        self.base = self.tmp / 'Game [v0].nsz'; pfs0(self.base, [meta(APP), 'a.ncz'])
        self.upd = self.tmp / 'Game [v65536].nsz'; pfs0(self.upd, [meta(APP | 0x800, 65536), 'b.ncz'])
        self.keys = self.tmp / 'custom keys' / 'console.keys'; self.keys.parent.mkdir(); self.keys.write_text('test keys\n')
        self.runs, self.cmds, self.fail_conversion, self.expect_key_symlink = [], [], False, True
        for cm in (mock.patch.object(nsp, 'PROG', mock.Mock()), mock.patch.object(nsp, 'say', lambda m: None), mock.patch.object(nsp.proc_group, 'run_parallel', self.fake_run_parallel),
                   mock.patch.object(importlib.util, 'find_spec', lambda m, *a: object() if m == 'nsz' else None)):
            cm.__enter__(); self.addCleanup(cm.__exit__, None, None, None)

    def fake_run_parallel(self, items, jobs, make_cmd, log_path, *, env=None, make_cwd=None, tool='subprocess', on_done=None, poll=0.2):
        for done, item in enumerate(items, 1):
            cmd = make_cmd(item)
            log = log_path(item)
            cwd = make_cwd(item) if make_cwd is not None else None
            self.cmds.append(cmd)
            self.fake_nsz(cmd, log, env=env, cwd=cwd, item=item)
            if on_done is not None:
                on_done(done)

    def fake_nsz(self, cmd, log, env=None, cwd=None, on_line=None, item=None):   # nsz -D -o OUT SRC, with keys.txt available before import; or a partial output and a non-zero exit
        src, out = Path(cmd[-1]), Path(cmd[cmd.index('-o') + 1])
        self.assertTrue(src.is_absolute())
        self.assertTrue(out.is_absolute())
        if cmd[0] == nsp.sys.executable:
            self.assertNotIn('--keys', cmd)   # the module: nsz 4.6.1's argument parser rejects it
            self.assertEqual(cmd[2], nsp.NSZ_MAIN)
        else: self.assertEqual([str(x) for x in cmd[1:3]], ['--keys', str(self.keys.resolve())])   # the standalone executable finds no keys in cwd
        self.assertEqual(Path(cwd), out)
        staged = Path(cwd) / 'keys.txt'
        if self.expect_key_symlink:
            self.assertTrue(staged.is_symlink())
            self.assertEqual(staged.resolve(), self.keys.resolve())
        else:
            self.assertFalse(staged.is_symlink())
            self.assertTrue(staged.is_file())
        self.assertEqual(staged.read_text(), 'test keys\n')
        self.runs.append(src.name)
        if src.suffix not in nsp.COMPRESSED: return   # the real nsz: PathTools.isCompressedGame takes a lowercase extension only, skips anything else and exits 0 with no output
        self.assertEqual(src, src.resolve())   # and it resolves a symlink before it looks at the extension
        (out / (src.stem + nsp.COMPRESSED[src.suffix])).write_bytes(b'partial' if self.fail_conversion else b'nsp of ' + src.name.encode())
        if self.fail_conversion:
            Path(log).write_text('nsz exit code 1\n')
            raise nsp.proc_group.ParallelError(item, 1, (), 5.0, log)

    def test_scan_and_convert(self):
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        self.assertEqual((app, fam['base'], fam['updates']), (APP, self.base, [(65536, self.upd)]))
        fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
        out = self.tmp / f'{APP:016X}_build' / 'nsp'
        self.assertEqual((fam['base'], fam['updates']), (out / 'Game [v0].nsp', [(65536, out / 'Game [v65536].nsp')]))
        self.assertEqual(fam['base'].read_bytes(), b'nsp of Game [v0].nsz')
        self.assertFalse((out / 'partial').exists())
        nsp.decompress_nsz(self.tmp, app, nsp.scan_nsps(self.tmp, fake_contents)[1], self.keys, {})   # unchanged sources: reused
        self.assertEqual(len(self.runs), 2)
        os.utime(self.upd, ns=(0, 0))   # a changed source: converted again
        nsp.decompress_nsz(self.tmp, app, nsp.scan_nsps(self.tmp, fake_contents)[1], self.keys, {})
        self.assertEqual(self.runs[2:], [self.upd.name])

    def test_work_dir(self):   # --work-dir: the conversions go to the build folder named, nothing to the NSP folder
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        work = self.tmp / 'builds' / 'game'
        fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {}, work)
        self.assertEqual(fam['base'], work / 'nsp' / 'Game [v0].nsp')
        self.assertTrue((work / 'nsp' / 'Game [v0].nsp.key').is_file())
        self.assertFalse((self.tmp / f'{APP:016X}_build').exists())

    def test_relative_paths(self):
        previous_cwd = Path.cwd(); self.addCleanup(os.chdir, previous_cwd); os.chdir(self.tmp)
        app, fam = nsp.scan_nsps(Path('.'), fake_contents)
        fam = nsp.decompress_nsz(Path('.'), app, fam, self.keys.relative_to(self.tmp), {})
        self.assertEqual(fam['base'].resolve(), (self.tmp / f'{APP:016X}_build/nsp/Game [v0].nsp').resolve())
        self.assertFalse((fam['base'].parent / 'partial').exists())

    def test_xcz_uses_the_selected_keys(self):
        self.base.rename(self.base.with_suffix('.xcz')); self.upd.unlink()
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
        self.assertEqual(fam['base'].suffix, '.xci')
        self.assertEqual(fam['base'].read_bytes(), b'nsp of Game [v0].xcz')
        self.assertFalse((fam['base'].parent / 'partial').exists())

    def test_extension_in_capitals_is_converted(self):
        self.upd.unlink()
        for capitals, lower, made in (('.NSZ', '.nsz', '.nsp'), ('.XCZ', '.xcz', '.xci')):
            with self.subTest(capitals=capitals):
                src = self.base.with_suffix(capitals); self.base.rename(src); content = src.read_bytes()
                app, fam = nsp.scan_nsps(self.tmp, fake_contents)
                self.assertEqual(fam['base'], src)
                fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
                self.assertEqual(fam['base'], self.tmp / f'{APP:016X}_build' / 'nsp' / f'Game [v0]{made}')
                self.assertEqual(fam['base'].read_bytes(), f'nsp of Game [v0]{lower}'.encode())
                self.assertEqual((sorted(p.name for p in self.tmp.iterdir() if p.is_file()), src.read_bytes()), ([src.name], content))   # the player's file stays as it was
                self.assertFalse((fam['base'].parent / 'partial').exists())
                src.rename(self.base)

    def test_extension_in_capitals_without_a_hard_link(self):   # another volume, exFAT
        self.upd.unlink(); src = self.base.with_suffix('.NSZ'); self.base.rename(src)
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        with mock.patch.object(os, 'link', side_effect=OSError('no hard links')):
            fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
        self.assertEqual(fam['base'].read_bytes(), b'nsp of Game [v0].nsz')
        self.assertTrue(src.is_file())

    def test_keys_copy_fallback_without_symlinks(self):   # Windows without Developer Mode, or filesystems without symlinks
        self.upd.unlink(); self.expect_key_symlink = False
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        with mock.patch.object(Path, 'symlink_to', side_effect=OSError(1314, 'no symlink privilege')):
            fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
        self.assertEqual(fam['base'].read_bytes(), b'nsp of Game [v0].nsz')
        self.assertFalse((fam['base'].parent / 'partial').exists())

    def test_lowercase_extension_is_given_as_it_is(self):
        self.upd.unlink()
        with mock.patch.object(os, 'link') as link: nsp.decompress_nsz(self.tmp, *nsp.scan_nsps(self.tmp, fake_contents), self.keys, {})
        link.assert_not_called()
        self.assertEqual(self.runs, [self.base.name])

    def test_failed_conversion_is_not_kept(self):
        app, fam = nsp.scan_nsps(self.tmp, fake_contents); self.fail_conversion = True
        with self.assertRaises(nsp.BuildError): nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
        out = self.tmp / f'{APP:016X}_build' / 'nsp'
        self.assertEqual(sorted(p.name for p in out.iterdir()), [])   # neither the partial file nor a key
        self.fail_conversion = False
        nsp.decompress_nsz(self.tmp, app, fam, self.keys, {})
        self.assertEqual((out / 'Game [v0].nsp').read_bytes(), b'nsp of Game [v0].nsz')

    def test_an_nsp_beside_wins_and_nsps_need_no_nsz(self):
        pfs0(self.tmp / 'Game [v0].nsp', [meta(APP)]); self.upd.unlink()
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        self.assertEqual((fam['base'], fam['updates']), (self.tmp / 'Game [v0].nsp', []))
        with mock.patch.object(importlib.util, 'find_spec', lambda m, *a: None):
            self.assertIs(nsp.decompress_nsz(self.tmp, app, fam, self.tmp / 'prod.keys', {}), fam)

    def test_missing_nsz(self):
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        with mock.patch.object(importlib.util, 'find_spec', lambda m, *a: None), mock.patch.object(shutil, 'which', lambda *a, **k: None), self.assertRaisesRegex(nsp.BuildError, 'pip install nsz'):
            nsp.decompress_nsz(self.tmp, app, fam, self.tmp / 'prod.keys', {'PATH': '/nowhere'})

    def standalone(self, help_text):   # no nsz module; a standalone executable on PATH whose --help prints help_text
        done = subprocess.CompletedProcess([], 0, stdout=help_text)
        return (mock.patch.object(importlib.util, 'find_spec', lambda m, *a: None), mock.patch.object(shutil, 'which', lambda n, path=None: '/tools/nsz' if n == 'nsz' else None),
                mock.patch.object(subprocess, 'run', lambda *a, **k: done))

    def test_nsz_executable_on_path(self):   # no nsz module: a standalone nsz 5 executable on PATH converts instead, its keys given by --keys
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        a, b, c = self.standalone('usage: nsz [-D] ... --keys KEYS')
        with a, b, c:
            fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {'PATH': '/tools'})
        self.assertEqual({str(c[0]) for c in self.cmds}, {'/tools/nsz'})
        self.assertEqual(fam['base'].read_bytes(), b'nsp of Game [v0].nsz')

    def test_nsz_executable_without_keys_option(self):   # an nsz before 5.0 on PATH: it would find no keys, so the build stops and says why
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        a, b, c = self.standalone('usage: nsz [-D] ...')
        with a, b, c, self.assertRaisesRegex(nsp.BuildError, 'no --keys option'):
            nsp.decompress_nsz(self.tmp, app, fam, self.keys, {'PATH': '/tools'})

    def test_old_nsz_does_not_hide_the_release_binary(self):
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        old, release = '/tools/nsz', '/tools/nsz-cli-macos-arm64'
        with mock.patch.object(importlib.util, 'find_spec', return_value=None), mock.patch.object(shutil, 'which', side_effect=[old, release]), \
             mock.patch.object(subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 0, stdout='usage: nsz [-D]'),
                                                           subprocess.CompletedProcess([], 0, stdout='usage: nsz --keys KEYS')]) as probe:
            nsp.decompress_nsz(self.tmp, app, fam, self.keys, {'PATH': '/tools'})
        self.assertEqual([c.args[0][0] for c in probe.call_args_list], [old, release])
        self.assertEqual(self.runs, [self.base.name, self.upd.name])

    def test_failed_help_does_not_select_an_executable(self):
        old, release = '/tools/nsz', '/tools/nsz-cli-macos-arm64'
        with mock.patch.object(importlib.util, 'find_spec', return_value=None), mock.patch.object(shutil, 'which', side_effect=[old, release]), \
             mock.patch.object(subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 1, stdout='failed to parse --keys'),
                                                           subprocess.CompletedProcess([], 0, stdout='usage: nsz --keys KEYS')]):
            self.assertEqual(nsp.nsz_command({'PATH': '/tools'}), [release])

    def test_relative_path_executable_runs_in_conversion_directory(self):
        previous_cwd = Path.cwd(); self.addCleanup(os.chdir, previous_cwd); os.chdir(self.tmp)
        tools = self.tmp / 'tools'; tools.mkdir()
        exe = tools / 'nsz'
        exe.write_text('#!/bin/sh\nif [ "$1" = "--help" ]; then echo "usage: nsz --keys KEYS"; exit 0; fi\n'
                       '[ "$1" = "--keys" ] && [ -f "$2" ] || exit 1\nshift 2\n[ "$1" = "-D" ] && [ "$2" = "-o" ] || exit 1\n'
                       'out=$3; src=$4; name=${src##*/}; name=${name%.nsz}.nsp\nprintf "converted" > "$out/$name"\n')
        exe.chmod(0o755)
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        with mock.patch.object(importlib.util, 'find_spec', return_value=None), mock.patch.object(nsp.proc_group, 'run_parallel', REAL_RUN_PARALLEL):
            fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {'PATH': 'tools'})
        self.assertEqual(fam['base'].read_bytes(), b'converted')
        self.assertEqual(fam['updates'][0][1].read_bytes(), b'converted')


class ParallelNszAndAoc(unittest.TestCase):
    """Real proc_group.run_parallel execution for decompress_nsz and extract_aoc: concurrency, isolated cwd, deterministic output, and cleanup on failure."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.tmp)
        self.keys = self.tmp / 'prod.keys'; self.keys.write_text('test keys\n')

    def _write_stub(self, name, body):
        script = self.tmp / name
        script.write_text(f'#!{sys.executable}\n{body}')
        script.chmod(0o755)
        return script

    def test_decompress_nsz_parallel_speedup_and_isolation(self):
        tools = self.tmp / 'tools'; tools.mkdir()
        exe = tools / 'nsz'
        exe.write_text(
            f'#!{sys.executable}\n'
            'import os, pathlib, sys, time\n'
            'if "--help" in sys.argv:\n'
            '    print("usage: nsz --keys KEYS"); sys.exit(0)\n'
            'out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])\n'
            'src = pathlib.Path(sys.argv[-1])\n'
            'assert pathlib.Path.cwd().resolve() == out.resolve(), (pathlib.Path.cwd(), out)\n'
            'assert (out / "keys.txt").read_text() == "test keys\\n"\n'
            'scratch = out / "scratch.tmp"\n'
            'assert not scratch.exists(), "shared scratch dir"\n'
            'scratch.write_text(src.name)\n'
            'time.sleep(0.2)\n'
            'assert scratch.read_text() == src.name\n'
            'dst = out / (src.stem + ".nsp")\n'
            'dst.write_bytes(b"out:" + src.name.encode())\n'
        )
        exe.chmod(0o755)
        base = self.tmp / 'Base.nsz'; pfs0(base, [meta(APP), 'a.ncz'])
        u1 = self.tmp / 'Upd1.NSZ'; pfs0(u1, [meta(APP | 0x800, 65536), 'b.ncz'])
        d1 = self.tmp / 'Dlc1.nsz'; pfs0(d1, [meta(APP + 0x1001, 0), 'c.ncz'])
        d2 = self.tmp / 'Dlc2.NSZ'; pfs0(d2, [meta(APP + 0x1002, 0), 'd.ncz'])
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        prog = mock.Mock()
        t0 = time.monotonic()
        with mock.patch.object(nsp, 'PROG', prog), mock.patch.object(nsp, 'say', lambda m: None), \
             mock.patch.object(importlib.util, 'find_spec', return_value=None), \
             mock.patch.object(os, 'cpu_count', return_value=4):
            fam = nsp.decompress_nsz(self.tmp, app, fam, self.keys, {'PATH': str(tools)})
        dt = time.monotonic() - t0
        self.assertLess(dt, 0.7, f'expected parallel speedup over ~0.8s serial, took {dt:.3f}s')
        out = self.tmp / f'{APP:016X}_build' / 'nsp'
        self.assertFalse((out / 'partial').exists())
        self.assertEqual(fam['base'].read_bytes(), b'out:Base.nsz')
        self.assertEqual(fam['updates'][0][1].read_bytes(), b'out:Upd1.nsz')
        self.assertEqual({p.read_bytes() for _, _, p in fam['dlc']}, {b'out:Dlc1.nsz', b'out:Dlc2.nsz'})
        done_vals = [c.kwargs['done'] for c in prog.set.call_args_list if 'done' in c.kwargs]
        self.assertEqual(done_vals[-1], 4)

    def test_decompress_nsz_failure_reaps_siblings_and_cleans_partial(self):
        tools = self.tmp / 'tools'; tools.mkdir()
        pids_file = self.tmp / 'pids.txt'
        exe = tools / 'nsz'
        exe.write_text(
            f'#!{sys.executable}\n'
            'import os, pathlib, sys, time\n'
            'if "--help" in sys.argv:\n'
            '    print("usage: nsz --keys KEYS"); sys.exit(0)\n'
            'src = pathlib.Path(sys.argv[-1])\n'
            f'with open({str(pids_file)!r}, "a") as f: f.write(f"{{os.getpid()}}\\n")\n'
            'if "Fail" in src.name:\n'
            '    time.sleep(0.1)\n'
            '    print("boom on", src.name)\n'
            '    sys.exit(2)\n'
            'time.sleep(30)\n'
        )
        exe.chmod(0o755)
        base = self.tmp / 'Slow1.nsz'; pfs0(base, [meta(APP), 'a.ncz'])
        u1 = self.tmp / 'Fail.nsz'; pfs0(u1, [meta(APP | 0x800, 65536), 'b.ncz'])
        d1 = self.tmp / 'Slow2.nsz'; pfs0(d1, [meta(APP + 0x1001, 0), 'c.ncz'])
        app, fam = nsp.scan_nsps(self.tmp, fake_contents)
        prog = mock.Mock()
        with mock.patch.object(nsp, 'PROG', prog), mock.patch.object(nsp, 'say', lambda m: None), \
             mock.patch.object(importlib.util, 'find_spec', return_value=None), \
             mock.patch.object(os, 'cpu_count', return_value=4):
            with self.assertRaisesRegex(nsp.BuildError, r'nsz exit code 2 on Fail\.nsz'):
                nsp.decompress_nsz(self.tmp, app, fam, self.keys, {'PATH': str(tools)})
        prog.end.assert_called_with(ok=False)
        out = self.tmp / f'{APP:016X}_build' / 'nsp'
        self.assertFalse((out / 'partial').exists())
        self.assertEqual(sorted(p.name for p in out.iterdir()), [])
        for line in pids_file.read_text().splitlines():
            pid = int(line)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_extract_aoc_parallel_speedup_and_deterministic_say(self):
        nx = self._write_stub(
            'fake_nx.py',
            'import pathlib, sys, time\n'
            'out = pathlib.Path(sys.argv[4])\n'
            'tid = sys.argv[6]\n'
            'time.sleep(0.2)\n'
            'out.write_bytes(b"img:" + tid.encode())\n',
        )
        work, logs = self.tmp / 'work', self.tmp / 'logs'
        work.mkdir()
        dlcs = []
        for idx in (4, 1, 3, 2):
            p = self.tmp / f'dlc_{idx}.nsp'; p.write_bytes(f'dlc{idx}'.encode())
            dlcs.append((APP + 0x1000 + idx, 0, p))
        said, prog = [], mock.Mock()
        t0 = time.monotonic()
        with mock.patch.object(nsp, 'PROG', prog), mock.patch.object(nsp, 'say', said.append), \
             mock.patch.object(os, 'cpu_count', return_value=4):
            out = nsp.extract_aoc(nx, self.keys, REPO, work, APP, {'dlc': dlcs}, logs)
        dt = time.monotonic() - t0
        self.assertLess(dt, 0.7, f'expected parallel speedup over ~0.8s serial, took {dt:.3f}s')
        self.assertEqual(out, work / 'aoc')
        self.assertEqual(said, [f'DLC index {i}: dlc_{i}.nsp' for i in (1, 2, 3, 4)])
        for i in (1, 2, 3, 4):
            self.assertEqual((out / f'{i}.img').read_bytes(), f'img:{APP + 0x1000 + i:016x}'.encode())
        self.assertTrue((work / 'aoc.key').is_file())
        done_vals = [c.kwargs['done'] for c in prog.set.call_args_list if 'done' in c.kwargs]
        self.assertEqual(done_vals[-1], 4)

    def test_extract_aoc_failure_and_straggler_reporting(self):
        nx = self._write_stub(
            'fail_nx.py',
            'import sys\n'
            'print("bad nca header")\n'
            'sys.exit(3)\n',
        )
        work, logs = self.tmp / 'work', self.tmp / 'logs'
        work.mkdir()
        p = self.tmp / 'dlc_1.nsp'; p.write_bytes(b'dlc1')
        prog = mock.Mock()
        with mock.patch.object(nsp, 'PROG', prog), mock.patch.object(nsp, 'say', lambda m: None):
            with self.assertRaisesRegex(nsp.BuildError, r'nx_extract exit code 3 on DLC index 1 \(dlc_1\.nsp\)'):
                nsp.extract_aoc(nx, self.keys, REPO, work, APP, {'dlc': [(APP + 0x1001, 0, p)]}, logs)
        prog.end.assert_called_with(ok=False)
        self.assertTrue(any('bad nca header' in str(c) for c in prog.say.call_args_list))

        log = logs / 'aoc_1.log'; log.write_text('straggler log line\n')
        prog.reset_mock()
        def raise_straggler(items, *a, **k):
            raise nsp.proc_group.ParallelError(items[0], 0, [(1234, 'child')], 5.0, log)
        with mock.patch.object(nsp, 'PROG', prog), mock.patch.object(nsp, 'say', lambda m: None), \
             mock.patch.object(nsp.proc_group, 'run_parallel', side_effect=raise_straggler):
            with self.assertRaisesRegex(nsp.BuildError, r'child \(pid 1234\) still ran 5 s later'):
                nsp.extract_aoc(nx, self.keys, REPO, work, APP, {'dlc': [(APP + 0x1001, 0, p)]}, logs)
        prog.end.assert_called_with(ok=False)


if __name__ == '__main__':
    unittest.main()
