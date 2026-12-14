"""PyInstaller entry point for the SlidePull desktop app."""
import sys

from slidepull.desktop import main

if __name__ == "__main__":
    sys.exit(main())
