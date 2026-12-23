"""One agent run with a scripted model, piped into the worker pod by the kind test (#234).

It uses the pod's own settings, service account and worktree claim, as a queued run does;
only the model is scripted. The repository's test command prints where it ran, then waits
so that the kind test can observe the pod.
"""

import json
import subprocess
import tempfile
import uuid
from pathlib import Path

from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_contracts import AgentObjective
from scf_worker.agent_runner import build_agent_runner, run_objective
from scf_worker.run_workspace import prepared_workspace

POLICY = """\
repo_id: sample
languages: [python]
tests_command: hostname && cat added.txt && sleep 10
commands:
  test: hostname && cat added.txt && sleep 10
"""

repo = Path(tempfile.mkdtemp()) / "sample"
(repo / ".scf").mkdir(parents=True)
(repo / ".scf" / "policy.yaml").write_text(POLICY)
for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True
    )

objective = AgentObjective(objective="Add a file", context={"repo_path": str(repo)})
model = ScriptedModelClient(
    [
        tool_response("write_file", {"path": "added.txt", "content": "from the worker\n"}),
        tool_response("run_tests"),
        tool_response("git_commit", {"message": "Add a file"}),
        finish_response("done", confidence=0.95),
    ]
)
run_id = uuid.uuid4()
with prepared_workspace(objective, run_id=run_id, workspace_id=uuid.uuid4()) as workspace:
    runner = build_agent_runner(model_client=model, tools=workspace.tools, repo_root=workspace.path)
    result = run_objective(runner, objective)
print(
    json.dumps(
        {
            "run_id": str(run_id),
            "status": str(result.status),
            "sandbox_kind": str(workspace.sandbox_kind),
            # What the test command's output became in the model's next request.
            "conversation": str(model.requests[-1].messages),
        }
    )
)
