#!/usr/bin/env python3
# Unit tests of the Windows port's pure-Python parts: python win/tests/test_win.py
import lzma, os, plistlib, struct, subprocess, sys, tempfile, unittest, zipfile, zlib
from unittest import mock
from pathlib import Path

WIN = Path(__file__).resolve().parents[1]
REPO = WIN.parent
sys.path.insert(0, str(WIN))
sys.path.insert(0, str(WIN / 'sdk'))
import xcrun, build_app, extract_xip, toolchain


class Toolchain(unittest.TestCase):
    def test_metal_tool_prefers_inner_toolchain_over_wrapper_shim(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel in ('bin/metal.exe', 'metal/32022/bin/metal.exe', 'metal/32023/bin/metal.exe'):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b'')
            old = os.environ.get('NXW_METAL_TOOLS')
            os.environ['NXW_METAL_TOOLS'] = str(root)
            try:
                got = toolchain.metal_tool('iphoneos', 'metal')
            finally:
                if old is None: os.environ.pop('NXW_METAL_TOOLS', None)
                else: os.environ['NXW_METAL_TOOLS'] = old
            self.assertEqual(got, root / 'metal/32023/bin/metal.exe')


class Xcrun(unittest.TestCase):
    def test_ios_min_becomes_target(self):
        a = xcrun.metal_args('iphoneos', ['-c', '-mios-version-min=18.0', '-fmetal-math-mode=relaxed', 'x.metal', '-o', 'x.air'])
        i = a.index('-target')
        self.assertEqual(a[i + 1], 'air64-apple-ios18.0')
        self.assertNotIn('-mios-version-min=18.0', a)

    def test_macos_gets_default_target(self):
        a = xcrun.metal_args('macosx', ['-c', '-fpreserve-invariance', 'x.metal', '-o', 'x.air'])
        self.assertEqual(a[0], '-target')
        self.assertTrue(a[1].startswith('air64-apple-macos'))

    def test_version_query_untouched(self):
        self.assertEqual(xcrun.metal_args('iphoneos', ['--version']), ['--version'])


