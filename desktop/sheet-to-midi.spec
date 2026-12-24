# PyInstaller recipe for the Mac app; run by desktop/build-mac.sh, which then adds Audiveris.
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

root = os.path.dirname(SPECPATH)

# music21 imports its own modules by name, so all of them go in except its tests. Its corpus
# (thousands of scores under various licences, never used here) stays out.
music21_modules = collect_submodules("music21", filter=lambda name: ".test" not in name)
music21_data = [
    (source, target)
    for source, target in collect_data_files("music21")
    if f"music21{os.sep}corpus" not in target
]

a = Analysis(
    [os.path.join(SPECPATH, "launch.py")],
    pathex=[os.path.join(root, "src")],
    datas=[
        (os.path.join(root, "src", "sheet_to_midi", "static"), "sheet_to_midi/static"),
        *music21_data,
    ],
    hiddenimports=music21_modules,
    excludes=["tkinter", "matplotlib", "IPython", "pytest"],
)
exe = EXE(
    PYZ(a.pure),
    a.scripts,
    exclude_binaries=True,
    name="sheet-to-midi",
    console=sys.platform != "darwin",
    upx=False,
)
files = COLLECT(exe, a.binaries, a.datas, upx=False, name="sheet-to-midi")
if sys.platform == "darwin":
    app = BUNDLE(
        files,
        name="Sheet to MIDI.app",
        icon=os.path.join(SPECPATH, "icon.icns"),
        bundle_identifier="com.github.markdjames.sheet-to-midi",
        version=os.environ.get("APP_VERSION", "0.1.0"),
        info_plist={
            # The newest that any bundled library asks for.
            "LSMinimumSystemVersion": "14.0",
            "NSHighResolutionCapable": True,
            "LSApplicationCategoryType": "public.app-category.music",
            # The page is served over plain HTTP, from this computer only.
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        },
    )
