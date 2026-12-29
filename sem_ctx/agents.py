from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from typing import Callable, Iterator, Optional, Sequence

from sem_ctx.protocol import (
    commit_protocol_update,
    prepare_protocol_update,
    resolve_agents_path,
)


SKILL_NAME = "sem-ctx"
SKILLS_CLI_VERSION = "1.13.0"
SKILLS_PACKAGE = f"skills@{SKILLS_CLI_VERSION}"
SKILL_RESOURCE_PARTS = ("skills", SKILL_NAME)
SKILL_INSTALL_GLOBS = (
    "*/skills/{skill_name}/SKILL.md",
    "agent/subagents/*/skills/{skill_name}/SKILL.md",
)
DEFAULT_SKILLS_DIR = ".agents/skills"
# Project-local skillsDir mapping extracted from pinned skills@1.13.0.
NON_UNIVERSAL_AGENT_SKILLS_DIRS = {
    "adal": ".adal/skills",
    "aider-desk": ".aider-desk/skills",
    "astrbot": "data/skills",
    "bob": ".bob/skills",
    "claude-code": ".claude/skills",
    "codearts-agent": ".codeartsdoer/skills",
    "codebuddy": ".codebuddy/skills",
    "codemaker": ".codemaker/skills",
    "continue": ".continue/skills",
    "eve": "agent/skills",
    "forgecode": ".forge/skills",
    "inference-sh": ".inferencesh/skills",
    "jazz": ".jazz/skills",
    "kode": ".kode/skills",
    "lingma": ".lingma/skills",
    "moxby": ".moxby/skills",
    "neovate": ".neovate/skills",
    "terramind": ".terramind/skills",
    "tinycloud": ".tinycloud/skills",
    "trae": ".trae/skills",
    "trae-cn": ".trae/skills",
}
UNIVERSAL_AGENTS = frozenset(
    {
        "amp",
        "antigravity",
        "antigravity-cli",
        "augment",
        "autohand-code",
        "cline",
        "codestudio",
        "codex",
        "command-code",
        "cortex",
        "crush",
        "cursor",
        "deepagents",
        "devin",
        "dexto",
        "droid",
        "firebender",
        "fx",
        "gemini-cli",
        "github-copilot",
        "goose",
        "grok",
        "hermes-agent",
        "junie",
        "kilo",
        "kimchi",
        "kimi-code-cli",
        "kiro-cli",
        "loaf",
        "mcpjam",
        "minimax-code",
        "mistral-vibe",
        "mux",
        "ona",
        "openclaw",
        "opencode",
        "openhands",
        "pi",
        "pochi",
        "posit-assistant",
        "promptscript",
        "qoder",
        "qoder-cn",
        "qwen-code",
        "reasonix",
        "replit",
        "roo",
        "rovodev",
        "sarvam-code",
        "tabnine-cli",
        "universal",
        "warp",
        "windsurf",
        "zcode",
        "zed",
        "zencoder",
        "zenflow",
    }
)

MISSING_NPX_MESSAGE = (
    "Could not find 'npx' on PATH. Install Node.js (which includes npm and npx) "
    "from https://nodejs.org/ and re-run 'sem-ctx agents install'."
)

MISSING_NODE_MESSAGE = (
    "Could not find 'node' to run 'npx' safely without a Windows command shell. "
    "Install Node.js from https://nodejs.org/ and re-run 'sem-ctx agents install'."
)


class AgentSetupError(Exception):
    """Raised when agent setup fails with an actionable status message."""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class AgentSetupResult:
    project_dir: Path
    agents_path: Path
    created: bool
    skill_name: str


def resolve_project_dir(
    dir_arg: Optional[str] = None,
    path_arg: Optional[str] = None,
) -> Path:
    """
    Resolves the target project directory for agent setup once.
    Defaults to the invoking directory rather than SEM_CTX_DIR config.
    """
    if dir_arg is not None and path_arg is not None:
        if not dir_arg.strip() or not path_arg.strip():
            raise ValueError("Target project directory must not be empty.")
        resolved_dir = Path(dir_arg).expanduser().resolve()
        resolved_path = Path(path_arg).expanduser().resolve()
        if resolved_dir != resolved_path:
            raise ValueError(
                f"Conflicting target directories: '--dir {dir_arg}' and '{path_arg}'. "
                "Specify only one project directory."
            )
        target = resolved_path
    else:
        raw = path_arg if path_arg is not None else dir_arg
        if raw is not None:
            if not raw.strip():
                raise ValueError("Target project directory must not be empty.")
            target = Path(raw).expanduser().resolve()
        else:
            target = Path.cwd().resolve()

    if not target.exists():
        raise ValueError(f"Target project directory does not exist: '{target}'.")
    if not target.is_dir():
        raise ValueError(f"Target project path is not a directory: '{target}'.")
    return target


