"""Thread and input handoff for the enhanced terminal."""
import threading

from prompt_toolkit.history import InMemoryHistory


def ensure_app(terminal, styles):
    if terminal._ui_thread is not None:
        if terminal._ui_error:
            raise terminal._ui_error
        if terminal._closed:
            raise EOFError()
        return
    terminal._app = terminal._make_app()
    terminal.editor.app = terminal._app
    terminal.editor.default_buffer = terminal._input_buffer

    def run():
        try:
            terminal._app.run(pre_run=terminal._ui_ready.set, handle_sigint=False,
                              set_exception_handler=False)
        except BaseException as error:
            terminal._ui_error = error
        finally:
            terminal._closed = True
            terminal._ui_ready.set()
            with terminal._lock:
                if terminal.policy and (terminal.policy.hangup or isinstance(terminal._ui_error, (OSError, EOFError))):
                    if not terminal.detached:
                        terminal.policy.disconnected(terminal)
                if terminal._request:
                    terminal._request['error'] = terminal._ui_error or EOFError()
                    terminal._request['event'].set()
                if terminal.detached:
                    if terminal.release:
                        terminal.release()
                elif terminal._cancel:
                    terminal._cancel()

    terminal._ui_thread = threading.Thread(target=run, name='miniagent-terminal', daemon=True)
    terminal._ui_thread.start()
    terminal._ui_ready.wait()
    if terminal._ui_error:
        raise terminal._ui_error


def stop_app(terminal):
    """Leave the alternate screen before the caller writes any command output."""
    app, thread = terminal._app, terminal._ui_thread
    if app is not None and thread.is_alive():
        def exit_app():
            if app.is_running and not app.is_done:
                app.exit()
        try:
            loop = app.loop
            if loop is not None:
                loop.call_soon_threadsafe(exit_app)
        except RuntimeError:
            pass  # The UI loop already closed.
        thread.join()
    terminal._app, terminal._ui_thread = None, None


def restore_draft(terminal, kind):
    if kind == "read" and terminal.draft and not terminal._input_buffer.text:
        terminal._input_buffer.insert_text(terminal.draft)
        terminal.draft = ""


def request_input(terminal, styles, kind, label='', **kwargs):
    request = dict(kind=kind, label=label, event=threading.Event(), error=None, value=None, **kwargs)
    def prepare():
        with terminal._lock:
            if kind == 'read' and terminal._pending_inputs:
                request['value'] = terminal._pending_queue.pop_first()
                request['event'].set()
                terminal._changed()
                return
            terminal._input_buffer.history = terminal.editor.history if kind in ('read', 'panel') else InMemoryHistory()
            if kind not in ('read', 'panel'):
                terminal._input_buffer.reset()
            terminal._request = request
            restore_draft(terminal, kind)
            terminal._changed()
    if terminal._ui_thread is None:
        terminal._request = request
        ensure_app(terminal, styles)
        if terminal.draft:
            terminal._app.loop.call_soon_threadsafe(restore_draft, terminal, kind)
    else:
        ensure_app(terminal, styles)
        terminal._app.loop.call_soon_threadsafe(prepare)
    while not request['event'].wait(0.1):
        if kind == "read" and terminal.sync_viewer:
            terminal.sync_viewer()
        if terminal._closed:
            raise terminal._ui_error or EOFError()
    if request['error'] is not None:
        raise request['error']
    return request['value']
