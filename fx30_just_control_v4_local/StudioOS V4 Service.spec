a = Analysis(
    ['v4_bridge.py'],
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
