"""Path shim so ``python -m bodhan_dub`` works from the recipe folder without install.

The real package lives in ``src/bodhan_dub`` (the layout requested by the
assignment). Installing the recipe with ``pip install -e .`` is the supported
setup; this shim is a convenience for local development and CI smoke tests.
"""

from pathlib import Path

__path__.append(str(Path(__file__).resolve().parent.parent / "src" / "bodhan_dub"))
