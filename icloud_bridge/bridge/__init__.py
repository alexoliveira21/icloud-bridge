"""iCloud Bridge: read iCloud Mail, write emails that wait for approval, and manage iCloud Calendar from Claude."""

__version__ = "0.2.0"


class BridgeError(Exception):
    """A problem that is safe and useful to show to the person or to Claude."""
