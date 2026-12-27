"""Deterministic multistep executor: run a click/fill plan against one window.

A workflow names its controls, so the only thing it cannot express is *order*:
click "Add" to open the entry fields, type three text boxes, click Save. The
plan is executed in order, the live UIA tree is re-read after every click, and
every fill is read back before Save is allowed.

The actions are ``click``/``double_click``, ``key`` and ``fill``, plus one
escape hatch: ``run`` hands a single screen to a script that already knows how
to drive it. Values are supplied by the caller as a plain record (``{key:
value}``); this module never reads a workbook, a row, or a database.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from core.config import AgentConfig, WorkflowConfig, project_root
from core.runtime.errors import RunnerAborted
from core.runtime.pause_guard import PauseGuard
from core.safety.controller import SafetyController
from desktop.input.input import (
    VK_A,
    VK_CONTROL,
    VK_DELETE,
    VK_ESCAPE,
    InputError,
    click_checked,
    double_click_checked,
    paste_text,
    press_chord,
    press_key,
    press_keys,
)
from desktop.screenshots.capture import Capture
from desktop.types import CLICKABLE_CONTROL_TYPES, WindowInfo
from desktop.uia.uia import UIAError, UIAInspection, inspect_window
from execution.actions.models import (
    ClickStep,
    DoubleClickStep,
    FillStep,
    FormStep,
    KeyStep,
    ProgressWait,
    ScriptStep,
)
from execution.verification.confirmation import (
    CONFIRMED,
    REJECTED,
    UNKNOWN,
    ConfirmationResult,
    SaveConfirmer,
)
from execution.verification.controls import (
    EDITABLE_CONTROL_TYPES,
    ResolvedTarget,
    resolve_page_target,
    values_match,
)
from execution.verification.evidence import check_row_appeared, footprint_values
from execution.verification.search import RowSearchUnsupported, find_appended_row

BUTTON_CONTROL_TYPES = CLICKABLE_CONTROL_TYPES

# How long to wait before reading a field again when the first read disagrees.
READ_BACK_RETRY_SECONDS = 0.15

# How long the executor waits for a control that is not there *yet*: a click
# that opens a form hands back a window before the form has finished drawing.
SETTLE_SECONDS = 10.0

# How often to look again while waiting for that form.
SETTLE_POLL_SECONDS = 0.25

#: The placeholder a ``run`` step uses for the values file the run was given.
SCRIPT_VALUES_PLACEHOLDER = "{values_file}"
#: The placeholder a ``run`` step uses for the job's own name, for its log.
SCRIPT_JOB_PLACEHOLDER = "{job_id}"
#: How many of a failed script's own output lines are quoted back.
SCRIPT_OUTPUT_TAIL = 3


@dataclass(frozen=True)
class PlanResult:
    """What one pass over the step plan did."""

    inspection: UIAInspection
    fields: dict[str, ResolvedTarget]
    steps_run: int = 0
    problems: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems


def _running(controller: SafetyController | None) -> bool:
    return controller is None or controller.check()


def _require_running(
    controller: SafetyController | None, message: str
) -> None:
    if not _running(controller):
        raise RunnerAborted(message)


def _wait(controller: SafetyController | None, seconds: float) -> bool:
    if seconds <= 0:
        return _running(controller)
    if controller is not None:
        return controller.wait(seconds)
    time.sleep(seconds)
    return True


def _progress_percent(
    inspection: UIAInspection,
    automation_id: str,
    *,
    use_snapshot_on_error: bool = True,
) -> tuple[float | None, str]:
    """Read one live UIA progress value as a percentage."""
    matches = [
        candidate
        for candidate in inspection.candidates
        if candidate.control_type == "ProgressBar"
        and candidate.automation_id == automation_id
    ]
    if not matches:
        return None, f"ProgressBar id={automation_id!r} was not found"
    if len(matches) != 1:
        return None, f"ProgressBar id={automation_id!r} is ambiguous"

    candidate = matches[0]
    try:
        raw = inspection.read_value(candidate.candidate_id)
    except (UIAError, AttributeError) as exc:
        if not use_snapshot_on_error:
            return (
                None,
                f"ProgressBar id={automation_id!r} could not be read live: {exc}",
            )
        raw = candidate.value
    match = re.search(r"[-+]?\d+(?:[.,]\d+)?", str(raw or ""))
    if match is None:
        return None, f"ProgressBar id={automation_id!r} has no readable numeric value"
    try:
        return float(match.group(0).replace(",", ".")), ""
    except ValueError:
        return None, f"ProgressBar id={automation_id!r} has an invalid value {raw!r}"


def add_button_labels(workflow: WorkflowConfig) -> list[str]:
    """The plan's first click: the button that opens the entry form."""
    for step in workflow.steps:
        if isinstance(step, ClickStep):
            return [step.button] if step.button else []
    return []


