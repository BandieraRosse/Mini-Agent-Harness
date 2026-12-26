"""Bridge validated tool calls to the process manager."""
from __future__ import annotations


from ..processes import command_timeout
from ..tool_errors import ToolError


class ShellTools:
    def _run_command(self, command: str, cwd: str = ".", timeout: float | None = None,
                     purpose: str = "task", **options) -> dict:
        if not command.strip():
            raise ToolError("command must not be empty.")
        resolved_cwd = self._path(cwd, directory=True, read_only=True)
        return self.process_manager.run(command=command, cwd=str(resolved_cwd), timeout=command_timeout(purpose, timeout),
                                        purpose=purpose, **options)

    def completion_blockers(self) -> list[dict]:
        return self.process_manager.completion_blockers()

    def _poll_command(self, job_id: str, offset: int | None = None, wait_ms: int | None = None,
                      max_output_bytes: int | None = None, output_mode: str | None = None,
                      wait: str | None = None) -> dict:
        return self.process_manager.poll(job_id, offset=offset, wait_ms=wait_ms, max_output_bytes=max_output_bytes,
                                         output_mode=output_mode, wait=wait)

    def _cancel_command(self, job_id: str) -> dict:
        return self.process_manager.cancel(job_id)

    def close(self) -> None:
        self.process_manager.close()
