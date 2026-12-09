"""Command-line client for the musings service.

Usage::

    export MUSINGS_URL=http://127.0.0.1:8000/api/v1
    export MUSINGS_TOKEN=<token>
    musings submit "df -kh"
    musings get <jobId>
    musings save mydir report.txt "hello"
    musings message "ready for review"
    musings messages
    musings pop <messageId>
    musings clear
    musings eot --reason "all data delivered"

Every command reads the service URL and token from the environment.
"""

from __future__ import annotations

import argparse
import json
import sys

import httpx

from client import transport


def client_build() -> httpx.Client:
    """Build an authenticated HTTP client from the environment.

    Returns:
        A client pointed at the configured service URL, with TLS trust
        resolved by ``client.transport``.

    Raises:
        SystemExit: When MUSINGS_URL or MUSINGS_TOKEN is unset.
    """
    return transport.client_build(timeout=30.0)


def output_print(payload: object) -> None:
    """Print a response payload as indented JSON.

    Args:
        payload: Decoded JSON payload.
    """
    print(json.dumps(payload, indent=2))


def job_submit(client: httpx.Client, command: str, description: str) -> None:
    """Submit a job and print it.

    Args:
        client: Authenticated client.
        command: Shell command to execute.
        description: Human-readable note about the job.
    """
    response = client.post(
        "/jobs", json={"command": command, "description": description}
    )
    response.raise_for_status()
    output_print(response.json())


def job_get(client: httpx.Client, jobId: str) -> None:
    """Fetch one job and print it.

    Args:
        client: Authenticated client.
        jobId: Job identifier.
    """
    response = client.get(f"/jobs/{jobId}")
    response.raise_for_status()
    output_print(response.json())


def job_list(client: httpx.Client) -> None:
    """List all jobs and print them.

    Args:
        client: Authenticated client.
    """
    response = client.get("/jobs")
    response.raise_for_status()
    output_print(response.json())


def file_save(client: httpx.Client, dirName: str, fileName: str, content: str) -> None:
    """Save content to a file through the service and print the outcome.

    Args:
        client: Authenticated client.
        dirName: Directory under the service base directory.
        fileName: Plain file name.
        content: Text content to write.
    """
    response = client.post(
        "/save", json={"dir": dirName, "file": fileName, "content": content}
    )
    response.raise_for_status()
    output_print(response.json())


def message_post(client: httpx.Client, content: str, author: str) -> None:
    """Post a message to the inbox and print it.

    Args:
        client: Authenticated client.
        content: Message body.
        author: Author label.
    """
    response = client.post("/messages", json={"content": content, "author": author})
    response.raise_for_status()
    output_print(response.json())


def messages_list(client: httpx.Client) -> None:
    """List the messages still in the inbox and print them.

    Args:
        client: Authenticated client.
    """
    response = client.get("/messages")
    response.raise_for_status()
    output_print(response.json())


def message_pop(client: httpx.Client, messageId: str) -> None:
    """Pop one message off the inbox and print it.

    The message is removed on the server, so this is how a consumer
    acknowledges a message it has acted on.

    Args:
        client: Authenticated client.
        messageId: Identifier of the message to remove.
    """
    response = client.delete(f"/messages/{messageId}")
    response.raise_for_status()
    output_print(response.json())


def messages_clear(client: httpx.Client) -> None:
    """Empty the inbox and print how many messages were removed.

    Args:
        client: Authenticated client.
    """
    response = client.delete("/messages")
    response.raise_for_status()
    output_print(response.json())


def eot_post(client: httpx.Client, reason: str) -> None:
    """Request server termination and print the outcome.

    Args:
        client: Authenticated client.
        reason: Reason recorded in the EOT marker.
    """
    response = client.post("/eot", json={"confirm": "EOT", "reason": reason})
    response.raise_for_status()
    output_print(response.json())


def parser_build() -> argparse.ArgumentParser:
    """Build the CLI argument parser.

    Returns:
        The configured parser.
    """
    parser = argparse.ArgumentParser(description="Client for the musings service.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    submitParser = subparsers.add_parser("submit", help="Submit a job.")
    submitParser.add_argument("shellCommand", help="Shell command to execute.")
    submitParser.add_argument("--description", default="", help="Job note.")

    getParser = subparsers.add_parser("get", help="Fetch one job.")
    getParser.add_argument("jobId", help="Job identifier.")

    subparsers.add_parser("list", help="List all jobs.")

    saveParser = subparsers.add_parser("save", help="Save a file.")
    saveParser.add_argument("dirName", help="Directory under the base directory.")
    saveParser.add_argument("fileName", help="Plain file name.")
    saveParser.add_argument("content", help="Text content to write.")

    messageParser = subparsers.add_parser("message", help="Post a message.")
    messageParser.add_argument("content", help="Message body.")
    messageParser.add_argument("--author", default="anonymous", help="Author label.")

    subparsers.add_parser("messages", help="List the messages in the inbox.")

    popParser = subparsers.add_parser("pop", help="Remove one message and print it.")
    popParser.add_argument("messageId", help="Message identifier.")

    subparsers.add_parser("clear", help="Remove every message from the inbox.")

    terminateParser = subparsers.add_parser("eot", help="Terminate the server.")
    terminateParser.add_argument("--reason", default="", help="Reason for termination.")

    return parser


def cli_run(argv: list[str] | None = None) -> None:
    """Run the CLI.

    Args:
        argv: Argument list; None means sys.argv.
    """
    args = parser_build().parse_args(argv)
    client = client_build()
    try:
        if args.command == "submit":
            job_submit(client, args.shellCommand, args.description)
        elif args.command == "get":
            job_get(client, args.jobId)
        elif args.command == "list":
            job_list(client)
        elif args.command == "save":
            file_save(client, args.dirName, args.fileName, args.content)
        elif args.command == "message":
            message_post(client, args.content, args.author)
        elif args.command == "messages":
            messages_list(client)
        elif args.command == "pop":
            message_pop(client, args.messageId)
        elif args.command == "clear":
            messages_clear(client)
        elif args.command == "eot":
            eot_post(client, args.reason)
    except httpx.HTTPStatusError as error:
        print(f"Request failed: {error.response.status_code} {error.response.text}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    cli_run()