class Shim(unittest.TestCase):
    def run_mapped(self, code):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'), NXW_SHIM_TRACE='1')
        return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env)

    @unittest.skipUnless(os.name == 'nt', 'the shim is active on Windows only')
    def test_which_python3_and_cdll(self):
        r = self.run_mapped(
            'import subprocess, ctypes\n'
            'p = subprocess.run(["which", "python"], capture_output=True, text=True); print("which", p.returncode, bool(p.stdout.strip()))\n'
            'p = subprocess.run(["python3", "-c", "print(42)"], capture_output=True, text=True); print("py3", p.stdout.strip())\n'
            'print("clone", getattr(ctypes.CDLL(None), "clonefile", None))'
        )
        self.assertIn('which 0 True', r.stdout, r.stderr)
        self.assertIn('py3 42', r.stdout)
        self.assertIn('clone None', r.stdout)

    @unittest.skipUnless(os.name == 'nt', 'the shim is active on Windows only')
    def test_vfs3_zstd_uses_git_dll(self):
        r = self.run_mapped(
            'import ctypes, pathlib, sitecustomize, subprocess, tempfile\n'
            'from unittest.mock import patch\n'
            'with tempfile.TemporaryDirectory() as d:\n'
            '    dll = pathlib.Path(d) / "libzstd.dll"\n'
            '    dll.touch()\n'
            '    result = subprocess.CompletedProcess([], 0, d + "\\n")\n'
            '    with (patch("shutil.which", return_value="git.exe"),\n'
            '          patch.object(subprocess, "run", return_value=result) as run,\n'
            '          patch.object(sitecustomize, "_CDLL") as load):\n'
            '        ctypes.CDLL("libzstd.dylib")\n'
            '        assert run.call_args.args[0] == ["git.exe", "--exec-path"]\n'
            '        load.assert_called_once_with(dll)\n'
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(os.name == 'nt', 'the shim is active on Windows only')
    def test_xlate_and_build_ipa_mapping(self):
        r = self.run_mapped(
            'import sitecustomize, subprocess\n'
            'try: subprocess.run(["C:/r/dm/gfx/tools/dmsh_xlate_bin/dmsh_xlate", "--source-sha"], capture_output=True)\nexcept OSError: pass\n'
            'try: subprocess.run(["bash", "C:/r/dm/ios/tools/build_ipa.sh", "out.ipa"], capture_output=True)\nexcept OSError: pass\n'
        )
        # Uses native win/build/tools/dmsh_xlate/dmsh_xlate.exe when built, else falls back to dotnet dmsh_xlate.dll
        has_exe = "dmsh_xlate.exe', '--source-sha']" in r.stderr
        has_dll = "dmsh_xlate.dll', '--source-sha']" in r.stderr
        self.assertTrue(has_exe or has_dll, r.stderr)
        self.assertIn("build_app.py', 'out.ipa']", r.stderr)


@unittest.skipUnless(os.name == 'nt', 'Windows CRT pipe handling')
class Arm32Translation(unittest.TestCase):
    def test_thumb_records_are_binary(self):
        import shutil
        zig = shutil.which('zig') or WIN / 'build/tools/zig/ziglang/zig.exe'
        if not Path(zig).is_file():
            self.skipTest('requires the optional ARM32 Zig toolchain')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            exe = root / 'arm32_xlate.exe'
            subprocess.run([zig, 'cc', REPO / 'dm/tools/arm32_xlate.c', '-o', exe], check=True)
            text = struct.pack('<I', 0xe1a00000) * 8
            (root / 'in.bin').write_bytes(text)
            # PC 26 starts with the Windows text-mode EOF byte. Keep it and the following record.
            records = b''.join(struct.pack('<4I', pc, 0, 0, 0xe1a00000) for pc in (24, 26, 28))
            subprocess.run([exe, '--raw', root / 'in.bin', root / 'tr.bin', root / 'tr.idx', '--thumb'],
                           input=records, capture_output=True, check=True)
            entries = (root / 'tr.idx').read_bytes()[16 + len(text):]
            self.assertEqual([pc for pc, _ in struct.iter_unpack('<II', entries)], [25, 27, 29])


class HostSources(unittest.TestCase):
    def test_repeat_embed_keeps_normalized_paths_and_tracks_binary_changes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'main.fixups.tsv').write_text('# ARCH\t32\n', encoding='utf-8')
            for ext in ('bin', 'tr.bin', 'tr.idx'):
                (root / f'main.{ext}').write_bytes(bytes(16))
            modules = [('', root, root / 'RomFS', ['main'])]
            asm, _ = build_app.build_embed(root, modules)
            expected = asm.read_text(encoding='utf-8')
            self.assertIn((root / 'main.tr.bin').as_posix(), expected)
            os.utime(asm, (1000000000, 1000000000))
            old = asm.stat().st_mtime_ns
            build_app.build_embed(root, modules)
            self.assertEqual(asm.stat().st_mtime_ns, old)
            self.assertEqual(asm.read_text(encoding='utf-8'), expected)
            asm.write_text('stale output', encoding='utf-8')
            build_app.build_embed(root, modules)
            self.assertEqual(asm.read_text(encoding='utf-8'), expected)
            os.utime(asm, (1000000000, 1000000000))
            os.utime(root / 'main.tr.bin', (1000000000, 1000000000))
            build_app.build_embed(root, modules)
            self.assertGreater(asm.stat().st_mtime_ns, old)

    def test_module_sections_match_ios_loader(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            script = REPO / 'dm/ios/tools/gen_embed.py'
            asm = root / 'embed.S'
            fixups = root / 'main.fixups.tsv'
            fixups.write_text('# ARCH\t32\n', encoding='utf-8')
            for ext in ('bin', 'tr.bin', 'tr.idx'):
                (root / f'main.{ext}').write_bytes(bytes(16))
            flags = build_app.py(script, '--tag', 'p1', root, asm, 'main')
            text = asm.read_text(encoding='utf-8')
            self.assertEqual(flags, '-Wl,-segprot,__DMp1mainW,rw,rw')
            for section, ext in (('__TEXT,__dmp1maintr', 'tr.bin'), ('__DMp1mainW,__img', 'bin'), ('__DATA,__dmp1mainix', 'tr.idx')):
                part = text.split('.section ' + section)[1].split('.section')[0]
                self.assertIn(f'main.{ext}"', part)
                self.assertIn('.p2align 14', part)
            fixups.write_text('# TEXT_END 4000\n# PATCH_OFF c000\n# KEY_PAGE_OFF 8000\n# KEY_PAGE_SIZE 4000\n', encoding='utf-8')
            (root / 'main.patched.bin').write_bytes(bytes(0x10000))
            build_app.py(script, root, asm, 'main')
            text = asm.read_text(encoding='utf-8')
            self.assertIn('__TEXT,__dmmainx0', text)
            self.assertIn('__TEXT,__dmmainx1', text)
            self.assertNotIn('.tr.bin', text)

    def test_generated_host_headers(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(build_app, 'build_host_msl') as msl:
            profile = Path(d) / 'profile'
            build_app.build_host_headers('010051D00E3A4000', profile)
            self.assertTrue((profile / 'game_profile.h').is_file())
            bridges = (profile / 'arm32_bridges_gen.h').read_text(encoding='utf-8')
            self.assertIn('g_gen_bridges[]', bridges)
            self.assertIn('nvnProgramSetShaders', bridges)
            msl.assert_called_once()

    def test_matches_makefile(self):
        items, incs = build_app.host_sources(Path('gen/x'), Path('gen/msl'))
        files = [f for f, _, _ in items]
        names = {f.name for f in files}
        self.assertIn('main.c', names)
        self.assertIn('entry.S', names)
        self.assertIn('arm32_entry.S', names)
        self.assertIn('hle_arm32.c', names)
        self.assertIn('save_sync.c', names)
        self.assertIn('save_sync_apple.m', names)
        self.assertIn('session_events.c', names)
        self.assertIn('lan_discovery.m', names)
        self.assertIn('hle_ssl_apple.m', names)
        self.assertIn('Network', build_app.FRAMEWORKS_BASE)
        self.assertIn('Security', build_app.FRAMEWORKS_BASE)
        self.assertIn('Photos', build_app.FRAMEWORKS_BASE)
        self.assertNotIn('front_mac.m', names)
        self.assertNotIn('audio_input_mac.m', names)
        self.assertTrue(any(f.parent.name == 'nvn' for f in files))
        self.assertTrue(any('libvpx' in str(f) for f in files))
        self.assertTrue(any('dav1d' in str(f) for f in files))
        self.assertTrue(any('opus' in str(f) for f in files))
        self.assertIn('vk_spirv.cpp', names)
        self.assertIn('spirv_msl.cpp', names)
        self.assertTrue(any('spirv-cross' in str(f) for f in files))
        self.assertTrue(all(f.exists() for f in files))
        self.assertEqual(incs[0], (REPO / 'dm/gfx/nvn/include').resolve())


class Plist(unittest.TestCase):
    def test_keys(self):
        p = build_app.info_plist('org.nxnative.x', 'Game', '1.2.1', 'public.app-category.games', False, 'en-US', '27.3', '24C5049b', True)
        self.assertEqual(p['CFBundleExecutable'], 'DmIOS')
        self.assertEqual(p['MinimumOSVersion'], '26.0')
        self.assertIn('NSLocalNetworkUsageDescription', p)
        self.assertEqual(p['NSBonjourServices'], ['_http._tcp'])
        self.assertIn('NSPhotoLibraryAddUsageDescription', p)
        self.assertEqual(p['UIApplicationSceneManifest']['UISceneConfigurations']['UIWindowSceneSessionRoleApplication'][0]['UISceneDelegateClassName'], 'SceneDelegate')
        self.assertEqual(p['UIApplicationSceneManifest']['UISceneConfigurations']['UIWindowSceneSessionRoleExternalDisplayNonInteractive'][0]['UISceneDelegateClassName'], 'DmTVSceneDelegate')
        plistlib.dumps(p, fmt=plistlib.FMT_BINARY)


def odc(name, mode, data=b'', ino=1):
    n = name.encode() + b'\0'
    h = b'070707' + b'%06o' % 0 + b'%06o' % ino + b'%06o' % mode + b'%06o' % 0 * 2 + b'%06o' % 1 + b'%06o' % 0 + b'%011o' % 0 + b'%06o' % len(n) + b'%011o' % len(data)
    return h + n + data


class Xip(unittest.TestCase):
    @staticmethod
    def _build_xip(cpio):
        half = len(cpio) // 2
        body = b'pbzx' + struct.pack('>Q', 1 << 24)
        for part in (cpio[:half], cpio[half:]):
            c = lzma.compress(part, format=lzma.FORMAT_XZ)
            body += struct.pack('>QQ', 1 << 24, len(c)) + c
        toc = (f'<?xml version="1.0"?><xar><toc><file id="1"><name>Content</name><data><offset>0</offset><length>{len(body)}</length>'
               '<encoding style="application/octet-stream"/></data></file></toc></xar>').encode()
        tc_z = zlib.compress(toc)
        return b'xar!' + struct.pack('>HHQQI', 28, 1, len(tc_z), len(toc), 0) + tc_z + body

    def test_extracts_only_the_sdk(self):
        sdk = './Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/'
        cpio = (odc('./Xcode.app/Contents/Info.plist', 0o100644, b'skip me') + odc(sdk + 'iPhoneOS.sdk', 0o040755) +
                odc(sdk + 'iPhoneOS.sdk/SDKSettings.json', 0o100644, b'{"Version": "27.3"}', ino=7) +
                odc(sdk + 'iPhoneOS.sdk/usr/lib/libz.tbd', 0o120755, b'libz.1.tbd') + odc(sdk + 'iPhoneOS.sdk/usr/lib/libz.1.tbd', 0o100644, b'tbd', ino=8) +
                odc(sdk + 'iPhoneOS.sdk/usr/include/canary.h', 0o100644, b'NULLcanary' + b'\0' * 6, ino=9) +
                odc('./Xcode.app/Contents/Developer/Platforms/MacOSX.platform/x/canary.h', 0o100644, b'#define REAL 1\n\0', ino=9) +
                odc(sdk + 'iPhoneOS.sdk/F.framework/Versions/Current', 0o120755, b'A') + odc(sdk + 'iPhoneOS.sdk/F.framework/Headers', 0o120755, b'Versions/Current/Headers') +
                odc(sdk + 'iPhoneOS.sdk/F.framework/Versions/A/Headers/f.h', 0o100644, b'int f;', ino=10) +
                odc(sdk + 'iPhoneOS27.3.sdk', 0o120755, b'iPhoneOS.sdk') + odc('TRAILER!!!', 0))
        xip = self._build_xip(cpio)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'x.xip'; p.write_bytes(xip); out = Path(d) / 'out'
            with mock.patch.object(sys, 'argv', ['extract_xip.py', str(p), str(out)]):
                extract_xip.main()
            self.assertEqual((out / 'iPhoneOS.sdk/SDKSettings.json').read_bytes(), b'{"Version": "27.3"}')
            self.assertEqual((out / 'iPhoneOS.sdk/usr/lib/libz.tbd').read_bytes(), b'tbd')
            self.assertFalse((out / 'Info.plist').exists())
            self.assertFalse((out / 'iPhoneOS27.3.sdk').exists())
            self.assertEqual((out / 'iPhoneOS.sdk/usr/include/canary.h').read_bytes(), b'#define REAL 1\n\0')
            self.assertEqual((out / 'iPhoneOS.sdk/F.framework/Headers/f.h').read_bytes(), b'int f;')

    def test_rejects_path_traversal_and_symlink_escape(self):
        sdk = './Xcode.app/Contents/Developer/Platforms/iPhoneOS.platform/Developer/SDKs/'
        cpio = (
            odc(sdk + 'iPhoneOS.sdk', 0o040755, b'', ino=1) +
            odc(sdk + 'iPhoneOS.sdk/SDKSettings.json', 0o100644, b'{"Version": "27.3"}', ino=2) +
            odc(sdk + '../zipslip_canary.txt', 0o100644, b'zipslip-marker\n', ino=3) +
            odc(sdk + '../hardlink_canary.txt', 0o100644, b'NULLcanary' + b'\0' * 6, ino=4) +
            odc('./Xcode.app/Contents/Developer/Platforms/MacOSX.platform/x/carrier.txt', 0o100644, b'hardlink-marker\n', ino=4) +
            odc(sdk + 'iPhoneOS.sdk/leak_canary.txt', 0o120755, b'../../host_canary.txt', ino=5) +
            odc(sdk + '../escape_dir', 0o040755, b'', ino=6) +
            odc(sdk + '/abs_canary.txt', 0o100644, b'abs-marker\n', ino=7) +
            odc(sdk + '..\\win_canary.txt', 0o100644, b'win-marker\n', ino=8) +
            odc(sdk + 'C:drive_canary.txt', 0o100644, b'drive-marker\n', ino=9) +
            odc(sdk + 'iPhoneOS.sdk/root_link', 0o120755, b'..', ino=10) +
            odc(sdk + 'iPhoneOS.sdk/abs_link', 0o120755, b'/etc/passwd', ino=11) +
            odc(sdk + 'iPhoneOS.sdk/win_link', 0o120755, b'C:\\Windows\\win.ini', ino=12) +
            odc(sdk + 'iPhoneOS.sdk/F.framework/Other/up.h', 0o100644, b'int up;', ino=13) +
            odc(sdk + 'iPhoneOS.sdk/F.framework/Versions/A/Headers/up.h', 0o120755, b'../../../Other/up.h', ino=14) +
            odc(sdk + 'iPhoneOS27.3.sdk', 0o120755, b'iPhoneOS.sdk', ino=15) +
            odc('TRAILER!!!', 0, b'', ino=0)
        )
        xip = self._build_xip(cpio)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'host_canary.txt').write_bytes(b'host-secret\n')
            p = root / 'evil.xip'; p.write_bytes(xip); out = root / 'out'
            with mock.patch.object(sys, 'argv', ['extract_xip.py', str(p), str(out)]):
                extract_xip.main()
            self.assertFalse((root / 'zipslip_canary.txt').exists())
            self.assertFalse((root / 'hardlink_canary.txt').exists())
            self.assertFalse((root / 'escape_dir').exists())
            self.assertFalse((root / 'win_canary.txt').exists())
            self.assertFalse((out / 'abs_canary.txt').exists())
            self.assertFalse((out / 'C:drive_canary.txt').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/leak_canary.txt').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/root_link').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/abs_link').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/win_link').exists())
            self.assertFalse((out / 'iPhoneOS27.3.sdk').exists())
            self.assertEqual((out / 'iPhoneOS.sdk/SDKSettings.json').read_bytes(), b'{"Version": "27.3"}')
            self.assertEqual((out / 'iPhoneOS.sdk/F.framework/Versions/A/Headers/up.h').read_bytes(), b'int up;')

    def test_safe_child_and_materialize_reject_escaped_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            out = root / 'out'; (out / 'iPhoneOS.sdk').mkdir(parents=True)
            for bad in ('', '.', './', '/', '/etc/passwd', '//host/share', '\\foo', 'a\\..\\b',
                        'C:foo', 'C:/foo', 'C:\\foo', '../escape', 'iPhoneOS.sdk/../../escape', 'a\x00b'):
                self.assertIsNone(extract_xip.safe_child(out, bad), f'expected None for {bad!r}')
            self.assertEqual(extract_xip.safe_child(out, 'iPhoneOS.sdk/a/b'), (out / 'iPhoneOS.sdk/a/b').resolve())
            host_file = root / 'secret.txt'; host_file.write_bytes(b'secret')
            links = [
                ('../outside.txt', 'iPhoneOS.sdk/a'),
                ('iPhoneOS.sdk/to_root', '..'),
                ('iPhoneOS.sdk/to_host', '../../secret.txt'),
                ('iPhoneOS.sdk/to_win_drive', 'C:/secret.txt'),
                ('iPhoneOS.sdk/to_unc', '\\\\server\\share\\file'),
            ]
            if os.name != 'nt':
                (out / 'iPhoneOS.sdk/preexisting_escape').symlink_to(host_file)
                links.append(('iPhoneOS.sdk/via_symlink', 'preexisting_escape'))
            extract_xip.materialize(out, links)
            self.assertFalse((root / 'outside.txt').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/to_root').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/to_host').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/to_win_drive').exists())
            self.assertFalse((out / 'iPhoneOS.sdk/to_unc').exists())
            if os.name != 'nt':
                self.assertFalse((out / 'iPhoneOS.sdk/via_symlink').exists())


