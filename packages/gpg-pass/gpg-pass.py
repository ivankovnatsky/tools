#!/usr/bin/env python3
"""Manage the GPG passphrase cache."""

import subprocess
import sys

import click


def run(command: list[str]) -> None:
    result = subprocess.run(command)
    if result.returncode != 0:
        sys.exit(result.returncode)


def signing_key() -> str | None:
    """git's user.signingKey, or None to let gpg pick its default key."""
    result = subprocess.run(
        ["git", "config", "--get", "user.signingKey"], stdout=subprocess.PIPE, text=True
    )
    if result.returncode > 1:
        sys.exit(result.returncode)
    return result.stdout.strip() or None


def cache_passphrase() -> None:
    key = signing_key()
    run(
        [
            "gpg",
            "--sign",
            *(["--default-key", key] if key else []),
            "-o",
            "/dev/null",
            "/dev/null",
        ]
    )
    click.echo("GPG passphrase cached.")


@click.group()
def main() -> None:
    """Manage the GPG passphrase cache."""


@main.command()
def cache() -> None:
    """Cache the configured GPG key passphrase."""
    cache_passphrase()


@main.command()
def drop() -> None:
    """Drop the cached GPG passphrase."""
    run(["gpgconf", "--kill", "gpg-agent"])
    click.echo("GPG passphrase cache dropped.")


if __name__ == "__main__":
    main(prog_name="gpg-pass")