def validate_agents(agents: Optional[Sequence[str]]) -> list[str]:
    if not agents:
        return []

    validated: list[str] = []
    seen: set[str] = set()
    for raw in agents:
        if not raw or not raw.strip():
            raise ValueError("Agent id passed to --agent must not be empty.")
        agent_id = raw.strip()
        if agent_id.startswith("-"):
            raise ValueError(f"Invalid agent id '{agent_id}': must not start with '-'.")
        if agent_id not in seen:
            seen.add(agent_id)
            validated.append(agent_id)
    return validated


def find_npx() -> str:
    npx_path = shutil.which("npx")
    if not npx_path:
        raise AgentSetupError(MISSING_NPX_MESSAGE)
    return npx_path


def _is_windows() -> bool:
    return os.name == "nt"


def resolve_npx_command(npx_path: str) -> list[str]:
    """
    Returns an argv prefix that launches npx safely without invoking a shell.
    On Windows, batch shims (npx.cmd / npx.bat) and extensionless shims are
    resolved to [node, npx-cli.js] so CreateProcess passes arguments verbatim
    without cmd.exe parsing.
    """
    is_windows = _is_windows()
    suffix = Path(npx_path).suffix.lower()
    needs_native = suffix in (".cmd", ".bat") or (is_windows and suffix == "")
    if not needs_native:
        return [npx_path]

    npx_dir = Path(npx_path).resolve().parent
    sibling_node = npx_dir / ("node.exe" if is_windows else "node")
    if sibling_node.is_file():
        node_exe = str(sibling_node)
    else:
        node_exe = shutil.which("node")
        if not node_exe:
            raise AgentSetupError(MISSING_NODE_MESSAGE)

    candidates = [
        npx_dir / "node_modules" / "npm" / "bin" / "npx-cli.js",
        Path(node_exe).resolve().parent / "node_modules" / "npm" / "bin" / "npx-cli.js",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return [node_exe, str(candidate)]

    prefix_js = npx_dir / "node_modules" / "npm" / "bin" / "npm-prefix.js"
    if prefix_js.is_file():
        try:
            proc = subprocess.run(
                [node_exe, str(prefix_js)],
                capture_output=True,
                text=True,
                check=False,
                shell=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                prefix_cli = (
                    Path(proc.stdout.strip())
                    / "node_modules"
                    / "npm"
                    / "bin"
                    / "npx-cli.js"
                )
                if prefix_cli.is_file():
                    return [node_exe, str(prefix_cli.resolve())]
        except OSError:
            pass

    raise AgentSetupError(
        f"Resolved 'npx' to '{npx_path}', which requires a Windows command shell to run, "
        "and could not locate 'node_modules/npm/bin/npx-cli.js' to invoke it directly. "
        "Install or repair Node.js from https://nodejs.org/ and re-run 'sem-ctx agents install'."
    )


def build_skills_command(
    npx_command: str | Sequence[str],
    skill_source: Path,
    *,
    agents: Sequence[str] = (),
    yes: bool = False,
) -> list[str]:
    prefix = [npx_command] if isinstance(npx_command, str) else list(npx_command)
    cmd = [
        *prefix,
        "--yes",
        SKILLS_PACKAGE,
        "add",
        str(skill_source),
        "--skill",
        SKILL_NAME,
        "--project",
        "--copy",
        "--no-lockfile",
        "--no-gitignore",
    ]
    for agent_id in agents:
        cmd.extend(["--agent", agent_id])
    if yes:
        cmd.append("--yes")
    return cmd


def snapshot_installed_skills(
    project_dir: Path,
    skill_name: str = SKILL_NAME,
) -> dict[Path, tuple[int, int, int, int, int]]:
    """
    Captures stat fingerprints for project-local copies of the skill under
    '<project_dir>/*/skills/<skill_name>/SKILL.md' and Eve subagent paths
    '<project_dir>/agent/subagents/*/skills/<skill_name>/SKILL.md' (the
    project-local layouts used by the pinned skills CLI).
    """
    snapshot: dict[Path, tuple[int, int, int, int, int]] = {}
    for pattern in SKILL_INSTALL_GLOBS:
        for skill_md in project_dir.glob(pattern.format(skill_name=skill_name)):
            try:
                st = skill_md.stat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                snapshot[skill_md.resolve()] = (
                    st.st_dev,
                    st.st_ino,
                    st.st_size,
                    st.st_mtime_ns,
                    st.st_ctime_ns,
                )
            except OSError:
                continue
    return snapshot


def expected_agent_skills_dir(agent_id: str) -> Optional[str]:
    if agent_id in NON_UNIVERSAL_AGENT_SKILLS_DIRS:
        return NON_UNIVERSAL_AGENT_SKILLS_DIRS[agent_id]
    if agent_id in UNIVERSAL_AGENTS:
        return DEFAULT_SKILLS_DIR
    return None


def _relative_display(project_dir: Path, path: Path) -> str:
    try:
        return path.relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def _verify_skill_install(
    project_dir: Path,
    selected_agents: Sequence[str],
    before: dict[Path, tuple[int, int, int, int, int]],
    after: dict[Path, tuple[int, int, int, int, int]],
    skill_name: str = SKILL_NAME,
) -> None:
    changed = {
        path
        for path, fingerprint in after.items()
        if path not in before or fingerprint != before[path]
    }
    if not changed:
        raise AgentSetupError(
            f"Skill installation was cancelled or did not install '{skill_name}'. "
            "AGENTS.md was not updated. "
            "Re-run 'sem-ctx agents install' to complete setup.",
            exit_code=1,
        )

    if not selected_agents:
        return

    subagent_changed: set[Path] = set()
    if "eve" in selected_agents:
        subagent_changed = {
            path.resolve()
            for path in project_dir.glob(f"agent/subagents/*/skills/{skill_name}/SKILL.md")
        } & changed

    installed: list[str] = []
    missing: list[str] = []
    for agent_id in selected_agents:
        skills_dir = expected_agent_skills_dir(agent_id)
        if skills_dir is None:
            continue
        expected_path = (project_dir / skills_dir / skill_name / "SKILL.md").resolve()
        rel_display = f"{skills_dir}/{skill_name}/SKILL.md"
        if expected_path in changed:
            installed.append(f"{agent_id} ({rel_display})")
        elif agent_id == "eve" and subagent_changed:
            sub_labels = ", ".join(
                sorted(_relative_display(project_dir, path) for path in subagent_changed)
            )
            installed.append(f"{agent_id} ({sub_labels})")
        else:
            missing.append(f"{agent_id} ({rel_display})")

    if missing:
        parts = []
        if installed:
            parts.append(f"Installed for: {', '.join(installed)}.")
        parts.append(f"Missing or skipped for: {', '.join(missing)}.")
        raise AgentSetupError(
            f"Skill installation was incomplete for '{skill_name}'. "
            f"{' '.join(parts)} "
            "AGENTS.md was not updated. "
            "Resolve any skipped destination or conflict and re-run 'sem-ctx agents install' to complete setup.",
            exit_code=1,
        )


@contextmanager
def isolated_skills_state_env() -> Iterator[dict[str, str]]:
    """
    Yields a child environment whose XDG_STATE_HOME points to a temporary
    skills lock file with findSkillsPrompt dismissed, preventing the pinned
    skills CLI from offering a global find-skills install after setup.
    """
    with tempfile.TemporaryDirectory(prefix="sem-ctx-skills-") as state_dir:
        lock_path = Path(state_dir) / "skills" / ".skill-lock.json"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(
            json.dumps(
                {
                    "version": 3,
                    "skills": {},
                    "dismissed": {"findSkillsPrompt": True},
                }
            ),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["XDG_STATE_HOME"] = state_dir
        yield env


def run_skills_installer(cmd: list[str], cwd: Path) -> None:
    try:
        with isolated_skills_state_env() as env:
            completed = subprocess.run(cmd, cwd=str(cwd), check=False, shell=False, env=env)
    except FileNotFoundError as exc:
        raise AgentSetupError(MISSING_NPX_MESSAGE) from exc
    except OSError as exc:
        raise AgentSetupError(f"Failed to execute '{cmd[0]}': {exc}.") from exc

    if completed.returncode in (130, -2):
        raise AgentSetupError(
            "Skill installation was cancelled.",
            exit_code=130,
        )
    if completed.returncode != 0:
        raise AgentSetupError(
            f"Skill installation failed with exit code {completed.returncode}.",
            exit_code=completed.returncode if completed.returncode > 0 else 1,
        )


def _has_skills_config(project_dir: Path, env: Optional[dict[str, str]] = None) -> bool:
    environ = os.environ if env is None else env
    no_config = environ.get("SKILLS_NO_CONFIG", "").strip().lower()
    if no_config in ("1", "true"):
        return False
    if environ.get("SKILLS_CONFIG", "").strip():
        return True

    candidates = [
        project_dir / "skills.config.yaml",
        project_dir / "skills.config.yml",
    ]
    xdg_config_home = environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config_home:
        global_dir = Path(xdg_config_home) / "skills"
    else:
        home = environ.get("HOME", "").strip() or environ.get("USERPROFILE", "").strip()
        global_dir = (Path(home) if home else Path.home()) / ".config" / "skills"
    candidates.extend(
        [
            global_dir / "config.yaml",
            global_dir / "config.yml",
        ]
    )
    return any(path.exists() or path.is_symlink() for path in candidates)


def _filter_unique_agents(
    candidates: Sequence[str],
    include_set: Optional[set[str]],
    exclude_set: set[str],
) -> list[str]:
    allowed: list[str] = []
    seen: set[str] = set()
    for agent_id in candidates:
        if include_set is not None and agent_id not in include_set:
            continue
        if agent_id in exclude_set:
            continue
        if agent_id not in seen:
            seen.add(agent_id)
            allowed.append(agent_id)
    return allowed


def _all_known_agents() -> list[str]:
    return sorted(UNIVERSAL_AGENTS | set(NON_UNIVERSAL_AGENT_SKILLS_DIRS.keys()))


def _extract_default_agents(payload: object, *, wildcard: bool = False) -> list[str]:
    parse_error = (
        "Could not parse configured agent defaults from 'skills config list --json'. "
        "AGENTS.md was not updated."
    )
    if not isinstance(payload, dict):
        raise AgentSetupError(parse_error)
    config = payload.get("config")
    if config is None:
        return _all_known_agents() if wildcard else []
    if not isinstance(config, dict):
        raise AgentSetupError(parse_error)
    agents_config = config.get("agents")
    if agents_config is None:
        return _all_known_agents() if wildcard else []
    if not isinstance(agents_config, dict):
        raise AgentSetupError(parse_error)

    defaults = agents_config.get("default")
    if defaults is not None and (
        not isinstance(defaults, list) or not all(isinstance(item, str) for item in defaults)
    ):
        raise AgentSetupError(parse_error)

    include = agents_config.get("include")
    if include is not None and (
        not isinstance(include, list) or not all(isinstance(item, str) for item in include)
    ):
        raise AgentSetupError(parse_error)
    exclude = agents_config.get("exclude")
    if exclude is not None and (
        not isinstance(exclude, list) or not all(isinstance(item, str) for item in exclude)
    ):
        raise AgentSetupError(parse_error)

    include_set = set(include) if include is not None else None
    exclude_set = set(exclude) if exclude is not None else set()

    if not wildcard and defaults:
        return _filter_unique_agents(defaults, include_set, exclude_set)
    # Without defaults (or when --agent '*' expands), verify the configured include list
    # (or all known agents for wildcard) minus exclude so partial installs cannot pass.
    if include is not None:
        return _filter_unique_agents(include, None, exclude_set)
    if wildcard:
        return _filter_unique_agents(_all_known_agents(), None, exclude_set)
    return []


def _resolve_configured_default_agents(
    npx_command: Sequence[str],
    project_dir: Path,
    *,
    wildcard: bool = False,
) -> list[str]:
    if not _has_skills_config(project_dir):
        return _all_known_agents() if wildcard else []

    cmd = [*npx_command, "--yes", SKILLS_PACKAGE, "config", "list", "--json"]
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise AgentSetupError(
            f"{MISSING_NPX_MESSAGE} AGENTS.md was not updated."
        ) from exc
    except OSError as exc:
        raise AgentSetupError(
            f"Failed to execute '{cmd[0]}': {exc}. AGENTS.md was not updated."
        ) from exc
    except KeyboardInterrupt:
        raise AgentSetupError(
            "Skill installation was cancelled. AGENTS.md was not updated. "
            "Re-run 'sem-ctx agents install' to complete setup.",
            exit_code=130,
        )

    if completed.returncode in (130, -2):
        raise AgentSetupError(
            "Skill installation was cancelled. AGENTS.md was not updated. "
            "Re-run 'sem-ctx agents install' to complete setup.",
            exit_code=130,
        )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        message = (
            f"Failed to read skills configuration (exit code {completed.returncode})"
            f"{f': {detail}' if detail else '.'}"
        )
        raise AgentSetupError(
            f"{message} AGENTS.md was not updated. "
            "Re-run 'sem-ctx agents install' after resolving the issue.",
            exit_code=completed.returncode if completed.returncode > 0 else 1,
        )

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AgentSetupError(
            f"Could not parse configured agent defaults from 'skills config list --json': {exc}. "
            "AGENTS.md was not updated."
        ) from exc
    return _extract_default_agents(payload, wildcard=wildcard)


def install_agents(
    dir_arg: Optional[str] = None,
    path_arg: Optional[str] = None,
    *,
    agents: Optional[Sequence[str]] = None,
    yes: bool = False,
    protocol_text: Optional[str] = None,
    runner: Optional[Callable[[list[str], Path], None]] = None,
) -> AgentSetupResult:
    """
    Installs the sem-ctx skill via npx skills and writes/updates the managed
    protocol block in AGENTS.md for the target project directory.
    """
    project_dir = resolve_project_dir(dir_arg=dir_arg, path_arg=path_arg)
    validated_agents = validate_agents(agents)
    agents_path = resolve_agents_path(str(project_dir / "AGENTS.md"))

    # Preflight AGENTS.md before invoking npx so invalid UTF-8 or malformed
    # markers fail cleanly without mutating the project.
    prepared = prepare_protocol_update(agents_path, protocol_text=protocol_text)
    npx_command = resolve_npx_command(find_npx())
    wildcard = bool(validated_agents and "*" in validated_agents)
    effective_agents = (
        validated_agents
        if validated_agents and not wildcard
        else _resolve_configured_default_agents(
            npx_command, project_dir, wildcard=wildcard
        )
    )

    exec_runner = runner if runner is not None else run_skills_installer
    skill_resource = resources.files("sem_ctx").joinpath(*SKILL_RESOURCE_PARTS)
    with resources.as_file(skill_resource) as skill_dir:
        skill_source = skill_dir.resolve()
        if not (skill_source / "SKILL.md").is_file():
            raise AgentSetupError(
                f"Packaged skill '{SKILL_NAME}' is missing SKILL.md at '{skill_source}'. "
                "AGENTS.md was not updated."
            )
        cmd = build_skills_command(
            npx_command,
            skill_source,
            agents=validated_agents,
            yes=yes,
        )
        before_skills = snapshot_installed_skills(project_dir)
        try:
            exec_runner(cmd, project_dir)
        except KeyboardInterrupt:
            raise AgentSetupError(
                "Skill installation was cancelled. AGENTS.md was not updated. "
                "Re-run 'sem-ctx agents install' to complete setup.",
                exit_code=130,
            )
        except AgentSetupError as exc:
            raise AgentSetupError(
                f"{exc} AGENTS.md was not updated. "
                "Re-run 'sem-ctx agents install' after resolving the issue.",
                exit_code=exc.exit_code,
            ) from exc

    # The pinned skills CLI exits 0 when an interactive user declines, cancels,
    # or skips a destination due to a category conflict. Confirm every selected
    # or configured default project-local destination was written before
    # committing AGENTS.md.
    after_skills = snapshot_installed_skills(project_dir)
    _verify_skill_install(project_dir, effective_agents, before_skills, after_skills)

    try:
        created = commit_protocol_update(prepared, protocol_text=protocol_text)
    except (OSError, ValueError) as exc:
        raise AgentSetupError(
            f"Installed the '{SKILL_NAME}' skill, but failed to update '{agents_path}': {exc} "
            "Re-run 'sem-ctx agents install' after fixing AGENTS.md to finish setup."
        ) from exc

    return AgentSetupResult(
        project_dir=project_dir,
        agents_path=agents_path,
        created=created,
        skill_name=SKILL_NAME,
    )