def step_keys(workflow: WorkflowConfig) -> list[str]:
    """Every data key the plan fills, in first-use order."""
    keys: dict[str, None] = {}
    for step in workflow.steps:
        if isinstance(step, FillStep):
            keys.setdefault(step.key, None)
    return list(keys)


def _resolved_files(
    values_file: str | Path | None, root: Path
) -> dict[str, str]:
    """What the placeholders in a script step stand for.

    The values file is made absolute once, here: the script runs with the
    project root as its working directory, and a relative path would then mean
    two different files to two readers of the same step.
    """
    if values_file is None:
        return {SCRIPT_VALUES_PLACEHOLDER: ""}
    path = Path(values_file)
    if not path.is_absolute():
        path = root / path
    return {SCRIPT_VALUES_PLACEHOLDER: str(path)}


def script_command(
    step: ScriptStep,
    *,
    values_file: str | Path | None = None,
    job_id: str = "",
    root: str | Path | None = None,
) -> tuple[list[str], str]:
    """The command a ``run`` step executes, and any reason it cannot run.

    Returned as a list, never as a shell string: an argument that contains a
    space or a quote has to arrive at the script exactly as it was written.
    """
    base = Path(root) if root is not None else project_root()
    files = _resolved_files(values_file, base)
    files[SCRIPT_JOB_PLACEHOLDER] = job_id

    def filled(text: str) -> str:
        for placeholder, value in files.items():
            text = text.replace(placeholder, value)
        return text

    script = filled(step.script)
    args = [filled(argument) for argument in step.args]
    if not files[SCRIPT_VALUES_PLACEHOLDER] and any(
        SCRIPT_VALUES_PLACEHOLDER in item for item in [step.script, *step.args]
    ):
        return [], (
            f"the step uses {SCRIPT_VALUES_PLACEHOLDER}, but this run was given no "
            "values file"
        )
    target = Path(script)
    if not target.is_absolute():
        target = base / target
    if target.suffix.casefold() == ".py":
        if not target.is_file():
            return [], (
                f"there is no script at {target}; the registered deterministic "
                "form filler is unavailable"
            )
        # Use the interpreter running the automation, not PATH's `python`.
        # This keeps the filler in the same environment as the launcher and
        # prevents a second Python installation from silently changing GUI or
        # dependency behaviour.
        return [sys.executable, str(target), *args], ""
    if not target.is_file():
        return [], f"there is no script at {target}"
    return [str(target), *args], ""


