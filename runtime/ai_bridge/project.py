"""
Project and track management: open / create / save / close projects and add,
rename, duplicate or remove tracks.

The MIDI Remote script only runs while a project is *active*, so opening and
closing work without the bridge: Cubase is launched with the project path
(an already running Cubase takes the file over) and its dialogs are answered
through window messages (runtime/ai_bridge/desktop.py). Observed on Cubase 15:

    open .cpr by path -> [template only] "select project folder" picker
                      -> "activate new project?"          (激活 / 否)
                      -> [rate differs] sample-rate prompt (调整工程设置 / 允许不同采样率)
    File/Close        -> [modified] 保存 / 不保存 / 取消
    closing the active project leaves the others *inactive* (bridge offline);
    reopening an open project does not activate it, closing its window and
    reopening does.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from runtime.ai_bridge.client import BridgeClient, BridgeError

DEFAULT_TEMPLATE = Path(r"C:\Program Files\Steinberg\Cubase 15\Project Templates\Cubase Pro\Piano Page Layout.cpr")
# Made by the first cubase_new_project from DEFAULT_TEMPLATE (tracks removed, editors closed); being a normal
# project it opens without the template folder prompt.
BLANK_PROJECT = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "KIStudio" / "AIBridge" / "Blank.cpr"
PROJECTS_ROOT = Path.home() / "Documents" / "Cubase Projects"

ACTIVATE = ("激活", "Activate")
# Opening a .cpr that was copied/moved: "use the new (1) or the old (2) project folder?"
NEW_FOLDER = ("新建", "New")
OLD_FOLDER = ("旧", "Old")
SAVE = ("保存", "Save")
DONT_SAVE = ("不保存", "Don't Save", "Do Not Save")
CANCEL = ("取消", "Cancel")
# Removing a track that holds events asks a Yes/No question right after the command.
REMOVE = ("移除", "删除", "Remove", "Delete", "是", "Yes")
ADD_TRACK_TITLES = ("添加轨道", "Add Track")

TRACK_COMMANDS = {
    "audio": "AddTrack/Audio",
    "audio_mono": "AddTrack/Audio Mono",
    "instrument": "AddTrack/Instrument",
    "midi": "AddTrack/MIDI",
    "sampler": "AddTrack/Sampler",
    "drum": "AddTrack/Drum",
    "group": "AddTrack/Group Channel",
    "fx": "AddTrack/FX Channel",
    "folder": "AddTrack/Folder",
    "vca": "AddTrack/VCA Fader",
    "marker": "AddTrack/Marker",
    "chord": "AddTrack/Chord",
    "tempo": "AddTrack/Tempo",
}


class ProjectError(BridgeError):
    def __init__(self, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.details = details


class ProjectOps:
    def __init__(self, client: BridgeClient, desk: Any = None, ops_factory: Callable[[BridgeClient], Any] | None = None) -> None:
        if desk is None:
            from runtime.ai_bridge import desktop as desk  # Windows only
        if ops_factory is None:
            from runtime.ai_bridge.ops import BridgeOps as ops_factory
        self.c = client
        self.desk = desk
        self._ops_factory = ops_factory

    # ------------------------------------------------------------- helpers --

    def _ops(self) -> Any:
        self.c.ensure()
        return self._ops_factory(self.c)

    def _bridge_up(self, timeout: float) -> bool:
        """(Re)connect with a fresh state cache: after a project switch the old one is stale."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.c.reset_state()
                self.c.ensure()
                return True
            except BridgeError:
                if time.monotonic() > deadline:
                    return False
                time.sleep(1.0)

    def guard_single_project(self) -> None:
        """Key commands go to Cubase's front project window, the bridge to the *active* project.
        With several projects open they can differ, so command-based operations refuse."""
        open_projects = self.desk.project_windows()
        if len(open_projects) > 1:
            raise ProjectError(
                f"{len(open_projects)} projects are open ({', '.join(open_projects)}): Cubase applies commands to the "
                "front window but the bridge to the active project. Close the others first "
                "(cubase_open_project with close_others, or cubase_close_project).",
                {"open_projects": open_projects},
            )

    def _dialog(self) -> Any:
        """First dialog that asks something. Button-less windows ("正在加载 MixConsole" ...) are progress windows."""
        for d in self.desk.dialogs():
            if d.buttons:
                return d
        return None

    def _answer(self, d: Any, captions: tuple[str, ...]) -> bool:
        button = self.desk.find_button(d, *captions)
        if button is None:
            return False
        self.desk.click(button)
        return True

    def _answer_prefix(self, d: Any, prefixes: tuple[str, ...], click: bool = True) -> bool:
        """Buttons like '新建 (1)' carry a suffix; match by prefix."""
        for caption, hwnd in d.buttons.items():
            if any(caption.strip().casefold().startswith(p.casefold()) for p in prefixes):
                if click:
                    self.desk.click(hwnd)
                return True
        return False

    def _pending(self, d: Any, why: str) -> ProjectError:
        return ProjectError(f"{why}; Cubase shows a dialog that needs a decision (answer it with cubase_answer_dialog)",
                            d.describe())

    def _project_window(self, name: str) -> int | None:
        for h, title, _ in self.desk.top_windows():
            for word in self.desk.PROJECT_WINDOW_WORDS:
                if word in title and title.split(word, 1)[1].strip() == name:
                    return h
        return None

    # ------------------------------------------------------------ projects --

    def list_projects(self) -> dict[str, Any]:
        open_projects = self.desk.project_windows()
        try:
            self.c.ensure()
            self.c.request("hello", timeout=1.5)  # a live answer, not just an open port
            bridge = True
        except BridgeError:
            self.c.close()
            bridge = False
        return {
            "open_projects": open_projects,
            "bridge_online": bridge,
            "dialogs": [d.describe() for d in self.desk.dialogs()],
            "note": None if bridge or not open_projects else
            "no project is active (the bridge only runs in the active project); reopen one with cubase_open_project",
        }

    def _close_window(self, name: str, others: str) -> dict[str, Any]:
        hwnd = self._project_window(name)
        if hwnd is None:
            return {"project": name, "closed": True}
        self.desk.close_window(hwnd)
        answered = None
        for _ in range(20):
            time.sleep(0.4)
            d = self._dialog()
            if d is not None and self.desk.find_button(d, *SAVE) and self.desk.find_button(d, *DONT_SAVE):
                if others == "save":
                    self._answer(d, SAVE)
                elif others == "discard":
                    self._answer(d, DONT_SAVE)
                else:
                    self._answer(d, CANCEL)
                    return {"project": name, "closed": False, "reason": "unsaved changes"}
                answered = others
            elif name not in self.desk.project_windows():
                return {"project": name, "closed": True, "unsaved_changes": answered}
        return {"project": name, "closed": name not in self.desk.project_windows(), "unsaved_changes": answered}

    def _close_projects(self, names: list[str], others: str) -> list[dict[str, Any]]:
        """Close project windows; stop at the first one that has unsaved changes under 'keep_if_unsaved'."""
        policy = {"save": "save", "discard": "discard"}.get(others, "keep")
        closed: list[dict[str, Any]] = []
        for n in names:
            r = self._close_window(n, policy)
            closed.append(r)
            if not r["closed"]:
                raise ProjectError(
                    f"{n} has unsaved changes (Cubase may also flag a project right after opening it), so nothing "
                    "was opened; ask the user, then pass others='save' or others='discard'",
                    {"closed": closed},
                )
        return closed

    def open_project(
        self, path: str, close_others: bool = True, others: str = "keep_if_unsaved",
        sample_rate: str = "ask", folder: str | None = None, timeout: float = 90.0,
    ) -> dict[str, Any]:
        """Open a .cpr. others: how to treat unsaved changes of projects closed on the way
        ('save' | 'discard' | 'keep_if_unsaved' = leave such a project open)."""
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise ProjectError(f"project file not found: {p}")
        name = p.stem
        steps: list[str] = []
        open_now = self.desk.project_windows()
        if open_now == [name] and self._bridge_up(2.0):
            return {"ok": True, "project": name, "steps": ["already open and active"], "open_projects": [name], "closed": []}
        # Close first, so a project that cannot be closed stops everything before anything is opened.
        # An open copy of the target is closed too: reopening an open project does not activate it.
        closed = self._close_projects([n for n in open_now if n == name or close_others], others)
        if closed:
            steps.append("closed: " + ", ".join(r["project"] for r in closed))
        before = set(self.desk.project_windows())
        self.desk.launch_with(str(p))
        steps.append("launched Cubase with the project path")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.6)
            d = self._dialog()
            if d is None:
                if name in self.desk.project_windows() and name not in before:
                    break
                continue
            if d.standard and self.desk.find_button(d, *self.desk.SELECT_FOLDER):
                self.desk.answer_folder_picker(d, folder or str(p.parent))
                steps.append("project folder: " + (folder or str(p.parent)))
            elif self._answer(d, ACTIVATE):
                steps.append("activated the new project")
            elif self._answer_prefix(d, OLD_FOLDER, click=False) and self._answer_prefix(d, NEW_FOLDER):
                # A .cpr copied from another folder: use its new location as the project folder.
                steps.append("project folder: the file's new location")
            elif self.desk.find_button(d, *self.desk.SAMPLE_RATE_ADJUST):
                if sample_rate == "adjust":
                    self._answer(d, self.desk.SAMPLE_RATE_ADJUST)
                    steps.append("sample rate: adjusted the project to the audio device")
                elif sample_rate == "keep":
                    self._answer(d, self.desk.SAMPLE_RATE_KEEP)
                    steps.append("sample rate: kept the project's rate")
                else:
                    raise self._pending(d, "the project's sample rate differs from the audio device "
                                           "(pass sample_rate='adjust' or 'keep')")
            else:
                raise self._pending(d, f"opening {name}")
        else:
            raise ProjectError(f"{name} did not open within {timeout:.0f} s", {"dialogs": [x.describe() for x in self.desk.dialogs()]})
        online = self._bridge_up(30.0)
        open_now = self.desk.project_windows()
        result = {"ok": online, "project": name, "path": str(p), "steps": steps, "closed": closed,
                  "open_projects": open_now, "bridge_online": online}
        if len(open_now) > 1:
            result["warning"] = ("other projects are still open (unsaved changes kept them); track and command tools "
                                 "refuse until only one project is open")
        return result

    def new_project(self, name: str, folder: str | None = None, template: str | None = None,
                    others: str = "keep_if_unsaved") -> dict[str, Any]:
        """Create <folder>/<name>.cpr. Default source: our blank project (made once from a factory template).
        Open projects are closed first (see open_project's `others`)."""
        target_dir = Path(folder).expanduser() if folder else PROJECTS_ROOT / name
        target = target_dir / f"{name}.cpr"
        if target.exists():
            raise ProjectError(f"{target} already exists; open it with cubase_open_project")
        if template:
            source = Path(template).expanduser()
        else:
            source = BLANK_PROJECT if BLANK_PROJECT.is_file() else DEFAULT_TEMPLATE
        if not source.is_file():
            raise ProjectError(f"template not found: {source}")
        closed = self._close_projects(self.desk.project_windows(), others)
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        opened = self.open_project(str(target), sample_rate="adjust", folder=str(target_dir))
        removed: list[str] = []
        if not opened["bridge_online"]:
            raise ProjectError(f"{name} opened but the bridge did not come online", opened)
        if template is None:
            # Factory templates bring tracks and editor windows (the score editor of "Piano Page Layout").
            for d in self.desk.dialogs():
                if not d.buttons and d.title not in ADD_TRACK_TITLES:
                    self.desk.close_window(d.hwnd)
            ops = self._ops()
            for _ in range(64):
                tracks = ops.list_channels()["tracks"]
                if not tracks:
                    break
                removed.append(tracks[0]["name"])
                self.remove_track(tracks[0]["position"], confirm=True, _ops=ops)
        self.save_project()
        if template is None and source == DEFAULT_TEMPLATE:
            BLANK_PROJECT.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(target, BLANK_PROJECT)
        # The open projects were closed above, before open_project ran, so its own `closed` is usually empty.
        closed += opened["closed"]
        steps = (["closed: " + ", ".join(r["project"] for r in closed)] if closed else []) + \
            [s for s in opened["steps"] if not s.startswith("closed: ")]
        return {"ok": opened["ok"], "project": name, "path": str(target), "source": str(source),
                "removed_template_tracks": removed, "steps": steps, "closed": closed,
                "open_projects": opened["open_projects"], "bridge_online": opened["bridge_online"]}

    def save_project(self) -> dict[str, Any]:
        self.guard_single_project()
        ops = self._ops()
        ops.run_command("File/Save", confirm=True)
        time.sleep(0.8)
        d = self._dialog()
        if d is not None:
            raise self._pending(d, "saving")
        return {"ok": True, "saved": True}

    def close_project(self, save: bool | None = None) -> dict[str, Any]:
        """Close the active project. save=None refuses when there are unsaved changes."""
        self.guard_single_project()
        ops = self._ops()
        before = self.desk.project_windows()
        ops.run_command("File/Close", confirm=True)
        answered = None
        for _ in range(20):
            time.sleep(0.4)
            d = self._dialog()
            if d is not None and self.desk.find_button(d, *SAVE) and self.desk.find_button(d, *DONT_SAVE):
                if save is None:
                    self._answer(d, CANCEL)
                    raise ProjectError("the project has unsaved changes; pass save=true or save=false")
                self._answer(d, SAVE if save else DONT_SAVE)
                answered = "saved" if save else "discarded"
            elif d is not None:
                raise self._pending(d, "closing")
            elif len(self.desk.project_windows()) < len(before):
                break
        remaining = self.desk.project_windows()
        return {
            "ok": len(remaining) < len(before), "unsaved_changes": answered, "open_projects": remaining,
            "note": "the remaining projects are inactive (bridge offline); reopen one with cubase_open_project" if remaining else None,
        }

    # -------------------------------------------------------------- tracks --

    def _wait_add_dialog(self, timeout: float = 2.5) -> Any:
        def find():
            for d in self.desk.dialogs():
                if d.title in ADD_TRACK_TITLES:
                    return d
            return None

        return self.desk.wait_for(find, timeout)

    def add_track(self, kind: str = "audio", name: str | None = None, count: int = 1) -> dict[str, Any]:
        command = TRACK_COMMANDS.get(kind)
        if command is None:
            raise ProjectError(f"unknown track type {kind!r}", sorted(TRACK_COMMANDS))
        self.guard_single_project()
        ops = self._ops()
        st = ops.st
        added = []
        for n in range(max(1, int(count))):
            before = [t["name"] for t in ops.list_channels(include_empty=False)["tracks"]]
            sel_before = st.title("sel", 0)
            s0 = st.seq
            ops.run_command(command)
            d = self._wait_add_dialog()
            if d:
                self.desk.press(d.hwnd, 0x0D)  # Enter confirms the dialog's defaults
            changed = ops.c.wait_for(lambda: st.title_seq.get(("sel", 0), 0) > s0, 4.0)
            ops.c.settle(["ch", "sel"], s0, first_ms=200, quiet_ms=150)
            new_name = st.title("sel", 0)
            if not changed and new_name == sel_before:
                d = self._dialog()
                if d is not None:
                    raise self._pending(d, f"adding a {kind} track")
            entry = {"type": kind, "name": new_name}
            if name:
                wanted = name if count == 1 else f"{name} {n + 1}"
                entry["name"] = self.rename_selected(wanted, ops)["name"]
            after = ops.list_channels()["tracks"]
            entry["position"] = next((t["position"] for t in after if t["name"] == entry["name"] and t["name"] not in before), None)
            if kind == "fx":
                entry.update(self._clear_dialog_effects(ops, entry["position"] or entry["name"]))
            added.append(entry)
        return {"ok": all(a["name"] for a in added), "added": added}

    @staticmethod
    def _clear_dialog_effects(ops: Any, channel: Any) -> dict[str, Any]:
        """The Add FX Track dialog loads the effect it shows (the last one picked; REVerence by default) into
        insert slot 1. Remove it so an FX track starts empty and cubase_load_plugin fills slot 1. The plug-in
        was just created with default settings, so nothing is lost."""
        if ops.direct is None:
            return {"note": "Cubase 14 cannot remove plug-ins through the bridge: the effect preselected in the "
                            "Add FX Track dialog may sit in insert slot 1 (check with cubase_list_inserts)"}
        removed, kept = [], []
        try:
            for ins in ops.direct.list_inserts(channel)["inserts"]:
                ok = ops.direct.remove_plugin(channel, ins["slot"])["ok"]
                (removed if ok else kept).append(f"{ins['plugin']} (slot {ins['slot']})")
        except BridgeError as e:
            kept.append(f"? ({e})")
        result: dict[str, Any] = {"removed_dialog_effects": removed}
        if kept:
            # The track exists either way, so report instead of failing the whole call.
            result["note"] = ("could not remove the effect the Add FX Track dialog loaded: " + ", ".join(kept) +
                              "; check with cubase_list_inserts")
        return result

    def rename_selected(self, name: str, ops: Any = None) -> dict[str, Any]:
        ops = ops or self._ops()
        st = ops.st
        old = st.title("sel", 0)
        ops.run_command("Edit/Rename First Selected Track")
        edit = self.desk.wait_for(lambda: self.desk.in_place_edit(), 2.0)
        if not edit:
            raise ProjectError("Cubase did not open the track name editor")
        s0 = st.seq
        self.desk.set_text(edit, name)
        self.desk.press(edit, 0x0D)
        ok = ops.c.wait_for(lambda: st.title("sel", 0) == name, 2.0)
        ops.c.settle(["ch", "sel"], s0, first_ms=150, quiet_ms=100)
        return {"ok": ok, "old_name": old, "name": st.title("sel", 0)}

    def rename_track(self, channel: Any, name: str) -> dict[str, Any]:
        self.guard_single_project()
        ops = self._ops()
        ref = ops.resolve(channel)
        sel = ops.select(ref)
        if not sel["ok"]:
            raise ProjectError(f"could not select {ref.name!r}")
        return self.rename_selected(name, ops)

    def remove_track(self, channel: Any, confirm: bool = False, _ops: Any = None) -> dict[str, Any]:
        if not confirm:
            raise ProjectError("removing a track deletes its events and settings; pass confirm=true if the user asked for it")
        self.guard_single_project()
        ops = _ops or self._ops()
        ref = ops.resolve(channel)
        if not ops.select(ref)["ok"]:
            raise ProjectError(f"could not select {ref.name!r}")
        before = len(ops.list_channels()["tracks"])
        s0 = ops.st.seq
        ops.run_command("Project/Remove Selected Tracks", confirm=True)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            time.sleep(0.3)
            d = self._dialog()
            if d is not None:
                if not self._answer(d, REMOVE):
                    raise self._pending(d, f"removing {ref.name}")
                continue
            if ops.st.seq > s0 and len([i for i in range(ops.nch) if ops.st.title("ch", i)]) < before:
                break
        ops.c.settle(["ch", "sel"], s0, first_ms=200, quiet_ms=150)
        remaining = [t["name"] for t in ops.list_channels()["tracks"]]
        return {"ok": len(remaining) < before, "removed": ref.name, "tracks": remaining}

    def duplicate_track(self, channel: Any, name: str | None = None) -> dict[str, Any]:
        self.guard_single_project()
        ops = self._ops()
        ref = ops.resolve(channel)
        if not ops.select(ref)["ok"]:
            raise ProjectError(f"could not select {ref.name!r}")
        s0 = ops.st.seq
        ops.run_command("Project/Duplicate Tracks")
        ops.c.wait_for(lambda: ops.st.title_seq.get(("sel", 0), 0) > s0, 3.0)
        ops.c.settle(["ch", "sel"], s0, first_ms=200, quiet_ms=150)
        result = {"ok": True, "source": ref.name, "copy": ops.st.title("sel", 0)}
        if name:
            result["copy"] = self.rename_selected(name, ops)["name"]
        return result

    # ------------------------------------------------------------- dialogs --

    def answer_dialog(self, button: str, title: str | None = None) -> dict[str, Any]:
        ds = [d for d in self.desk.dialogs() if title is None or d.title == title]
        if not ds:
            raise ProjectError("no Cubase dialog is open")
        d = ds[0]
        if button.lower() in ("enter", "escape"):
            self.desk.press(d.hwnd, 0x0D if button.lower() == "enter" else 0x1B)
        elif not self._answer(d, (button,)):
            raise ProjectError(f"the dialog has no button {button!r}", d.describe())
        time.sleep(0.6)
        return {"ok": True, "answered": d.describe(), "dialogs_now": [x.describe() for x in self.desk.dialogs()]}