class PackIpa(unittest.TestCase):
    def test_exec_bit_on_windows(self):
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / 'DmIOS.app'; app.mkdir()
            (app / 'DmIOS').write_bytes(b'\xcf\xfa\xed\xfe')
            (app / 'Info.plist').write_bytes(b'x')
            ipa = Path(d) / 'a.ipa'
            subprocess.run([sys.executable, str(REPO / 'dm/ios/tools/pack_ipa.py'), str(ipa), '--exec', 'Payload/DmIOS.app/DmIOS', f'Payload/DmIOS.app={app}'], check=True, capture_output=True)
            with zipfile.ZipFile(ipa) as z:
                modes = {i.filename: i.external_attr >> 16 for i in z.infolist()}
            self.assertEqual(modes['Payload/DmIOS.app/DmIOS'] & 0o777, 0o755)
            self.assertEqual(modes['Payload/DmIOS.app/Info.plist'] & 0o777, 0o644 if os.name == 'nt' else modes['Payload/DmIOS.app/Info.plist'] & 0o777)

    def test_repeat_pack_replaces_existing_ipa_and_idx(self):
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / 'DmIOS.app'; app.mkdir()
            (app / 'DmIOS').write_bytes(b'\xcf\xfa\xed\xfe')
            (app / 'Info.plist').write_bytes(b'v1')
            ipa = Path(d) / 'a.ipa'
            cmd = [sys.executable, str(REPO / 'dm/ios/tools/pack_ipa.py'), str(ipa), '--exec', 'Payload/DmIOS.app/DmIOS', f'Payload/DmIOS.app={app}']
            subprocess.run(cmd, check=True, capture_output=True)
            self.assertTrue((Path(d) / 'a.ipa.idx').is_file())
            for env, content in ((None, b'v2-plain'), (dict(os.environ, PYTHONPATH=str(WIN / 'pyshim')), b'v3-shimmed')):
                (app / 'Info.plist').write_bytes(content)
                r = subprocess.run(cmd, capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                with zipfile.ZipFile(ipa) as z:
                    self.assertEqual(z.read('Payload/DmIOS.app/Info.plist'), content)


class ProbeMetalTT(unittest.TestCase):
    def test_probe_reports_unsupported_target_and_accepts_supported(self):
        orig_tool = build_app.tc.metal_tool
        orig_run = build_app.subprocess.run
        build_app.tc.metal_tool = lambda sdk, name: Path('metal-tt.exe')
        def fake_run(args, **kw):
            ver = args[args.index('-ios-version-min') + 1]
            if ver == '27.0':
                return subprocess.CompletedProcess(args, 1, '', "metal-tt.exe: Architectures not supported for deployment target 'iOS 27.0': 'applegpu_g18p'\n")
            return subprocess.CompletedProcess(args, 0, '', '')
        build_app.subprocess.run = fake_run
        try:
            self.assertIn("iOS 27.0", build_app.probe_metal_tt('g18p', '27.0'))
            self.assertIsNone(build_app.probe_metal_tt('g18p', '26.0'))
        finally:
            build_app.tc.metal_tool = orig_tool
            build_app.subprocess.run = orig_run


class ProcGroupWin(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows proc_group stop_all guard')
    def test_stop_all_on_windows(self):
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import proc_group
        g = proc_group.Group([sys.executable, '-c', 'import time; time.sleep(30)'], grace=1.0)
        try:
            proc_group.stop_all([g])
            self.assertTrue(g.done)
            self.assertIsNotNone(g.p.poll())
        finally:
            if g.p.poll() is None: g.p.kill(); g.p.wait()


class RomfsPosix(unittest.TestCase):
    def test_romfs_os_uses_posix_separators(self):
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import romfs
        with tempfile.TemporaryDirectory() as d:
            sub = Path(d) / 'Effect'
            sub.mkdir()
            f = sub / 'AncientBall.sesetlist'
            f.write_bytes(b'x')
            (Path(d) / 'Effect0').mkdir()
            (Path(d) / 'Effect0' / 'Other.bin').write_bytes(b'y')
            walked = sorted((romfs.os.path.join(dp, fn), romfs.os.path.relpath(romfs.os.path.join(dp, fn), d))
                            for dp, _, fs in romfs.os.walk(d) for fn in fs)
            self.assertEqual([r for _, r in walked], ['Effect/AncientBall.sesetlist', 'Effect0/Other.bin'])
            self.assertTrue(all('\\' not in p and '\\' not in r for p, r in walked))
            self.assertEqual(romfs.os.sep, '/')
            self.assertEqual(romfs.os.path.normpath('../../../Game/Shaders/Test.uexp'), '../../../Game/Shaders/Test.uexp')
            self.assertEqual(romfs.os.path.join(romfs.os.path.dirname('a/b/c'), 'd'), 'a/b/d')


class LinkFilelist(unittest.TestCase):
    def test_link_uses_filelist_for_many_objects(self):
        seen = {}
        orig_run = build_app.subprocess.run
        orig_rt = build_app.compat_rt_needed
        def fake_run(args, **kw):
            seen['args'] = list(args)
            i = args.index('-filelist')
            seen['filelist'] = Path(args[i + 2]).read_text(encoding='utf-8').splitlines()
            return subprocess.CompletedProcess(args, 0, '', '')
        build_app.subprocess.run = fake_run
        build_app.compat_rt_needed = lambda _: None
        try:
            objs = [Path(f'C:/Users/Test/Very Long Game Folder Name/build/obj/file_{i:03d}.o') for i in range(300)]
            build_app.link(Path('clang'), Path('sdk'), objs, ['Foundation', 'Metal'], ['-Wl,-sectcreate,a,b,c'], Path('DmIOS'))
        finally:
            build_app.subprocess.run = orig_run
            build_app.compat_rt_needed = orig_rt
        self.assertEqual(seen['filelist'], [str(o) for o in objs])
        self.assertIn('-lc++', seen['args'])
        self.assertLess(sum(len(a) + 1 for a in seen['args']), 4096)


class BuildAppUpstreamMirrors(unittest.TestCase):
    def test_info_plist_includes_bluetooth_usage_description(self):
        pl = build_app.info_plist(
            'org.nxnative.test', 'Test', '1.0', 'public.app-category.games',
            False, 'en-US', '26.0', '23A', False,
        )
        self.assertIn('NSBluetoothAlwaysUsageDescription', pl)
        self.assertTrue(pl['NSBluetoothAlwaysUsageDescription'])

    def test_copy_program_tables_prefers_gz_manifest_and_allows_missing_vk_shader_map(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            gd = root / 'profile'; gd.mkdir()
            patched = root / 'patched'; patched.mkdir()
            (patched / 'main.fixups.tsv').write_text('', encoding='utf-8')
            (patched / 'main.gates.tsv').write_text('', encoding='utf-8')
            (patched / 'main.cuts.tsv').write_text('', encoding='utf-8')
            (patched / 'main.obs.tsv').write_text('', encoding='utf-8')
            (gd / 'pso_manifest.tsv').write_text('old', encoding='utf-8')
            (gd / 'pso_manifest.tsv.gz').write_bytes(b'\x1f\x8bnew')
            vnacp = root / 'control.nacp'; vnacp.write_bytes(b'nacp')
            td = root / 'out'
            prof = type('Prof', (), {'dir': gd})()
            seen = {}
            orig_py = build_app.py
            def fake_py(*args, **kw):
                seen['py_args'] = args
                return 'ok'
            build_app.py = fake_py
            try:
                build_app.copy_program_tables('0100', prof, patched, vnacp, 'vulkan', td, {}, extra_patched=[root / 'p1'])
            finally:
                build_app.py = orig_py
            self.assertTrue((td / 'pso_manifest.tsv.gz').is_file())
            self.assertFalse((td / 'pso_manifest.tsv').exists())
            self.assertFalse((td / 'shader_map.tsv').exists())
            self.assertIn(root / 'p1', seen['py_args'])

    def test_region_skip_accepts_mac_only_kwarg(self):
        import ast
        src = (WIN / 'build_ipa_windows.py').read_text(encoding='utf-8')
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'region_skip')
        arg_names = [a.arg for a in fn.args.args]
        self.assertIn('mac_only', arg_names)


class DerivedProfileSymlink(unittest.TestCase):
    """Shader-only profiles use the original patches.py without copying or linking it."""
    CHILD = r'''
import importlib.util, sys, tempfile
from pathlib import Path
repo = Path(sys.argv[1]); sys.path.insert(0, str(repo / 'dm/games')); import game
spec = importlib.util.spec_from_file_location('build_ipa_from_nsp', repo / 'scripts/build_ipa_from_nsp.py')
up = importlib.util.module_from_spec(spec); sys.modules['build_ipa_from_nsp'] = up; spec.loader.exec_module(up)
sys.path.insert(0, str(repo / 'dm/tools')); import nacp, profile_guess; up.nacp, up.pg = nacp, profile_guess   # main() imports these before any step
def refuse(self, target, target_is_directory=False): raise AssertionError('unexpected symlink')
Path.symlink_to = refuse
with tempfile.TemporaryDirectory() as d:
    root = Path(d); src = root / 'repo' / '0100000000AB0000'; src.mkdir(parents=True)
    (src / 'game.tsv').write_text('title_id\t0100000000AB0000\nname\tTest\nmodules\tmain\n', encoding='utf-8')
    (src / 'patches.py').write_text('CUTS = {}\n', encoding='utf-8'); (src / 'README.md').write_text('note\n', encoding='utf-8')
    ver = root / 'v0'; ver.mkdir(); out = root / 'work' / 'profile' / '0100000000AB0000'
    up.derive_profile(game.Game(src), out, 'v0', ver, ['main'], shader_only=True)
    print('files', sorted(p.name for p in out.iterdir()))
'''

    def test_shader_only_profile_without_symlink_privilege(self):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'), PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
        r = subprocess.run([sys.executable, '-c', self.CHILD, str(REPO)], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("files ['README.md', 'game.tsv']", r.stdout, r.stderr[-2000:])


class AesShim(unittest.TestCase):
    CHILD = r'''
import ctypes, sys
sys.path.insert(0, sys.argv[1])
import aes
# NIST FIPS 197 C.1 (AES-128 ECB)
assert aes.decrypt(bytes.fromhex('000102030405060708090a0b0c0d0e0f'), bytes.fromhex('69c4e0d86a7b0430d8cdb78070b4c55a')) == bytes.fromhex('00112233445566778899aabbccddeeff')
# NIST FIPS 197 C.3 (AES-256 ECB)
assert aes.decrypt(bytes.fromhex('000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f'), bytes.fromhex('8ea2b7ca516745bfeafc49904b496089')) == bytes.fromhex('00112233445566778899aabbccddeeff')
# NIST SP 800-38A F.2.1 (AES-128 CBC, 2 blocks)
iv = bytes.fromhex('000102030405060708090a0b0c0d0e0f')
ct = bytes.fromhex('7649abac8119b246cee98e9b12e9197d5086cb9b507219ee95db113a917678b2')
pt = bytes.fromhex('6bc1bee22e409f96e93d7e117393172aae2d8a571e03ac9c9eb76fac45af8e51')
assert aes.decrypt(bytes.fromhex('2b7e151628aed2a6abf7158809cf4f3c'), ct, iv=iv) == pt
assert aes.decrypt(bytes.fromhex('000102030405060708090a0b0c0d0e0f'), b'') == b''
print('aes ok')
'''

    def test_aes_ecb_and_cbc_vectors(self):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'))
        if os.name != 'nt': env['NXW_LINUX'] = '1'
        r = subprocess.run([sys.executable, '-c', self.CHILD, str(REPO / 'dm/tools')], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn('aes ok', r.stdout)

    def test_cccrypt_posix_openssl_dispatch(self):
        code = r'''
import ctypes, os
cc = ctypes.CDLL('/usr/lib/libSystem.B.dylib').CCCrypt
calls = []
class FakeLib:
    EVP_aes_256_cbc = staticmethod(lambda: 0x1234)
    def EVP_CIPHER_CTX_new(self): return 0x5678
    def EVP_CIPHER_CTX_free(self, ctx): calls.append(('free', ctx))
    def EVP_CipherInit_ex(self, ctx, cipher, eng, key, iv, enc):
        calls.append(('init', cipher, len(key), len(iv), enc)); return 1
    def EVP_CIPHER_CTX_set_padding(self, ctx, pad):
        calls.append(('pad', pad)); return 1
    def EVP_CipherUpdate(self, ctx, out, outl, src, srclen):
        ctypes.memmove(out, b'P' * srclen, srclen); outl._obj.value = srclen; return 1
    def EVP_CipherFinal_ex(self, ctx, out, outl):
        outl._obj.value = 0; return 1
cc._load_libcrypto = lambda: FakeLib()
orig_name = os.name
try:
    os.name = 'posix'
    out, moved = ctypes.create_string_buffer(16), ctypes.c_size_t()
    rc = cc(1, 0, 0, b'K' * 32, 32, b'I' * 16, b'C' * 16, 16, out, 16, ctypes.byref(moved))
finally:
    os.name = orig_name
assert rc == 0 and moved.value == 16 and out.raw == b'P' * 16
assert ('init', 0x1234, 32, 16, 0) in calls and ('pad', 0) in calls and ('free', 0x5678) in calls
print('openssl ok')
'''
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'))
        if os.name != 'nt': env['NXW_LINUX'] = '1'
        r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn('openssl ok', r.stdout)


class Mods(unittest.TestCase):
    def test_parse_ips_and_ips32(self):
        import mods
        ips = b'PATCH' + b'\x00\x01\x20' + b'\x00\x04' + b'\x1f\x20\x03\xd5' + b'\x00\x02\x00' + b'\x00\x00' + b'\x00\x03\xaa' + b'EOF'
        self.assertEqual(mods.parse_ips(ips), [(0x120, b'\x1f\x20\x03\xd5'), (0x200, b'\xaa\xaa\xaa')])
        ips32 = b'IPS32' + b'\x00\x01\x00\x04' + b'\x00\x02' + b'\xde\xad' + b'EEOF'
        self.assertEqual(mods.parse_ips(ips32), [(0x10004, b'\xde\xad')])
        with self.assertRaises(ValueError):
            mods.parse_ips(b'NOPE!')

    def test_parse_pchtxt(self):
        import mods
        text = '''
@nsobid-AABBCCDD11223344
@flag offset_shift 0x100
@enabled
00000010 1F2003D5 // nop
00000020 "hi"
@disabled
00000030 DEADBEEF
@stop
00000040 CAFEBABE
'''
        groups = mods.parse_pchtxt(text)
        self.assertEqual(groups, [('aabbccdd11223344', [(0x110, bytes.fromhex('1f2003d5')), (0x120, b'hi\0')])])

    def test_find_and_overlay_romfs(self):
        import mods
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            romfs = root / 'romfs'; (romfs / 'data').mkdir(parents=True)
            (romfs / 'data/a.bin').write_bytes(b'base-a')
            (romfs / 'data/b.bin').write_bytes(b'base-b')
            mroot = root / 'mods'
            (mroot / '01_mod/exefs').mkdir(parents=True)
            (mroot / '01_mod/exefs/aabb.ips').write_bytes(b'PATCHEOF')
            (mroot / '01_mod/romfs/data').mkdir(parents=True)
            (mroot / '01_mod/romfs/data/a.bin').write_bytes(b'mod1-a')
            (mroot / '02_mod/romfs/data').mkdir(parents=True)
            (mroot / '02_mod/romfs/data/a.bin').write_bytes(b'mod2-a')
            (mroot / '02_mod/romfs/data/c.bin').write_bytes(b'mod2-c')
            patches, rdirs = mods.find(mroot)
            self.assertEqual([p.name for p in patches], ['aabb.ips'])
            self.assertEqual(len(rdirs), 2)
            out = root / 'merged'
            logs = []
            mods.overlay_romfs(romfs, rdirs, out, log=logs.append)
            self.assertEqual((out / 'data/a.bin').read_bytes(), b'mod2-a')
            self.assertEqual((out / 'data/b.bin').read_bytes(), b'base-b')
            self.assertEqual((out / 'data/c.bin').read_bytes(), b'mod2-c')
            # Second call reuses the stamped folder
            logs.clear()
            mods.overlay_romfs(romfs, rdirs, out, log=logs.append)
            self.assertTrue(any('reusing' in m for m in logs))

    def test_overlay_romfs_image_replaces_and_adds(self):
        import mods
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import romfs_image
        def _read_entry(img, idx, path):
            isdir, off, sz = idx[path]
            self.assertFalse(isdir)
            with open(img, 'rb') as f:
                f.seek(off)
                return f.read(sz)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            base_dir = root / 'base'; (base_dir / 'Data').mkdir(parents=True)
            (base_dir / 'Data/a.bin').write_bytes(b'orig-aaaa')
            (base_dir / 'Data/b.bin').write_bytes(b'orig-bbbb')
            src_img = root / 'RomFS.img'
            romfs_image.pack(base_dir, src_img)

            m1 = root / 'mods/01_first/romfs'; (m1 / 'data').mkdir(parents=True)
            (m1 / 'data/a.bin').write_bytes(b'mod1-a')
            m2 = root / 'mods/02_second/romfs'; (m2 / 'data').mkdir(parents=True); (m2 / 'Extra').mkdir(parents=True)
            (m2 / 'data/a.bin').write_bytes(b'mod2-longer-replacement!')
            (m2 / 'Extra/new.txt').write_bytes(b'brand-new-file')

            dst_img = root / 'RomFS.mods.img'
            logs = []
            mods.overlay_romfs_image(src_img, [m1, m2], dst_img, log=logs.append)
            self.assertTrue(dst_img.is_file())
            idx = romfs_image.read_index(dst_img)
            self.assertEqual(_read_entry(dst_img, idx, 'Data/a.bin'), b'mod2-longer-replacement!')
            self.assertEqual(_read_entry(dst_img, idx, 'Data/b.bin'), b'orig-bbbb')
            self.assertEqual(_read_entry(dst_img, idx, 'Extra/new.txt'), b'brand-new-file')

            # Second call reuses the stamped image
            logs.clear()
            mods.overlay_romfs_image(src_img, [m1, m2], dst_img, log=logs.append)
            self.assertTrue(any('reusing' in m for m in logs))

            # Changing a mod file invalidates the stamp and rebuilds
            (m2 / 'Extra/new.txt').write_bytes(b'updated-new-file!')
            logs.clear()
            mods.overlay_romfs_image(src_img, [m1, m2], dst_img, log=logs.append)
            self.assertFalse(any('reusing' in m for m in logs))
            idx2 = romfs_image.read_index(dst_img)
            self.assertEqual(_read_entry(dst_img, idx2, 'Extra/new.txt'), b'updated-new-file!')


class UpstreamParity(unittest.TestCase):
    def _shim_env(self):
        env = dict(os.environ, PYTHONPATH=str(WIN / 'pyshim'))
        if os.name != 'nt':
            env['NXW_LINUX'] = '1'
        return env

    def test_hook_signatures_match_build_ipa_from_nsp(self):
        code = f"""
import importlib.util, inspect, sys
from pathlib import Path
sys.path.insert(0, {str(WIN)!r})
import build_ipa_windows as biw
spec = importlib.util.spec_from_file_location('_up_sig_check', {str(REPO / 'scripts/build_ipa_from_nsp.py')!r})
up = importlib.util.module_from_spec(spec)
spec.loader.exec_module(up)
hooked = (
    'build_shaders', 'check_prereqs', 'find_nx_extract', 'patch_files',
    'rewrite', 'packed_romfs', 'heap_check', 'region_check', 'toolchain',
    'capture_glslc', 'build_mac_host', 'capture_shaders', 'can_clone',
    'apple_silicon', 'translator_key',
)
orig_sigs = {{name: inspect.signature(getattr(up, name)) for name in hooked}}
biw.install_hooks(up, repo=Path({str(REPO)!r}), xl_exe=Path('dmsh_xlate'), nx_exe=Path('nx_extract'))
for name, orig_sig in orig_sigs.items():
    new_sig = inspect.signature(getattr(up, name))
    o_spec = [(p.name, p.kind, p.default is not inspect.Parameter.empty) for p in orig_sig.parameters.values()]
    n_spec = [(p.name, p.kind, p.default is not inspect.Parameter.empty) for p in new_sig.parameters.values()]
    assert n_spec == o_spec, f'hook signature drift on {{name}}: upstream={{orig_sig}}, win={{new_sig}}'
print('signatures ok')
"""
        r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=self._shim_env())
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn('signatures ok', r.stdout)

    def test_launcher_exports_all_swift_cdecl_symbols(self):
        import re
        cdecl_re = re.compile(r'@_cdecl\("([^"]+)"\)')
        swift_syms = set()
        for sf in sorted((REPO / 'dm/ios/Sources').glob('*.swift')):
            swift_syms.update(cdecl_re.findall(sf.read_text(encoding='utf-8')))
        self.assertTrue(swift_syms, 'expected @_cdecl symbols in dm/ios/Sources/*.swift')
        launcher_m = (WIN / 'ios/Launcher.m').read_text(encoding='utf-8')
        for sym in sorted(swift_syms):
            self.assertRegex(launcher_m, rf'\b{re.escape(sym)}\s*\(', f'win/ios/Launcher.m missing @_cdecl symbol {sym}')

    def test_launcher_dynamic_type_and_adaptive_layout(self):
        launcher_m = (WIN / 'ios/Launcher.m').read_text(encoding='utf-8')
        # Dynamic Type scaling and UIFontMetrics
        self.assertIn('adjustsFontForContentSizeCategory = YES', launcher_m)
        self.assertIn('UIFontMetrics metricsForTextStyle:UIFontTextStyleBody', launcher_m)
        self.assertIn('scaled_bold_font(UIFontTextStyleTitle3)', launcher_m)
        self.assertNotIn('cfg.attributedTitle = [[NSAttributedString alloc] initWithString:@"Play"', launcher_m)
        # Adaptive DmLauncherVC layout and scroll view
        self.assertIn('UIScrollView *cardScroll = [UIScrollView new]', launcher_m)
        self.assertIn('UITraitHorizontalSizeClass.class', launcher_m)
        self.assertIn('UITraitPreferredContentSizeCategory.class', launcher_m)
        self.assertIn('@available(iOS 17.0, *)', launcher_m)
        self.assertIn('traitCollectionDidChange:', launcher_m)
        self.assertIn('UIContentSizeCategoryIsAccessibilityCategory(', launcher_m)
        self.assertIn('playPrefW.priority = UILayoutPriorityDefaultHigh', launcher_m)
        # Accessible touch targets (>= 44pt, no zero insets)
        self.assertNotIn('NSDirectionalEdgeInsetsZero', launcher_m)
        self.assertIn('heightAnchor constraintGreaterThanOrEqualToConstant:44', launcher_m)
        self.assertIn('widthAnchor constraintGreaterThanOrEqualToConstant:44', launcher_m)
        # Shared accessibility row stacking helper in DmSettingsVC
        self.assertIn('configureRowInContentView:', launcher_m)
        self.assertIn('overrideUserInterfaceStyle = UIUserInterfaceStyleDark', launcher_m)

    def test_info_plist_matches_project_yml(self):
        import re, build_app
        yml_lines = (REPO / 'dm/ios/project.yml').read_text(encoding='utf-8').splitlines()
        in_props = False
        prop_keys = []
        for ln in yml_lines:
            if re.match(r'^      properties:\s*$', ln):
                in_props = True
                continue
            if in_props:
                if re.match(r'^    \S', ln) or re.match(r'^      \S', ln) and not ln.startswith('        '):
                    break
                m = re.match(r'^        ([A-Za-z0-9_~]+):', ln)
                if m:
                    prop_keys.append(m.group(1))
        self.assertTrue(prop_keys, 'failed to parse info.properties keys from dm/ios/project.yml')
        pl = build_app.info_plist('org.nxnative.test', 'Test', '1.0', 'public.app-category.games', True, 'en-US', '27.3', '24C5049b', True)
        for k in prop_keys:
            self.assertIn(k, pl, f'win/build_app.py info_plist missing dm/ios/project.yml key {k}')

    def test_mods_wiring_discover_and_packed_romfs(self):
        import build_ipa_windows as biw
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            nsp = root / 'game_nxw'; nsp.mkdir()
            (root / 'mods/my_mod/romfs').mkdir(parents=True)
            (root / 'mods/my_mod/romfs/hello.txt').write_bytes(b'modded!')
            prev = os.environ.pop('NXW_MODS_DIR', None)
            try:
                found = biw._discover_mods_dir(['-k', 'prod.keys', str(nsp)])
                self.assertEqual(found, (root / 'mods').resolve())
            finally:
                if prev is not None: os.environ['NXW_MODS_DIR'] = prev

            code = f"""
import importlib.util, sys
from pathlib import Path
sys.path.insert(0, {str(WIN)!r})
sys.path.insert(0, {str(REPO / 'dm/tools')!r})
import build_ipa_windows as biw, romfs_image
root = Path({str(root)!r})
base_dir = root / 'base'; base_dir.mkdir()
(base_dir / 'hello.txt').write_bytes(b'stock')
game_dir = root / 'v0'; game_dir.mkdir()
romfs_image.pack(base_dir, game_dir / 'RomFS.img')
spec = importlib.util.spec_from_file_location('_up_mods_check', {str(REPO / 'scripts/build_ipa_from_nsp.py')!r})
up = importlib.util.module_from_spec(spec)
spec.loader.exec_module(up)
up.say = lambda *_a, **_kw: None
biw.install_hooks(up, repo=Path({str(REPO)!r}), mods_dir=root / 'mods')
out_rfs = up.packed_romfs(Path({str(REPO)!r}), game_dir, 0x0100000000000000, trinity_overlay=None)
assert (out_rfs / 'hello.txt').read_bytes() == b'modded!'
print('packed_romfs mods ok')
"""
            r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=self._shim_env())
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertIn('packed_romfs mods ok', r.stdout)


class SharedObjCache(unittest.TestCase):
    def test_shareable_classification_and_write_if_changed(self):
        import build_app
        with tempfile.TemporaryDirectory() as d:
            gen = Path(d) / 'Gen'; (gen / 'profile').mkdir(parents=True)
            vpx_c = REPO / 'dm/third_party/libvpx/vp8/vp8_dx_iface.c'
            host_c = REPO / 'dm/host/main.c'
            embed_s = gen / 'embed.S'
            self.assertTrue(build_app._is_shareable_item(vpx_c, [REPO / 'dm/third_party/libvpx'], (gen,)))
            self.assertFalse(build_app._is_shareable_item(host_c, [gen / 'profile', REPO / 'dm/host'], (gen,)))
            self.assertFalse(build_app._is_shareable_item(embed_s, [REPO / 'dm/host'], (gen,)))

            hdr = gen / 'profile/game_profile.h'
            self.assertTrue(build_app._write_if_changed(hdr, '#define X 1\n'))
            mt1 = hdr.stat().st_mtime_ns
            self.assertFalse(build_app._write_if_changed(hdr, '#define X 1\n'))
            self.assertEqual(hdr.stat().st_mtime_ns, mt1)
            self.assertTrue(build_app._write_if_changed(hdr, '#define X 2\n'))


class DoctorAndGui(unittest.TestCase):
    def test_doctor_reports_optional_unicorn(self):
        import doctor
        rows = doctor.checks()
        uni = [r for r in rows if 'unicorn' in r['name']]
        self.assertEqual(len(uni), 1)
        self.assertFalse(uni[0]['required'])

    def test_gui_build_cli_args(self):
        import importlib.util
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader('_nxw_gui_mod', str(WIN / 'gui.pyw'))
        spec = importlib.util.spec_from_loader('_nxw_gui_mod', loader)
        gui = importlib.util.module_from_spec(spec)
        loader.exec_module(gui)
        cmd = gui.build_cli_args(
            'D:/Games/Test', keys='D:/keys/prod.keys', out='D:/out.ipa', split=True, iml=False,
            app_name='My Game', lang='ja', bundle_id='org.me.game', show_fps=False,
            icon='D:/icon.png', mods_dir='D:/Games/Test/mods', pso_ios_min='26.0', clean_obj=True,
        )
        for tok in ('-k', 'D:/keys/prod.keys', '-o', 'D:/out.ipa', '--romfs', 'separate',
                    '--no-entitlements', '--app-name', 'My Game', '-l', 'ja', '--bundle-id', 'org.me.game',
                    '--no-show-fps', '--icon', 'D:/icon.png', '--mods', 'D:/Games/Test/mods',
                    '--pso-ios-min', '26.0', '--clean-obj'):
            self.assertIn(tok, cmd)
        cap = gui.parse_capture_ipa(
            '[RED] this game compiles shaders only at run time; capture them on your iPhone: '
            '1) Sideload C:\\Users\\Sam\\Documents\\Well Dweller\\WellDweller-capture.ipa and run until the title screen, wait a minute. '
            '2) Copy "On My iPhone > Well Dweller (capture) > gl_capture" to C:\\Users\\Sam\\Documents\\Well Dweller. 3) Run the build again.'
        )
        self.assertEqual(cap, (
            r'C:\Users\Sam\Documents\Well Dweller\WellDweller-capture.ipa',
            'On My iPhone > Well Dweller (capture) > gl_capture',
            r'C:\Users\Sam\Documents\Well Dweller',
        ))
        self.assertIsNone(gui.parse_capture_ipa('[RED] unrelated failure'))

    def test_love_shaders_reads_zbic_nso_via_canonical_loader(self):
        import love_shaders, zbic
        # Build a minimal valid ZBIC-compressed NSO0 (flag bit 7 + segment 0/1/2 compressed bits)
        seg0 = b'\x1f\x20\x03\xd5' * (0x1000 // 4)
        seg1 = b'not-a-love-game\0' + b'\0' * (0x1000 - 16)
        seg2 = b'\0' * 0x1000
        c0 = zbic.compress(seg0)
        c1 = zbic.compress(seg1)
        c2 = zbic.compress(seg2)
        hdr = bytearray(0x100)
        hdr[0:4] = b'NSO0'
        struct.pack_into('<I', hdr, 0x0c, (1 << 7) | 0b111)   # ZBIC + all 3 segments compressed
        fo0 = 0x100
        fo1 = fo0 + len(c0)
        fo2 = fo1 + len(c1)
        struct.pack_into('<III', hdr, 0x10, fo0, 0x0000, len(seg0))
        struct.pack_into('<III', hdr, 0x20, fo1, 0x1000, len(seg1))
        struct.pack_into('<III', hdr, 0x30, fo2, 0x2000, len(seg2))
        struct.pack_into('<III', hdr, 0x60, len(c0), len(c1), len(c2))
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'main'
            p.write_bytes(bytes(hdr) + c0 + c1 + c2)
            img = love_shaders.nso_image(p)
            self.assertEqual(len(img), 0x3000)
            self.assertIn(b'not-a-love-game', img)
            self.assertFalse(love_shaders.is_love(p))


class SdkAutoCuts(unittest.TestCase):
    def _synth_sdk(self, sym_name=b'_ZN2nn2os6detail20AddressRegionManagerC2Ev', include_align=True):
        img = bytearray(0x2000)
        # MOD0 header at 0x80, pointer at offset 4
        struct.pack_into('<I', img, 4, 0x80)
        struct.pack_into('<4si', img, 0x80, b'MOD0', 0x100 - 0x80)
        # Dynamic table at 0x100: DT_SYMTAB (6) -> 0x200, DT_STRTAB (5) -> 0x230, DT_NULL (0)
        struct.pack_into('<qQqQqQ', img, 0x100, 6, 0x200, 5, 0x230, 0, 0)
        # Strtab at 0x230: \0 + sym_name + \0
        img[0x231:0x231 + len(sym_name)] = sym_name
        # Symtab at 0x200: null sym (24 bytes), then sym #1 at 0x218 pointing to 0x400 (size 0x40)
        struct.pack_into('<IBBHQQ', img, 0x218, 1, 0, 0, 1, 0x400, 0x40)
        # Constructor at 0x400: two #0x3fe00000 loads (mov w8, #0x3fe00000; orr w9, wzr, #0x3fe00000)
        img[0x404:0x408] = bytes.fromhex('08fca752')
        img[0x410:0x414] = bytes.fromhex('e9230b32')
        if include_align:
            # AllocateAddressRegion snippet at 0x450:
            # mov w8, #0x2000000  (0x52a04008)
            # lsr x9, x0, #30     (0xd35efc09)
            # mov w10, #0x40000000 (0x52a8000a)
            struct.pack_into('<III', img, 0x450, 0x52a04008, 0xd35efc09, 0x52a8000a)
        return bytes(img)

    def test_finds_node_area_and_alignment_cuts(self):
        import sdk_auto_cuts
        cuts = sdk_auto_cuts.find(self._synth_sdk(), 0x1000, log=lambda _: None)
        self.assertEqual(len(cuts), 3)
        self.assertEqual((cuts[0][0], cuts[0][1], cuts[0][2]), (0x404, '08fca752', '087ca052'))
        self.assertEqual((cuts[1][0], cuts[1][1], cuts[1][2]), (0x410, 'e9230b32', '097ca052'))
        self.assertEqual((cuts[2][0], cuts[2][1], cuts[2][2]), (0x458, '0a00a852', '0a40a052'))

    def test_skips_when_symbol_missing(self):
        import sdk_auto_cuts
        cuts = sdk_auto_cuts.find(self._synth_sdk(sym_name=b'_ZN2nn2os5OtherEv'), 0x1000, log=lambda _: None)
        self.assertEqual(cuts, [])


class EmuHelpers(unittest.TestCase):
    def test_oodle_and_glslc_helpers(self):
        try:
            import oodle_emu, glslc_emu
        except ImportError as e:
            self.skipTest(f'unicorn not installed: {e}')
        self.assertEqual(oodle_emu.func_start([0x100, 0x200, 0x350], 0x240), 0x200)
        self.assertEqual(oodle_emu.func_next([0x100, 0x200, 0x350], 0x200, 0x500), 0x350)
        self.assertEqual(oodle_emu.func_next([0x100, 0x200, 0x350], 0x350, 0x500), 0x500)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            exefs = root / 'extract/v0/ExeFS'; exefs.mkdir(parents=True)
            (exefs / 'main').write_bytes(b'NSO0')
            patched = root / 'patched_v0'; patched.mkdir()
            self.assertEqual(oodle_emu.exefs_for(patched), exefs.resolve())
            self.assertIsNone(glslc_emu.glslc_module(exefs))
        self.assertEqual(glslc_emu.fnv(b''), 0xcbf29ce484222325)
        self.assertEqual(glslc_emu.fnv(b'foobar'), 0x85944171f73967e8)


class WinSpawnShaderPool(unittest.TestCase):
    def test_prewarm_only_for_large_or_full_ios_compiles(self):
        import dmsh_win_pool as pool
        ios, pch = mock.Mock(DEPTH=['-depth']), mock.Mock()
        ios.tools.return_value = (['metal', '-c'], ['metallib'])
        with mock.patch.dict(sys.modules, ios_metal=ios, dmsh_pch=pch), \
                mock.patch.object(sys, 'path', sys.path.copy()), \
                mock.patch.dict(os.environ, {'IOSOUT': 'out'}, clear=True), \
                mock.patch.object(pool.cf, 'ThreadPoolExecutor') as executor:
            for args, env in [(['key'], {}), ([], {'DMSH_PCH': '0'}),
                              ([], {'DMSH_SOURCE_ONLY': '1'}), ([], {'IOSOUT': ''}),
                              ([], {'DMSH_PROCS': '0'})]:
                with mock.patch.object(sys, 'argv', ['build', 'pkg', 'cache', *args]), \
                        mock.patch.dict(os.environ, env):
                    pool.prewarm_ios()
            executor.assert_not_called()
            with mock.patch.object(sys, 'argv', ['build', 'pkg', 'cache']):
                pool.prewarm_ios()
            executor.return_value.submit.assert_called_once_with(pch.header, ['metal', '-c', '-depth'])
            executor.return_value.shutdown.assert_called_once_with(wait=False)

    def test_worker_definitions_have_all_their_build_inputs(self):
        # Check the real driver's dependency tree without running its top
        # level (which validates the tools and removes old shader outputs).
        import builtins, dis, marshal, types
        import dmsh_win_pool as pool
        code = marshal.loads(pool._worker_code(str(REPO / 'dm/gfx/tools/dmsh_build.py')))
        defs = {c.co_name: c for c in code.co_consts if isinstance(c, types.CodeType)}
        defined = {i.argval for i in dis.get_instructions(code) if i.opname == 'STORE_NAME'}
        self.assertFalse(defined.intersection(pool._WORKER_GLOBALS))

        def dependencies(c):
            names = {i.argval for i in dis.get_instructions(c) if i.opname == 'LOAD_GLOBAL'}
            for child in c.co_consts:
                if isinstance(child, types.CodeType):
                    names.update(dependencies(child))
            return names

        seen, pending = set(), {'fin_worker', 'mac_compile', 'SourceOutputs'}
        while pending:
            name = pending.pop()
            seen.add(name)
            if name in defs:
                pending.update(dependencies(defs[name]) - seen)
        local = {'STORE', 'MTL', 'ios_metal', 'OLD_IMAGE', 'PRE_STATS', 'VIN_STATS', 'PULL_STATS',
                 'SIDE_STATS', 'BF_STATS', 'COUNTERS', 'DONE', 'PROGRESS', '_prog', '_prog_step',
                 'keys', 'NMISS', 'packs', 'packs_lock', 'jobs', 'c1s', 'xerr'}
        self.assertEqual(seen - defined - local - set(pool._WORKER_GLOBALS) - set(dir(builtins)), set())

    def test_batch_keeps_metal_parallel_and_restores_mesh_concurrency(self):
        import dmsh_win_pool as pool
        state = {'NJ': 12, 'BATCH': 48}
        workers = pool._WinSpawnPool(8, state)
        self.assertEqual((state['BATCH'], state['NJ'], workers._max_workers), (48, 3, 8))
        workers.shutdown()
        self.assertEqual(state['NJ'], 12)

    @unittest.skipUnless(os.name == 'nt', 'Windows Vulkan SDK')
    def test_cross_dll_matches_cli_and_declines_unknown_options(self):
        import dmsh_win_pool as pool
        exe = toolchain.tool_on_path('spirv-cross')
        glsl = toolchain.tool_on_path('glslangValidator') or toolchain.tool_on_path('glslang')
        if not exe or not glsl: self.skipTest('Vulkan SDK not installed')
        flags = ['--msl', '--msl-version', '30200', '--msl-argument-buffers',
                 '--msl-texture-buffer-native', '--msl-pad-fragment-output']
        self.assertIsNone(pool._cross_library(exe, flags + ['--flip-vert-y']))
        library = pool._cross_library(exe, flags)
        if not library: self.skipTest('Matching SPIRV-Cross DLL unavailable')
        def cli(spv, output):
            return subprocess.run([exe, *flags, spv, '--output', output], capture_output=True, text=True)
        original = mock.Mock(side_effect=cli)
        self.assertIs(pool._cross_msl((library[0], b'other revision'), original), original)
        cross = pool._cross_msl(library, original)
        with tempfile.TemporaryDirectory() as d:
            src, spv, out, ref = [Path(d) / n for n in ('shader.frag', 'a.spv', 'out.metal', 'ref.metal')]
            for value in (1, 2):
                src.write_text(f'#version 450\nlayout(location=0) out vec4 c; void main(){{c=vec4({value}.0);}}')
                subprocess.run([glsl, '-V', src, '-o', spv], check=True, capture_output=True)
                self.assertEqual(cli(spv, ref).returncode, 0)
                self.assertEqual(cross(spv, out).returncode, 0)
                self.assertEqual(out.read_text(), ref.read_text())
            original.assert_called_once()  # first output proved the DLL and CLI agree
            spv.write_bytes(b'bad')
            self.assertNotEqual(cross(spv, out).returncode, 0)
            self.assertEqual(original.call_count, 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows-only spawn shader pool')
    def test_served_remote_tcp_roundtrip(self):
        if 'fcntl' not in sys.modules:
            import importlib.util as _iu
            _sp = _iu.spec_from_file_location('_nxw_shim_test', WIN / 'pyshim/sitecustomize.py')
            _sp.loader.exec_module(_iu.module_from_spec(_sp))
        sys.path.insert(0, str(REPO / 'dm/tools'))
        import shader_cache
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / 'cas.db'
            store = shader_cache.Store(db)
            served = shader_cache.Served(store, 2)
            try:
                r1 = shader_cache.Remote.connect(served.connect_info())
                r2 = shader_cache.BufferedRemote.connect(served.connect_info())
                try:
                    r1.put('metallib/ios/a.metallib', b'MTLB' + b'x' * 200)
                    self.assertTrue(r2.has('metallib/ios/a.metallib'))
                    self.assertEqual(r2.get('metallib/ios/a.metallib'), b'MTLB' + b'x' * 200)
                    with mock.patch.object(store, 'put_many_prepared', wraps=store.put_many_prepared) as writes:
                        with r2.batch():
                            r2.put('stage/k/1', b'one' * 40)
                            with r2.batch(): r2.put('stage/k/2', b'two' * 40)
                            self.assertFalse(store.db.in_transaction)
                        writes.assert_called_once()
                    # Second write of an already-stored blob links by digest (payload=None) without resending bytes.
                    with mock.patch.object(store, 'put_many_prepared', wraps=store.put_many_prepared) as writes2:
                        with r2.batch():
                            r2.put('stage/k/1_dup', b'one' * 40)
                        writes2.assert_called_once()
                        sent_items = writes2.call_args.args[0]
                        self.assertEqual(len(sent_items), 1)
                        self.assertIsNone(sent_items[0][3])
                    self.assertEqual(r1.get('stage/k/1_dup'), b'one' * 40)
                    # Cross-worker in-flight deduplication: a second worker waits for the owner until release.
                    import threading, time
                    self.assertTrue(r1.inflight_acquire('metallib/ios/shared.metallib'))
                    got = []
                    def waiter():
                        got.append(r2.inflight_acquire('metallib/ios/shared.metallib'))
                    t = threading.Thread(target=waiter); t.start()
                    time.sleep(0.05)
                    self.assertEqual(got, [])
                    r1.inflight_release('metallib/ios/shared.metallib')
                    t.join(timeout=5)
                    self.assertEqual(got, [False])
                    for read in (False, True):
                        with self.assertRaises(RuntimeError), r2.batch():
                            r2.put('stage/k/1', b'changed')
                            if read: self.assertEqual(r2.get('stage/k/1'), b'changed')
                            raise RuntimeError('interrupted')
                        self.assertEqual(r1.get('stage/k/1'), b'one' * 40)
                    self.assertEqual(r1.get('stage/k/1'), b'one' * 40)
                    self.assertEqual(r1.get('stage/k/2'), b'two' * 40)
                    names = ['stage/k/1', 'stage/k/2']
                    outputs = [db.parent / 'one', db.parent / 'two']
                    with mock.patch.object(r1, '_call', wraps=r1._call) as call:
                        self.assertTrue(r1.restore_group(names, outputs))
                        call.assert_called_once_with('get_raw_group', names)
                    self.assertEqual([p.read_bytes() for p in outputs], [b'one' * 40, b'two' * 40])
                    outputs[0].unlink()
                    self.assertFalse(r1.restore_group([names[0], 'missing'], outputs))
                    self.assertFalse(outputs[0].exists())
                    r1.delete_prefix('stage/k/')
                    self.assertFalse(r2.has('stage/k/1'))
                finally:
                    r1.close(); r2.close()
            finally:
                served.close(); store.close()

    def test_dmsh_build_ast_anchors(self):
        import ast
        build_py = REPO / 'dm/gfx/tools/dmsh_build.py'
        tree = ast.parse(build_py.read_text(encoding='utf-8'), filename=str(build_py))
        cut_idx = end_idx = None
        for idx, node in enumerate(tree.body):
            if (cut_idx is None and isinstance(node, ast.Assign)
                    and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == 'keys'
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == 'build_keys'):
                cut_idx = idx
            elif (cut_idx is not None and isinstance(node, ast.Assign)
                    and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == 'SERVED'):
                end_idx = idx
                break
        self.assertIsNotNone(cut_idx, 'keys = build_keys(...) anchor missing in dmsh_build.py')
        self.assertIsNotNone(end_idx, 'SERVED anchor missing in dmsh_build.py')
        fn_names = {n.name for n in tree.body[cut_idx:end_idx] if isinstance(n, ast.FunctionDef)}
        self.assertIn('fin_worker', fn_names)


class Achievements(unittest.TestCase):
    def test_bundled_catalogs_valid(self):
        import fetch_achievements as fa
        catalogs = sorted((REPO / 'dm/games').glob('*/achievements.tsv'))
        self.assertGreaterEqual(len(catalogs), 2)
        for tsv in catalogs:
            entries, errs = fa.validate_catalog(tsv, check_icons=True)
            self.assertEqual(errs, [], f'{tsv} validation errors: {errs}')
            self.assertGreater(len(entries), 0)

    def test_format_and_trigger_validation(self):
        import fetch_achievements as fa
        rows = [
            {'id': '01_intro', 'title': 'First Step', 'description': 'Finish intro', 'global_pct': 91.2, 'hidden': False, 'trigger': 'hook'},
            {'id': '02_boss', 'title': 'Boss Down', 'description': 'Defeat boss', 'global_pct': 34.5, 'hidden': True, 'trigger': 'hook:deadbeef'},
            {'id': '03_hp', 'title': 'Full HP', 'description': 'Reach 100 HP', 'global_pct': 12.0, 'hidden': False, 'trigger': 'mem:delta:u32:main+0x1200->+0x18>=100 && u8:heap+0x40==1'},
            {'id': '04_save', 'title': 'Clear', 'description': 'Beat game', 'global_pct': 5.5, 'hidden': True, 'trigger': 'save:exists:slot0.sav && contains:slot0.sav:CLEAR && u32:slot0.sav@0x10>=1'},
        ]
        tsv_text = fa.format_tsv(rows, header_comments=['Test Game (0100000000000000)'])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'achievements.tsv'
            p.write_text(tsv_text, encoding='utf-8')
            parsed, errs = fa.validate_catalog(p, check_icons=False)
            self.assertEqual(errs, [])
            self.assertEqual(len(parsed), 4)
        self.assertIsNotNone(fa.validate_trigger('bad:expr'))
        self.assertIsNotNone(fa.validate_trigger('mem:badtype:main+0x10==1'))
        self.assertIsNotNone(fa.validate_trigger('save:u32:slot0.sav==1'))

    def test_traversal_save_paths_and_unsafe_ids_rejected(self):
        import fetch_achievements as fa
        # Valid nested relative save path is allowed
        self.assertIsNone(fa.validate_trigger('save:exists:slot0/save.dat && contains:slot0/save.dat:OK && u8:slot0/save.dat@0==0x4f'))

        # Traversal, absolute, backslash, and dot segments must be rejected
        for bad_trig in (
            'save:exists:../canary_outside_save.txt',
            'save:contains:../canary_outside_save.txt:NX_CANARY_MARKER_42',
            'save:u8:../canary_outside_save.txt@0==0x4e',
            'save:exists:/etc/passwd',
            'save:exists:\\windows\\win.ini',
            'save:exists:sub\\..\\secret.sav',
            'save:exists:./valid.sav',
            'save:exists:slot0//save.dat',
            'save:exists:slot0/../../escape.sav',
        ):
            self.assertIsNotNone(fa.validate_trigger(bad_trig), f'expected error for {bad_trig!r}')

        # Catalog with 1 valid trigger and 3 traversal triggers reports errors for all 3 traversal rows
        tsv = '\n'.join([
            'id\ttitle\tdescription\tglobal_pct\thidden\ttrigger',
            'baseline_valid\tValid Save\tChecks file inside save dir\t50.0\t0\tsave:exists:valid.sav',
            'trav_exists\tExists Probe\tProbes file outside save dir\t10.0\t0\tsave:exists:../canary_outside_save.txt',
            'trav_contains\tContains Probe\tSearches file outside save dir\t10.0\t0\tsave:contains:../canary_outside_save.txt:NX_CANARY_MARKER_42',
            'trav_offset\tOffset Probe\tReads byte outside save dir\t10.0\t0\tsave:u8:../canary_outside_save.txt@0==0x4e',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'achievements.tsv'
            p.write_text(tsv, encoding='utf-8')
            _, errs = fa.validate_catalog(p, check_icons=False)
            self.assertEqual(len(errs), 3, f'expected 3 traversal errors, got: {errs}')

            # Unsafe achievement IDs must be rejected by validate_catalog
            bad_ids_tsv = '\n'.join([
                'id\ttitle\tdescription\tglobal_pct\thidden\ttrigger',
                '../escape\tBad 1\tdesc\t0.0\t0\thook',
                'dir/name\tBad 2\tdesc\t0.0\t0\thook',
                'dir\\name\tBad 3\tdesc\t0.0\t0\thook',
                '..\tBad 4\tdesc\t0.0\t0\thook',
                'a..b\tBad 5\tdesc\t0.0\t0\thook',
            ]) + '\n'
            p_ids = Path(d) / 'bad_ids.tsv'
            p_ids.write_text(bad_ids_tsv, encoding='utf-8')
            _, id_errs = fa.validate_catalog(p_ids, check_icons=False)
            self.assertEqual(len(id_errs), 5, f'expected 5 unsafe-ID errors, got: {id_errs}')

        self.assertEqual(fa.sanitize_icon_stem('..'), 'achievement')
        self.assertEqual(fa.sanitize_icon_stem('../foo'), 'achievement')

    def test_obs_achievement_constant_and_wiring_parity(self):
        import re
        dm_h = (REPO / 'dm/host/dm.h').read_text(encoding='utf-8')
        patch_py = (REPO / 'dm/tools/patch_nso.py').read_text(encoding='utf-8')
        m_c = re.search(r'OBS_ACHIEVEMENT\s*=\s*(\d+)', dm_h)
        self.assertIsNotNone(m_c, 'OBS_ACHIEVEMENT missing in dm/host/dm.h')
        self.assertIn('OBS_ACHIEVEMENT', patch_py)
        self.assertIn(f', {m_c.group(1)}', patch_py)

        # Host source list picks up hle_achievements.c automatically
        items, _ = build_app.host_sources(Path('/tmp/gh'), Path('/tmp/msl'))
        names = {f.name for f, _, _ in items}
        self.assertIn('hle_achievements.c', names)

        # UI and packaging parity across Swift, UIKit Launcher.m, build_ipa.sh, and build_app.py
        ui_m = (REPO / 'dm/ios/Sources/DmAchievementsUI.m').read_text(encoding='utf-8')
        self.assertIn('void dm_achievements_show(void)', ui_m)
        self.assertIn('void front_achievement_unlocked(', ui_m)
        for rel in ('dm/ios/Sources/GameMenu.swift', 'win/ios/Launcher.m'):
            self.assertIn('dm_achievements_show', (REPO / rel).read_text(encoding='utf-8'), rel)
        for rel in ('dm/ios/tools/build_ipa.sh', 'win/build_app.py'):
            src = (REPO / rel).read_text(encoding='utf-8')
            self.assertIn('achievements.tsv', src, rel)
            self.assertIn('achievements_icons', src, rel)


class RomfsOverlayAndIcons(unittest.TestCase):
    def test_exefs_patch_split_dirs_windows_drives(self):
        import exefs_patch
        with mock.patch.object(exefs_patch.os, 'name', 'nt'):
            self.assertEqual(exefs_patch.split_dirs(r'C:\mods\a'), [r'C:\mods\a'])
            self.assertEqual(exefs_patch.split_dirs(r'C:\mods\a:D:\mods\b'), [r'C:\mods\a', r'D:\mods\b'])
            self.assertEqual(exefs_patch.split_dirs(r'C:/mods/a;D:/mods/b'), ['C:/mods/a', 'D:/mods/b'])
            self.assertEqual(exefs_patch.split_dirs(''), [])

    def test_mod_overlay_maps(self):
        with tempfile.TemporaryDirectory() as d:
            m1, m2 = Path(d) / 'mod1', Path(d) / 'mod2'
            m1.mkdir(); m2.mkdir()
            spec = f'{m1}:{m2}'
            got = build_app.mod_overlay_maps(spec)
            self.assertEqual(got, [('000', str(m1.resolve())), ('001', str(m2.resolve()))])
            self.assertEqual(build_app.mod_overlay_maps(''), [])
            with self.assertRaises(SystemExit):
                build_app.mod_overlay_maps(str(Path(d) / 'does_not_exist'))

    def test_make_icons_center_crops_non_square(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow not installed')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / 'wide.png'
            app = root / 'app'; app.mkdir()
            # 200x100 image: red left/right bars (0..50, 150..200), pure green 100x100 center square
            im = Image.new('RGB', (200, 100), (255, 0, 0))
            im.paste(Image.new('RGB', (100, 100), (0, 255, 0)), (50, 0))
            im.save(src, 'PNG')
            self.assertTrue(build_app.make_icons(src, app))
            out = Image.open(app / 'AppIcon.png')
            self.assertEqual(out.size, (1024, 1024))
            # Center crop removes red side bars completely: corners and center are green
            for xy in ((4, 4), (512, 512), (1019, 1019)):
                r, g, b = out.getpixel(xy)
                self.assertLess(r, 10)
                self.assertGreater(g, 245)
                self.assertLess(b, 10)


if __name__ == '__main__':
    unittest.main(verbosity=2)
