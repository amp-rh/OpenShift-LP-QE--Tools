'''Offline pytest suite for apps/bsod-detector: synthetic inputs, no cluster, guest or network (see README.md).'''
import importlib
import sys
from pathlib import Path

# The fixture packages are ../bsod_fixture/libs (bsod_fixture.libs) and ./fixtures (fixtures). pytest--offline.ini puts
#   .. and . on the import path for the suite's own runs; a run pointed at a parent directory does not read that file
#   and imports this one first, so the paths are added here as well (each once).
SUITE_DIR = Path(__file__).resolve().parent
SUITE_CONFIG = SUITE_DIR / 'pytest--offline.ini'
for importDir in (SUITE_DIR.parent, SUITE_DIR):
    if importDir not in {Path(entry).resolve() for entry in sys.path}:
        sys.path.insert(0, str(importDir))
FIXTURE_MODULES = importlib.import_module('bsod_fixture.libs').FIXTURE_MODULES

# Registers every `fxt*` fixture of the fixture modules, for this directory only. Unlike `pytest_plugins`, this also
#   works when pytest is pointed at a parent directory, so such a run of the unittest modules next to this directory
#   stays as it was. Registering by prefix means a new fixture cannot be forgotten.
for moduleName in FIXTURE_MODULES:
    globals().update({
        name: value for (name, value) in vars(importlib.import_module(moduleName)).items() if name.startswith('fxt')
    })


def pytest_ignore_collect(collection_path, config):
    '''
    A run pointed at a parent directory does not read pytest--offline.ini and collects only the unittest modules there,
    as it always has: the fixture unit tests under test--unit/ (test_<Fixture>.py) belong to this suite's own runs.
    '''
    isSuiteRun = config.inipath is not None and Path(config.inipath).resolve() == SUITE_CONFIG
    if not isSuiteRun and collection_path.resolve().is_relative_to(SUITE_DIR / 'test--unit'):
        return True
    return None
