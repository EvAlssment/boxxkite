"""Wires all commands into the `boxxkite` typer app. Individual commands live
in their own modules (cmd_*.py) to keep each file small and focused; this
module's only job is composition.
"""

from __future__ import annotations

import typer

from . import (
    cmd_allowlist,
    cmd_audit,
    cmd_backup,
    cmd_config,
    cmd_context,
    cmd_diagnostics,
    cmd_doctor,
    cmd_exec,
    cmd_files,
    cmd_handoff,
    cmd_images,
    cmd_keys,
    cmd_log,
    cmd_login,
    cmd_mcp,
    cmd_new,
    cmd_secrets,
    cmd_skills,
    cmd_snapshots,
    cmd_session,
    cmd_signup,
    cmd_upgrade,
    cmd_up,
    cmd_volumes,
    cmd_webhooks,
    cmd_whoami,
)
from .errors import cli_error_boundary

app = typer.Typer(
    name="boxxkite",
    help=(
        "CLI for boxxkite, a self-hostable sandbox for agent code execution. "
        "Use `boxxkite up` for local docker-compose dev, or `boxxkite signup` "
        "(new account) / `boxxkite login` (existing account) / "
        "`boxxkite config set-url`/`set-key` to target a hosted control-plane."
    ),
    no_args_is_help=True,
)

config_app = typer.Typer(
    help="Manage hosted-mode configuration: the control-plane URL and your API key.",
    no_args_is_help=True,
)
config_app.command("set-key")(cli_error_boundary(cmd_config.set_key))
config_app.command("set-url")(cli_error_boundary(cmd_config.set_url))
config_app.command("show")(cli_error_boundary(cmd_config.show))
app.add_typer(config_app, name="config")

session_app = typer.Typer(
    help=(
        "Manage hosted sandbox sessions. Hosted mode only: local docker-compose mode "
        "(`boxxkite up`) starts a single exec/file-ops sidecar with no session API of its own."
    ),
    no_args_is_help=True,
)
session_app.command("create")(cli_error_boundary(cmd_session.create))
session_app.command("ls")(cli_error_boundary(cmd_session.ls))
session_app.command("get")(cli_error_boundary(cmd_session.get))
session_app.command("rm")(cli_error_boundary(cmd_session.rm))
app.add_typer(session_app, name="session")

diagnostics_app = typer.Typer(
    help="Inspect hosted sandbox logs, pod state, lifecycle events, and failure reasons.",
    no_args_is_help=True,
)
diagnostics_app.command("summary")(cli_error_boundary(cmd_diagnostics.summary))
diagnostics_app.command("logs")(cli_error_boundary(cmd_diagnostics.logs))
diagnostics_app.command("inspect")(cli_error_boundary(cmd_diagnostics.inspect))
diagnostics_app.command("events")(cli_error_boundary(cmd_diagnostics.events))
app.add_typer(diagnostics_app, name="diagnostics")

files_app = typer.Typer(
    help="View, create, edit, and search files in a sandbox (hosted session or local docker-compose sidecar).",
    no_args_is_help=True,
)
files_app.command("view")(cli_error_boundary(cmd_files.view))
files_app.command("create")(cli_error_boundary(cmd_files.create))
files_app.command("edit")(cli_error_boundary(cmd_files.edit))
files_app.command("ls")(cli_error_boundary(cmd_files.ls))
files_app.command("glob")(cli_error_boundary(cmd_files.glob))
files_app.command("grep")(cli_error_boundary(cmd_files.grep))
app.add_typer(files_app, name="files")

keys_app = typer.Typer(
    help="Manage API keys. Hosted mode only, and authenticated separately from "
    "sandbox operations -- these prompt for your account email/password each time.",
    no_args_is_help=True,
)
keys_app.command("ls")(cli_error_boundary(cmd_keys.ls))
keys_app.command("rm")(cli_error_boundary(cmd_keys.rm))
app.add_typer(keys_app, name="keys")

allowlist_app = typer.Typer(
    help=(
        "Manage the account's command allowlist for `boxxkite exec` -- an opt-in "
        "guardrail against accidental/unexpected commands, not a sandbox-escape "
        "boundary (allowing an interpreter like python3/bash/node still permits "
        "arbitrary code). Hosted mode only. Empty allowlist means unrestricted."
    ),
    no_args_is_help=True,
)
allowlist_app.command("get")(cli_error_boundary(cmd_allowlist.get))
allowlist_app.command("set")(cli_error_boundary(cmd_allowlist.set_))
allowlist_app.command("clear")(cli_error_boundary(cmd_allowlist.clear))
app.add_typer(allowlist_app, name="allowlist")

secrets_app = typer.Typer(
    help=(
        "Manage org-scoped secrets for the sidecar's secrets-broker http_request tool. "
        "Hosted mode only. Values are write-only -- accepted on create, never shown again."
    ),
    no_args_is_help=True,
)
secrets_app.command("create")(cli_error_boundary(cmd_secrets.create))
secrets_app.command("ls")(cli_error_boundary(cmd_secrets.ls))
secrets_app.command("rm")(cli_error_boundary(cmd_secrets.rm))
app.add_typer(secrets_app, name="secrets")

snapshots_app = typer.Typer(
    help=(
        "Manage filesystem snapshots for hosted sandbox sessions. Hosted mode only -- "
        "local docker-compose mode (`boxxkite up`) has no snapshot API of its own."
    ),
    no_args_is_help=True,
)
snapshots_app.command("create")(cli_error_boundary(cmd_snapshots.create))
snapshots_app.command("ls")(cli_error_boundary(cmd_snapshots.ls))
snapshots_app.command("get")(cli_error_boundary(cmd_snapshots.get))
snapshots_app.command("restore")(cli_error_boundary(cmd_snapshots.restore))
snapshots_app.command("rm")(cli_error_boundary(cmd_snapshots.rm))
app.add_typer(snapshots_app, name="snapshots")