def run_script(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    cwd: str | Path | None = None,
    output: Callable[[str], None] = print,
    controller: SafetyController | None = None,
    target_handle: int | None = None,
) -> tuple[bool, str]:
    """Supervise a script until it exits, the operator stops, or time runs out."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("FACT_SCRIPT_WINDOW_HANDLE", None)
    if target_handle:
        env["FACT_SCRIPT_WINDOW_HANDLE"] = str(target_handle)
    try:
        with tempfile.TemporaryFile() as transcript:
            process = subprocess.Popen(
                list(command),
                cwd=str(cwd if cwd is not None else project_root()),
                stdout=transcript,
                stderr=subprocess.STDOUT,
                env=env,
            )
            deadline = time.monotonic() + timeout_seconds
            timeout = False
            output_size = 0
            try:
                while process.poll() is None:
                    if controller is not None:
                        size = os.fstat(transcript.fileno()).st_size
                        if not controller.poll_child(progressed=size != output_size):
                            raise RunnerAborted("stopped while waiting for the filler script")
                        output_size = size
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timeout = True
                        break
                    try:
                        process.wait(timeout=min(0.25, remaining))
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired as exc:
                        raise RunnerAborted("the filler script could not be stopped") from exc
                transcript.seek(0)
                lines = []
                for raw in transcript:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        output(f"  | {line}")
                        lines.append(line)
                        if len(lines) > SCRIPT_OUTPUT_TAIL:
                            lines.pop(0)
    except OSError as exc:
        return True, f"it could not be run: {exc}"

    tail = " | ".join(lines)
    if timeout:
        return True, f"it was still running after {timeout_seconds:g}s and was stopped" + (
            f": {tail}" if tail else ""
        )
    if process.returncode != 0:
        return True, f"it exited with code {process.returncode}" + (f": {tail}" if tail else "")
    return False, tail


def execute_form_steps(
    steps: Sequence[FormStep],
    values: dict[str, str],
    *,
    window: WindowInfo,
    inspection: UIAInspection,
    labels: dict[str, str],
    types: dict[str, str],
    controller: SafetyController | None = None,
    delay: float = 0.0,
    pause_after_click: float = 0.5,
    require_foreground: bool = False,
    read_back_retry_seconds: float = READ_BACK_RETRY_SECONDS,
    settle_seconds: float = 0.0,
    start_index: int = 0,
    values_file: str | Path | None = None,
    job_id: str = "",
    script_cwd: str | Path | None = None,
    before_step: Callable[[int, FormStep], bool | UIAInspection | WindowInfo] | None = None,
    before_click: Callable[[int], None] | None = None,
    on_step: Callable[[int, FormStep], None] | None = None,
    reacquire: Callable[[], tuple[WindowInfo, UIAInspection]] | None = None,
    checkpoint_handoff: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    output: Callable[[str], None] = print,
) -> PlanResult:
    """Run the plan in order, re-reading the live UI after every click.

    A click may create the controls the next steps need, so the tree is
    re-inspected after each one; a fill never changes the tree, so its
    read-back uses the inspection that resolved it.

    ``settle_seconds`` is how long a step keeps looking for a control that is
    not on screen yet - a click that opens a form hands back a window before the
    form has finished drawing. Callers that drive a live app pass
    :data:`SETTLE_SECONDS`; a caller that has already read the screen passes 0.

    ``start_index`` skips steps already known to be done (a resumed run): step
    numbers in messages stay absolute, so step 3 of the plan is still "step 3".
    ``before_step`` is called before a step does anything - a precondition, so
    an exception from it runs nothing - and ``on_step`` after it genuinely
    finished, which is where a caller records its checkpoint.
    A checkpoint can supply the inspection for a checked click. With
    ``checkpoint_handoff``, adjacent click and script steps omit the eager
    refresh and let the next checkpoint establish the live target.

    ``values_file`` and ``job_id`` are what a ``run`` step's placeholders stand
    for; ``script_cwd`` is where a script is started (the project root). A
    script is one action, so Stop is honoured before it and after it, not in
    the middle: the script owns its own interrupt key.
    """
    fields: dict[str, ResolvedTarget] = {}
    problems: list[str] = []
    warnings: list[str] = []
    executed = 0
    guard = PauseGuard(controller, window, output)

    def read_again() -> UIAInspection:
        """Re-read the live screen, allowing the target window to change.

        A click can close the window the plan started on (FACT closes Login and
        shows the main menu), so the executor asks the caller for the *current*
        window instead of re-reading a handle that may already be dead.
        """
        nonlocal window, inspection
        if reacquire is not None:
            window, inspection = reacquire()
            guard.set_window(window)
            return inspection
        inspection = inspect_window(window)
        return inspection


    def screen_when_drawn(seconds: float) -> UIAInspection:
        """Re-read the screen, waiting while the window it lands on is opening.

        Clicking Add in FACT can close one window and open another, and for a
        moment there is nothing readable at all. Giving up on that first read
        reports a missing window for a form that was about to appear, so keep
        asking until ``seconds`` have passed.
        """
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            try:
                return read_again()
            except UIAError:
                if time.monotonic() >= deadline:
                    raise
                sleep(SETTLE_POLL_SECONDS)

    def defer_to_next_checkpoint(index: int) -> bool:
        if (
            checkpoint_handoff
            and before_step is not None
            and index < len(steps)
            and isinstance(steps[index], (ClickStep, DoubleClickStep, ScriptStep))
        ):
            # FACT can destroy the old window as soon as input is sent.
            guard.set_window(None)
            return True
        return False

    def inspect_checkpoint(index: int, step: FormStep) -> UIAInspection:
        assert before_step is not None
        nonlocal window
        checked = before_step(index, step)
        if isinstance(checked, UIAInspection):
            window = checked.window
            guard.set_window(window)
            return checked
        if checked:
            return screen_when_drawn(settle_seconds)
        return inspection

    def target_when_drawn(
        label: str, control_types: Sequence[str], seconds: float,
        refresh_target: Callable[[], UIAInspection] | None = None,
    ) -> tuple[ResolvedTarget | None, str]:
        """Resolve a control, waiting for a form that is still being drawn.

        The same rule as :func:`screen_when_drawn`, one level down: the window
        is there but the field the step types into has not been painted yet.
        """
        nonlocal inspection
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            found, warning = resolve_page_target(
                inspection, label=label, control_types=control_types
            )
            if found is not None or time.monotonic() >= deadline:
                return found, warning
            sleep(SETTLE_POLL_SECONDS)
            try:
                inspection = refresh_target() if refresh_target is not None else read_again()
            except UIAError:
                # The window went away while we looked: keep waiting for it.
                continue

    def wait_for_progress(
        condition: ProgressWait, step_number: int, button_label: str
    ) -> bool:
        """Hold a configured click until its UIA progress bar is complete."""
        nonlocal inspection
        wait_started = time.monotonic()
        deadline = wait_started + condition.timeout_seconds
        stable_reads = 0
        stable_since: float | None = None
        last_value: float | None = None
        last_issue = "no progress reading yet"
        live_reads = 0
        refresh_scans = 0
        max_live_read_seconds = 0.0
        max_refresh_scan_seconds = 0.0
        output(
            f"  step {step_number}: waiting for progress bar "
            f"{condition.automation_id!r} to reach {condition.target_percent:g}%"
        )

        while True:
            guard.check(f"stopped while waiting for progress before step {step_number}")
            read_started = time.monotonic()
            last_value, issue = _progress_percent(
                inspection,
                condition.automation_id,
                use_snapshot_on_error=False,
            )
            live_reads += 1
            max_live_read_seconds = max(
                max_live_read_seconds, time.monotonic() - read_started
            )

            if issue:
                # The progress control can be recreated while FACT refreshes
                # the list. Rebuild the tree only when the cached live element
                # is missing or unreadable, not on every poll.
                scan_started = time.monotonic()
                refresh_scans += 1
                try:
                    inspection = inspect_window(window)
                    last_value, issue = _progress_percent(
                        inspection, condition.automation_id
                    )
                except UIAError as exc:
                    last_value = None
                    issue = str(exc)
                finally:
                    max_refresh_scan_seconds = max(
                        max_refresh_scan_seconds,
                        time.monotonic() - scan_started,
                    )

            if issue:
                last_issue = issue
            if last_value is not None and last_value >= condition.target_percent:
                if stable_reads == 0:
                    stable_since = time.monotonic()
                stable_reads += 1
                if stable_reads >= condition.stable_reads:
                    now = time.monotonic()
                    stable_elapsed = (
                        now - stable_since if stable_since is not None else 0.0
                    )
                    output(
                        f"  step {step_number}: progress is "
                        f"{last_value:g}% (ready in "
                        f"{now - wait_started:.2f}s; "
                        f"{condition.target_percent:g}% confirmed over "
                        f"{stable_elapsed:.2f}s; {live_reads} live read(s), "
                        f"{refresh_scans} full refresh scan(s), "
                        f"max live read {max_live_read_seconds:.3f}s, "
                        f"max refresh {max_refresh_scan_seconds:.3f}s)"
                    )
                    return True
            else:
                stable_reads = 0
                stable_since = None
                if last_value is not None:
                    last_issue = f"currently {last_value:g}%"

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                current = (
                    f"last value {last_value:g}%"
                    if last_value is not None
                    else last_issue
                )
                problems.append(
                    f"step {step_number}: progress bar "
                    f"{condition.automation_id!r} did not reach "
                    f"{condition.target_percent:g}% within "
                    f"{condition.timeout_seconds:g}s ({current}); "
                    f"{button_label!r} was not clicked "
                    f"({live_reads} live read(s), {refresh_scans} full refresh "
                    f"scan(s), max live read {max_live_read_seconds:.3f}s, "
                    f"max refresh {max_refresh_scan_seconds:.3f}s)"
                )
                return False
            sleep(min(SETTLE_POLL_SECONDS, remaining))

    for index, step in enumerate(steps, start=1):
        if index <= start_index:
            continue
        if guard.check("stopped while filling the form"):
            # The user took over while the run was paused, so the screen may
            # have changed underneath it: read the live UI again before aiming.
            try:
                inspection = read_again()
            except UIAError as exc:
                problems.append(
                    f"step {index}: could not re-read the window after the "
                    f"pause: {exc}"
                )
                break

        if isinstance(step, ClickStep):
            action = "click"
            label = step.button
            control_types = BUTTON_CONTROL_TYPES
        elif isinstance(step, DoubleClickStep):
            action = "double_click"
            label = step.button
            control_types = BUTTON_CONTROL_TYPES
        elif isinstance(step, ScriptStep):
            # A script is a leaf: it types into the form itself, so the screen
            # it belongs on is checked first, exactly like a fill's. When it
            # returns, the screen belongs to whatever it left behind.
            target = before_step(index, step) if before_step is not None else None
            _require_running(
                controller, f"stopped before step {index} (script)"
            )
            command, complaint = script_command(
                step,
                values_file=values_file,
                job_id=job_id,
                root=script_cwd,
            )
            if complaint:
                problems.append(
                    f"step {index} (run {step.script!r}): {complaint}"
                )
                break
            output(f"  step {index}: run {step.script!r}")
            script_started = time.monotonic()
            failed, detail = run_script(
                command,
                timeout_seconds=step.timeout_seconds,
                cwd=script_cwd,
                output=output,
                controller=controller,
                target_handle=target.handle if isinstance(target, WindowInfo) else None,
            )
            output(
                f"  step {index}: script process finished in "
                f"{time.monotonic() - script_started:.2f}s"
            )
            if failed:
                user_stop_markers = (
                    "stopped from the automation hotkey",
                    "aborted (Ctrl+Alt+X)",
                )
                if any(marker in detail for marker in user_stop_markers):
                    raise RunnerAborted(detail)
                message = f"step {index} (run {step.script!r}): {detail}"
                if step.optional:
                    warnings.append(f"{message}; skipped")
                    output(f"  {message}; skipped")
                    continue
                problems.append(message)
                break
            executed += 1
            if detail:
                output(f"    {detail}")
            # Persist completion before handing off. A following script has
            # its own form-specific UIA checks, and its state checkpoint reads
            # the required controls; avoid a duplicate full-tree scan here.
            if on_step is not None:
                on_step(index, step)
            if defer_to_next_checkpoint(index):
                continue
            if (
                before_step is not None
                and index < len(steps)
                and isinstance(steps[index], ScriptStep)
            ):
                continue
            try:
                inspection = screen_when_drawn(settle_seconds)
            except UIAError as exc:
                problems.append(
                    f"step {index}: the screen could not be read after "
                    f"{step.script!r}: {exc}"
                )
                break
            continue
        elif isinstance(step, KeyStep):
            # A key press aims at nothing: it goes to whatever has focus, which
            # is the field the previous step filled. Keeping it in the plan as
            # its own step is what makes "Tab to commit" visible in the file.
            if before_step is not None:
                before_step(index, step)
            if guard.check(f"stopped before key step {index}"):
                raise RunnerAborted(f"focus changed while preparing key step {index}")
            executed += 1
            try:
                press_keys(step.keys)
            except InputError as exc:
                problems.append(f"step {index} (key {step.keys!r}): {exc}")
                break
            output(f"  step {index}: key {step.keys!r}")
            if on_step is not None:
                on_step(index, step)
            if pause_after_click > 0:
                sleep(pause_after_click)
            try:
                inspection = screen_when_drawn(settle_seconds)
            except UIAError as exc:
                problems.append(
                    f"step {index}: could not re-read the window after "
                    f"pressing {step.keys!r}: {exc}"
                )
                break
            continue
        else:
            action = "fill"
            label = step.field or labels.get(step.key, "")
            control_types = EDITABLE_CONTROL_TYPES

        if not label:
            problems.append(
                f"step {index}: field {step.key!r} has no field label; "
                "add \"field\" to the step"
            )
            break

        is_click = action in ("click", "double_click")
        checkpoint_ran = False
        if is_click and before_step is not None:
            # Check the screen before aiming. A checkpoint may have to wait for
            # the dialog or form the previous step opened, and the window the
            # executor still holds can be the one behind it. Waiting first also
            # means a missing control is reported as "the screen is not the
            # expected one" instead of a misleading "no match".
            checkpoint_ran = True
            try:
                inspection = inspect_checkpoint(index, step)
            except UIAError as exc:
                problems.append(
                    f"step {index}: could not re-read the window after the "
                    f"checkpoint: {exc}"
                )
                break

        target, warning = target_when_drawn(
            label, control_types, settle_seconds,
            (lambda: inspect_checkpoint(index, step)) if is_click and checkpoint_handoff else None,
        )
        if warning:
            warnings.append(f"step {index}: {warning}")
        if target is None:
            message = (
                f"step {index} ({action} {label!r}): no match in the live "
                "window"
            )
            if step.optional:
                if not checkpoint_ran and before_step is not None:
                    before_step(index, step)
                warnings.append(f"{message}; skipped")
                output(f"  {message}; skipped")
                continue
            problems.append(message)
            break

        # Fills read back through the inspection that resolved their target, so
        # they keep the original order: find the field, then confirm the screen.
        if not is_click and before_step is not None:
            before_step(index, step)

        if isinstance(step, ClickStep) and step.wait_for_progress is not None:
            if not wait_for_progress(step.wait_for_progress, index, label):
                break
            target, warning = resolve_page_target(
                inspection, label=label, control_types=control_types
            )
            if target is None:
                problems.append(
                    f"step {index} (click {label!r}): the button was no longer "
                    "available after the progress bar completed"
                )
                break

        if guard.check(f"stopped before step {index}"):
            # The operator could have moved the window or changed the selected
            # row after this step resolved its target. Require a fresh attempt.
            raise RunnerAborted(f"the run was paused after preparing step {index}")
        x, y = target.rect.center
        try:
            if is_click and before_click is not None:
                candidate = next(
                    (
                        item for item in inspection.candidates
                        if item.candidate_id == target.candidate_id
                    ),
                    None,
                )
                if candidate is None or not candidate.enabled:
                    raise InputError(f"the {label!r} control is unavailable or disabled")
                _require_running(controller, f"stopped before clicking {label!r}")
                before_click(index)
            if isinstance(step, DoubleClickStep):
                double_click_checked(
                    x,
                    y,
                    window,
                    require_foreground=require_foreground,
                )
            else:
                click_checked(
                    x,
                    y,
                    window,
                    require_foreground=require_foreground,
                )
        except InputError as exc:
            problems.append(f"step {index} ({action} {label!r}): {exc}")
            break
        executed += 1

        if action in ("click", "double_click"):
            if pause_after_click > 0:
                sleep(pause_after_click)
            output(f"  step {index}: {action.replace('_', '-')} {label!r}")
            # The input was sent successfully. Record it before reading the next
            # screen so an unexpected modal cannot make a Save click replayable.
            if on_step is not None:
                on_step(index, step)
            if defer_to_next_checkpoint(index):
                continue
            try:
                inspection = screen_when_drawn(settle_seconds)
            except UIAError as exc:
                problems.append(
                    f"step {index}: could not re-read the window after "
                    f"clicking {label!r}: {exc}"
                )
                break
            continue

        if delay > 0:
            sleep(delay)
        if guard.check("stopped while filling the form"):
            # Pausing between the click and the paste would leave the field
            # selected and send the paste wherever the user left the focus:
            # click the field again before typing into it.
            again_x, again_y = target.rect.center
            try:
                click_checked(
                    again_x,
                    again_y,
                    window,
                    require_foreground=require_foreground,
                )
            except InputError as exc:
                problems.append(f"step {index} ({action} {label!r}): {exc}")
                break
            if delay > 0:
                sleep(delay)
        value = values.get(step.key, "")
        press_chord(VK_CONTROL, VK_A)
        if value:
            paste_text(value)
        else:
            press_key(VK_DELETE)
        if delay > 0:
            sleep(delay)
        fields[step.key] = target
        output(f"  step {index}: fill {label!r} = {value!r}")

        expected = value
        field_type = types.get(step.key, "text")
        # ``None`` means "cannot tell", not "wrong": the value is unreadable
        # either because the control has no id or because reading it failed, and
        # neither is evidence that the paste did not land.
        observed: str | None = None
        if target.candidate_id is not None:
            try:
                observed = inspection.read_value(target.candidate_id)
            except UIAError as exc:
                warnings.append(
                    f"step {index}: could not read {label!r} back ({exc}); "
                    "relying on the save check"
                )
            if (
                observed is not None
                and not values_match(observed, expected, field_type)
                and read_back_retry_seconds > 0
            ):
                # The target applies a paste a moment after the keystroke, so
                # the first read can arrive before the text does. Look once more
                # before failing a record that was actually filled correctly.
                sleep(read_back_retry_seconds)
                try:
                    observed = inspection.read_value(target.candidate_id)
                except UIAError as exc:
                    warnings.append(
                        f"step {index}: could not read {label!r} back again "
                        f"({exc}); relying on the save check"
                    )
                    observed = None
            if observed is not None and not values_match(observed, expected, field_type):
                problems.append(
                    f"step {index} ({label!r}): read back {observed!r}, "
                    f"expected {expected!r}"
                )
                break

        if on_step is not None:
            on_step(index, step)

    return PlanResult(
        inspection=inspection,
        fields=fields,
        steps_run=executed,
        problems=tuple(problems),
        warnings=tuple(warnings),
    )


def save_screenshot(
    capture: Capture,
    directory: Path,
    label: str,
    attempt: int,
    phase: str,
) -> Path:
    """Save one evidence screenshot and return its path."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    path = directory / f"form_{stamp}_{label}_attempt{attempt}_{phase}.png"
    directory.mkdir(parents=True, exist_ok=True)
    capture.image.save(path)
    return path


