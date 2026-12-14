"""Entry point for the frozen (PyInstaller) build."""
import multiprocessing

from gerber2stencil.gui import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
