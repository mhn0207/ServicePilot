"""Run the browser recovery test in a fresh, disposable Docker stack."""
import argparse
import json
import secrets
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[3] / "backend"
sys.path.insert(0, str(BACKEND / "scripts"))
import benchmark_chat_http as bench


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Locally built ServicePilot API image")
    parser.add_argument("--output", required=True, type=Path, help="New evidence directory")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new evidence directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    prefix = "sp-browser-" + secrets.token_hex(6)
    customer, reviewer = (secrets.token_urlsafe(40) for _ in range(2))
    launch = bench.run_container

    def start_customer_stack(*args, env=None, **kwargs):
        # The load harness normally grants its synthetic customer the admin role.
        if env and "SERVICEPILOT_API_TOKENS" in env:
            roles = {customer: {"user_id": "u1001", "role": "user"},
                     reviewer: {"user_id": "ui-reviewer", "role": "admin"}}
            env = {**env, "SERVICEPILOT_API_TOKENS": json.dumps(roles)}
        return launch(*args, env=env, **kwargs)

    with ExitStack() as stack:
        with patch.object(bench, "run_container", start_customer_stack):
            url, api, _ = bench.start_stack(stack, prefix, args.image, bench.provider_from(BACKEND / ".env"),
                                            customer, reviewer)
        settings = {"gateway": url, "customerToken": customer, "customerUserId": "u1001",
                    "conversationId": "browser-" + secrets.token_hex(6), "orderId": "ORD-20261024"}
        subprocess.run(["node", str(HERE / "run.cjs"), "-", api, str(args.output.resolve())],
                       input=json.dumps(settings), text=True, check=True)


if __name__ == "__main__":
    main()
