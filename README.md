# gerber2stencil

Turn the solder-paste layer of your Gerber files into a **3D-printable SMT stencil** (STL), with
alignment features built in so you don't need a jig.

- Reads Gerbers from **KiCad, Altium, Eagle/Fusion, EasyEDA/JLC** and others, from a folder or a `.zip`
- Auto-detects the top/bottom paste, board outline and drill files; any of them can be picked by hand
- **Adjustable thickness** and **opening tolerance** (grow or shrink every pad opening, per side)
- **Bottom-layer** option, which mirrors the stencil correctly
- Alignment you can turn on or off:
  - **Corner brackets**: L-shaped lips that hug two opposite (or all four) board corners
  - **Pegs**: tapered pins that drop into drill holes you choose (the two farthest-apart holes are picked for you)
- Optional **stiffening frame** to keep a thin FDM sheet flat
- Live **3D preview**, in print orientation or placed on the board
- Warnings for openings too small to print and for pads that merge at the chosen tolerance
- Exports a watertight STL that sits flat on the print bed

![screenshot](docs/screenshot.png)

## Download (Windows)

Grab `gerber2stencil-<version>-windows-x64.zip` from
[Releases](https://github.com/Justin-Taylor-EE/gerber2stencil/releases), unzip it anywhere and run
`gerber2stencil\gerber2stencil.exe`. No Python install needed.

## Install from source

Requires Python 3.10+ (tested on 3.14, Windows 11).

```powershell
git clone https://github.com/Justin-Taylor-EE/gerber2stencil.git
cd gerber2stencil
py -m venv .venv
.venv\Scripts\activate
pip install -e .
```

## Run

```powershell
gerber2stencil
```

or `python -m gerber2stencil [path\to\gerbers.zip]`.

1. **Open folder…** or **Open .zip…** with your Gerber export.
2. Check the detected files. Use **…** to pick a file by hand, **✕** to go back to auto-detect.
3. Adjust the settings in the **Stencil**, **Alignment** and **Printer** tabs; the preview updates as you go.
   - **Simple** mode shows the settings most boards need. Thickness is set in printer layers
     (layers × the layer height on the Printer tab).
   - **Advanced** mode shows every dimension in exact millimetres, with finer steps.
   - Fields ignore the mouse wheel until you click into them, so scrolling never changes a value.
4. **Export STL…**

## How the stencil is built

```
            squeegee side (flat, on the print bed)
  ┌──────────────────────────────────────────────┐  ← sheet, "Thickness" (0.20 mm)
  │  ▉   ▉▉   ▉       pad openings        ▉▉     │
  └─┬──┬──────────────────────────────────┬──┬───┘
    │  │ frame                     bracket│  │      ← frame / brackets / pegs on the board side
    └──┘                                  └──┘
```

The STL is exported **upside down** with the sheet flat on the bed and the brackets, pegs and frame
pointing up, so there are no overhangs and no supports. Flip the stencil over to use it. The
geometry is already mirrored to account for that flip.

| Setting | Default | Notes |
|---|---|---|
| Thickness | 0.20 mm | = paste height. On FDM use a whole number of layers. |
| Opening tolerance | +0.05 mm | Per side. FDM openings come out slightly small, so a small positive value helps. |
| Min opening (warn) | 0.40 mm | About the smallest opening an FDM printer with a 0.4 mm nozzle resolves. |
| Border | 15 mm | Sheet margin around the board. |
| Board thickness | 1.6 mm | Sets the default bracket depth and peg length. Change it for thinner boards. |
| Frame | 6 × 1.0 mm | On the board side, outside the board edge. Kept below the board thickness. |
| Bracket clearance | 0.15 mm | Gap between the bracket and the board edge. |
| Peg clearance | 0.15 mm | Peg is this much smaller than its hole, per side. |

## FDM printing tips

- Print with a **0.2 mm first layer**, so the 0.20 mm sheet is a single layer. Fine-tune first-layer
  squish so the openings stay open.
- PETG or PLA both work. A smooth PEI or glass bed gives a smooth squeegee side.
- Print a test stencil and check the smallest openings against a pad before running a real board.
  Adjust **Opening tolerance** to match your printer.
- Resin printers handle finer pitch. Set the thickness to 0.10–0.15 mm and the min opening to about 0.2 mm.

## Development

```powershell
pip install -e .[dev]
pytest
```

The code is in `src/gerber2stencil/`:

- `gerber_io.py`: file detection and Gerber/Excellon → shapely geometry
- `stencil.py`: settings, the stencil builder (manifold3d) and STL export
- `gui.py`: the PySide6 + PyVista app

### Building the Windows app

```powershell
pip install -e .[dev]
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

This builds `dist\gerber2stencil\gerber2stencil.exe` with PyInstaller, smoke-tests it on
`tests\data\sample_board` (`gerber2stencil.exe --selftest <gerbers> <out_dir>`), and zips it to
`dist\gerber2stencil-<version>-windows-x64.zip`. The build bundles only the VTK modules the app
uses, listed in `packaging\vtk_modules.txt`. If a new VTK feature fails to load in the exe, add its
module there.

## Roadmap

- Command-line interface for scripted and batch exports
- Embossed label (board name and thickness) on the frame

## License

No license has been chosen. The source is public to read, but all rights are reserved by the author.
