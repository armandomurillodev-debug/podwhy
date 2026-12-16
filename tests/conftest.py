import sys
from pathlib import Path

# Make `import factories` work from any test module.
sys.path.insert(0, str(Path(__file__).parent))