def form_is_open(window: WindowInfo, config: AgentConfig) -> bool:
    """True when the Save button is on screen, i.e. the form is still open."""
    try:
        inspection = inspect_window(window)
    except UIAError:
        return False
    target, _warning = resolve_page_target(
        inspection,
        label=config.actions.save_button,
        control_types=BUTTON_CONTROL_TYPES,
    )
    return target is not None


def clear_open_form(
    window: WindowInfo,
    config: AgentConfig,
    *,
    output: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Close a form left open by a failed attempt; False when it will not close.

    Retrying with the previous form still open clicks "add" on top of it and the
    fills land in the abandoned form: a duplicate record, or one holding another
    record's values. Closing it first is the only safe way to start again.
    """
    if not form_is_open(window, config):
        return True
    output("  a form from the failed attempt is still open; closing it")
    press_key(VK_ESCAPE)
    sleep(0.3)
    if not form_is_open(window, config):
        output("  the form was closed")
        return True
    output("  the form did not close, so the record will not be retried")
    return False


def read_save_window(window: WindowInfo) -> UIAInspection | None:
    """The screen a save is checked against, wide enough to see list records."""
    try:
        return inspect_window(window, include_data_items=True)
    except UIAError:
        return None


def verify_save(
    *,
    config: AgentConfig,
    confirmation: SaveConfirmer | None,
    window: WindowInfo,
    before: UIAInspection | None,
    post: Capture,
    evidence: str,
    values: dict[str, str],
    anchor_labels: Sequence[str] = (),
    output: Callable[[str], None] = print,
) -> ConfirmationResult:
    """Decide whether the Save worked: the model reads the screen, or we do.

    ``verifier: "row"`` is the local path - no model call, no screenshot sent
    anywhere. It needs the screen as it was before the click, so a record that
    was already listed cannot be mistaken for the new one. When the new record
    landed below the fold the screen is scrolled down looking for it, never
    upwards. ``verifier: "none"`` is the "just fill and save it" mode: the
    screen is not read at all, and every Save counts as done.
    """
    if config.confirmation.verifier == "none":
        return ConfirmationResult(
            outcome=CONFIRMED,
            reason="the screen is not checked (verifier: none)",
            source="no check",
        )
    if config.confirmation.verifier == "row":
        after = read_save_window(window)
        if after is None:
            return ConfirmationResult(
                outcome=UNKNOWN,
                reason="could not read the window after Save",
                source="window text",
            )
        footprint = footprint_values(config)
        result = check_row_appeared(
            before,
            after,
            values,
            footprint,
            config.confirmation.error_patterns,
        )
        if (
            result.outcome in (CONFIRMED, REJECTED)
            or not config.scrolling.enabled
        ):
            return result
        search = find_appended_row(
            after,
            window=window,
            before=before,
            values=values,
            footprint=footprint,
            error_patterns=config.confirmation.error_patterns,
            anchor_labels=anchor_labels,
            max_screens=config.scrolling.max_screens,
            settle_seconds=config.scrolling.settle_seconds,
            wheel_notches=config.scrolling.wheel_notches,
            note=output,
        )
        if search.fatal:
            raise RowSearchUnsupported(search.fatal)
        return search.result
    if confirmation is None:
        return ConfirmationResult(
            outcome=UNKNOWN,
            reason="no text confirmer was given, so the Save cannot be confirmed",
        )
    return confirmation.confirm(post.image, weak_hint=evidence)


__all__ = [
    "BUTTON_CONTROL_TYPES",
    "PlanResult",
    "READ_BACK_RETRY_SECONDS",
    "add_button_labels",
    "clear_open_form",
    "execute_form_steps",
    "form_is_open",
    "read_save_window",
    "SCRIPT_JOB_PLACEHOLDER",
    "SCRIPT_VALUES_PLACEHOLDER",
    "run_script",
    "save_screenshot",
    "script_command",
    "step_keys",
    "verify_save",
]
