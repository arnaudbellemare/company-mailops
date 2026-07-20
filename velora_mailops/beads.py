import json
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import TaskCandidate


def _positional(value: str) -> str:
    """Neutralise a leading dash so an email subject cannot become a CLI option.

    The title is passed as a bare positional argument, so a subject such as
    "--dry-run: roof leak" would otherwise be parsed as a flag. A trailing "--"
    separator is not usable here because the runner appends "--json" after the
    arguments it is given.
    """
    text = (value or "").strip()
    return text.lstrip("-").strip() or "Untitled task"


class TaskStore(ABC):
    @abstractmethod
    def upsert(self, candidate: TaskCandidate) -> str:
        raise NotImplementedError

    @abstractmethod
    def update_status(self, bead_id: str, status: str, note: str = "") -> None:
        raise NotImplementedError


class BeadsTaskStore(TaskStore):
    def __init__(self, workspace: str = ".", parent: str = "") -> None:
        self.workspace = Path(workspace)
        self.parent = parent

    def _run(self, arguments: List[str]) -> Any:
        process = subprocess.run(
            ["br"] + arguments + ["--json"],
            cwd=str(self.workspace),
            check=False,
            capture_output=True,
            text=True,
        )
        if process.returncode:
            raise RuntimeError("br {} failed: {}".format(" ".join(arguments), process.stderr or process.stdout))
        return json.loads(process.stdout) if process.stdout.strip() else {}

    def _issues(self) -> List[Dict[str, Any]]:
        result = self._run(["list"])
        return result.get("issues", []) if isinstance(result, dict) else result

    def upsert(self, candidate: TaskCandidate) -> str:
        external = "mailops:{}".format(candidate.dedupe_key)
        issues = self._issues()
        existing = next((issue for issue in issues if issue.get("external_ref") == external), None)
        if existing:
            self._run([
                "update", existing["id"], "--title", candidate.title,
                "--description", candidate.description, "--due", candidate.due_at.isoformat(),
                "--set-labels", ",".join(candidate.labels),
            ])
            return str(existing["id"])
        # Adopt a previously hand-created Outlook task without overwriting its
        # higher-quality operator description. StateStore then links the whole
        # conversation to this Bead for future idempotent runs.
        source_existing = next(
            (issue for issue in issues if issue.get("external_ref") == candidate.external_ref),
            None,
        )
        if source_existing:
            return str(source_existing["id"])
        arguments = [
            "create", _positional(candidate.title), "--type", "task",
            "--priority", str(candidate.priority),
            "--description", candidate.description, "--labels", ",".join(candidate.labels),
            "--external-ref", external, "--due", candidate.due_at.isoformat(),
        ]
        if self.parent:
            arguments.extend(["--parent", self.parent])
        result = self._run(arguments)
        return str(result["id"])

    def update_status(self, bead_id: str, status: str, note: str = "") -> None:
        if status == "closed":
            self._run(["close", bead_id, "--reason", note or "Resolved by mail operations workflow"])
        else:
            arguments = ["update", bead_id, "--status", status]
            if note:
                arguments.extend(["--notes", note])
            self._run(arguments)


class MemoryTaskStore(TaskStore):
    def __init__(self) -> None:
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.counter = 0

    def upsert(self, candidate: TaskCandidate) -> str:
        if candidate.dedupe_key in self.tasks:
            self.tasks[candidate.dedupe_key]["candidate"] = candidate
            return str(self.tasks[candidate.dedupe_key]["id"])
        self.counter += 1
        bead_id = "test-{}".format(self.counter)
        self.tasks[candidate.dedupe_key] = {"id": bead_id, "candidate": candidate, "status": candidate.status}
        return bead_id

    def update_status(self, bead_id: str, status: str, note: str = "") -> None:
        for item in self.tasks.values():
            if item["id"] == bead_id:
                item["status"] = status
                item["note"] = note
                return
        raise KeyError(bead_id)
