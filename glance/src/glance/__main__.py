"""glance command line: dashboard (default) and doctor."""

import argparse
import sys
from pathlib import Path


def _doctor(config_arg: str | None) -> int:
    """Build the config and (when jira is configured) a client, then run the read-only checks."""
    import asyncio

    from glance.bitbucket_api import BitbucketClient
    from glance.config import ConfigError, load
    from glance.doctor import doctor
    from glance.doctor_launch import Probe
    from glance.jira_api import JiraClient
    from glance.secret import read_token

    try:
        cfg = load(Path(config_arg).expanduser() if config_arg else None)
    except ConfigError as e:
        print(f"glance doctor: FAIL config: {e}")
        return 1
    client = None
    if cfg.jira is not None:
        jira = cfg.jira
        client = JiraClient(jira, token=lambda: read_token(jira.token_service, jira.token_account))

    bitbucket = None
    if cfg.reviews is not None:
        reviews = cfg.reviews
        bitbucket = BitbucketClient(reviews, token=lambda: read_token(reviews.token_service, reviews.token_account))

    async def run() -> int:
        try:
            return await doctor(cfg, client, sys.stdout, bitbucket=bitbucket, launch=Probe())
        finally:
            if client is not None:
                await client.aclose()
            if bitbucket is not None:
                await bitbucket.aclose()

    return asyncio.run(run())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="glance", description="Always-on terminal dashboard.")
    parser.add_argument("--dry-run", action="store_true", help="never write to Jira")
    parser.add_argument("--config", metavar="PATH", help="config file (default: ~/.config/glance/glance.toml)")
    sub = parser.add_subparsers(dest="command")
    doctor = sub.add_parser("doctor", help="check configuration and connectivity")
    doctor.add_argument("--config", metavar="PATH", default=argparse.SUPPRESS, help="config file")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return _doctor(args.config)
    from glance.config import ConfigError, load

    try:
        config = load(Path(args.config).expanduser() if args.config else None)
    except ConfigError as e:
        print(f"glance: {e}", file=sys.stderr)
        return 2
    from glance.app import GlanceApp

    app = GlanceApp(config, dry_run=args.dry_run)
    app.run()
    return app.return_code or 0


if __name__ == "__main__":
    sys.exit(main())
