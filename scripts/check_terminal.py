"""Offline keyboard check. Run python -m scripts.check_terminal in a real TTY."""
import sys
from time import monotonic, sleep

from miniagent.security import Redactor
from miniagent.ui import Terminal


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("需要交互终端。SSH 请分配伪终端。")
    ui = Terminal(Redactor())
    if ui.editor is None:
        sys.exit("需要增强终端，请先安装项目依赖。")
    ui.user("中文\tX\nabcd\tX")
    ui.notice("离线检查，已排队 A 和 B。按 Shift+← 撤回 B，再输入大写 X 并按 Enter。"
              "限时 60 秒，Ctrl+C 退出。")
    ui._pending_inputs.extend(["A", "B"])

    def check():
        deadline = monotonic() + 60
        while monotonic() < deadline:
            ui.check_cancelled()
            with ui._lock:
                if ui._pending_inputs == ["A", "BX"]:
                    return True
                if len(ui._pending_inputs) > 2:
                    return False
            sleep(0.05)
        return False

    try:
        passed = ui.run_action(check, allow_input=True)
    except KeyboardInterrupt:
        return 130
    finally:
        ui.close()
    if not passed:
        print("未通过。请检查组合键是否被终端拦截，以及输入是否为大写 X。")
        return 1
    print("PASS  撤回并编辑后，队列依次为 A、BX。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
