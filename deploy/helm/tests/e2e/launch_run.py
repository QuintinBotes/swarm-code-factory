"""One queued agent run, piped into the worker pod by the kind test (#242).

It stores what the API stores for a run on a connected repository, queues the run for the
Celery worker and waits for its recorded outcome. The model is the offline scripted one,
which ``SCF_ALLOW_SCRIPTED_AGENT`` selects in the run pod.
"""

import json
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from scf_contracts import AgentObjective
from scf_db.models import AgentRun, Workspace
from scf_db.models.enums import RunStatus
from scf_db.session import create_session_factory
from scf_worker.agent_runner import run_agent_task
from scf_worker.dispatch import workspace_mirrors

GIT = ("git", "-c", "user.name=t", "-c", "user.email=t@t")
workspace_id, run_id = uuid.uuid4(), uuid.uuid4()

# The workspace's mirror of the repository, as a first fetch would leave it.
source = Path(tempfile.mkdtemp())
subprocess.run([*GIT, "init", "-q", "-b", "main"], cwd=source, check=True)
subprocess.run([*GIT, "commit", "-q", "--allow-empty", "-m", "init"], cwd=source, check=True)
mirror = workspace_mirrors(workspace_id) / "owner" / "sample"
subprocess.run([*GIT, "clone", "-q", "--bare", str(source), str(mirror)], check=True)

context = {
    "agent_run_id": str(run_id),
    "workspace_id": str(workspace_id),
    "repo_full_name": "owner/sample",
}
inputs = AgentObjective(objective="Say hello", context=context).model_dump(mode="json")
sessions = create_session_factory()
with sessions() as session:
    session.add(Workspace(id=workspace_id, name="run jobs", slug=f"run-jobs-{run_id.hex[:8]}"))
    session.flush()
    session.add(
        AgentRun(id=run_id, workspace_id=workspace_id, status=RunStatus.PENDING, inputs=inputs)
    )
    session.commit()
run_agent_task.delay(inputs)
print(json.dumps({"run_id": str(run_id)}), flush=True)

for _ in range(300):
    with sessions() as session:
        row = session.get_one(AgentRun, run_id)
        ended, status, output = row.completed_at, row.status.value, row.output or {}
    if ended:
        break
    time.sleep(1)
print(json.dumps({"ended": bool(ended), "status": status, "output": output}, default=str))
