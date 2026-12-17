"""Install-time independent paths for the RFD4 Studio gateway."""

import argparse
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import NamedTemporaryFile

from . import backend_worker


def _create(path: Path, content: str) -> None:
    """Publish complete owner-only files without replacing concurrent edits."""
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as tmp:
        try:
            tmp.write(content + "\n")
            tmp.close()
            os.link(tmp.name, path)
        except FileExistsError:
            pass
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def initialize(home: Path) -> None:
    """Initialize a private gateway for a separately managed local HTTP worker."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("access-token", "session-secret"):
        _create(home / name, secrets.token_urlsafe(48))

    config = home / "backends.json"
    local = {
        "id": "local",
        "mode": "warm_http",
        "transport": "local",
        "python": sys.executable,
        "worker_path": str(Path(backend_worker.__file__).resolve()),
        "worker_config": str(config),
        "job_root": str(home / "jobs"),
        "token_file": str(home / "worker-token"),
    }
    _create(config, json.dumps({"default_backend": "local", "backends": [local]}, indent=2))
    backend_worker.load_config(config)
    print(f"Backend configuration: {config}")
    print(f"Gateway login token file: {home / 'access-token'}")
    print("Configure an existing compute service in backends.json before submitting jobs.")


def main() -> None:
    """Run the gateway with a private per-installation state directory."""
    parser = argparse.ArgumentParser(prog="rfd4-studio")
    parser.add_argument("--home", type=Path, default=Path.home() / ".rfd4")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create missing configuration files and secrets")
    serve = commands.add_parser("serve", help="Listen on the loopback interface")
    serve.add_argument("--port", type=int)
    args = parser.parse_args()
    home = args.home.expanduser().resolve()
    if args.command == "init":
        initialize(home)
        return
    if args.port is not None:
        if not 1 <= args.port <= 65535:
            parser.error("port must be between 1 and 65535")
        os.environ["GRADIO_SERVER_PORT"] = str(args.port)
    for key, name in (
        ("RFD4_BACKENDS_FILE", "backends.json"),
        ("RFD4_ACCESS_TOKEN_FILE", "access-token"),
        ("RFD4_SESSION_SECRET_FILE", "session-secret"),
    ):
        path = os.environ.setdefault(key, str(home / name))
        if not Path(path).is_file():
            parser.error(f"Missing {path}. Run rfd4-studio --home {home} init first.")
    os.environ.setdefault("ANNOTATION_STUDIO_SESSION_DIR", str(home / "sessions"))
    os.environ.setdefault("ANNOTATION_STUDIO_WORKSPACE_DIR", str(home / "workspaces"))
    # Studio resolves its state directories when its modules are first imported.
    from .frontend import main as run_gateway

    run_gateway()
