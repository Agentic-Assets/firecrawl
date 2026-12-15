"""Check a fresh public scrape through the loopback API without credentials."""

import json
import subprocess
import sys


def check() -> bool:
    """Require both a successful local response and the expected upstream page."""
    try:
        result = subprocess.run(
            ["curl", "--disable", "--noproxy", "*", "-fsS", "--connect-timeout", "5", "--max-time", "60",
             "--max-filesize", "1048576", "-w", "%{http_code}", "-H", "Content-Type: application/json",
             "-d", '{"url":"https://www.iana.org/domains/reserved","formats":["markdown"],"maxAge":0}',
             "http://127.0.0.1:3002/v2/scrape"],
            capture_output=True, timeout=65, check=False,
        )
        if result.returncode or result.stdout[-3:] != b"200":
            return False
        response = json.loads(result.stdout[:-3])
        markdown = response["data"]["markdown"].lower()
        return (
            response["success"] is True and response["data"]["metadata"]["statusCode"] == 200
            and "iana" in markdown and "rfc 2606" in markdown
        )
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError):
        return False


if __name__ == "__main__":
    sys.exit(0 if check() else 1)
