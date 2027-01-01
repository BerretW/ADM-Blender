"""Run the Unreal FBX batch converter from a source tree or unpacked extension:

blender -b --factory-startup --python-exit-code 1 --python unreal_batch.py -- --input DIR --output DIR
"""

import importlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(HERE))
    package = importlib.import_module(os.path.basename(HERE))
    package.register()
    cli = importlib.import_module(f"{package.__name__}.blender.unreal_cli")
    code = cli.main(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    sys.stdout.flush()
    sys.exit(code)
