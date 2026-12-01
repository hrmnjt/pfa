"""``python -m pfa``: the same as the ``pfa`` command. The login service starts the app this way."""

import sys

from .cli import main

sys.exit(main())
