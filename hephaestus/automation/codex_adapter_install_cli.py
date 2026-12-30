"""Install and recover the released isolation adapter with JSON output."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from hephaestus.automation.codex_adapter_distribution import (
    RELEASE_CATALOG_FILENAME,
    InstallStateStore,
    PodmanSeams,
    ReleaseCatalog,
    adapter_command_json,
    canonical_json,
    default_podman_seams,
    diagnose_install_state,
    install_adapter,
    load_release_catalog,
    parse_release_manifest,
    remove_adapter,
    rollback_adapter,
    stage_release_assets,
    upgrade_adapter,
)
from hephaestus.cli.utils import add_json_arg, add_version_arg

_DEFAULT_ROOT = Path("/opt/hephaestus-codex")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hephaestus-install-agent-isolation-adapter")
    add_version_arg(parser)
    add_json_arg(parser)
    parser.add_argument("command", choices=("install", "diagnose", "upgrade", "rollback", "remove"))
    parser.add_argument("--release-manifest", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--release-assets", type=Path)
    parser.add_argument("--install-root", type=Path, default=_DEFAULT_ROOT)
    parser.add_argument("--operator-home", type=Path, default=Path.home())
    return parser


def run_codex_adapter_command(
    argv: Sequence[str],
    *,
    seams: PodmanSeams,
    catalog_loader: Callable[..., ReleaseCatalog] = load_release_catalog,
) -> str:
    """Execute one command through injected host seams and return canonical JSON."""
    args = _parser().parse_args(list(argv))
    store = InstallStateStore(args.install_root)
    if args.command == "diagnose":
        return canonical_json(asdict(diagnose_install_state(store))).decode("utf-8")
    if args.command == "rollback":
        return adapter_command_json(args.command, rollback_adapter(store))
    if args.command == "remove":
        return remove_adapter(None, None, args.install_root, store, seams)
    if args.release_manifest is None:
        raise ValueError("--release-manifest is required for install and upgrade")
    catalog_path = (
        args.release_assets / RELEASE_CATALOG_FILENAME
        if args.release_assets is not None
        else args.catalog
    )
    catalog = catalog_loader(catalog_path)
    manifest = parse_release_manifest(args.release_manifest.read_bytes())
    if args.release_assets is not None:
        stage_release_assets(
            args.release_assets,
            catalog,
            manifest,
            args.install_root,
            seams,
            release_manifest=args.release_manifest,
        )
    installer = upgrade_adapter if args.command == "upgrade" else install_adapter
    record = installer(
        catalog=catalog,
        manifest=manifest,
        install_root=args.install_root,
        install_state=store,
        seams=seams,
        operator_home=args.operator_home,
    )
    return adapter_command_json(args.command, record)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the installed adapter command with the production host seams."""
    try:
        arguments = sys.argv[1:] if argv is None else list(argv)
        print(run_codex_adapter_command(arguments, seams=default_podman_seams()))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True, separators=(",", ":")))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