skills_app = typer.Typer(
    help="Install boxxkite's sandbox troubleshooting skill for Claude Code or Cursor.",
    no_args_is_help=True,
)
skills_app.command("install")(cli_error_boundary(cmd_skills.install))
app.add_typer(skills_app, name="skills")

upgrade_app = typer.Typer(
    help="Inspect the Helm chart migration path before an upgrade.",
    no_args_is_help=True,
)
upgrade_app.command("check")(cli_error_boundary(cmd_upgrade.check))
app.add_typer(upgrade_app, name="upgrade")

images_app = typer.Typer(
    help=(
        "Build and manage declarative custom sandbox images (pre-approved base + "
        "exact-version-pinned packages). Hosted mode only, and only available on "
        "deployments with the declarative builder enabled server-side."
    ),
    no_args_is_help=True,
)
images_app.command("build")(cli_error_boundary(cmd_images.build))
images_app.command("get")(cli_error_boundary(cmd_images.get))
images_app.command("ls")(cli_error_boundary(cmd_images.ls))
images_app.command("rm")(cli_error_boundary(cmd_images.rm))
app.add_typer(images_app, name="images")

volumes_app = typer.Typer(
    help=(
        "Create and manage independent PVC-backed storage volumes, mountable into a "
        "sandbox session via `boxxkite session create --volume-mounts`. Hosted mode only, "
        "and only available on deployments with independent volumes enabled server-side."
    ),
    no_args_is_help=True,
)
volumes_app.command("create")(cli_error_boundary(cmd_volumes.create))
volumes_app.command("get")(cli_error_boundary(cmd_volumes.get))
volumes_app.command("ls")(cli_error_boundary(cmd_volumes.ls))
volumes_app.command("rm")(cli_error_boundary(cmd_volumes.rm))
app.add_typer(volumes_app, name="volumes")

webhooks_app = typer.Typer(
    help=(
        "Manage registered webhooks for outbound sandbox event notifications "
        "(sandbox.created/sandbox.destroyed). Hosted mode only."
    ),
    no_args_is_help=True,
)
webhooks_app.command("create")(cli_error_boundary(cmd_webhooks.create))
webhooks_app.command("ls")(cli_error_boundary(cmd_webhooks.ls))
webhooks_app.command("rm")(cli_error_boundary(cmd_webhooks.rm))
webhooks_app.command("deliveries")(cli_error_boundary(cmd_webhooks.deliveries))
app.add_typer(webhooks_app, name="webhooks")

mcp_app = typer.Typer(
    help=(
        "Wire boxxkite's MCP server into an MCP-compatible client's own config file "
        "(Claude Code, Cursor, Windsurf, Claude Desktop, Codex). Hosted mode only -- reads "
        "the base_url/api_key already saved by `boxxkite signup` or `boxxkite config`."
    ),
    no_args_is_help=True,
)
mcp_app.command("init")(cli_error_boundary(cmd_mcp.init))
app.add_typer(mcp_app, name="mcp")

audit_app = typer.Typer(
    help=(
        "Verify a HashChainedSQLiteAuditSink database file's hash chain for "
        "tamper-evidence (docs/TAMPER-EVIDENT-AUDIT-DESIGN.md). Local-only -- "
        "operates directly on a SQLite file, never a hosted control-plane."
    ),
    no_args_is_help=True,
)
audit_app.command("verify")(cli_error_boundary(cmd_audit.verify))
app.add_typer(audit_app, name="audit")

backup_app = typer.Typer(
    help=(
        "Create, inspect, and restore versioned self-hosted control-plane backups "
        "(Postgres dumps + named volume directories). Local/operator tooling -- not "
        "the hosted API. Secrets encryption key bytes are never stored in the "
        "archive; only key references go into key-material.json. See "
        "docs/guides/backup-restore.md and GitHub issue #118."
    ),
    no_args_is_help=True,
)
backup_app.command("create")(cli_error_boundary(cmd_backup.create))
backup_app.command("inspect")(cli_error_boundary(cmd_backup.inspect))
backup_app.command("restore")(cli_error_boundary(cmd_backup.restore))
app.add_typer(backup_app, name="backup")

context_app = typer.Typer(
    help=(
        "Read a local coding-agent session and print a portable context artifact for "
        "starting a fresh session of another agent. Local-only: reads session files on "
        "this machine and never contacts a hosted control-plane."
    ),
    no_args_is_help=True,
)
context_app.command("export")(cli_error_boundary(cmd_context.export))
app.add_typer(context_app, name="context")

app.command("doctor")(cli_error_boundary(cmd_doctor.doctor))
app.command("up")(cli_error_boundary(cmd_up.up))
app.command("exec")(cli_error_boundary(cmd_exec.exec_cmd))
app.command("signup")(cli_error_boundary(cmd_signup.signup))
app.command("login")(cli_error_boundary(cmd_login.login))
app.command("new")(cli_error_boundary(cmd_new.new))
app.command("whoami")(cli_error_boundary(cmd_whoami.whoami))
app.command("log")(cli_error_boundary(cmd_log.log))
app.command("watch")(cli_error_boundary(cmd_log.watch))
app.command("handoff")(cli_error_boundary(cmd_handoff.handoff))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
