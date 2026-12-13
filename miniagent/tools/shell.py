"""Bridge validated tool calls to the process manager."""
from __future__ import annotations


from ..tool_errors import ToolError


class ShellTools:
    def _run_command(self, command: str, cwd: str = ".", timeout: float = 600, background: bool = False,
                     yield_time_ms: int = 10_000, max_output_bytes: int | None = None, purpose: str = "task",
                     output_mode: str | None = None) -> dict:
        if not command.strip():
            raise ToolError("command must not be empty.")
        self._path(cwd, directory=True)
        return self.process_manager.run(command=command, cwd=cwd, timeout=timeout, background=background,
                                        yield_time_ms=yield_time_ms, max_output_bytes=max_output_bytes,
                                        purpose=purpose, output_mode=output_mode)

    def completion_blockers(self) -> list[dict]:
        return self.process_manager.completion_blockers()

    def _poll_command(self, job_id: str, offset: int | None = None, wait_ms: int | None = None,
                      max_output_bytes: int | None = None, output_mode: str | None = None,
                      wait_for_completion: bool | None = None) -> dict:
        return self.process_manager.poll(job_id, offset=offset, wait_ms=wait_ms, max_output_bytes=max_output_bytes,
                                         output_mode=output_mode, wait_for_completion=wait_for_completion)

    def _cancel_command(self, job_id: str) -> dict:
        return self.process_manager.cancel(job_id)

    def close(self) -> None:
        self.process_manager.close()
