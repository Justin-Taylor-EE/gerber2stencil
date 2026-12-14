# PyInstaller spec: build with  .venv\Scripts\pyinstaller packaging\gerber2stencil.spec --noconfirm
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

import pathlib

vtk_modules = [ln.strip() for ln in pathlib.Path("vtk_modules.txt").read_text().splitlines()
               if ln.strip() and not ln.startswith("#")]

hiddenimports = (
    vtk_modules +
    ["pyvista", "pyvista.plotting", "pyvista.plotting.plotter", "pyvista.plotting.opts"]
    + collect_submodules("pyvistaqt")
    + collect_submodules("gerbonara")
    + ["manifold3d", "trimesh.exchange.stl", "shapely"]
)
datas = collect_data_files("gerbonara") + collect_data_files("pyvista")

# Qt modules the app never uses; dropping them keeps the build much smaller.
excludes = [
    "tkinter", "vtk", "vtkmodules.all", "vtkmodules.web", "vtkmodules.test", "pyvista.examples", "pyvista.trame", "pyvista.ext", "scipy", "pandas", "imageio", "meshio", "IPython", "jupyter", "pytest", "notebook", "trame",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel", "PySide6.QtWebSockets", "PySide6.QtQuick", "PySide6.QtQuick3D",
    "PySide6.QtQuickWidgets", "PySide6.QtQml", "PySide6.Qt3DCore", "PySide6.Qt3DRender",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets", "PySide6.QtPdf", "PySide6.QtPdfWidgets",
    "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtGraphs", "PySide6.QtBluetooth",
    "PySide6.QtNetworkAuth", "PySide6.QtPositioning", "PySide6.QtLocation", "PySide6.QtSensors",
    "PySide6.QtSerialPort", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtDesigner", "PySide6.QtHelp",
    "PySide6.QtSpatialAudio", "PySide6.QtTextToSpeech", "PySide6.QtRemoteObjects", "PySide6.QtScxml",
]

a = Analysis(
    ["launcher.py"],
    pathex=["../src"],
    hiddenimports=hiddenimports,
    datas=datas,
    excludes=excludes,
    noarchive=False,
)


# ---- trim the build ---------------------------------------------------------------------------
# The VTK hook copies every DLL in vtk.libs (~240 MB). Keep only the ones the bundled vtkmodules
# extensions actually link against (walking PE imports transitively).
import os
import pefile


def _pe_imports(path):
    try:
        pe = pefile.PE(path, fast_load=True)
        pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
        return {e.dll.decode().lower() for e in getattr(pe, "DIRECTORY_ENTRY_IMPORT", [])}
    finally:
        try:
            pe.close()
        except Exception:
            pass


vtk_libs = {os.path.basename(dest).lower(): src for dest, src, _ in a.binaries
            if dest.replace("\\", "/").startswith("vtk.libs/")}
needed, todo = set(), [src for dest, src, _ in a.binaries if dest.replace("\\", "/").startswith("vtkmodules/")]
while todo:
    for dll in _pe_imports(todo.pop()):
        if dll in vtk_libs and dll not in needed:
            needed.add(dll)
            todo.append(vtk_libs[dll])

# Qt pieces the app never loads (QML/Quick, PDF, WebEngine, software OpenGL, translations).
qt_drop = ("opengl32sw.dll", "qt6quick", "qt6qml", "qt6pdf", "qt6webengine", "qt6virtualkeyboard",
           "qt6labs", "qt6shadertools", "qt6charts", "qt6graphs", "qt6multimedia", "qt6designer",
           "/translations/", "/qml/", "qtvirtualkeyboard", "qpdf.dll")


def _keep(entry):
    dest = entry[0].replace("\\", "/").lower()
    if dest.startswith("vtk.libs/"):
        return os.path.basename(dest) in needed
    if dest.startswith("pyside6/"):
        return not any(k in dest for k in qt_drop)
    return True


before = len(a.binaries) + len(a.datas)
a.binaries = [b for b in a.binaries if _keep(b)]
a.datas = [d for d in a.datas if _keep(d)]
print(f"trim: kept {len(needed)}/{len(vtk_libs)} VTK DLLs, removed {before - len(a.binaries) - len(a.datas)} files")

pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="gerber2stencil",
    icon="icon.ico",
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="gerber2stencil", upx=False)
