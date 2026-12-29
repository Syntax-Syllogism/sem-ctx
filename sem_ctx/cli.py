import sys
import json
import argparse
import traceback

from sem_ctx import __version__
from sem_ctx.agents import AgentSetupError, install_agents
from sem_ctx.config import (
    ConfigError,
    ContextDirectoryNotResolvedError,
    resolve_target_dir,
    set_default_target_dir
)
from sem_ctx.core import (
    rebuild_index,
    search_directory,
    template_hits
)
from sem_ctx.creation import build_template_context
from sem_ctx.protocol import install_protocol

def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("--limit must be >= 1")
    return parsed

def main():
    parser = argparse.ArgumentParser(
        description="Semantic Context: A lightweight local markdown semantic search utility and template lookup."
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"sem-ctx {__version__}",
    )

    # Global directory override
    parser.add_argument(
        "--dir",
        help="Path to the target directory. Overrides configuration file and environment variables."
    )

    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # Subcommand: set-default
    parser_set_default = subparsers.add_parser(
        "set-default",
        help="Sets the default global target directory."
    )
    parser_set_default.add_argument(
        "path",
        help="Absolute path to the default target directory."
    )

    # Subcommand: install-protocol
    parser_install_protocol = subparsers.add_parser(
        "install-protocol",
        help="Adds the Semantic Context agent protocol to AGENTS.md."
    )
    parser_install_protocol.add_argument(
        "path",
        nargs="?",
        help="Path to AGENTS.md or a directory containing it (default: ./AGENTS.md)."
    )

    # Subcommand: agents
    parser_agents = subparsers.add_parser(
        "agents",
        help="Manages coding agent instructions and skills."
    )
    agents_subparsers = parser_agents.add_subparsers(
        dest="agents_command",
        help="Available agent subcommands"
    )
    parser_agents_install = agents_subparsers.add_parser(
        "install",
        help="Installs the sem-ctx AGENTS.md protocol block and agent skill into a project."
    )
    parser_agents_install.add_argument(
        "path",
        nargs="?",
        help="Target project directory (default: current working directory)."
    )
    parser_agents_install.add_argument(
        "--agent",
        action="append",
        metavar="ID",
        help="Agent ID to install the skill for via the skills CLI (repeatable)."
    )
    parser_agents_install.add_argument(
        "-y", "--yes",
        action="store_true",
        help="Skip interactive confirmation prompts in the skills CLI."
    )

    # Subcommand: search
    parser_search = subparsers.add_parser(
        "search",
        help="Performs a local semantic vector search in the target directory."
    )
    parser_search.add_argument(
        "query",
        help="The search query or phrase."
    )
    parser_search.add_argument(
        "--json",
        action="store_true",
        help="Format search results as raw JSON for script parsing."
    )
    parser_search.add_argument(
        "-n", "--limit",
        type=_positive_int,
        default=5,
        help="Maximum number of search results to return (default: 5)."
    )

    # Subcommand: template
    parser_template = subparsers.add_parser(
        "template",
        help="Finds the best template and target folder for a new item."
    )
    parser_template.add_argument(
        "query",
        help="The kind of item template to find, such as 'work item' or 'decision note'."
    )
    parser_template.add_argument(
        "--json",
        action="store_true",
        help="Format template context as raw JSON for agent parsing."
    )
    parser_template.add_argument(
        "-n", "--limit",
        type=_positive_int,
        default=5,
        help="Maximum number of template candidates to return (default: 5)."
    )

    # Subcommand: reindex
    subparsers.add_parser(
        "reindex",
        help="Forces a full rebuild of the local semantic search index."
    )

    # Parse arguments
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command == "agents" and not args.agents_command:
        parser_agents.print_help()
        sys.exit(0)

    try:
        _run(args)
    except KeyboardInterrupt:
        print("\nOperation cancelled by user.", file=sys.stderr)
        sys.exit(130)
    except AgentSetupError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(e.exit_code)
    except (ConfigError, ContextDirectoryNotResolvedError, OSError, ValueError) as e:
        # Expected failures the user can fix: a short message, no traceback.
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception:
        # Anything else is probably a bug. Show the traceback so it is not
        # mistaken for a user error.
        traceback.print_exc()
        print("Error: unexpected internal failure (see traceback above).", file=sys.stderr)
        sys.exit(1)


def _run(args) -> None:
    # Command: set-default
    if args.command == "set-default":
        resolved_path = set_default_target_dir(args.path)
        print(f"Success: Global default target directory set to: {resolved_path}")
        return

    # Command: install-protocol
    if args.command == "install-protocol":
        agents_path, created = install_protocol(args.path)
        action = "created" if created else "updated"
        print(f"Success: {action} Semantic Context agent protocol in: {agents_path}")
        return

    # Command: agents
    if args.command == "agents":
        if args.agents_command == "install":
            result = install_agents(
                dir_arg=args.dir,
                path_arg=args.path,
                agents=args.agent,
                yes=args.yes,
            )
            action = "created" if result.created else "updated"
            print(
                f"Success: installed '{result.skill_name}' skill and {action} "
                f"Semantic Context agent protocol in: {result.agents_path}"
            )
            return

    # All other commands require a resolved target directory
    target_dir = resolve_target_dir(args.dir)

    # Command: search
    if args.command == "search":
        search_results = search_directory(target_dir, args.query, top_k=args.limit)

        if args.json:
            print(json.dumps(search_results, indent=2, ensure_ascii=False))
        elif not search_results:
            print("The directory is empty or contains no indexed markdown files.")
        else:
            print("=" * 60)
            print(f"Semantic search results for: \"{args.query}\"")
            print("=" * 60)
            for idx, res in enumerate(search_results, 1):
                print(f"{idx}. {res['path']} (Score: {res['score']})")
                print(f"   {res['snippet']}")
                print("-" * 60)

    # Command: template
    elif args.command == "template":
        hits = template_hits(target_dir, args.query)
        context = build_template_context(target_dir, args.query, hits, limit=args.limit)

        if args.json:
            print(json.dumps(context, indent=2, ensure_ascii=False))
        elif not context["template_path"]:
            print(f"No template candidates found for: \"{args.query}\"")
        else:
            print("=" * 60)
            print(f"Template context for: \"{args.query}\"")
            print("=" * 60)
            print(f"Template: {context['template_path']}")
            print(f"Target folder: {context['target_dir']}")
            print(f"Target reason: {context['target_dir_reason']}")
            print(f"Naming notes: {context['naming_notes']}")
            if context["nearby_files"]:
                print("Nearby markdown files:")
                for item in context["nearby_files"]:
                    print(f"- {item['name']}")
            print("-" * 60)
            print("Template candidates:")
            for idx, candidate in enumerate(context["candidates"], 1):
                print(f"{idx}. {candidate['path']} (Score: {candidate['score']})")
                print(f"   {candidate['snippet']}")
                print(f"   Reasons: {', '.join(candidate['reasons'])}")
                print("-" * 60)

        # Same exit status in text and JSON modes: 1 when no template qualifies.
        if not context["template_path"]:
            sys.exit(1)

    # Command: reindex
    elif args.command == "reindex":
        print(f"Forcing full index rebuild for: {target_dir.resolve()}")
        rebuild_index(target_dir)
        print("Full index rebuild completed successfully.")


if __name__ == "__main__":
    main()
