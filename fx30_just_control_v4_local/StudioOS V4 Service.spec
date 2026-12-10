import os
import shutil
import subprocess
from pathlib import Path

spec_dir = Path(SPECPATH).resolve()
helper_source = spec_dir / 'coreaudio_capture.c'
midi_source = spec_dir / 'coremidi_send.c'
helper_build_dir = Path(workpath).resolve()
helper_build_dir.mkdir(parents=True, exist_ok=True)
helper_binary = helper_build_dir / 'coreaudio_capture'
midi_binary = helper_build_dir / 'coremidi_send'

clang = shutil.which('clang') or '/usr/bin/clang'
subprocess.run(
    [
        clang, '-O2', '-Wall', '-Wextra', '-Werror',
        '-framework', 'CoreAudio', '-framework', 'CoreFoundation',
        str(helper_source), '-o', str(helper_binary),
    ],
    check=True,
)
os.chmod(helper_binary, 0o755)
subprocess.run(
    [
        clang, '-O2', '-Wall', '-Wextra', '-Werror',
        '-framework', 'CoreMIDI', '-framework', 'CoreFoundation',
        str(midi_source), '-o', str(midi_binary),
    ],
    check=True,
)
os.chmod(midi_binary, 0o755)

a = Analysis(
    ['v4_bridge.py'],
    binaries=[(str(helper_binary), '.'), (str(midi_binary), '.')],
    datas=[('dashboard.html', '.'), ('dashboard.js', '.')],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='StudioOS V4 Service',
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    name='StudioOS V4 Service',
)
app = BUNDLE(
    coll,
    name='StudioOS V4 Service.app',
    bundle_identifier='com.buildstudio.studioos.v4service',
    info_plist={
        'NSMicrophoneUsageDescription':
            'StudioOS V4 Service records a local backup WAV from the RODECaster Pro II.',
    },
)
