"""``scf-cli factory``: pause, stop and resume the factory from the host (#610).

It writes to the database directly, so it works when the API does not answer. Only here
can ``--everywhere`` (the kill switch) stop a deployment with several workspaces.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from scf_api.services import factory_pause
from scf_db.factory_pause import autonomy_disabled
from scf_db.models import RepositoryConnection, Workspace

GROUP = "factory"


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    group = sub.add_parser(GROUP, help="Pause, stop and resume the factory")
    commands = group.add_subparsers(dest="command", required=True)
    status = commands.add_parser("status", help="what is paused in a workspace")
    status.add_argument("--workspace", required=True, help="workspace slug")
    for name in ("pause", "resume"):
        command = commands.add_parser(name)
        scope = command.add_mutually_exclusive_group(required=True)
        scope.add_argument("--workspace", help="workspace slug")
        scope.add_argument(
            "--everywhere", action="store_true", help="every workspace: the kill switch"
        )
        command.add_argument("--repository", help="only this repository of --workspace")
        command.add_argument("--reason", required=name == "pause")
        if name == "pause":
            command.add_argument(
                "--cancel-in-flight",
                action="store_true",
                help="also cancel runs at their next checkpoint and empty integration queues",
            )


def run(args: argparse.Namespace) -> int:
    from scf_db import create_db_engine, create_session_factory, get_database_url

    factory = create_session_factory(create_db_engine(get_database_url()))
    with factory() as session:
        try:
            return apply(args, session)
        except LookupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1


def apply(args: argparse.Namespace, session: Session) -> int:
    everywhere = getattr(args, "everywhere", False)
    if everywhere and args.repository:
        raise LookupError("--repository needs --workspace")
    workspace_id = None
    if not everywhere:
        workspace_id = session.scalar(select(Workspace.id).where(Workspace.slug == args.workspace))
        if workspace_id is None:
            raise LookupError(f"no workspace {args.workspace!r}")
    if args.command == "status":
        assert workspace_id is not None
        for row, covers in factory_pause.recent(session, workspace_id):
            print(f"paused: {covers}, by {row.paused_by} at {row.paused_at}: {row.reason}")
        if autonomy_disabled():
            print("SCF_AUTONOMY_DISABLED is set: every repository is supervised")
        return 0
    repository_id = None
    if args.repository:
        connection, wanted = RepositoryConnection, args.repository.lower()
        repository_id = session.scalar(
            select(connection.id).where(
                connection.workspace_id == workspace_id,
                or_(
                    func.lower(connection.name) == wanted, func.lower(connection.repo_id) == wanted
                ),
            )
        )
        if repository_id is None:
            raise LookupError(f"no repository {args.repository!r} in this workspace")
    actor = factory_pause.Actor(ref=f"cli:{getpass.getuser()}")
    if args.command == "resume":
        if not factory_pause.resume(
            session,
            workspace_id=workspace_id,
            repository_id=repository_id,
            actor=actor,
            reason=args.reason,
        ):
            raise LookupError("that is not paused")
        factory_pause.wake_worker(factory_pause.workspaces_to_wake(session, workspace_id))
        print("resumed")
        return 0
    done = factory_pause.pause(
        session,
        workspace_id=workspace_id,
        repository_id=repository_id,
        actor=actor,
        reason=args.reason,
        cancel_in_flight=args.cancel_in_flight,
    )
    factory_pause.wake_worker([])
    print("paused")
    for run_id in done.cancelled:
        print(f"cancelling run {run_id}")
    for run_id in done.failed:
        print(f"error: run {run_id} could not be cancelled", file=sys.stderr)
    return 1 if done.failed else 0
