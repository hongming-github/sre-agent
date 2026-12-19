"""Health payload for the public Vercel endpoint."""

import os

from sre_agent import __version__


def status(import_mode: str) -> dict[str, str]:
    """Describe the running deployment.

    Only fixed fields plus VERCEL_REGION are returned: the endpoint is public, so no other
    environment value may leak into it.
    """
    return {
        "service": "sre-agent",
        "version": __version__,
        "import_mode": import_mode,
        "region": os.environ.get("VERCEL_REGION", "unknown"),
    }
