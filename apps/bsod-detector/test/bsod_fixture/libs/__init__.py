'''
Reusable fixtures, registered by ../../Pytest/conftest.py: the offline suite's here, and the opt-in `fxtBSODdet`
(../../Pytest/fixtures/BSODdet.py), which that suite covers with an inert process stand-in.
'''
import sys

# Runs before any fixture module: modules imported from here on (including the scripts under test) leave no bytecode
#   cache in the repository.
sys.dont_write_bytecode = True

# The fixture modules; ../../Pytest/conftest.py registers every `fxt*` fixture in them, and test--isolation.py checks
#   that it did.
FIXTURE_MODULES = (
    'bsod_fixture.libs.isolation', 'bsod_fixture.libs.artifacts', 'bsod_fixture.libs.components',
    'fixtures.BSODdet',
)
# Every test module requires these by name (pytestmark), so a run without ../../Pytest/conftest.py (for example
#   --noconftest) errors at setup instead of running unguarded.
GUARD_FIXTURES = ('fxtOfflineModuleGuard', 'fxtOfflineGuard')
