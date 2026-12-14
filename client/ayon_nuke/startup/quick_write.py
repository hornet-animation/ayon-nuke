import nuke
import os
import re
from ayon_nuke import api
import json
import hornet_deadline_utils
from ayon_core.lib import Logger
from ayon_core.settings import get_current_project_settings

import ayon_nuke.api.lib as lib
from ayon_nuke.version import __version__ as ADDON_VERSION
from hornet_deadline_utils import save_script_with_render, deadlineNetworkSubmit

from ayon_nuke.api.lib import (
    create_write_node,
    INSTANCE_DATA_KNOB,
    get_ovs_pathing,
)

try:
    import nukescripts
except ImportError:
    nukescripts = None


log = Logger.get_logger(__name__)

# Bumped whenever OVS/publish behavior changes, so a live (dev-mode) session
# can be verified against the source. Printed at module load and echoed by
# the OVS flows.
QUICK_WRITE_REV = "ovs-publish-revC"

nuke.tprint(
    "[hornet quick_write {}] loaded from: {}".format(
        QUICK_WRITE_REV, os.path.abspath(__file__)
    )
)

# Hidden knob that stamps the AYON nuke addon (bundle) version that created
# the node. Sourced from ayon_nuke.version.__version__, which create_package.py
# rewrites from package.py on every build -- so a version bump + rebuild updates
# this automatically for newly created nodes, with no edits here.
ADDON_VERSION_KNOB = "hornet_addon_version"

# Group-level knob holding the render output path. Named "file" with the
# label "File Output"; older nodes carry the legacy knob (named and labelled
# "File output") until their panel is rebuilt, so lookups must try both.
FILE_OUTPUT_KNOB = "file"
FILE_OUTPUT_LABEL = "File Output"
LEGACY_FILE_OUTPUT_KNOB = "File output"


def get_file_output_knob(node):
    """Return the group's file-output knob (current or legacy name), or None."""
    return node.knob(FILE_OUTPUT_KNOB) or node.knob(LEGACY_FILE_OUTPUT_KNOB)


# Passive cross-shot warning applied to pasted nodes (see flag_foreign_shot).
FOREIGN_SHOT_LABEL_PREFIX = "FOREIGN SHOT: "
FOREIGN_SHOT_TILE_COLOR = 0xE8822EFF  # same orange as the obsolete backdrops
PRERENDER_TILE_COLOR = 2880113407
ADOPTED_TILE_COLOR = 0xCC0000FF  # red: node was adopted, needs a re-render

# dict mapping extension to list of exposed parameters from write node to top level group node
knobMatrix = {
    "exr": ["compression", "autocrop", "datatype", "heroview", "metadata",
            "interleave"],
    "png": ["datatype"],
    "dpx": ["datatype"],
    "tiff": ["datatype", "compression"],
    "jpeg": [],
}

universalKnobs = ["colorspace", "views", "raw"]

knobMatrix = {key: universalKnobs + value for key, value in knobMatrix.items()}
presets = {
    "exr": [
        ("channels", "rgba"),
        ("datatype", "16 bit half"),
    ],
    "png": [
        ("channels", "rgba"),
        ("datatype", "16 bit"),
    ],
    "dpx": [
        ("channels", "rgb"),
        ("datatype", "10 bit"),
        ("big endian", True),
    ],
    "jpeg": [("channels", "rgb")],
}


# ---------------------------------------------------------------------------
# Quick Write / OVS default settings
#
# Layered config, resolved fresh at node creation:
#     user TOML  overrides  project TOML  overrides  hardcoded fallback
#
# menu.py declares the editable hardcoded fallback + the two TOML locations
# at its top and injects them via configure_defaults() at startup (keeps the
# knobs to tweak in one obvious place, avoids a menu<->quick_write import
# cycle). The values below are only used if that injection hasn't run (e.g. a
# bare module reload). TOML files are re-read on every node create, so editing
# them takes effect without a Nuke restart; editing menu.py needs a restart.
# ---------------------------------------------------------------------------
_QW_DEFAULTS = {
    "deadlinePriority": 90,
    "deadlineChunkSize": 1,
    "concurrentTasks": 1,
    # Deadline task timeout in minutes; 0 = none. A task still running past it
    # is errored (OnTaskTimeout=Error), which Deadline then requeues, so a hung
    # frame gets picked up again instead of holding a worker forever. Lives in
    # the submit popup only (no node knob); this is the popup's starting value
    # and what skip-popup submits use.
    "deadlineTaskTimeout": 0,
    # Channels new Hornet PreWrite nodes start with ("" = leave Nuke's default).
    "prerender_channels": "rgba",
    # Drive letters the farm cannot see. Any Read/DeepRead whose file (or
    # proxy) path lives on one of these blocks farm submission outright.
    # Comma/space separated letters; "" disables the check.
    "forbidden_read_drives": "C",
    # Where "Ingest" copies Reads found on a forbidden drive at submit time;
    # {workdir} = the shot's AYON work dir (the saved script's dir if unset).
    "local_read_ingest_dir": "{workdir}/ingest",
    # Farm copy of the script: "off" = full copy as before, "reads" = full
    # copy minus Read nodes nothing depends on, "log" = full copy plus a
    # report of what "on" would strip, "on" = only the nodes upstream of the
    # submitted write (full copy kept beside it as *_full.nk).
    "sanitize_render_script": "reads",
    # Warn before rendering/submitting a write set to more than rgba (e.g.
    # "all"). The warning's "don't warn me again" writes this False to the
    # user TOML; re-enable via Quick Write Defaults.
    "warn_extra_channels": True,
    "deadlinePool": "",          # "" -> the project's primary Deadline pool
    "deadlineGroup": "nuke",
    # Text filter applied to the Deadline Group dropdown (case-insensitive
    # substring); "" shows every group. No match -> the full list.
    "deadlineGroupFilter": "nuke",
    "generate_review_media": True,
    # Same toggle for precomp (prerender) nodes; separate so precomps can stay
    # off by default -- every publish with it on runs the ffmpeg profiles.
    "prerender_generate_review_media": False,
    "burnin": False,
    "publish_on_farm": False,
    # EXR compression applied to the interior Write whenever file_type becomes
    # exr (node creation included). Matched by prefix against Nuke's own
    # labels ("DWAA (32 scanlines)", "PIZ Wavelet ..."), so "DWAA", "PIZ",
    # "Zip" all work. "" leaves Nuke's default alone.
    "compression": "DWAA",
}
_QW_PROJECT_TOML = "{project_root}/assets/nuke/config/quick_write.toml"
_QW_USER_TOML = "~/.nuke/quick_write.toml"


def configure_defaults(defaults=None, project_toml=None, user_toml=None):
    """Inject the editable defaults/paths declared at the top of menu.py."""
    global _QW_DEFAULTS, _QW_PROJECT_TOML, _QW_USER_TOML
    if defaults:
        _QW_DEFAULTS = dict(defaults)
    if project_toml:
        _QW_PROJECT_TOML = project_toml
    if user_toml:
        _QW_USER_TOML = user_toml


def _read_toml(path):
    """Parse a TOML file to a dict; {} if missing/unparseable. Uses stdlib
    tomllib (3.11+), falling back to tomli, then toml -- all present in the
    AYON dependency set."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        try:
            import tomllib as _t
        except ImportError:
            import tomli as _t
        with open(path, "rb") as f:
            return _t.load(f) or {}
    except ImportError:
        try:
            import toml as _t2
            with open(path, "r", encoding="utf-8") as f:
                return _t2.load(f) or {}
        except Exception as e:
            log.warning(f"No TOML parser available; ignoring {path} ({e})")
    except Exception as e:
        log.warning(f"Could not read defaults TOML {path}: {e}")
    return {}


def _resolve_project_root():
    """Absolute project directory (anatomy work root + project name), or ''."""
    try:
        from ayon_core.pipeline import Anatomy
        root = Anatomy().roots["work"].value.replace("\\", "/").rstrip("/")
        return "{}/{}".format(root, os.environ.get("AYON_PROJECT_NAME", ""))
    except Exception as e:
        log.warning(f"Could not resolve project root for defaults: {e}")
        return ""


def _merge_toml_over(merged, path):
    """Layer a TOML file's values (top-level keys and/or a [quick_write]
    table) over `merged`, in place, for keys we recognise."""
    data = _read_toml(path)
    if not isinstance(data, dict):
        return
    candidates = {k: v for k, v in data.items() if not isinstance(v, dict)}
    if isinstance(data.get("quick_write"), dict):
        candidates.update(data["quick_write"])
    applied = False
    for k, v in candidates.items():
        if k in merged:
            merged[k] = v
            applied = True
    if applied:
        nuke.tprint(
            "[hornet quick_write {}] applied defaults from {}".format(
                QUICK_WRITE_REV, path
            )
        )


def get_quick_write_defaults():
    """Resolved defaults dict: hardcoded <- project TOML <- user TOML."""
    merged = dict(_QW_DEFAULTS)
    project_toml = os.path.expanduser(
        _QW_PROJECT_TOML.replace("{project_root}", _resolve_project_root())
    )
    user_toml = os.path.expanduser(_QW_USER_TOML)
    _merge_toml_over(merged, project_toml)   # project first ...
    _merge_toml_over(merged, user_toml)      # ... user overrides
    return merged


def _apply_default_compression(interior, ftype):
    """Set the interior Write's EXR compression to the configured default.

    Runs on every file_type change (node creation included) and only for
    exr. The default comes from the TOML layers ("compression" key) and is
    prefix-matched, case-insensitively, against Nuke's own labels -- so
    "DWAA" selects "DWAA (32 scanlines)" whatever the version's exact text,
    and can never match DWAB. "" leaves Nuke's default alone.
    """
    if interior is None or ftype != "exr":
        return
    want = str(get_quick_write_defaults().get("compression") or "").strip()
    if not want:
        return
    knob = interior.knob("compression")
    if knob is None:
        return
    try:
        target = next(
            (v for v in knob.values()
             if v.strip().lower().startswith(want.lower())),
            None,
        )
    except Exception:
        return
    if target is None:
        log.warning(f"No EXR compression matching '{want}' on this Nuke")
        return
    if knob.value() != target:
        knob.setValue(target)


def _default_task_timeout():
    """Deadline task timeout (minutes) from the TOML-layered defaults; 0 = none."""
    try:
        return max(0, int(get_quick_write_defaults().get("deadlineTaskTimeout") or 0))
    except (TypeError, ValueError):
        return 0


def _apply_prerender_channels(write):
    """Set a new PreWrite's interior Write channels to the configured default
    ("prerender_channels", e.g. "rgba"; "" leaves Nuke's default)."""
    try:
        wanted = str(get_quick_write_defaults().get("prerender_channels") or "").strip()
    except Exception:
        return
    if not wanted or write is None:
        return
    knob = write.knob("channels")
    if knob is None:
        return
    try:
        knob.setValue(wanted)
    except Exception as exc:
        log.warning(f"Could not set prerender channels to '{wanted}': {exc}")


def _channels_beyond_rgba(selection):
    """True when a Write 'channels' selection outputs more than rgba.

    Accepts the knob's value forms: a channel set ("rgba", "rgb", "alpha",
    "all", a layer name like "depth") or a space-separated per-channel list
    ("rgba.red rgba.green depth.Z"). Anything outside the rgb/rgba/alpha
    layers -- including "all" -- counts as beyond rgba.
    """
    sel = (selection or "").strip()
    if not sel or sel == "none":
        return False
    if sel == "all":
        return True
    for part in sel.split():
        if part.split(".")[0] not in ("rgb", "rgba", "alpha"):
            return True
    return False


def _confirm_extra_channels(node):
    """Warn before rendering a write whose interior Write outputs more than
    rgba (bigger, slower files, usually unintended).

    OK renders anyway, Cancel aborts. Ticking "don't warn me again" writes
    warn_extra_channels = false to this user's TOML, so it is per-user and
    re-enableable from the Quick Write Defaults dialog. Fails open.
    """
    try:
        if not get_quick_write_defaults().get("warn_extra_channels", True):
            return True
    except Exception:
        return True
    interior = _find_interior_write(node)
    if interior is None:
        return True
    knob = interior.knob("channels")
    if knob is None:
        return True
    selection = knob.value()
    if not _channels_beyond_rgba(selection):
        return True
    if nukescripts is None:
        return True

    panel = nukescripts.PythonPanel("Extra Channels")
    what = "ALL" if selection.strip() == "all" else "extra"
    panel.addKnob(nuke.Text_Knob(
        "msg", "",
        "<b>Rendering {} channels! Is this what you want?</b><br><br>"
        "<font color='#808080'>{}  channels: {}</font>".format(
            what, node.name(), selection
        ),
    ))
    suppress = nuke.Boolean_Knob("suppress", "Don't warn me again (this user)")
    suppress.setFlag(nuke.STARTLINE)
    panel.addKnob(suppress)
    proceed = panel.showModalDialog()

    if suppress.value():
        try:
            _, user_toml = _resolved_toml_paths()
            _write_quick_write_toml(user_toml, {"warn_extra_channels": False})
            nuke.tprint(
                "[hornet quick_write] extra-channels warning disabled for this "
                "user ({}); re-enable via Quick Write Defaults.".format(user_toml)
            )
        except Exception as exc:
            log.warning(f"Could not persist warn_extra_channels=false: {exc}")
    return bool(proceed)


def _forbidden_read_drives():
    """Upper-case drive letters from the "forbidden_read_drives" default."""
    try:
        raw = str(get_quick_write_defaults().get("forbidden_read_drives") or "")
    except Exception:
        raw = "C"
    return {
        part.strip().rstrip(":").upper()
        for part in raw.replace(",", " ").split()
        if part.strip()
    }


def _local_read_nodes(drives=None, start=None):
    """Read/DeepRead nodes whose file or proxy path sits on a forbidden drive
    letter. Returns [(node, offending_path), ...]. With `start`, only Reads
    upstream of it count (the sanitised farm script loads nothing else).

    Checks both the raw knob value and its evaluation (TCL/expressions), so a
    path built at runtime is caught too. ntpath.splitdrive handles either
    slash style and ignores UNC paths, which have no drive letter.
    """
    import ntpath

    drives = _forbidden_read_drives() if drives is None else drives
    if not drives:
        return []
    offenders = []
    for read in hornet_deadline_utils._reads_to_check(start):
        for knob_name in ("file", "proxy"):
            knob = read.knob(knob_name)
            if knob is None:
                continue
            candidates = [knob.value() or ""]
            try:
                candidates.append(knob.evaluate() or "")
            except Exception:
                pass
            hit = None
            for path in candidates:
                drive, _ = ntpath.splitdrive(path.strip())
                if len(drive) == 2 and drive[1] == ":" and drive[0].upper() in drives:
                    hit = path
                    break
            if hit:
                offenders.append((read, hit))
                break
    return offenders


def _confirm_no_local_reads(node):
    """Farm-submit gate for Reads on a local drive the farm cannot see.

    Selects the offenders in the DAG and asks: Ingest & Submit (copy their
    frames to the network and repoint the Reads), Submit Anyway, or Cancel.
    Returns True (clear / ingested), "override" (Submit Anyway) or False.
    Local renders are unaffected (checked only on the farm path).
    """
    offenders = _local_read_nodes(start=node)
    if not offenders:
        return True
    drives = ", ".join(sorted(d + ":" for d in _forbidden_read_drives()))
    lines = "\n".join(
        "  {}  ->  {}".format(read.fullName(), path) for read, path in offenders
    )
    try:
        for n in nuke.selectedNodes():
            n.setSelected(False)
        for read, _ in offenders:
            read.setSelected(True)
    except Exception:
        pass

    dest = _ingest_dir()
    choice = _prompt_local_reads(node, len(offenders), drives, lines, dest)
    if choice == "override":
        log.warning(
            f"Submitting '{node.name()}' with {len(offenders)} Read(s) on a "
            f"local drive -- user override"
        )
        return "override"
    if choice != "ingest":
        return False

    failed = ingest_local_reads([r for r, _ in offenders], dest)
    if failed:
        nuke.message(
            "Ingest finished, but some Reads could not be moved off the "
            "local drive -- nothing was submitted:\n\n{}".format(
                "\n".join("  {}  ({})".format(n, why) for n, why in failed)
            )
        )
        return False
    remaining = _local_read_nodes(start=node)
    if remaining:
        nuke.message(
            "These Reads still point at a local drive -- nothing was "
            "submitted:\n\n{}".format(
                "\n".join("  {}  ->  {}".format(r.fullName(), p) for r, p in remaining)
            )
        )
        return False
    return True


def _ingest_dir():
    """Network folder that local Reads are copied into on "Ingest"."""
    try:
        tmpl = str(
            get_quick_write_defaults().get("local_read_ingest_dir")
            or "{workdir}/ingest"
        )
    except Exception:
        tmpl = "{workdir}/ingest"
    # Saved script's dir first (AYON_WORKDIR goes stale across shots).
    work = (_current_work_dir() or "").replace("\\", "/").rstrip("/")
    try:
        return tmpl.format(workdir=work).replace("\\", "/").rstrip("/")
    except Exception:
        return work + "/ingest"


def _prompt_local_reads(node, count, drives, lines, dest):
    """Three-way choice for Reads on a local drive at farm submit.
    Returns "ingest", "override" or "cancel"."""
    QtWidgets = None
    try:
        from qtpy import QtWidgets
    except ImportError:
        pass
    if QtWidgets is None or QtWidgets.QApplication.instance() is None:
        return "cancel"
    box = QtWidgets.QMessageBox()
    box.setWindowTitle("Reads on a local drive")
    box.setIcon(QtWidgets.QMessageBox.Warning)
    box.setText(
        "'{}': {} Read node(s) reference a local drive ({}) that the farm "
        "cannot see. They are selected in the node graph.".format(
            node.name(), count, drives
        )
    )
    box.setInformativeText(
        "{}\n\nIngest copies their frames to:\n    {}\nand switches the "
        "Reads to the copies, then submits.\n\nSubmit Anyway sends the job "
        "as-is -- it will fail on any worker that can't see the drive.".format(
            lines, dest
        )
    )
    ingest_btn = box.addButton("Ingest && Submit", QtWidgets.QMessageBox.AcceptRole)
    override_btn = box.addButton("Submit Anyway", QtWidgets.QMessageBox.DestructiveRole)
    cancel_btn = box.addButton("Cancel", QtWidgets.QMessageBox.RejectRole)
    box.setDefaultButton(ingest_btn)
    getattr(box, "exec_", box.exec)()
    clicked = box.clickedButton()
    if clicked is ingest_btn:
        return "ingest"
    if clicked is override_btn:
        return "override"
    return "cancel"


def _source_files(path):
    """Files on disk for a Read path: every frame of a %0Nd / #### sequence,
    or the single file. None when the path uses TCL (can't resolve safely)."""
    import glob

    if not path or "[" in path:
        return None
    p = path.replace("\\", "/")
    if re.search(r"%0?\d*d|#+", p):
        return sorted(glob.glob(re.sub(r"%0?\d*d|#+", "*", p)))
    return [p] if os.path.isfile(p) else []


def ingest_local_reads(reads, dest_root):
    """Copy each Read's file/proxy sequence that sits on a forbidden drive into
    dest_root/<source folder name>/ and repoint the knob at the copy (frame
    pattern kept). Plain Reads, not AYON loads. Returns [(node, reason)] for
    anything that could not be ingested. One undo step; cancellable."""
    import ntpath
    import shutil

    drives = _forbidden_read_drives()
    jobs = []      # (read, knob, new_path, [(src, dst)])
    failed = []
    for read in reads:
        for knob_name in ("file", "proxy"):
            knob = read.knob(knob_name)
            raw = (knob.value() or "") if knob is not None else ""
            drive, _ = ntpath.splitdrive(raw.strip())
            if not (len(drive) == 2 and drive[0].upper() in drives):
                continue
            files = _source_files(raw)
            if files is None:
                failed.append((read.fullName(), knob_name + " path uses TCL"))
                continue
            if not files:
                failed.append((read.fullName(), "no files found for " + raw))
                continue
            src_dir = os.path.dirname(raw.replace("\\", "/"))
            dst_dir = "{}/{}".format(dest_root, os.path.basename(src_dir) or "read")
            new_path = "{}/{}".format(dst_dir, os.path.basename(raw.replace("\\", "/")))
            pairs = [(f, "{}/{}".format(dst_dir, os.path.basename(f))) for f in files]
            jobs.append((read, knob, new_path, pairs))

    total = sum(len(p) for *_, p in jobs)
    if not total:
        return failed
    task = nuke.ProgressTask("Ingesting local Reads")
    done = 0
    copied_jobs = []
    try:
        for read, knob, new_path, pairs in jobs:
            ok = True
            for src, dst in pairs:
                if task.isCancelled():
                    failed.append((read.fullName(), "cancelled"))
                    raise StopIteration
                task.setMessage(os.path.basename(src))
                task.setProgress(int(100 * done / total))
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if not (os.path.isfile(dst) and os.path.getsize(dst) == os.path.getsize(src)):
                        shutil.copy2(src, dst)
                except Exception as exc:
                    failed.append((read.fullName(), "copy failed: {}".format(exc)))
                    ok = False
                    break
                done += 1
            if ok:
                copied_jobs.append((read, knob, new_path))
    except StopIteration:
        pass
    finally:
        del task

    if copied_jobs:
        undo = nuke.Undo()
        undo.begin("Ingest local Reads")
        try:
            for read, knob, new_path in copied_jobs:
                knob.setValue(new_path)
                log.info(f"Ingested {read.fullName()} {knob.name()} -> {new_path}")
        finally:
            undo.end()
    return failed


# ---------------------------------------------------------------------------
# Review media colorspace readout
#
# ExtractFFmpegReview (project settings > nuke > publish, set in the AYON web
# UI) encodes one movie per matching profile. Each profile names an output
# OCIO colorspace and a delivery tag; the input colorspace is the write's.
# These helpers mirror the plugin's own filter logic so the panel can say up
# front what review media a publish of this node will produce.
# ---------------------------------------------------------------------------

_TASK_TYPE_CACHE = {}


def _current_task_type():
    """The AYON task type of the current context (cached), or None."""
    project = os.environ.get("AYON_PROJECT_NAME", "")
    folder = os.environ.get("AYON_FOLDER_PATH", "")
    task = os.environ.get("AYON_TASK_NAME", "")
    key = (project, folder, task)
    if key in _TASK_TYPE_CACHE:
        return _TASK_TYPE_CACHE[key]
    task_type = None
    try:
        import ayon_api

        folder_entity = ayon_api.get_folder_by_path(project, folder)
        if folder_entity:
            task_entity = ayon_api.get_task_by_name(
                project, folder_entity["id"], task
            )
            if task_entity:
                task_type = task_entity.get("taskType")
    except Exception as e:
        log.debug(f"Could not resolve task type: {e}")
    _TASK_TYPE_CACHE[key] = task_type
    return task_type


def _review_filters_match(settings, criteria):
    """ExtractFFmpegReview's matcher: empty filter list = wildcard. An
    unknown criterion (None) is treated as matching."""
    for key, value in criteria.items():
        filt = settings.get(key) or []
        if filt and value is not None and value not in filt:
            return False
    return True


def review_media_plan(node):
    """What review media publishing `node` will produce, per AYON settings.

    Returns (state, lines): state is "on", "off", "none" or "unknown"; lines
    describe each matching profile as "name: input -> output (delivery,
    codec.ext)".
    """
    try:
        plugin = (
            get_current_project_settings()
            .get("nuke", {}).get("publish", {})
            .get("ExtractFFmpegReview", {})
        )
    except Exception as e:
        return "unknown", ["couldn't read AYON settings ({})".format(e)]
    if not plugin.get("enabled", False):
        return "off", ["ExtractFFmpegReview is disabled in AYON settings"]

    try:
        data = parse_publish_instance(node)
    except Exception:
        data = {}
    criteria = {
        "product_types": data.get("productType") or data.get("productBaseType"),
        "hosts": "nuke",
        "task_types": _current_task_type(),
        "task_names": os.environ.get("AYON_TASK_NAME") or None,
    }
    if not _review_filters_match(plugin, criteria):
        return "off", ["not generated for this node (AYON plugin filters)"]

    profiles = [
        p for p in plugin.get("profiles") or []
        if _review_filters_match(p, criteria)
    ]
    if not profiles:
        return "none", ["no review profile matches this node"]

    interior = _find_interior_write(node)
    cs_knob = interior.knob("colorspace") if interior is not None else None
    source = cs_knob.value() if cs_knob is not None else "?"
    lines = []
    for p in profiles:
        cs = p.get("colorspace") or {}
        codec = p.get("codec") or {}
        output = cs.get("output") or "{} (unchanged)".format(source)
        delivery = cs.get("delivery") or "none"
        lines.append("{}: {} -> {}  ({}, {}.{})".format(
            p.get("name") or "profile", source, output, delivery,
            codec.get("codec") or "?", codec.get("movie_ext") or "?",
        ))
    return "on", lines


def review_colorspace_text(node):
    """HTML for the panel / popup readout."""
    state, lines = review_media_plan(node)
    colour = {"on": "#3fb8b0", "off": "#808080",
              "none": "#e0a040", "unknown": "#e0a040"}[state]
    return "<font color='{}'>{}</font>".format(colour, "<br>".join(lines))


def update_review_colorspace_display(node):
    """Refresh the panel's Review media readout (best effort)."""
    knob = node.knob("review_colorspace")
    if knob is None:
        return
    try:
        knob.setValue(review_colorspace_text(node))
    except Exception as e:
        log.debug(f"Review colorspace readout not updated: {e}")


def _resolved_toml_paths():
    """(project_toml, user_toml) as they resolve right now."""
    try:
        project = _QW_PROJECT_TOML.format(project_root=_resolve_project_root())
    except Exception:
        project = _QW_PROJECT_TOML
    return project.replace("\\", "/"), os.path.expanduser(_QW_USER_TOML)


def _write_quick_write_toml(path, values):
    """Write `values` into the [quick_write] table of the TOML at `path`.

    Uses tomlkit when available so unrelated content and comments in the
    file survive; otherwise rewrites the file as just the [quick_write]
    table."""
    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        import tomlkit
    except ImportError:
        tomlkit = None
    if tomlkit is not None:
        doc = tomlkit.document()
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    doc = tomlkit.parse(fh.read())
            except Exception:
                doc = tomlkit.document()
        table = doc.get("quick_write")
        if table is None:
            table = tomlkit.table()
            doc["quick_write"] = table
        for key, value in values.items():
            table[key] = value
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(tomlkit.dumps(doc))
        return
    lines = ["[quick_write]"]
    for key, value in values.items():
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, int):
            text = str(value)
        else:
            text = json.dumps(str(value))
        lines.append("{} = {}".format(key, text))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def configure_quick_write_defaults_ui():
    """Dialog to edit the TOML-layered Quick Write defaults.

    One field per default, seeded with the values currently in effect, plus
    a choice of which layer to write: the project TOML (everyone on the
    project) or the user TOML in ~/.nuke (this user only). Saving writes the
    [quick_write] table; the next node created picks it up -- no restart.
    """
    if nukescripts is None:
        nuke.message("Quick Write Defaults needs a GUI session.")
        return
    defaults = get_quick_write_defaults()
    project_toml, user_toml = _resolved_toml_paths()

    panel = nukescripts.PythonPanel("Quick Write Defaults")
    scope = nuke.Enumeration_Knob("scope", "Write to", ["project", "user"])
    scope.setTooltip("project: shared by everyone on this project\n"
                     "user: this machine's ~/.nuke override")
    panel.addKnob(scope)
    panel.addKnob(nuke.Text_Knob(
        "paths", "",
        "project: {}\nuser: {}".format(project_toml, user_toml),
    ))
    panel.addKnob(nuke.Text_Knob("div", "", ""))

    fields = {}
    for key in _QW_DEFAULTS:
        value = defaults.get(key)
        if isinstance(value, bool):
            knob = nuke.Boolean_Knob(key, key)
            knob.setValue(bool(value))
        elif isinstance(value, int):
            knob = nuke.Int_Knob(key, key)
            knob.setValue(int(value))
        else:
            knob = nuke.String_Knob(key, key)
            knob.setValue("" if value is None else str(value))
        knob.setFlag(nuke.STARTLINE)
        panel.addKnob(knob)
        fields[key] = knob

    if not panel.showModalDialog():
        return

    values = {}
    for key, knob in fields.items():
        template = _QW_DEFAULTS[key]
        if isinstance(template, bool):
            values[key] = bool(knob.value())
        elif isinstance(template, int):
            values[key] = int(knob.value())
        else:
            values[key] = str(knob.value())
    target = project_toml if scope.value() == "project" else user_toml
    try:
        _write_quick_write_toml(target, values)
    except Exception as exc:
        nuke.message("Could not write {}:\n{}".format(target, exc))
        return
    nuke.message("Saved Quick Write defaults to:\n{}".format(target))


def quick_write_node(family="render"):
    """Menu/hotkey entry point: prompt for a variant and create a Hornet Write.

    `family` selects the product type ('render', 'prerender' or 'image').
    Aborts silently if the user cancels the variant prompt.
    """
    # return
    variant = nuke.getInput("Variant for Hornet Write Node", "Main")
    if not variant:
        return
    variant = variant.title()
    _quick_write_node(variant, family, inpanel=True)


def ovs_write_node(family="render"):
    """Menu entry point for an Oversized (OVS) write node.

    Same as quick_write_node but flags the node OVS, so it renders straight
    to the publish location (bypassing the temp render tree) for renders too
    large or long to route through the normal pipeline.
    """
    variant = nuke.getInput("Variant for Emergency Write Node", "Main").title()
    _quick_write_node(variant, family, is_ovs=True)

def quick_node_data(family="render", variant="_Main", is_ovs=False):
    """Build the publish_instance dict for a new Hornet Write node.

    Assembles the AYON product/instance metadata (subset, product name,
    folder path, hierarchy, task, etc.) from the current environment
    (AYON_FOLDER_PATH / AYON_TASK_NAME) for the given family and variant.
    Also the single source of truth for the expected context, used by
    check_shot_context and the adopt flow to detect cross-shot mismatches.
    """
    folder_path = os.environ["AYON_FOLDER_PATH"]
    if "/" in folder_path:
        ayon_asset_name = folder_path.split("/")[-1]
    else:
        ayon_asset_name = folder_path
    # Parent folders without empty parts: "/sequences/prepro/sh010" ->
    # ["sequences", "prepro"]. hierarchy never carries a leading slash, at any
    # depth -- it used to for 2+ levels, which made check_shot_context flag
    # nodes whose stored hierarchy lacked it.
    ayon_parents = [p for p in folder_path.split("/")[:-1] if p]
    ayon_hierarchy = "/".join(ayon_parents)

    return {
        "subset": family + os.environ["AYON_TASK_NAME"] + variant,
        "variant": variant,
        "id": "pyblish.avalon.instance",
        "creator": f"create_write_{family}",
        "creator_identifier": f"create_write_{family}",
        "folderPath": os.environ['AYON_FOLDER_PATH'],
        "task": os.environ["AYON_TASK_NAME"],
        "productBaseType": family,
        "productType": family,
        "productName": family + os.environ["AYON_TASK_NAME"] + variant,
        "hierarchy": ayon_hierarchy,
        "folder": {"name": folder_path.split("/")[-1],
                   'type': 'Shot',
                   'path': os.environ['AYON_FOLDER_PATH'],
                   'parents': ayon_parents},
        "fpath_template": "{work}/renders/nuke/{subset}/{subset}.{frame}.{ext}",
        "is_ovs": is_ovs,
    }
def _quick_write_node(variant, family="render", is_ovs=False, inpanel=True):
    """
    Separated this from the nuke.getInput call to allow calls from other scripts,
    such as a loop in the Kroger versioning script
    """

    if not os.path.exists(nuke.Root().name()):
        nuke.message("You must save script first")
        return

    variant = variant.title()

    nuke.tprint("hornet write node")

    if any(
        var is None or var == ""
        for var in [os.environ["AYON_TASK_NAME"], os.environ["AYON_FOLDER_PATH"]]
    ):
        nuke.alert(
            "missing AYON_TASK_NAME and AYON_FOLDER_PATH, can't make quick write"
        )

    # variant = nuke.getInput('Variant for Quick Write Node','Main').title()
    variant = "_" + variant if variant[0] != "_" else variant

    for existing_variants in [
        parse_publish_instance(node)["variant"]
        for node in get_all_ayon_write_nodes()
    ]:
        if variant == existing_variants:
            nuke.message("Variant already exists")
            return

    if variant == "_" or variant == None or variant == "":
        nuke.message("No Variant Specified, will not create Write Node")
        return
    for nde in nuke.allNodes("Write"):
        if (
            nde.knob("name").value()
            == family + os.environ["AYON_TASK_NAME"] + variant
        ):
            nuke.message("Write Node already exists")
            return
    data = quick_node_data(family, variant, is_ovs)
    qnode = create_write_node(
        data["subset"],
        data,
        prerender=True if family == "prerender" else False,
        inpanel=inpanel,
    )

    qnode = nuke.toNode(family + os.environ["AYON_TASK_NAME"] + variant)
    print(f"Created Write Node: {qnode.name()}")
    data["folderPath"] = os.environ["AYON_FOLDER_PATH"]
    api.set_node_data(qnode, api.INSTANCE_DATA_KNOB, data)
    instance_data = json.loads(qnode.knob(api.INSTANCE_DATA_KNOB).value()[7:])
    instance_data.pop("version", None)
    instance_data["task"] = os.environ["AYON_TASK_NAME"]
    instance_data["creator_attributes"] = {
        "render_target": "frames_farm",
        "review": True,
    }
    instance_data["publish_attributes"] = {
        "CollectFramesFixDef": {"frames_to_fix": "", "rewrite_version": False},
        "ValidateCorrectAssetContext": {"active": True},
        "NukeSubmitDeadline": {
            "priority": 95,
            "chunk": 1,
            "concurrency": 1,
            "use_gpu": True,
            "suspend_publish": False,
            "workfile_dependency": True,
            "use_published_workfile": True,
        },
    }
    qnode.knob(api.INSTANCE_DATA_KNOB).setValue(
        "JSON:::" + json.dumps(instance_data)
    )
    if family == "prerender":
        qnode.knob("tile_color").setValue(PRERENDER_TILE_COLOR)

    # Stamp the bundle version BEFORE the file_type set below: that set triggers
    # embedOptions, which builds the visible version display by reading this
    # knob. The knob is in DONT_DELETE, so it survives embedOptions' purge.
    stamp_addon_version(qnode)

    with qnode.begin():
        inside_write = nuke.toNode(
            "inside_" + family + os.environ["AYON_TASK_NAME"] + variant.title()
        )
        if family == "prerender":
            _apply_prerender_channels(inside_write)
            inside_write.knob("file_type").setValue("exr")
        else:
            inside_write.knob("file_type").setValue("dpx")

    # Show the latest published version on the node in the DAG. The TCL
    # expression evaluates the read-only 'publish_version' knob live.
    qnode.knob("label").setValue("publish version: [value publish_version]")

    return qnode


def stamp_addon_version(node):
    """Add/refresh a hidden knob recording the addon version on `node`.

    The value is the addon version active when the node is created. It is not
    auto-updated on load, so an old node opened after an update still reports
    the version it was made with -- which is the point for regression testing.
    """
    knob = node.knob(ADDON_VERSION_KNOB)
    if knob is None:
        knob = nuke.String_Knob(ADDON_VERSION_KNOB, "AYON Nuke Addon Version")
        knob.setVisible(False)
        node.addKnob(knob)
    knob.setValue(ADDON_VERSION)

    # Refresh the visible label too, in case it was built (by embedOptions)
    # before this stamp existed.
    display = node.knob("addon_version_display")
    if display is not None:
        display.setValue(_format_version_display(ADDON_VERSION))


def _format_version_display(version_string):
    """Grey HTML label text for the visible addon-version knob."""
    return "<font color='#808080'>addon {}</font>".format(
        version_string or "unstamped"
    )


def restore_file_output_height():
    """Fix the 'File output' multiline knob collapsing to one line on reload.

    Nuke does not persist the editor height of a Multiline_Eval_String_Knob that
    was added at runtime (inside embedOptions' knobChanged), so on script load it
    renders as a single line. A freshly added multiline knob gets its normal
    multi-line height, so we rebuild just that knob in place: remove everything
    from 'File output' to the end of the panel and re-add it, recreating only the
    multiline knob fresh while re-adding the rest as-is (values and order kept).

    Registered as an onCreate handler; a no-op on nodes without the panel.
    """
    group = nuke.thisNode()
    if group is None or "publish_instance" not in group.knobs():
        return

    knobs = group.allKnobs()
    names = [k.name() for k in knobs]
    # Old nodes carry the legacy knob name; keep whichever the node has, so
    # embedded button scripts saved on old nodes keep resolving their knob.
    target = next(
        (n for n in (FILE_OUTPUT_KNOB, LEGACY_FILE_OUTPUT_KNOB) if n in names),
        None,
    )
    if target is None:
        # Panel not built yet (e.g. onCreate during initial creation) -- nothing
        # to restore; embedOptions will build it at proper height.
        return

    tail = knobs[names.index(target):]
    for knob in tail:
        group.removeKnob(knob)
    for knob in tail:
        if knob.name() == target:
            if target == FILE_OUTPUT_KNOB:
                fresh = nuke.Multiline_Eval_String_Knob(
                    FILE_OUTPUT_KNOB, FILE_OUTPUT_LABEL
                )
            else:
                fresh = nuke.Multiline_Eval_String_Knob(target)
            fresh.setValue(knob.value())
            fresh.setFlag(nuke.READ_ONLY)
            group.addKnob(fresh)
        else:
            group.addKnob(knob)


DONT_DELETE = [
    api.INSTANCE_DATA_KNOB,
    ADDON_VERSION_KNOB,
]


# Knob names whose values must survive a file_type change. embedOptions purges
# and rebuilds the whole panel on every file_type change, re-seeding these from
# defaults/root; we snapshot them before the purge and restore them after, so a
# user's frame range, publish range, Deadline params and publish toggles are
# kept. Format-specific knobs (extension + per-format Link_Knobs) are excluded
# on purpose so they still follow the chosen format.
_PRESERVE_ACROSS_FILETYPE = (
    "first", "last", "framelist",
    "publishFirst", "publishLast", "usePublishRange",
    "deadlinePriority", "deadlineChunkSize", "concurrentTasks",
    "deadlinePool", "deadlineGroupFilter", "deadlineGroup", "skip_popup",
    "skip_publish_popup",
    "publish_on_farm", "generate_review_media", "burnin",
)


def _snapshot_settings(group):
    """Capture format-independent user settings before a file_type rebuild.

    Returns {knob_name: value} for the _PRESERVE_ACROSS_FILETYPE knobs that
    currently exist on `group` (empty on a node's first build). Lets a
    file_type change keep frame range, publish range, Deadline params and the
    publish toggles instead of resetting them to defaults.
    """
    snap = {}
    for name in _PRESERVE_ACROSS_FILETYPE:
        k = group.knob(name)
        if k is None:
            continue
        try:
            snap[name] = k.value()
        except Exception:
            pass
    return snap


def _restore_settings(group, interior, snap):
    """Re-apply values captured by _snapshot_settings after the rebuild.

    Render range (first/last) is written to the interior write node -- the
    group's first/last are Link_Knobs onto it -- everything else to the group.
    Only names still present are touched, so it is safe to call from either
    rebuild path and harmless to call more than once.
    """
    if not snap:
        return
    for name, val in snap.items():
        try:
            if name in ("first", "last"):
                k = interior.knob(name) if interior is not None else None
            else:
                k = group.knob(name)
            if k is not None:
                k.setValue(val)
        except Exception:
            pass


def embedOptions():
    """knobChanged handler (inner Write) that (re)builds the whole Hornet panel.

    Fires when the interior write's `file_type` changes. Purges every knob on
    the parent Group except those in DONT_DELETE, then rebuilds the full
    property panel: the Variant field, the Output / Rendering / Publish
    sections (format-dependent linked knobs, Deadline submission controls,
    publish controls) and the Info tab. Runs only on real Hornet groups
    (those carrying publish_instance) and is a no-op for other file_type
    changes.
    """
    nde = nuke.thisNode()
    print(f"nde: {nde.name()}")
    knb = nuke.thisKnob()

    # log.info(' knob of type' + str(knb.Class()))
    htab = nuke.Tab_Knob("htab", "Hornet")
    htab.setName("htab")
    if knb == nde.knob("file_type"):
        group = nuke.toNode(
            ".".join(["root"] + nde.fullName().split(".")[:-1])
        )
        ftype = knb.value()
    else:
        return

    # if we don't check for this it attempts to embed the options on the views write node
    # when the approval frames function creates vanilla write nodes within it
    if "publish_instance" not in group.knobs().keys():
        return

    # Don't early-return on formats missing from knobMatrix (mov, mxf, ...):
    # that skipped the purge below, leaving the previous format's Link_Knobs
    # pointing at knobs the new write lacks ("Missing knob"). Instead we always
    # purge and rebuild, defaulting unknown formats to just the universal knobs.

    # Snapshot user settings before the purge; restored at the end of the
    # rebuild so a file_type change doesn't reset them.
    _preserved = _snapshot_settings(group)

    for knb in group.allKnobs():
        try:
            # never clear or touch the invisible string knob that contains the pipeline JSON data
            # if knb.name() != api.INSTANCE_DATA_KNOB:
            if knb.name() not in DONT_DELETE:
                if knb.name() == api.INSTANCE_DATA_KNOB:
                    print("warning you are deleting the instance data knob!")
                    continue
                group.removeKnob(knb)
        except:
            continue

    # Expose publish knobs based on emergency status
    if INSTANCE_DATA_KNOB in group.knobs():
        data = json.loads(
            group.knobs()[INSTANCE_DATA_KNOB].value().replace("JSON:::", "", 1)
        )

        if "is_ovs" in data.keys():
            is_ovs = data["is_ovs"]
        else:
            is_ovs = False
    else:
        is_ovs = False


    # === Variant field -- sits at the very top of the panel ===
    # Backed by the `variant` key in publish_instance JSON. Edits trigger
    # on_variant_field_changed, which renames the node and interior write and
    # rewrites the render paths. Shown without the leading underscore.
    variant_field = nuke.String_Knob("variant_field", "Variant")
    try:
        _current_variant = parse_publish_instance(group).get("variant", "")
        variant_field.setValue(_current_variant.lstrip("_"))
    except Exception as _e:
        log.warning(f"Could not seed variant_field initial value: {_e}")
    variant_field.setTooltip(
        "Rename this write's variant. Renames the node, the interior write, "
        "and the render output path. Any frames already rendered to the old "
        "path are left in place; you must clean them up manually."
    )
    variant_field.setFlag(nuke.STARTLINE)
    group.addKnob(variant_field)
    group.addKnob(nuke.Text_Knob("variant_divider", "", ""))

    # Section headers are plain Text_Knobs, not collapsible groups: group
    # headers ignore rich text, but Text_Knob values render HTML, so these
    # can be styled.
    output_header = nuke.Text_Knob("output_header", "", "<b>Output</b>")
    output_header.setFlag(nuke.STARTLINE)
    group.addKnob(output_header)

    # Blank spacer row (a " " label/text renders as a gap, "" as a divider).
    output_gap = nuke.Text_Knob("output_gap", " ", " ")
    output_gap.setFlag(nuke.STARTLINE)
    group.addKnob(output_gap)

    if FILE_OUTPUT_KNOB not in group.knobs().keys():
        fle = nuke.Multiline_Eval_String_Knob(
            FILE_OUTPUT_KNOB, FILE_OUTPUT_LABEL
        )
        fle.setText(nde.knob("file").value())
        # Read-only (not disabled): still selectable/copyable, just not
        # editable -- the path is managed by the pipeline.
        fle.setFlag(nuke.READ_ONLY)
        group.addKnob(fle)
        link = nuke.Link_Knob("channels")
        link.makeLink(nde.name(), "channels")
        link.setName("channels")
        group.addKnob(link)
        if "file_type" not in group.knobs().keys():
            link = nuke.Link_Knob("file_type")
            link.makeLink(nde.name(), "file_type")
            link.setName("file_type")
            link.setFlag(0x1000)
            group.addKnob(link)
        for kname in knobMatrix.get(ftype, universalKnobs):
            # Only link knobs the inner write actually exposes for this format,
            # so unsupported formats don't produce "Missing knob" entries.
            if nde.knob(kname) is None:
                continue
            link = nuke.Link_Knob(kname)
            link.makeLink(nde.name(), kname)
            link.setName(kname)
            link.setFlag(0x1000)
            group.addKnob(link)
    log.info("links made")

    renderFirst = nuke.Link_Knob("first")
    renderFirst.makeLink(nde.name(), "first")
    renderFirst.setName("first")
    renderFirst.setLabel("Render Start")

    renderLast = nuke.Link_Knob("last")
    renderLast.makeLink(nde.name(), "last")
    renderLast.setName("last")
    renderLast.setLabel("Render End")
    framelist = nuke.String_Knob("framelist", "Frame List", "")

    publishFirst = nuke.Int_Knob("publishFirst", "Publish Start")
    publishLast = nuke.Int_Knob("publishLast", "Publish End")

    usePublishRange = nuke.Boolean_Knob(
        "usePublishRange", "My Publish Range is different from my render range"
    )

    framelist.setValue(f"{nuke.root().firstFrame()}-{nuke.root().lastFrame()}")
    nde.knob("first").setValue(nuke.root().firstFrame())
    nde.knob("last").setValue(nuke.root().lastFrame())
    publishFirst.setValue(nuke.root().firstFrame())
    publishLast.setValue(nuke.root().lastFrame())
    publishFirst.setEnabled(True)
    publishLast.setEnabled(True)
    #to be removed, set to true by default while framelist is tested
    usePublishRange.setValue(True)


    # Spacer, then divider between the output options and the pipeline.
    output_end_gap = nuke.Text_Knob("output_end_gap", " ", " ")
    output_end_gap.setFlag(nuke.STARTLINE)
    group.addKnob(output_end_gap)

    dynamic_div = nuke.Text_Knob("dynamic_div", "")
    dynamic_div.setFlag(nuke.STARTLINE)
    group.addKnob(dynamic_div)

    # The orange temp-files warning shares the header row -- both live in the
    # same Text_Knob value. (OVS nodes render straight to the publish
    # location, so no warning there.)
    rendering_text = "<b>Rendering</b>"
    if not is_ovs:
        rendering_text += (
            "&nbsp;&nbsp;&nbsp;<font color='orange'>All rendered files are "
            "TEMPORARY and WILL BE OVERWRITTEN unless published</font>"
        )
    rendering_header = nuke.Text_Knob("rendering_header", "", rendering_text)
    rendering_header.setFlag(nuke.STARTLINE)
    group.addKnob(rendering_header)

    rendering_gap = nuke.Text_Knob("rendering_gap", " ", " ")
    rendering_gap.setFlag(nuke.STARTLINE)
    group.addKnob(rendering_gap)

    set_globals_button = nuke.PyScript_Knob(
        "set_globals",
        "Set to Globals",
        "set_ranges_to_globals(nuke.thisNode())",
    )
    set_globals_button.clearFlag(nuke.STARTLINE)
    set_globals_button.setTooltip(
        "Set both the render frame range and the publish range to the "
        "script's global frame range."
    )

    group.addKnob(framelist)
    group.addKnob(set_globals_button)

    renderInterval = nuke.Int_Knob("renderInterval", "Render every")
    renderInterval.setValue(1)
    renderInterval.setTooltip(
        "Render every N frames (1 = every frame, 2 = every other frame, etc.)"
    )
    #group.addKnob(renderInterval)

    renderIntervalLabel = nuke.Text_Knob("renderIntervalLabel", "", "frame(s)")
    renderIntervalLabel.clearFlag(nuke.STARTLINE)
    #group.addKnob(renderIntervalLabel)

    submit_to_deadline = nuke.PyScript_Knob(
        "submit",
        "Submit to Deadline",
        "render_or_submit(nuke.thisNode())",
    )

    skip_popup = nuke.Boolean_Knob("skip_popup", "skip popup")
    skip_popup.setValue(False)
    skip_popup.clearFlag(nuke.STARTLINE)
    skip_popup.setTooltip(
        "Skip the Submission Settings popup and submit straight to Deadline "
        "using the node's current settings."
    )

    clear_temp_outputs_button = nuke.PyScript_Knob(
        "clear",
        "Clear Temp Outputs",
        "import os, quick_write;fpath = os.path.dirname(quick_write.get_file_output_knob(nuke.thisNode()).value());[os.remove(os.path.join(fpath, f)) for f in os.listdir(fpath) if os.path.isfile(os.path.join(fpath, f))]",
    )
    publish_button = nuke.PyScript_Knob(
        "publish",
        "Publish",
        "check_and_show_publisher()",
        # "from ayon_core.tools.utils import host_tools;host_tools.show_publisher(tab='Publish')",
    )
    readfrom_src = "import read_node_utils;read_node_utils.write_to_read(nuke.thisNode(), allow_relative=False)"
    readfrom = nuke.PyScript_Knob(
        "readfrom", "Read From Rendered", readfrom_src
    )

    render_local_button = nuke.PyScript_Knob(
        "renderlocal",
        "Render Local",
        "render_or_submit(nuke.thisNode(), local=True)",
    )

    div = nuke.Text_Knob("div", "", "")
    deadlinePriority = nuke.Int_Knob("deadlinePriority", "Priority")
    deadlinePriority.setRange(0, 90)
    deadlinePriority.setTooltip(
        "Render priority (0-90). For higher priority on a single submission, "
        "use the Submission Settings dialog that appears after Submit to Deadline."
    )
    deadlineChunkSize = nuke.Int_Knob("deadlineChunkSize", "    Chunk Size")
    concurrentTasks = nuke.Int_Knob("concurrentTasks", "    Concurrent Tasks")
    # deadlinePool = nuke.String_Knob("deadlinePool", "Pool")
    deadlinePool = nuke.Enumeration_Knob("deadlinePool", "Pool", hornet_deadline_utils.get_deadline_pools())
    # deadlineGroup = nuke.String_Knob("deadlineGroup", "Group")
    deadlineGroup = nuke.Enumeration_Knob(
        "deadlineGroup", "Group",
        filter_deadline_groups(
            hornet_deadline_utils.get_deadline_groups(),
            get_quick_write_defaults().get("deadlineGroupFilter", "nuke"),
        ),
    )
    deadlineGroupFilter = nuke.String_Knob("deadlineGroupFilter", "filter")
    deadlineGroupFilter.setTooltip(
        "Only list Deadline groups containing this text (case-insensitive). "
        "Empty shows every group; no match shows the full list."
    )

    read_from_publish_button = nuke.PyScript_Knob(
        "readfrompublish",
        # "Read Latest" (newest render on disk) is OVS-only behaviour; the
        # regular Hornet Write keeps the original "Read From Publish" label
        # and version-linked lookup.
        "Read Latest" if is_ovs else "Read From Publish",
        "read_node_utils.read_from_publish(nuke.thisNode())",
    )

    navigate_to_render_button = nuke.PyScript_Knob(
        "navigate_to_render",
        "Navigate to Render",
        "read_node_utils.navigate_to_render(nuke.thisNode())",
    )

    navigate_to_publish_button = nuke.PyScript_Knob(
        "navigate_to_publish",
        "Navigate to Publish",
        "read_node_utils.navigate_to_publish(nuke.thisNode())",
    )

    ovswarn = nuke.Text_Knob(
        "ovswarn",
        "",
        """- This node is for when pipeline steps needs to be bypassed due to an incredibly long or large render.\n
        - Publishing ovs renders will force increment your workfile.""",
    )

    concurrentTasks.setTooltip(
        "Tasks each Deadline worker renders at once. Set to 1 for heavy "
        "scripts."
    )
    quick_publish_button = nuke.PyScript_Knob(
        "quick_publish",
        "Publish",
        "quick_publish_wrapper(nuke.thisNode())",
    )
    _d = get_quick_write_defaults()
    deadlineChunkSize.setValue(int(_d["deadlineChunkSize"]))
    concurrentTasks.setValue(int(_d["concurrentTasks"]))
    # Empty pool default -> fall back to the project's primary Deadline pool.
    deadlinePool.setValue(_d["deadlinePool"] or get_deadlin_pool())
    deadlineGroupFilter.setValue(str(_d.get("deadlineGroupFilter", "nuke") or ""))
    if _d["deadlineGroup"] in deadlineGroup.values():
        deadlineGroup.setValue(_d["deadlineGroup"])
    deadlinePriority.setValue(int(_d["deadlinePriority"]))

    usePublishRange.setFlag(nuke.STARTLINE)
    submit_to_deadline.setFlag(nuke.STARTLINE)
    publishFirst.setFlag(nuke.STARTLINE)
    publishLast.clearFlag(nuke.STARTLINE)
    render_local_button.setFlag(nuke.STARTLINE)
    deadlinePriority.setFlag(nuke.STARTLINE)
    deadlineChunkSize.clearFlag(nuke.STARTLINE)  # Don't start a new line
    concurrentTasks.clearFlag(nuke.STARTLINE)
    deadlineGroup.clearFlag(nuke.STARTLINE)  # Pool and Group share a line
    deadlineGroupFilter.clearFlag(nuke.STARTLINE)  # filter sits beside Group

    group.addKnob(deadlinePriority)
    group.addKnob(deadlineChunkSize)
    group.addKnob(concurrentTasks)
    group.addKnob(deadlinePool)
    group.addKnob(deadlineGroup)
    group.addKnob(deadlineGroupFilter)

    # Invisible filler at the end of the Pool/Group row: the last widget on a
    # line stretches to fill it, so without this the Group dropdown hogs the
    # row. With the stretch absorbed here, both dropdowns size to content.
    deadline_row_filler = nuke.Text_Knob("deadline_row_filler", " ", " ")
    deadline_row_filler.clearFlag(nuke.STARTLINE)
    group.addKnob(deadline_row_filler)

    # Spacer between the Deadline settings and the submit row.
    submit_top_gap = nuke.Text_Knob("submit_top_gap", " ", " ")
    submit_top_gap.setFlag(nuke.STARTLINE)
    group.addKnob(submit_top_gap)

    group.addKnob(submit_to_deadline)
    group.addKnob(skip_popup)

    # Spacer between the Deadline submit row and the utility buttons below.
    submit_gap = nuke.Text_Knob("submit_gap", " ", " ")
    submit_gap.setFlag(nuke.STARTLINE)
    group.addKnob(submit_gap)

    group.addKnob(render_local_button)

    # Read From Rendered works for OVS too: write_to_read reads the write's own
    # file path, which for OVS is the publish location it renders straight to.
    group.addKnob(readfrom)

    if not is_ovs:
        group.addKnob(clear_temp_outputs_button)
        group.addKnob(navigate_to_render_button)


    # OVS caveats sit just above the Publish section (the temp-files warning
    # for normal nodes lives at the top of the Rendering section instead).
    if is_ovs:
        group.addKnob(nuke.Text_Knob("tempwarn_gap", "", ""))
        group.addKnob(ovswarn)

    # --- Quick Publish settings (formerly the separate embed_quick_publish
    # knobChanged callback, now built inline so the version label can sit last).
    is_prerender = False
    try:
        qp_data = json.loads(
            group.knobs()["publish_instance"].value().replace("JSON:::", "", 1)
        )
        is_prerender = qp_data.get("productBaseType", "") == "prerender"
    except (KeyError, TypeError, ValueError):
        is_prerender = False

    publish_on_farm_checkbox = nuke.Boolean_Knob(
        "publish_on_farm", "Publish on Farm"
    )
    publish_on_farm_checkbox.setValue(bool(_d["publish_on_farm"]))
    publish_on_farm_checkbox.setTooltip(
        "Run the full publish on the farm, including review media "
        "generation. Unchecked runs the publish (and review extraction) "
        "locally."
    )
    publish_on_farm_checkbox.setFlag(nuke.STARTLINE)

    # Spacer, then divider line above the Publish section.
    rendering_end_gap = nuke.Text_Knob("rendering_end_gap", " ", " ")
    rendering_end_gap.setFlag(nuke.STARTLINE)
    group.addKnob(rendering_end_gap)

    publish_div = nuke.Text_Knob("publish_div", "")
    publish_div.setFlag(nuke.STARTLINE)
    group.addKnob(publish_div)

    # The grey "current version" readout in this header is synced from the
    # publish_version int (Info tab) by _update_publish_header_version(),
    # which refresh_latest_publish_display() calls at the end of the build.
    publish_header = nuke.Text_Knob("publish_header", "", "<b>Publish</b>")
    publish_header.setFlag(nuke.STARTLINE)
    group.addKnob(publish_header)

    publish_gap = nuke.Text_Knob("publish_gap", " ", " ")
    publish_gap.setFlag(nuke.STARTLINE)
    group.addKnob(publish_gap)

    # Publish range: start/end fields, a button to copy the render range, and a
    # tickbox to keep them synced automatically.
    match_to_render_button = nuke.PyScript_Knob(
        "match_to_render",
        "Match to Render Range",
        "match_publish_to_render(nuke.thisNode())",
    )
    match_to_render_button.clearFlag(nuke.STARTLINE)
    match_to_render_button.setTooltip(
        "Set the publish range to the render (Frame List) range."
    )
    auto_match_checkbox = nuke.Boolean_Knob("auto_match", "Auto Match")
    auto_match_checkbox.setValue(False)
    auto_match_checkbox.clearFlag(nuke.STARTLINE)
    auto_match_checkbox.setTooltip(
        "Automatically match the publish range to the render range whenever "
        "the Frame List changes."
    )

    group.addKnob(publishFirst)
    group.addKnob(publishLast)
    group.addKnob(match_to_render_button)
    group.addKnob(auto_match_checkbox)

    group.addKnob(publish_on_farm_checkbox)

    # Review options: renders and precomps (prerender) alike. Precomps take
    # their own default so ffmpeg only runs on them when wanted.
    review_default = _d.get(
        "prerender_generate_review_media" if is_prerender
        else "generate_review_media",
        False if is_prerender else True,
    )
    generate_review_checkbox = nuke.Boolean_Knob(
        "generate_review_media", "Generate Review Media"
    )
    generate_review_checkbox.setValue(bool(review_default))
    generate_review_checkbox.setTooltip(
        "Generate review media (mp4/mov) for the rendered sequence. "
        "Unchecked skips ExtractFFmpegReview entirely."
    )
    generate_review_checkbox.setFlag(nuke.STARTLINE)

    burnin_checkbox = nuke.Boolean_Knob("burnin", "Apply burnins to Review")
    burnin_checkbox.setValue(bool(_d["burnin"]))
    burnin_checkbox.setTooltip(
        "Add burnin information (timecode, frame numbers, etc.) to "
        "review media. Unchecked disables burnins."
    )
    burnin_checkbox.setFlag(nuke.STARTLINE)

    group.addKnob(generate_review_checkbox)
    group.addKnob(burnin_checkbox)

    # What the review media will be, from the AYON web UI settings.
    review_cs = nuke.Text_Knob("review_colorspace", "Review media", "")
    review_cs.setTooltip(
        "From AYON project settings > nuke > publish > "
        "ExtractFFmpegReview: one line per review profile that matches "
        "this node -- input colorspace -> output OCIO colorspace "
        "(delivery tagging, codec)."
    )
    review_cs.setFlag(nuke.STARTLINE)
    group.addKnob(review_cs)
    update_review_colorspace_display(group)

    # Spacer between the publish options and the action buttons.
    publish_buttons_gap = nuke.Text_Knob("publish_buttons_gap", " ", " ")
    publish_buttons_gap.setFlag(nuke.STARTLINE)
    group.addKnob(publish_buttons_gap)

    # Publish action buttons.
    quick_publish_button.setFlag(nuke.STARTLINE)
    group.addKnob(quick_publish_button)
    skip_publish_popup = nuke.Boolean_Knob("skip_publish_popup", "skip popup")
    skip_publish_popup.setValue(False)
    skip_publish_popup.clearFlag(nuke.STARTLINE)
    skip_publish_popup.setTooltip(
        "Skip the Publish Settings popup and publish straight away using the "
        "node's current settings and publish range."
    )
    group.addKnob(skip_publish_popup)
    group.addKnob(read_from_publish_button)
    group.addKnob(navigate_to_publish_button)

    # Spacer, then divider line under the Publish section, above the
    # addon-version stamp.
    publish_end_gap = nuke.Text_Knob("publish_end_gap", " ", " ")
    publish_end_gap.setFlag(nuke.STARTLINE)
    group.addKnob(publish_end_gap)

    version_div = nuke.Text_Knob("version_div", "")
    version_div.setFlag(nuke.STARTLINE)
    group.addKnob(version_div)

    # Visible, read-only addon-version stamp at the bottom of the main tab.
    # Text_Knob is a label (not editable); the value renders HTML, so we grey
    # it out. Sourced from the hidden ADDON_VERSION_KNOB so it reflects the
    # bundle that created the node, not the currently-running one.
    stamp_knob = group.knob(ADDON_VERSION_KNOB)
    stamped_version = stamp_knob.value().strip() if stamp_knob else ""
    version_display = nuke.Text_Knob("addon_version_display", "")
    version_display.setValue(_format_version_display(stamped_version))
    version_display.setFlag(nuke.STARTLINE)
    group.addKnob(version_display)

    # --- Info section -------------------------------------------------------
    # A collapsed group at the bottom of the main tab rather than its own tab:
    # Nuke focuses the tab holding the last-added knob, so a separate Info tab
    # made every node creation / file_type rebuild jump to it.
    group.addKnob(nuke.Tab_Knob("info_tab", "Info", nuke.TABBEGINCLOSEDGROUP))

    # Non-editable publish-version int: persists in the script and can be
    # referenced by expressions (the DAG label reads it); refreshed from the
    # server on build / on demand. A manual refresh sits beside it (the
    # server isn't polled on script load).
    publish_version_knob = nuke.Int_Knob("publish_version", "Latest Version")
    publish_version_knob.setEnabled(False)
    publish_version_knob.setTooltip(
        "Latest successful publish version for this product (read-only)."
    )
    publish_version_knob.setFlag(nuke.STARTLINE)
    refresh_latest_button = nuke.PyScript_Knob(
        "refresh_latest_publish",
        "Refresh",
        "refresh_latest_publish_display(nuke.thisNode())",
    )
    refresh_latest_button.clearFlag(nuke.STARTLINE)
    refresh_latest_button.setTooltip("Re-query the server for the latest version")
    group.addKnob(publish_version_knob)
    group.addKnob(refresh_latest_button)
    refresh_latest_publish_display(group)

    show_instance_button = nuke.PyScript_Knob(
        "show_instance_data",
        "Show Instance Data",
        "import quick_write;quick_write.show_instance_data(nuke.thisNode())",
    )
    show_instance_button.setFlag(nuke.STARTLINE)
    show_instance_button.setTooltip(
        "Show this node's publish_instance JSON in a dialog, with an option "
        "to copy it to the clipboard."
    )
    group.addKnob(show_instance_button)
    group.addKnob(nuke.Tab_Knob("info_tab_end", None, nuke.TABENDGROUP))

    # views is left at the Write's own default rather than forced to the
    # first view in the script.

    # Restore the settings that should survive a file_type change (frame range,
    # publish range, Deadline params, publish toggles) instead of resetting to
    # defaults. Done before the range-colour/header refreshes so they act on
    # the restored values.
    # Configured EXR compression (TOML-layered default) on the interior Write.
    _apply_default_compression(nde, ftype)

    _restore_settings(group, nde, _preserved)
    try:
        apply_deadline_group_filter(group, keep=_preserved.get("deadlineGroup"))
    except Exception as e:
        log.warning(f"Could not apply Deadline group filter: {e}")

    # Initial label-color state for the publish range knobs.
    update_publish_range_color(group)

    # Orange warning after "Output" when the render path targets another shot.
    update_output_header_warning(group)

    # (A hide/show cycle used to sit here to land the panel back on its first
    # tab; in Nuke 17 the re-show doesn't take, so changing file type closed
    # the panel. The panel may now stay on the last-built tab instead.)




def check_existing_files_pattern(node):
    """Check if files matching the write node's output pattern already exist."""
    import glob
    import re

    try:
        out_knob = get_file_output_knob(node)
        if out_knob is not None:
            file_path = out_knob.value()
        else:
            node_name = node["name"].value()
            interior_write = "inside_" + node_name
            wnode = nuke.toNode(interior_write)
            if wnode is not None and "file" in wnode.knobs():
                file_path = wnode["file"].value()
            else:
                return True

        if not file_path:
            return True

        glob_pattern = re.sub(r"#+", "*", file_path)
        glob_pattern = re.sub(r"%\d+d", "*", glob_pattern)

        existing_files = glob.glob(glob_pattern)

        if existing_files:
            file_list = existing_files[:10]
            if len(existing_files) > 10:
                file_list.append(
                    f"... and {len(existing_files) - 10} more files"
                )

            files_display = "\n".join([os.path.basename(f) for f in file_list])
            message = f"WARNING: Files matching the output pattern already exist:\n\n{files_display}\n\nThis render may overwrite existing files.\n\nContinue anyway?"

            return nuke.ask(message)

        return True

    except Exception as e:
        log.error(f"Error checking existing files: {e}")
        return True


def get_frame_range_with_interval(node):
    """Generate frame range string with interval in format start-endxinterval"""
    try:
        # Get frame range from inside write node
        inside_name = f"inside_{node.name()}"
        inside_write = nuke.toNode(inside_name)

        if inside_write:
            start = int(inside_write["first"].value())
            end = int(inside_write["last"].value())
        else:
            start = int(nuke.root().firstFrame())
            end = int(nuke.root().lastFrame())

        # Get interval from group node
        interval = 1
        if node.knob("renderInterval"):
            interval = max(1, int(node["renderInterval"].value()))

        if interval == 1:
            return f"{start}-{end}"
        else:
            return f"{start}-{end}x{interval}"
    except Exception as e:
        log.error(f"Error getting frame range: {e}")
        return (
            f"{int(nuke.root().firstFrame())}-{int(nuke.root().lastFrame())}"
        )


def set_ranges_to_globals(node):
    """Set the render frame range and the publish range to the script globals.

    Drives the linked render first/last (which propagate to the interior write),
    the 'Frame List' string, and the publish start/end from root first/last.
    """
    first = int(nuke.root().firstFrame())
    last = int(nuke.root().lastFrame())

    for knob_name, value in (
        ("first", first),
        ("last", last),
        ("framelist", "{}-{}".format(first, last)),
        ("publishFirst", first),
        ("publishLast", last),
    ):
        knob = node.knob(knob_name)
        if knob is not None:
            knob.setValue(value)


def _parse_framelist_bounds(framelist):
    """Return (first, last) ints from a Deadline-style frame list, or None.

    Handles comma-separated ranges and 'start-endxstep' step syntax, e.g.
    '1001-1100', '1-10,20-30', '1-100x2'.
    """
    frames = []
    for part in str(framelist).split(","):
        part = part.strip().split("x")[0]  # drop any step
        for token in part.split("-"):
            token = token.strip()
            if token.isdigit():
                frames.append(int(token))
    if not frames:
        return None
    return min(frames), max(frames)


def match_publish_to_render(node):
    """Set the publish range (publishFirst/publishLast) to the render range,
    parsed from the node's 'Frame List'."""
    framelist_knob = node.knob("framelist")
    if framelist_knob is None:
        return
    bounds = _parse_framelist_bounds(framelist_knob.value())
    if bounds is None:
        return
    first, last = bounds
    if node.knob("publishFirst") is not None:
        node["publishFirst"].setValue(first)
    if node.knob("publishLast") is not None:
        node["publishLast"].setValue(last)


def update_publish_range_color(node):
    """Color the Publish Start/End labels orange when the publish range
    differs from the render (Frame List) range; plain when they match."""
    pf = node.knob("publishFirst")
    pl = node.knob("publishLast")
    framelist_knob = node.knob("framelist")
    if pf is None or pl is None or framelist_knob is None:
        return
    bounds = _parse_framelist_bounds(framelist_knob.value())
    if bounds is None:
        return
    if (int(pf.value()), int(pl.value())) != bounds:
        pf.setLabel("<font color='orange'>Publish Start</font>")
        pl.setLabel("<font color='orange'>Publish End</font>")
    else:
        pf.setLabel("Publish Start")
        pl.setLabel("Publish End")


def auto_match_publish_range():
    """knobChanged handler: when 'Frame List' changes and 'Auto Match' is on,
    keep the publish range synced to the render range. Also recolors the
    Publish Start/End labels whenever either range changes."""
    node = nuke.thisNode()
    knob = nuke.thisKnob()
    if knob is None:
        return
    if knob.name() == "framelist":
        auto = node.knob("auto_match")
        if auto is not None and auto.value():
            match_publish_to_render(node)
        update_publish_range_color(node)
    elif knob.name() in ("publishFirst", "publishLast"):
        update_publish_range_color(node)


def _confirm_publish_range(node):
    """Warn (OK/Cancel) if the publish range differs from the render range.

    Returns True to proceed, False to abort.
    """
    framelist_knob = node.knob("framelist")
    pf = node.knob("publishFirst")
    pl = node.knob("publishLast")
    if framelist_knob is None or pf is None or pl is None:
        return True
    bounds = _parse_framelist_bounds(framelist_knob.value())
    if bounds is None:
        return True
    r_first, r_last = bounds
    p_first, p_last = int(pf.value()), int(pl.value())
    if (p_first, p_last) == (r_first, r_last):
        return True
    return nuke.ask(
        "Publish range ({}-{}) differs from the render range ({}-{}).\n\n"
        "Publish anyway?".format(p_first, p_last, r_first, r_last)
    )


def read_from_rendered_selected():
    """Run Read From Rendered on the selected Hornet Write node(s).

    Menu/hotkey entry point -- unlike the on-node button it can't rely on
    nuke.thisNode(), so it acts on the current selection.
    """
    import read_node_utils
    nodes = [
        n for n in nuke.selectedNodes()
        if n.Class() == "Group" and "publish_instance" in n.knobs()
    ]
    if not nodes:
        nuke.message("Select a Hornet Write node first.")
        return
    for node in nodes:
        read_node_utils.write_to_read(node, allow_relative=False)


PRIORITY_KNOB_MAX = 90


def on_priority_clamp():
    """knobChanged handler that hard-caps deadlinePriority at PRIORITY_KNOB_MAX.

    setRange only constrains the slider -- typed entries can still exceed the
    range -- so we clamp here for hard enforcement. Higher priorities are
    reachable via the Submission Settings dialog at submit time.
    """
    node = nuke.thisNode()
    knob = nuke.thisKnob()
    if knob is None or knob.name() != "deadlinePriority":
        return
    try:
        v = int(knob.value())
    except Exception:
        return
    if v > PRIORITY_KNOB_MAX:
        knob.setValue(PRIORITY_KNOB_MAX)
        nuke.tprint(
            f"Priority capped at {PRIORITY_KNOB_MAX}. Use the Submission "
            f"Settings dialog at submit time for higher one-off values."
        )


# Fall back to object when nukescripts is unavailable (headless import) so the
# module still loads; the dialog is only ever instantiated in a GUI session.
_PanelBase = nukescripts.PythonPanel if nukescripts else object


class PublishSettingsDialog(_PanelBase):
    """One-shot dialog shown before Quick Publish. Shows what is about to be
    published and lets Review / Burnin / Farm be set for this publish only --
    like SubmitSettingsDialog, nothing is written back to the node."""

    def __init__(self, node, is_ovs=False):
        nukescripts.PythonPanel.__init__(self, "Publish Settings")
        self._node = node

        try:
            latest, _ = get_latest_publish_version(node)
        except Exception:
            latest = None
        summary = "<b>{}</b>".format(node.name())
        if is_ovs:
            summary += "<br>OVS: version resolved from the frames on disk"
        if latest is not None:
            summary += "<br>latest published v{:03d}".format(int(latest))
        if node.knob("generate_review_media") is not None:
            try:
                summary += "<br><br>review media:<br>" + review_colorspace_text(node)
            except Exception:
                pass
        self.addKnob(nuke.Text_Knob("summary", "", summary))
        self.addKnob(nuke.Text_Knob("div", "", ""))

        # Publish range for THIS publish, seeded from the node. The publish
        # reads the node's publishFirst/publishLast, so an edit here is applied
        # to the node for the duration of the publish and then put back.
        pf, pl = node.knob("publishFirst"), node.knob("publishLast")
        self._has_range = pf is not None and pl is not None
        if self._has_range:
            self.first = nuke.Int_Knob("publish_first", "Publish Range")
            self.first.setValue(int(pf.value()))
            self.last = nuke.Int_Knob("publish_last", "to")
            self.last.setValue(int(pl.value()))
            self.last.clearFlag(nuke.STARTLINE)
            self.first.setTooltip(
                "Frames to publish this time only; the node keeps its own "
                "range. First = last publishes a single frame (image)."
            )
            self.addKnob(self.first)
            self.addKnob(self.last)

        # Only offer the toggles the node actually has (old nodes may lack
        # some).
        self._toggles = {}
        for knob_name, label in (
            ("generate_review_media", "Generate Review Media"),
            ("burnin", "Apply burnins to Review"),
            ("publish_on_farm", "Publish on Farm"),
        ):
            source = node.knob(knob_name)
            if source is None:
                continue
            box = nuke.Boolean_Knob(knob_name, label)
            box.setValue(bool(source.value()))
            box.setFlag(nuke.STARTLINE)
            self.addKnob(box)
            self._toggles[knob_name] = box

    def option(self, knob_name):
        """The dialog's value for a toggle (False if the node lacks it)."""
        box = self._toggles.get(knob_name)
        return bool(box.value()) if box is not None else False

    def publish_range(self):
        """(first, last) chosen in the dialog, or None if the node has no
        publish range knobs."""
        if not self._has_range:
            return None
        return int(self.first.value()), int(self.last.value())


class SubmitSettingsDialog(_PanelBase):
    """One-shot dialog shown before farm submission. Values entered here are
    used for this submission only and are NOT written back to the node -- so
    a priority of, say, 99 here doesn't persist past this submit."""

    def __init__(self, node):
        """Build the dialog, seeding every field from the node's current
        Deadline knobs (frame list, priority, chunk, concurrency, pool,
        group)."""
        nukescripts.PythonPanel.__init__(self, "Submission Settings")
        self._node = node

        # Frame list -- pre-filled from the node's framelist knob. Edits here
        # are forwarded to the Deadline submission via the overrides dict
        # (get_frame_range_for_deadline reads from knobValues["framelist"]).
        self.framelist = nuke.String_Knob("framelist", "Frame List")
        fl_knob = node.knob("framelist")
        self.framelist.setValue(fl_knob.value() if fl_knob else "")
        self.addKnob(self.framelist)

        self.priority = nuke.Int_Knob("priority", "Priority")
        self.priority.setValue(int(node.knob("deadlinePriority").value()))
        # No range cap here -- that's the whole point of this dialog
        self.addKnob(self.priority)

        self.chunk = nuke.Int_Knob("chunk", "Chunk Size")
        self.chunk.setValue(int(node.knob("deadlineChunkSize").value()))
        self.addKnob(self.chunk)

        self.concurrent = nuke.Int_Knob("concurrent", "Concurrent Tasks")
        self.concurrent.setValue(int(node.knob("concurrentTasks").value()))
        self.addKnob(self.concurrent)

        # Task timeout: minutes before a still-running task is errored and
        # requeued by Deadline. Popup-only setting, seeded from the TOML
        # default (no node knob).
        self.timeout = nuke.Int_Knob("timeout", "Task Timeout (min)")
        self.timeout.setValue(_default_task_timeout())
        self.timeout.setTooltip(
            "Minutes before a running task is errored and requeued. "
            "0 = no timeout."
        )
        self.addKnob(self.timeout)

        # Shown in Deadline Monitor's Comment column for this job.
        self.comment = nuke.String_Knob("comment", "Comment")
        self.comment.setTooltip(
            "Note for this submission, shown in Deadline Monitor's Comment "
            "column (e.g. what changed, who it's for)."
        )
        self.addKnob(self.comment)

        pool_node_knob = node.knob("deadlinePool")
        self.pool = nuke.Enumeration_Knob(
            "pool", "Pool", list(pool_node_knob.values())
        )
        self.pool.setValue(pool_node_knob.value())
        self.addKnob(self.pool)

        group_node_knob = node.knob("deadlineGroup")
        self.group = nuke.Enumeration_Knob(
            "group", "Group", list(group_node_knob.values())
        )
        self.group.setValue(group_node_knob.value())
        self.addKnob(self.group)

    def overrides(self):
        """Return the dialog's values as a dict keyed by node knob name."""
        return {
            "framelist": self.framelist.value(),
            "deadlinePriority": int(self.priority.value()),
            "deadlineChunkSize": int(self.chunk.value()),
            "concurrentTasks": int(self.concurrent.value()),
            "deadlineTaskTimeout": int(self.timeout.value()),
            "deadlineComment": self.comment.value(),
            "deadlinePool": self.pool.value(),
            "deadlineGroup": self.group.value(),
        }


def _copy_to_clipboard(text):
    """Put `text` on the system clipboard via Qt. Returns True on success."""
    QtWidgets = None
    try:
        from PySide2 import QtWidgets
    except ImportError:
        try:
            from PySide6 import QtWidgets
        except ImportError:
            pass
    if QtWidgets is not None and QtWidgets.QApplication.instance() is not None:
        QtWidgets.QApplication.clipboard().setText(text)
        return True
    return False


class InstanceDataDialog(_PanelBase):
    """Read-only view of a node's publish_instance JSON with a copy button."""

    def __init__(self, node):
        """Build the dialog, pretty-printing the node's publish_instance JSON
        into a read-only field (or an error string if it won't parse)."""
        nukescripts.PythonPanel.__init__(
            self, f"Instance Data -- {node.name()}"
        )
        try:
            self._json_text = json.dumps(parse_publish_instance(node), indent=2)
        except Exception as e:
            self._json_text = f"Could not parse instance data: {e}"

        self.text = nuke.Multiline_Eval_String_Knob("instance_json", " ")
        self.text.setValue(self._json_text)
        self.text.setFlag(nuke.READ_ONLY)
        self.addKnob(self.text)

        self.copy_btn = nuke.PyScript_Knob("copy_json", "Copy to Clipboard")
        self.addKnob(self.copy_btn)

    def knobChanged(self, knob):
        """Copy the JSON to the clipboard when the Copy button is pressed."""
        if knob is not None and knob.name() == "copy_json":
            if _copy_to_clipboard(self._json_text):
                nuke.message("Instance data copied to clipboard.")
            else:
                nuke.message("Could not access the clipboard.")


def show_instance_data(node):
    """Button entry point: show the node's instance JSON in a dialog."""
    if INSTANCE_DATA_KNOB not in node.knobs():
        nuke.message("No instance data on this node.")
        return
    InstanceDataDialog(node).showModalDialog()


def render_or_submit(node, local=False):
    """ wrapper for Deadline and Render Local buttons."""
    # Pre-flight: scan whole script for duplicate variants. Cheap enough to
    # do every submit; deliberately not wired to the variant_field knob's
    # knobChanged so we don't re-scan on every keystroke.
    duplicates = find_duplicate_variants_in_script()
    if duplicates:
        lines = []
        for variant, names in duplicates.items():
            lines.append(
                f"  Variant '{variant.lstrip('_')}' is used by: "
                f"{', '.join(names)}"
            )
        nuke.message(
            "Cannot render: duplicate variant names found in this script.\n\n"
            + "\n".join(lines)
            + "\n\nEach Hornet write node must have a unique variant. "
            "Edit the Variant field on the colliding nodes and try again."
        )
        log.warning(
            f"Render aborted on '{node.name()}' -- duplicate variants: "
            f"{list(duplicates.keys())}"
        )
        return
    if not check_shot_context(node):
        print("aborted shot context mismatch")
        return
    if lib.get_node_data(node, "publish_instance").get("is_ovs"):
        update_ovs_write_version(node)
    if node.knob("_cancelled") and node["_cancelled"].value():
        print("Cancelled by user")
        return

    # The render path can still target another shot's work area even after
    # the instance data was adopted (the context fix patches JSON only, it
    # does not repath). Rendering there is allowed, but never silent:
    # proceed / adopt current shot / cancel. Covers Deadline AND local.
    foreign_prefix = _render_path_shot_mismatch(node)
    if foreign_prefix is not None:
        choice = _prompt_foreign_render_path(node, foreign_prefix)
        if choice == "cancel":
            print("Render cancelled: foreign render path")
            return
        if choice == "adopt":
            ok, err = adopt_node_to_current_shot(node)
            if ok:
                nuke.message(
                    f"'{node.name()}' now renders into the current shot.\n\n"
                    f"Check the updated output path, then render again."
                )
            else:
                nuke.message(f"Adopt failed:\n\n{err}")
            # Deliberately no render either way -- the user re-renders after
            # checking the new path.
            return
        log.warning(
            f"Foreign-shot render allowed by user on '{node.name()}' "
            f"(work area: {foreign_prefix})"
        )
    if not _confirm_extra_channels(node):
        print("Render cancelled: write outputs more than rgba")
        return

    if local:
        # Group-traversal lookup rather than nuke.toNode(f"inside_{name}") so
        # a stale interior name (e.g. from a paste or a failed rename) doesn't
        # crash the render.
        interior = _find_interior_write(node)
        if interior is None:
            nuke.message(
                f"Could not find the interior Write node inside "
                f"'{node.name()}'. The node may be corrupted -- try deleting "
                f"and recreating it."
            )
            return
        interior.knob("Render").execute()
        save_script_with_render(
            get_file_output_knob(node).getValue(),
            lib.get_node_data(node, "publish_instance")["is_ovs"],
        )
    else:
        # Farm path. When "skip popup" is on, submit straight from the node's
        # knobs. Otherwise show the one-shot settings dialog and pass its values
        # through as overrides (not written back to the node), so the priority
        # clamp can't clobber them and nothing persists past this submit.
        # Farm workers cannot see local drives; refuse rather than submit a
        # job that fails on every task.
        local_reads = _confirm_no_local_reads(node)
        if local_reads is False:
            print("Submission cancelled: Read node(s) on a local drive")
            return
        allow_local = local_reads == "override"
        skip = node.knob("skip_popup")
        if skip is not None and skip.value():
            # No popup -> the timeout still applies, from the TOML default.
            deadlineNetworkSubmit(
                node=node,
                overrides={"deadlineTaskTimeout": _default_task_timeout()},
                allow_local_reads=allow_local,
            )
            return
        dialog = SubmitSettingsDialog(node)
        if not dialog.showModalDialog():
            print(f"Submission cancelled by user on '{node.name()}'")
            return
        deadlineNetworkSubmit(
            node=node, overrides=dialog.overrides(),
            allow_local_reads=allow_local,
        )


def update_ovs_write_version(node):
    """Set the version of ovs quickwrite filepaths based on latest target version."""

    # Clear any previous cancellation flag
    if node.knob("_cancelled"):
        node["_cancelled"].setValue(False)

    if INSTANCE_DATA_KNOB in node.knobs():
        data = json.loads(
            node.knobs()[INSTANCE_DATA_KNOB].value().replace("JSON:::", "", 1)
        )
        if data.get("is_ovs", False):
            if not check_existing_files_pattern(node):
                log.info("Render/submission cancelled due to existing files.")
                # Set cancellation flag
                if not node.knob("_cancelled"):
                    cancel_knob = nuke.Boolean_Knob("_cancelled", "")
                    cancel_knob.setVisible(False)
                    node.addKnob(cancel_knob)
                node["_cancelled"].setValue(True)
                return

    if INSTANCE_DATA_KNOB in node.knobs():
        data = json.loads(
            node.knobs()[INSTANCE_DATA_KNOB].value().replace("JSON:::", "", 1)
        )
        if "is_ovs" not in data.keys():
            log.warning(
                f"{node.name()} is missing is_ovs key, it is probably an old node"
            )
        else:
            if data["is_ovs"] and not check_existing_files_pattern(node):
                prompt = nuke.ask(
                    "Set render output path to latest new product version?"
                )
                if prompt:
                    try:
                        fpath_new = get_ovs_pathing(
                            _ovs_data_with_current_ext(node, data)
                        )
                        node_name = node["name"].value()
                        wnode = _find_interior_write(node)
                        if wnode is not None:
                            wnode["file"].setValue(fpath_new)
                            out_knob = get_file_output_knob(node)
                            if out_knob is not None:
                                out_knob.setValue(fpath_new)
                            # Re-stamp: records the addon version that last
                            # re-pointed this OVS node, and backfills the knob
                            # on older OVS nodes created before stamping existed.
                            stamp_addon_version(node)
                            log.info(
                                f"Updating ovs write path for {node_name}: {fpath_new}"
                            )
                            nuke.toNode(node_name)
                        else:
                            log.warning(
                                f"No interior write node found in {node_name}, cannot set file path."
                            )
                    except Exception as e:
                        log.error(f"Error setting ovs write version: {e}")
                        nuke.message(
                            "Error setting ovs write version. Check the console for details."
                        )
                else:
                    log.warning(
                        f"{node.name()} is potentially set to output to an old version, this may overwrite existing files on disk"
                    )
    else:
        log.debug(
            f"{node.name()} is missing instance data knob, cannot set version"
        )


# Backdrops drawn by older builds; still removed so scripts don't keep them.
OBSOLETE_BACKDROP_PREFIX = "obsolete_locate_"
# Obsolete marker: one red line appended to the node's label. It travels with
# the node, can't overlap anything and doesn't widen it. The line is matched
# exactly when clearing, so the rest of the label (publish version readout,
# FOREIGN SHOT prefix, artist notes) is never touched.
OBSOLETE_LABEL_LINE = "<font color='#e03030'><b>obsolete</b></font>"

# Earlier builds drew the tag through the node's `icon` knob (padded copies in
# a temp cache); recognised here only so _set_obsolete_marker clears them.
_LEGACY_OBSOLETE_ICON = "/obsolete.png"
_LEGACY_OBSOLETE_ICON_CACHE = "hornet_obsolete_icons"


def _set_obsolete_marker(node, on):
    """Add or remove the red 'obsolete' label line on `node` (only ever
    touches that line), and clear any icon tag left by older builds."""
    icon = node.knob("icon")
    if icon is not None:
        current = (icon.value() or "").replace("\\", "/")
        if current.endswith(_LEGACY_OBSOLETE_ICON) or _LEGACY_OBSOLETE_ICON_CACHE in current:
            icon.setValue("")

    label = node.knob("label")
    if label is None:
        return
    value = label.value() or ""
    lines = [
        line for line in (value.split("\n") if value else [])
        if line != OBSOLETE_LABEL_LINE
    ]
    if on:
        lines.append(OBSOLETE_LABEL_LINE)
    new = "\n".join(lines)
    if new != value:
        label.setValue(new)


def locate_obsolete_nodes(notify=True):
    """Tag the AYON write nodes that are out of date.

    A node is obsolete when its stamped addon version differs from the current
    ADDON_VERSION, or when it carries no stamp at all (created before stamping
    existed). Each match gets a red "obsolete" line in its label; up-to-date
    nodes have it cleared, so a re-run after fixing nodes tidies itself up. Intended for checking extant nodes after an
    addon update.

    Args:
        notify (bool): show the summary/all-clear dialog. Pass False for a
            silent run (e.g. on script load) -- tags are still applied.
    """
    obsolete = []
    for node in get_all_ayon_write_nodes():
        knob = node.knob(ADDON_VERSION_KNOB)
        stamped = knob.value().strip() if knob else ""
        is_obsolete = stamped != ADDON_VERSION
        _set_obsolete_marker(node, is_obsolete)
        if is_obsolete:
            obsolete.append((node, stamped or "<unstamped>"))

    # Older builds drew backdrops; clear any that are still around.
    for bd in nuke.allNodes("BackdropNode"):
        if bd.name().startswith(OBSOLETE_BACKDROP_PREFIX):
            nuke.delete(bd)

    if not obsolete:
        if notify:
            nuke.message(
                f"All AYON write nodes are up to date (addon {ADDON_VERSION})."
            )
        return []

    if notify:
        lines = "\n".join(
            f"  {node.name()}  --  {ver}"
            for node, ver in sorted(obsolete, key=lambda t: t[0].name())
        )
        nuke.message(
            f"Current addon version: {ADDON_VERSION}\n\n"
            f"{len(obsolete)} obsolete write node(s) found and tagged in the "
            f"node graph:\n\n{lines}"
        )
    return [(node.name(), ver) for node, ver in obsolete]


def locate_obsolete_on_load():
    """onScriptLoad handler: silently tag obsolete nodes (GUI only).

    Skipped in terminal/farm sessions, wrapped so a failure can never block
    loading a script, and restores the script's modified state so merely
    opening it to look isn't flagged as an unsaved change.
    """
    if not nuke.GUI:
        return
    try:
        was_modified = nuke.Root().modified()
        try:
            restored = restore_grey_tiles()
            if restored:
                nuke.tprint(
                    "[hornet quick_write] restored the tile colour of {} "
                    "grey Hornet write node(s)".format(restored)
                )
        except Exception as e:
            log.warning(f"restore_grey_tiles failed: {e}")
        found = locate_obsolete_nodes(notify=False)
        if not was_modified:
            nuke.Root().setModified(False)
        if found:
            lines = "\n".join(
                f"  {name}  --  {ver}" for name, ver in sorted(found)
            )
            nuke.message(
                "WARNING: {} obsolete AYON write node(s) found in this script "
                "(current addon {}).\nThey carry a red 'obsolete' line in their "
                "label in the node graph.\n\n{}".format(len(found), ADDON_VERSION, lines)
            )
    except Exception as e:
        log.warning(f"locate_obsolete_on_load failed: {e}")


def _ovs_data_with_current_ext(node, data):
    """Return a copy of the instance data with `ext` corrected to what the
    node actually renders.

    The JSON stores the extension from node-creation time (imageio default,
    usually exr), but _quick_write_node flips file_type afterwards (dpx for
    renders) without updating the JSON -- so get_ovs_pathing(data) would
    rebuild paths with the wrong extension and lose track of real renders.
    """
    ext = None
    interior = _find_interior_write(node)
    if interior is not None:
        try:
            ext = (interior["file_type"].value() or "").strip() or None
        except Exception:
            ext = None
        if not ext:
            try:
                ext = os.path.splitext(
                    interior["file"].value()
                )[1].lstrip(".") or None
            except Exception:
                ext = None
    if ext and ext != data.get("ext"):
        data = dict(data)
        data["ext"] = ext
    return data


def sync_ovs_write_versions():
    """onScriptSave hook: point OVS write nodes at the current publish version.

    OVS nodes render straight into the versioned publish tree, so when the
    workfile version increments their output path must follow -- otherwise the
    node keeps writing to the old version folder. Non-OVS writes render to an
    unversioned temp path, so they are left alone.

    Only runs when workfile and publish versions are linked (the Hornet
    setup): in that mode get_ovs_pathing() resolves to the workfile-matched
    version, so re-deriving on every save is idempotent. When versions are NOT
    linked, get_ovs_pathing() increments each call, which would bump the
    version on every save -- so we skip and leave versioning to render/publish
    time.
    """
    # Stand down while a publish is running: quick_publish saves the script
    # mid-run, and re-syncing then would yank a deliberately re-pointed OVS
    # node back to the (empty) workfile-version path.
    if _OVS_SYNC_SUSPENDED["active"]:
        nuke.tprint(
            "[hornet quick_write {}] OVS save-sync suspended "
            "(publish in progress)".format(QUICK_WRITE_REV)
        )
        return

    # Collect OVS nodes first -- this is cheap and local (just parses the
    # publish_instance JSON). is_version_file_linked() below makes a server
    # round-trip, and this runs on EVERY save, so bail before that when the
    # script has no OVS nodes (the common case).
    ovs_nodes = []
    for node in get_all_ayon_write_nodes():
        try:
            data = parse_publish_instance(node)
        except Exception:
            continue
        if data.get("is_ovs"):
            ovs_nodes.append((node, data))
    if not ovs_nodes:
        return

    try:
        if not lib.is_version_file_linked():
            return
    except Exception as e:
        log.warning(f"OVS version sync skipped (link check failed): {e}")
        return

    for node, data in ovs_nodes:
        try:
            fpath_new = get_ovs_pathing(_ovs_data_with_current_ext(node, data))
        except Exception as e:
            log.warning(
                f"Could not resolve OVS path for '{node.name()}': {e}"
            )
            continue
        interior = _find_interior_write(node)
        if interior is not None and "file" in interior.knobs():
            interior["file"].setValue(fpath_new)
        out_knob = get_file_output_knob(node)
        if out_knob is not None:
            out_knob.setValue(fpath_new)
        nuke.tprint(
            "[hornet quick_write {}] OVS save-sync re-pointed '{}' -> "
            "{}".format(QUICK_WRITE_REV, node.name(), fpath_new)
        )


def get_all_ayon_write_nodes():
    """Return every AYON/Hornet write node in the script.

    Identifies them as Group nodes carrying the publish_instance data knob.
    """
    ayon_write_nodes = []

    for node in nuke.allNodes():
        if node.Class() == "Group":
            # Check if it has AYON instance data
            if INSTANCE_DATA_KNOB in node.knobs():
                ayon_write_nodes.append(node)

    return ayon_write_nodes


def parse_publish_instance(qnode):
    """Parse a node's publish_instance JSON into a dict.

    Strips the leading 'JSON:::' marker (7 chars) before decoding. Raises if
    the knob is missing or the value is not valid JSON.
    """
    return json.loads(qnode.knob(api.INSTANCE_DATA_KNOB).value()[7:])


def _publish_product_context(node):
    """Return (project_name, product_name, folder_path) for the node's product."""
    try:
        data = json.loads(
            node.knob(INSTANCE_DATA_KNOB).value().replace("JSON:::", "", 1)
        )
    except (AttributeError, ValueError):
        return None, None, None
    project = os.environ.get("AYON_PROJECT_NAME")
    folder_path = data.get("folderPath") or os.environ.get("AYON_FOLDER_PATH")
    product = data.get("productName")
    return project, product, folder_path


def get_latest_publish_version(node):
    """(version_int, version_name) of the latest published version for the
    node's product, or (0, 'v000') if it has never been published."""
    project, product, folder_path = _publish_product_context(node)
    if not (project and product and folder_path):
        return 0, "v000"
    # Single-frame publishes go to "<product>_singleFrame" (see
    # collect_nuke_instance_data), so check both and report the newer --
    # otherwise a single-frame node always read v000.
    best = (0, "v000")
    for name in (product, product + "_singleFrame"):
        try:
            found = lib.get_server_pub_version(project, name, folder_path)
        except Exception:
            continue
        if found and found[0] > best[0]:
            best = found
    return best


def _update_publish_header_version(node):
    """Sync the 'most recent publish' readout in the Publish header text to
    the 'publish_version' int (which lives in the Info section): teal vNNN,
    or grey NONE when nothing has been published yet."""
    header = node.knob("publish_header")
    version_knob = node.knob("publish_version")
    if header is None or version_knob is None:
        return
    version = int(version_knob.value())
    if version > 0:
        readout = "<font color='#3fb8b0'>most recent publish v{:03d}</font>".format(
            version
        )
    else:
        readout = "<font color='#808080'>most recent publish NONE</font>"
    header.setValue("<b>Publish</b>&nbsp;&nbsp;&nbsp;" + readout)


def refresh_latest_publish_display(node):
    """Query the server and update the non-editable 'publish_version' int and
    the Publish-header readout that mirrors it.

    On query error the existing (persisted) int value is left untouched, but
    the header readout is still synced to it.
    """
    knob = node.knob("publish_version")
    if knob is None:
        return
    try:
        latest, _ = get_latest_publish_version(node)
    except Exception as e:
        log.warning(f"Could not query latest publish version: {e}")
        _update_publish_header_version(node)
        return
    knob.setValue(int(latest))
    _update_publish_header_version(node)


def _confirm_publish_version(node):
    """Warn (OK/Cancel) if the version about to be published already exists.

    Only meaningful when workfile/publish versions are linked (Hornet setup):
    the publish then targets the workfile version, so re-publishing an already-
    published workfile version collides and fails cryptically at pyblish time.
    When versions are not linked AYON auto-increments, so there is nothing to
    warn about. Fails open (returns True) on any error.
    """
    try:
        if not lib.is_version_file_linked():
            return True
        latest, _ = get_latest_publish_version(node)
        workfile_version = int(lib.get_version_from_path(nuke.Root().name()))
    except Exception as e:
        log.warning(f"Publish version pre-check skipped: {e}")
        return True

    if workfile_version > latest:
        return True

    return nuke.ask(
        "Version v{:03d} already exists for this product "
        "(latest published is v{:03d}).\n\n"
        "Publishing over an existing version will fail. Continue anyway?"
        .format(workfile_version, latest)
    )


def _confirm_render_exists(node):
    """Abort the publish (with a message) if no rendered frames exist on disk.

    Publishing a write node that was never rendered fails deep in pyblish with
    an opaque error, so catch the obvious 'nothing rendered' case up front.
    Returns True to proceed, False to abort.
    """
    import glob
    import re

    out_knob = get_file_output_knob(node)
    if out_knob is None:
        return True
    # Build the glob from the RAW path: Nuke 17's evaluate() expands the frame
    # token to the current frame (e.g. .0025.dpx), so an evaluated path only
    # ever matches one frame and reported "no frames" for a valid render
    # whenever the playhead sat outside it. Only evaluate when the path holds
    # TCL, and then wildcard the frame number evaluate() filled in.
    raw = out_knob.value() or ""
    if not raw:
        return True
    if "[" in raw:
        try:
            evaluated = out_knob.evaluate() or raw
        except Exception:
            evaluated = raw
        path = re.sub(r"\d+(?=\.[A-Za-z0-9]+$)", "*", evaluated)
    else:
        path = raw

    # Turn the frame-numbered output path into a glob and see if anything exists.
    glob_pattern = re.sub(r"%0?\d*d", "*", path)
    glob_pattern = re.sub(r"#+", "*", glob_pattern)
    if glob.glob(glob_pattern):
        return True

    nuke.message(
        "No rendered frames found for this write node:\n\n{}\n\n"
        "Render before publishing.".format(path)
    )
    return False


# While a publish runs, the onScriptSave OVS version-sync must stand down:
# quick_publish() saves the script mid-run, and the sync would re-point a
# deliberately re-pointed OVS node back at the (empty) workfile version.
_OVS_SYNC_SUSPENDED = {"active": False}


def _frames_matching_pattern(path_pattern):
    """Return files on disk matching a frame-numbered output pattern
    (%04d / #### tokens are globbed)."""
    import glob as _glob
    pat = re.sub(r"%0?\d*d", "*", path_pattern)
    pat = re.sub(r"#+", "*", pat)
    return _glob.glob(pat)


def _ovs_version_is_published(data, version_num):
    """True when the node's product already has `version_num` on the AYON
    server. Raises on server/lookup errors -- the caller decides the
    fallback policy."""
    import ayon_api
    project = os.environ.get("AYON_PROJECT_NAME")
    folder_path = data.get("folderPath")
    product_name = data.get("productName")
    if not (project and folder_path and product_name):
        return False
    folder = ayon_api.get_folder_by_path(project, folder_path)
    if not folder:
        return False
    product = ayon_api.get_product_by_name(
        project, product_name, folder["id"]
    )
    if not product:
        return False
    return ayon_api.get_version_by_name(
        project, version_num, product["id"]
    ) is not None


def _find_publishable_ovs_version(path, data):
    """Search the OVS product directory backwards (newest version first) for
    a render that is both on disk and not yet published.

    `path` is the node's current output path
    (.../product/vNNN/name_vNNN.%04d.ext); candidate paths are derived by
    swapping the version folder/filename tokens. A candidate must have files
    matching the frame pattern, parse as a coherent sequence (file_sequence
    check, run only on globbed candidates and soft-failing to the glob
    result), and not already exist as a version on the AYON server.

    Returns (version, path_at_version, skipped, already_published). `skipped`
    is a list of (version, reason) pairs for reporting. `already_published` is
    the version number that stopped the search because the most recent render
    on disk is already published (else None) -- we stop there rather than
    walking back to an older, unpublished render. (None, None, skipped, None)
    when no render exists on disk at all.
    """
    version_dir = os.path.dirname(path)
    product_dir = os.path.dirname(version_dir)
    vname_old = os.path.basename(version_dir)
    base_old = os.path.basename(path)
    skipped = []
    if not os.path.isdir(product_dir):
        return None, None, skipped, None

    candidates = []
    for entry in os.listdir(product_dir):
        m = re.match(r"^v(\d+)$", entry)
        if m and os.path.isdir(os.path.join(product_dir, entry)):
            candidates.append((int(m.group(1)), entry))

    stem_old, ext_old = os.path.splitext(base_old)

    for num, vname in sorted(candidates, reverse=True):
        stem_cand = stem_old.replace(vname_old, vname)
        cand_path = os.path.join(
            product_dir, vname, stem_cand + ext_old
        ).replace("\\", "/")
        frames = _frames_matching_pattern(cand_path)
        if not frames:
            # Extension drift fallback: the node's path extension can be
            # stale (the instance JSON keeps the creation-time ext, usually
            # exr, while the node actually renders e.g. dpx). Accept frames
            # with any extension and adopt the one found on disk.
            loose = _frames_matching_pattern(
                os.path.join(product_dir, vname, stem_cand + ".*")
                .replace("\\", "/")
            )
            if loose:
                ext_found = os.path.splitext(loose[0])[1]
                frames = [
                    f for f in loose
                    if os.path.splitext(f)[1].lower() == ext_found.lower()
                ]
                cand_path = os.path.join(
                    product_dir, vname, stem_cand + ext_found
                ).replace("\\", "/")
                log.warning(
                    f"OVS search: {vname} frames found with extension "
                    f"'{ext_found}' (node path says '{ext_old}'); using "
                    f"what's on disk"
                )
        if not frames:
            skipped.append((num, "no frames on disk"))
            continue
        if len(frames) > 1:
            try:
                from file_sequence import SequenceFactory
                if not SequenceFactory.from_filenames(
                    [os.path.basename(f) for f in frames]
                ):
                    skipped.append((num, "files do not parse as a sequence"))
                    continue
            except Exception:
                pass  # validation is best-effort; trust the glob
        try:
            if _ovs_version_is_published(data, num):
                # This is the most recent version that actually holds a
                # render on disk, and it is already published. Stop here
                # rather than walking further back to an older, unpublished
                # render -- publishing that would resurrect a superseded
                # version.
                skipped.append((num, "already published"))
                return None, None, skipped, num
        except Exception as e:
            log.warning(
                f"Could not check the server for v{num:03d} ({e}); "
                f"treating it as unpublished"
            )
        return num, cand_path, skipped, None
    return None, None, skipped, None


def _confirm_ovs_publish_version(node):
    """OVS publish pre-flight: ensure we publish a version that has frames.

    OVS nodes render straight into the versioned publish tree, and the
    publish pipeline targets the CURRENT workfile version. After a
    render -> version-up -> publish sequence, both the node path and the
    pipeline point at a version folder with no frames and the publish
    fails. This resolves the newest version folder that actually holds a
    valid render, re-points the node at it, and asks before publishing
    when that version differs from the script version.

    Returns True to proceed, False to abort.
    """
    try:
        data = parse_publish_instance(node)
    except Exception:
        return True
    if not data.get("is_ovs"):
        return True

    nuke.tprint(
        "[hornet quick_write {}] OVS publish pre-flight running on "
        "'{}'".format(QUICK_WRITE_REV, node.name())
    )

    out_knob = get_file_output_knob(node)
    if out_knob is None:
        return True
    path = (out_knob.value() or "").replace("\\", "/")
    if not path:
        return True

    try:
        script_version = int(lib.get_version_from_path(nuke.Root().name()))
    except Exception:
        script_version = None

    chosen, chosen_path, skipped, already_pub = _find_publishable_ovs_version(
        path, data
    )
    nuke.tprint(
        "[hornet quick_write {}] OVS search: chose {} | skipped: {}".format(
            QUICK_WRITE_REV,
            "v{:03d}".format(chosen) if chosen is not None else "nothing",
            ", ".join(
                "v{:03d} ({})".format(n, w) for n, w in skipped
            ) or "none",
        )
    )

    if chosen is None:
        if already_pub is not None:
            nuke.message(
                "The most recent OVS render (v{:03d}) is already "
                "published.\n\nNothing to publish -- render a new version "
                "first.".format(already_pub)
            )
            return False
        lines = "\n".join(
            "  v{:03d}: {}".format(num, why) for num, why in skipped
        ) or "  (no version folders found)"
        nuke.message(
            "Nothing publishable for this OVS node.\n\n"
            "Searched {}:\n{}\n\n"
            "Render a new version before publishing.".format(
                os.path.dirname(os.path.dirname(path)), lines
            )
        )
        return False

    try:
        path_version = int(lib.get_version_from_path(path))
    except Exception:
        path_version = None

    # Node target, newest unpublished render and script version all agree:
    # publish silently, exactly like a normal same-version flow.
    if chosen == path_version and (
        script_version is None or chosen == script_version
    ):
        return True

    prompt = "About to publish OVS render v{:03d}".format(chosen)
    if script_version is not None:
        prompt += " -- the script is at v{:03d}".format(script_version)
    prompt += ".\n"
    if skipped:
        prompt += "\nSkipped: " + ", ".join(
            "v{:03d} ({})".format(num, why) for num, why in skipped
        ) + "\n"
    prompt += "\nProceed?"
    if not nuke.ask(prompt):
        return False

    # Re-point the node so collection reads -- and integration publishes --
    # the version that actually holds the chosen render.
    if chosen != path_version:
        interior = _find_interior_write(node)
        if interior is not None and "file" in interior.knobs():
            interior["file"].setValue(chosen_path)
        out_knob.setValue(chosen_path)
        log.info(f"OVS publish re-pointed '{node.name()}' to {chosen_path}")
    return True


def quick_publish_wrapper(node):
    """Publish button handler: run pre-flight checks then quick_publish().

    Gates in order: shot-context match, OVS version resolution (OVS nodes
    only), rendered frames exist on disk, publish range vs render range,
    and target version not already published (non-OVS only -- OVS versions
    are resolved by the OVS gate). Reads the review / burn-in /
    publish-on-farm options off the node and forwards them to
    hornet_publish_utils.quick_publish, then refreshes the latest-version
    readout. Aborts (with a console note) if any gate fails.
    """
    from hornet_publish_utils import quick_publish

    # Same shot-context gate as render/submit: without it a node pasted from
    # another shot publishes into that other shot with no warning at all.
    if not check_shot_context(node):
        print("Publish cancelled: shot context mismatch")
        return

    try:
        is_ovs = bool(parse_publish_instance(node).get("is_ovs"))
    except Exception:
        is_ovs = False

    # OVS: make sure the publish targets a version that actually has frames
    # (otherwise the pipeline publishes the current script version, which
    # fails after render -> version-up -> publish). Runs before the
    # render-exists gate so a re-pointed path passes it.
    if not _confirm_ovs_publish_version(node):
        print("Publish cancelled: OVS version check")
        return

    if not _confirm_render_exists(node):
        print("Publish cancelled: no rendered frames found")
        return

    if not _confirm_publish_range(node):
        print("Publish cancelled: publish range differs from render range")
        return

    # The workfile-vs-server version pre-check compares against the CURRENT
    # workfile version, which for OVS is no longer what gets published (the
    # OVS gate above resolved the real version), so skip it for OVS.
    if not is_ovs and not _confirm_publish_version(node):
        print("Publish cancelled: target version already exists")
        return

    range_override = None
    skip = node.knob("skip_publish_popup")
    if (skip is not None and skip.value()) or nukescripts is None:
        # No popup: publish with the node's own options, as before.
        review_knob = node.knobs().get("generate_review_media")
        review = review_knob.value() if review_knob else False

        integrate_farm_knob = node.knobs().get("publish_on_farm")
        integrate_farm = (
            integrate_farm_knob.value() if integrate_farm_knob else False
        )

        burnin_knob = node.knobs().get("burnin")
        burnin = burnin_knob.value() if burnin_knob else False
    else:
        # One-shot Publish Settings popup: options for this publish only.
        dialog = PublishSettingsDialog(node, is_ovs=is_ovs)
        if not dialog.showModalDialog():
            print(f"Publish cancelled by user on '{node.name()}'")
            return
        review = dialog.option("generate_review_media")
        integrate_farm = dialog.option("publish_on_farm")
        burnin = dialog.option("burnin")
        range_override = dialog.publish_range()
        if range_override is not None and range_override[1] < range_override[0]:
            nuke.message(
                "Publish range end ({1}) is before its start ({0}); nothing "
                "published.".format(*range_override)
            )
            return
    # review extraction follows the publish location
    review_farm = integrate_farm

    # Range override: the collectors read publishFirst/publishLast off the
    # node, so set them for the publish and restore them afterwards. The
    # script saved mid-publish records the published range; the session is
    # put back and marked modified so the next save matches the panel again.
    saved_range = None
    pf, pl = node.knob("publishFirst"), node.knob("publishLast")
    if range_override is not None and pf is not None and pl is not None:
        current = (int(pf.value()), int(pl.value()))
        if current != range_override:
            saved_range = current
            pf.setValue(range_override[0])
            pl.setValue(range_override[1])
            log.info(
                f"Publishing '{node.name()}' with range override "
                f"{range_override[0]}-{range_override[1]} (node keeps "
                f"{current[0]}-{current[1]})"
            )

    _OVS_SYNC_SUSPENDED["active"] = True
    try:
        with nuke.root():
            quick_publish(
                node,
                review=review,
                review_farm=review_farm,
                integrate_farm=integrate_farm,
                burnin=burnin,
            )
    finally:
        _OVS_SYNC_SUSPENDED["active"] = False
        if saved_range is not None:
            try:
                pf.setValue(saved_range[0])
                pl.setValue(saved_range[1])
                nuke.root().setModified(True)
            except Exception as e:
                log.warning(f"Could not restore publish range: {e}")

    # Reflect the new version in the read-only label (best effort).
    refresh_latest_publish_display(node)


def get_deadlin_pool():
    """Return the project's default (primary) Deadline pool from settings,
    or 'local' if the setting isn't present."""
    settings = get_current_project_settings()
    try:
        return settings["deadline"]["publish"]["CollectDeadlinePools"][
            "primary_pool"
        ]
    except KeyError:
        return "local"

def refresh_deadline_pools(quick_write_node):
    """Re-query the live Deadline pool list and repopulate the node's
    deadlinePool enum, preserving the current selection when it still
    exists (else falling back to the first entry)."""
    pool_knob = quick_write_node.knobs().get("deadlinePool")
    # group_knob = quick_write_node.knobs().get("deadlineGroup")
    current_pool = pool_knob.value()
    # current_group = group_knob.value()
    pool_knob.setValues(hornet_deadline_utils.get_deadline_pools())
    if current_pool in pool_knob.values():
        pool_knob.setValue(current_pool)
    else:
        pool_knob.setValue(pool_knob.values()[0])

def refresh_deadline_groups(quick_write_node):
    """Re-query the live Deadline group list and repopulate the node's
    deadlineGroup enum, preserving the current selection when it still
    exists (else falling back to the first entry)."""
    apply_deadline_group_filter(
        quick_write_node, groups=hornet_deadline_utils.get_deadline_groups()
    )


def filter_deadline_groups(groups, text):
    """Groups containing `text` (case-insensitive substring). Empty text ->
    all groups; no match -> all groups, so the dropdown is never empty
    because of a typo."""
    groups = list(groups or [])
    needle = (text or "").strip().lower()
    if not needle:
        return groups
    matches = [g for g in groups if needle in str(g).lower()]
    return matches or groups


def apply_deadline_group_filter(node, groups=None, keep=None):
    """Repopulate the node's deadlineGroup enum through its filter field.

    `groups` defaults to the enum's full Deadline list (re-queried); `keep`
    is the selection to hold onto (default: current), falling back to the
    first filtered entry when it no longer qualifies.
    """
    group_knob = node.knob("deadlineGroup")
    if group_knob is None:
        return
    filt = node.knob("deadlineGroupFilter")
    text = filt.value() if filt is not None else ""
    if groups is None:
        groups = hornet_deadline_utils.get_deadline_groups()
    wanted = keep if keep is not None else group_knob.value()
    values = filter_deadline_groups(groups, text)
    if not values:
        return
    group_knob.setValues(values)
    group_knob.setValue(wanted if wanted in values else values[0])


def refresh_deadline_callback():
    """knobChanged handler (Group) that refreshes the Deadline pool/group
    lists on demand: opening either enum re-queries Deadline so the choices
    reflect the current farm state rather than what was cached at build."""
    node = nuke.thisNode()
    knob = nuke.thisKnob()
    if knob.name() == "deadlinePool":
        try:
            refresh_deadline_pools(node)
        except Exception as e:
            log.error(f"Error refreshing deadline pools: {e}")
    elif knob.name() == "colorspace":
        update_review_colorspace_display(node)
    elif knob.name() in ("deadlineGroup", "deadlineGroupFilter"):
        try:
            refresh_deadline_groups(node)
        except Exception as e:
            log.error(f"Error refreshing deadline groups: {e}")

def check_shot_context(node):
    """Guard run before render/submit/publish: verify the node's stored
    context matches the current shot/task.

    A node copied from another script (or shot) keeps its original
    folderPath/hierarchy/folder/task, which would render or publish into
    someone else's shot. On mismatch, offer to patch the instance data to
    the current context; if the user declines, warn and let them proceed
    into the foreign shot or cancel.

    Returns True to allow the operation to continue, False to abort. Note it
    patches only the instance JSON -- the render *path* is repathed
    separately by the adopt flow / the render-path gate.

    Anchored to the saved script: first checks that the session env agrees
    with where the script is saved, and refuses to offer the env-based fix
    when it does not (stale session context).
    """
    if INSTANCE_DATA_KNOB not in node.knobs():
        return True

    # The expected context below comes from the AYON env. If the saved script
    # lives outside the env's shot work area, the env is stale for this
    # script and "fixing" the node to it would move it to the WRONG shot.
    # Warn and let the user decide rather than offering that fix.
    if not _env_matches_script():
        script_dir = _script_work_dir()
        env_dir = os.environ.get("AYON_WORKDIR", "?").replace("\\", "/")
        proceed = nuke.ask(
            f"'{node.name()}': this script is saved outside the session's "
            f"shot work area, so the write node's context cannot be checked "
            f"against it reliably.\n\n"
            f"Script:  {script_dir}\n"
            f"Session: {env_dir}\n\n"
            f"Relaunch Nuke from the shot this script belongs to for a proper "
            f"check.\n\nProceed anyway?"
        )
        if not proceed:
            log.warning(
                f"Shot context check on '{node.name()}' aborted: script "
                f"saved outside session work area"
            )
        return bool(proceed)

    data = json.loads(
        node.knobs()[INSTANCE_DATA_KNOB].value().replace("JSON:::", "", 1)
    )
    family = data.get("productBaseType", "render")
    variant = data.get("variant", "_Main")
    is_ovs = data.get("is_ovs", False)
    expected = quick_node_data(family, variant, is_ovs)

    # these fields are the true context (env == this script's shot, checked
    # above, so comparing to the env is comparing to the script's shot)
    mismatched = []
    changes_details = []
    for key in ("folderPath", "hierarchy", "folder", "task"):
        if not _context_value_equal(key, data.get(key), expected.get(key)):
            mismatched.append(key)
            changes_details.append(
                f"  {key}: '{data.get(key)}' -> '{expected.get(key)}'"
            )

    if not mismatched:
        return True

    node_name = node.name()
    changes_str = "\n".join(changes_details)
    msg = (
        f"Node '{node_name}' has node data that doesn't match the shot context.\n\n"
        f"This can happen when a node is copied from another script.\n\n"
        f"The following changes will be made:\n"
        f"{changes_str}\n\n"
        f"Update instance data to match the current context?"
    )
    if nuke.ask(msg):
        for key in ("folderPath", "hierarchy", "folder", "task",
                     "subset", "productName"):
            data[key] = expected[key]
        node.knobs()[INSTANCE_DATA_KNOB].setValue(
            "JSON:::" + json.dumps(data)
        )
        log.info(f"Patched instance data on '{node_name}' to match current context")
        try:
            clear_foreign_shot_flag(node)
        except Exception as e:
            log.warning(f"Could not clear foreign-shot flag: {e}")
        nuke.message(f"Updated '{node_name}' to current shot context.")
        return True

    log.warning(f"Shot context mismatch on '{node_name}', user declined fix — blocking submission")
    return False


# ---------------------------------------------------------------------------
# Variant rename (ported from the nuke_hornet_write_dev rez package)
# ---------------------------------------------------------------------------


def _normalize_variant(raw):
    """Title-case, sanitize and underscore-prefix a variant string.

    Non-alphanumeric characters are dropped (node names can't contain spaces
    or punctuation, so letting them through would make the rename fail).
    Returns None if nothing usable remains.
    """
    v = (raw or "").strip()
    if not v:
        return None
    v = re.sub(r"[^A-Za-z0-9_]", "", v.title()).strip("_")
    if not v:
        return None
    return "_" + v


def find_duplicate_variants_in_script():
    """Scan all Hornet write nodes and return a dict mapping each duplicated
    variant to the list of node names that share it. Empty dict if no
    duplicates.

    Cheap -- just parses each node's publish_instance JSON, no I/O.
    """
    by_variant = {}
    for n in get_all_ayon_write_nodes():
        try:
            v = parse_publish_instance(n).get("variant")
        except Exception:
            continue
        if not v:
            continue
        by_variant.setdefault(v, []).append(n.name())
    return {v: names for v, names in by_variant.items() if len(names) > 1}


def _compute_subset(family, task, variant):
    """Mirror the subset construction used in quick_node_data()."""
    return family + task + variant


def _rewrite_path_with_subset(old_path, old_subset, new_subset):
    """Substitute the subset token in an existing file path.

    Used directly only as a fallback when we can't anchor the rewrite to the
    standard '/renders/nuke/' marker (e.g. OVS or a manually-edited path).
    Both directory and filename components contain the subset, so a simple
    string replace covers both occurrences. Returns None if old_subset is
    not found.
    """
    if not old_path or not old_subset:
        return None
    if old_subset not in old_path:
        return None
    return old_path.replace(old_subset, new_subset)


def _rewrite_path_for_context(old_path, old_subset, new_subset):
    """Rebuild a Hornet render path for a variant rename OR a cross-shot
    context update.

    Two-step rewrite anchored on the '/renders/nuke/' marker:
      1. Replace everything before the marker with the current AYON_WORKDIR.
         For same-shot variant renames this is a no-op; for cross-shot
         pastes it re-anchors the path to the new shot's workspace.
      2. Substitute old_subset -> new_subset in the remainder.

    Returns None if the marker isn't found in old_path (e.g. OVS path which
    targets the publish tree directly, or a path that's been manually
    edited away from the template shape). Caller should fall back to
    subset-only substitution and warn.
    """
    if not old_path:
        return None
    new_work = os.environ.get("AYON_WORKDIR", "").replace("\\", "/")
    if not new_work:
        return None

    marker = "/renders/nuke/"
    idx = old_path.replace("\\", "/").find(marker)
    if idx == -1:
        return None

    remainder = old_path.replace("\\", "/")[idx + len(marker):]
    if old_subset and old_subset in remainder:
        remainder = remainder.replace(old_subset, new_subset)
    return f"{new_work}{marker}{remainder}"


def _find_interior_write(group_node):
    """Find the Write node living inside a Hornet write group, regardless of
    its current name.

    Nuke's paste behaviour doesn't always preserve the `inside_<groupname>`
    naming convention, so name-based lookups (`nuke.toNode(f"inside_X")`) are
    unreliable after a paste. Traversing the group's children is robust.
    """
    try:
        for child in group_node.nodes():
            if child.Class() == "Write":
                return child
    except Exception as e:
        log.warning(f"Could not traverse group '{group_node.name()}': {e}")
    return None


def _rename_group_and_interior(node, old_node_name, new_node_name):
    """Rename the group node and its interior write. Returns (ok, error_msg).

    Critical ordering: we grab a *reference* to the interior write BEFORE
    renaming the group, so we don't depend on the interior following the
    `inside_<groupname>` naming convention. The reference stays valid across
    the group rename.
    """
    interior = _find_interior_write(node)
    try:
        node["name"].setValue(new_node_name)
    except Exception as e:
        return False, f"Could not rename group node: {e}"
    if interior is not None:
        try:
            interior["name"].setValue(f"inside_{new_node_name}")
        except Exception as e:
            log.warning(
                f"Renamed group but could not rename interior write: {e}"
            )
    else:
        log.warning(
            f"No interior Write node found inside group '{new_node_name}'. "
            f"Render/submit may fail until the interior is named "
            f"'inside_{new_node_name}'."
        )
    return True, None


def _update_path_knobs(node, new_node_name, old_subset, new_subset):
    """Rewrite both the interior write's `file` knob and the group's
    file-output display knob.

    Primary strategy: _rewrite_path_for_context, which re-anchors the path
    on '/renders/nuke/' to handle cross-shot pastes (where the work-dir
    prefix itself changes, not just the subset). Falls back to subset-only
    substitution if the marker isn't found (OVS or manually-edited paths).
    """

    def _rewrite(old_path):
        """Context-rewrite one path, falling back to subset substitution."""
        rewritten = _rewrite_path_for_context(old_path, old_subset, new_subset)
        if rewritten is not None:
            return rewritten
        # Fallback for OVS / non-standard paths
        return _rewrite_path_with_subset(old_path, old_subset, new_subset)

    interior = _find_interior_write(node)
    if interior is not None and "file" in interior.knobs():
        new_file = _rewrite(interior["file"].value())
        if new_file is None:
            log.warning(
                f"Could not auto-update interior file path on "
                f"'{new_node_name}'. Manual update may be needed."
            )
        else:
            interior["file"].setValue(new_file)

    out_knob = get_file_output_knob(node)
    if out_knob is not None:
        new_out = _rewrite(out_knob.value())
        if new_out is not None:
            out_knob.setValue(new_out)


def _apply_variant_change(node, new_variant_raw, interactive=True):
    """Apply a variant rename to a Hornet write group node.

    Updates publish_instance JSON, renames group + interior write, and
    rewrites file path knobs. Performs validation (empty, duplicate within
    script, optional server-side product collision warning).

    interactive=False skips the server-collision confirmation dialog (used
    by the paste auto-dedup, which must not pop modals mid-paste).

    Returns (True, None) on success, (False, message) on failure.
    """
    new_variant = _normalize_variant(new_variant_raw)
    if not new_variant:
        return False, "Variant cannot be empty."

    if INSTANCE_DATA_KNOB not in node.knobs():
        return False, "Node has no publish_instance data."

    data = json.loads(
        node.knobs()[INSTANCE_DATA_KNOB].value().replace("JSON:::", "", 1)
    )

    old_variant = data.get("variant", "")
    if old_variant == new_variant:
        return True, None  # no-op

    family = data.get("productBaseType", "render")
    task = data.get("task") or os.environ.get("AYON_TASK_NAME", "")

    old_subset = _compute_subset(family, task, old_variant)
    new_subset = _compute_subset(family, task, new_variant)
    old_node_name = node.name()
    new_node_name = new_subset

    # Within-script collision check
    for other in get_all_ayon_write_nodes():
        if other.fullName() == node.fullName():
            continue
        try:
            other_variant = parse_publish_instance(other).get("variant")
        except Exception:
            continue
        if other_variant == new_variant:
            return False, (
                f"Variant '{new_variant.lstrip('_')}' is already used by node "
                f"'{other.name()}'."
            )

    # Server-side existence check: an interactive rename to a product that
    # already has published versions is refused outright (publishing to it
    # would version-up the existing product). Non-interactive (paste dedup)
    # proceeds with a log -- in-script uniqueness is its job, and the
    # publish-time version pre-check still guards the collision.
    try:
        import ayon_api
        project_name = os.environ.get("AYON_PROJECT_NAME")
        folder_path = data.get("folderPath")
        if project_name and folder_path:
            folder = ayon_api.get_folder_by_path(project_name, folder_path)
            if folder:
                existing = ayon_api.get_product_by_name(
                    project_name, new_subset, folder["id"]
                )
                if existing:
                    if not interactive:
                        log.info(
                            f"Product '{new_subset}' already exists on the "
                            f"server; proceeding (non-interactive rename)."
                        )
                    else:
                        return False, (
                            f"Product '{new_subset}' already exists on the "
                            f"server with published versions.\n\n"
                            f"Choose a different variant name."
                        )
    except Exception as e:
        log.warning(f"Server-side product existence check skipped: {e}")

    # Update JSON in-memory first
    data["variant"] = new_variant
    data["subset"] = new_subset
    data["productName"] = new_subset

    # Rename nodes
    ok, err = _rename_group_and_interior(node, old_node_name, new_node_name)
    if not ok:
        return False, err

    # Update file path knobs via subset substitution
    _update_path_knobs(node, new_node_name, old_subset, new_subset)

    # Persist updated JSON last (stale JSON > inconsistent JSON if anything
    # above failed partially)
    node.knobs()[INSTANCE_DATA_KNOB].setValue("JSON:::" + json.dumps(data))

    # Sync the visible variant_field knob (if present). Skip if we're already
    # inside its knobChanged callback to avoid re-entry -- that path sets the
    # knob itself after we return.
    vf = node.knob("variant_field")
    if vf is not None:
        try:
            current_thiskob = nuke.thisKnob()
        except Exception:
            current_thiskob = None
        if current_thiskob is None or current_thiskob.name() != "variant_field":
            try:
                vf.setValue(new_variant.lstrip("_"))
            except Exception:
                pass

    # The product changed, so re-query the latest-publish readout (Info tab
    # int + Publish header). Best effort.
    try:
        refresh_latest_publish_display(node)
    except Exception as e:
        log.warning(f"Could not refresh publish version after rename: {e}")

    log.info(
        f"Variant change: '{old_variant}' -> '{new_variant}' "
        f"(node '{old_node_name}' -> '{new_node_name}')"
    )
    return True, None


def on_variant_field_changed():
    """knobChanged handler for the variant_field String_Knob on the panel.

    Registered globally on Group nodes; filters to Hornet write nodes and to
    the variant_field knob specifically.
    """
    node = nuke.thisNode()
    knob = nuke.thisKnob()
    if knob is None or knob.name() != "variant_field":
        return
    if INSTANCE_DATA_KNOB not in node.knobs():
        return

    new_raw = knob.value()
    try:
        current = parse_publish_instance(node).get("variant", "")
    except Exception:
        current = ""

    normalized = _normalize_variant(new_raw)
    if normalized is None or normalized == current:
        return

    ok, err = _apply_variant_change(node, new_raw)
    if not ok:
        # Restore the visible field to the unchanged variant
        try:
            knob.setValue(current.lstrip("_"))
        except Exception:
            pass
        nuke.message(f"Variant change rejected:\n\n{err}")
        return

    # Normalize what the user sees (e.g. "main " -> "Main")
    try:
        knob.setValue(normalized.lstrip("_"))
    except Exception:
        pass


# --- Paste dedup -----------------------------------------------------------
# A copy/pasted Hornet write node arrives with the same variant as its
# source, silently duplicating a product. dedup_variant_on_create below
# auto-increments the pasted node's variant to keep variants unique.
#
# Script load must NOT trigger it (opening a saved script must never mutate
# it), but onCreate fires for every node during load too. Loading is
# detected with the Root-onCreate + deferred-clear pair: every load (startup,
# File > New, File > Open) creates a Root first, while a paste never does.
# The deferred clear runs only after the synchronous load finishes.

_SCRIPT_LOADING = {"active": False}


def _defer(func):
    """Run `func` after the current synchronous operation (script load,
    paste) finishes, via a 0-ms Qt timer -- nuke has no executeDeferred
    (that's a Maya API). Falls back to calling immediately when no Qt app
    exists (terminal/farm sessions, where these callbacks aren't registered
    anyway -- menu.py is GUI-only)."""
    QtCore = None
    try:
        from PySide2 import QtCore
    except ImportError:
        try:
            from PySide6 import QtCore
        except ImportError:
            pass
    if QtCore is not None and QtCore.QCoreApplication.instance() is not None:
        QtCore.QTimer.singleShot(0, func)
    else:
        func()


def flag_script_loading():
    """onCreate(Root) handler: marks the start of a script load."""
    _SCRIPT_LOADING["active"] = True
    _defer(_clear_script_loading_flag)


def _clear_script_loading_flag():
    """Deferred companion to flag_script_loading: clears the flag once the
    synchronous script load has finished, re-enabling paste dedup."""
    _SCRIPT_LOADING["active"] = False


def increment_name(name):
    """General-purpose: increment a trailing numeric counter on a string.

    Behaviour:
      - If the string ends in digits, increment them while preserving padding
        ("Main_01" -> "Main_02", "Hero_009" -> "Hero_010"). Overflow naturally
        extends the width ("999" -> "1000").
      - If the string ends in non-digit characters, append "_1".
      - Empty input returns "_1".

    The match is purely on trailing digits, so internal numerics are left
    alone ("Layer3_Main" -> "Layer3_Main_1").
    """
    if not name:
        return "_1"
    m = re.search(r"(\d+)$", name)
    if m:
        num_str = m.group(1)
        padding = len(num_str)
        new_num_str = str(int(num_str) + 1).zfill(padding)
        return name[: m.start()] + new_num_str
    return name + "_1"


def _node_matches_context(node):
    """True when the node's stored folderPath/task belong to the shot the
    saved script lives in.

    Every component of the stored folderPath (hierarchy + folder) must appear,
    consecutively, as directory components of the script path, and the task
    name must appear as a component. Falls back to comparing against the AYON
    env for unsaved scripts.
    """
    try:
        data = parse_publish_instance(node)
    except Exception:
        return True
    env_folder = os.environ.get("AYON_FOLDER_PATH", "")
    env_task = os.environ.get("AYON_TASK_NAME", "")
    stored_folder = data.get("folderPath") or env_folder
    stored_task = data.get("task") or env_task

    script = nuke.root().name()
    if not script or script == "Root":
        return stored_folder == env_folder and stored_task == env_task

    parts = [p for p in script.replace("\\", "/").split("/") if p]
    lowered = [os.path.normcase(p) for p in parts]
    comps = [
        os.path.normcase(c)
        for c in stored_folder.replace("\\", "/").split("/") if c
    ]
    if comps:
        n = len(comps)
        folder_ok = any(
            lowered[i:i + n] == comps for i in range(len(lowered) - n + 1)
        )
        if not folder_ok:
            return False
    if stored_task and os.path.normcase(stored_task) not in lowered:
        return False
    return True


def flag_foreign_shot(node):
    """Mark a node pasted from another shot: orange tile + DAG label prefix.

    Passive warning only -- check_shot_context still gates submit/publish,
    and accepting its fix clears the flag via clear_foreign_shot_flag.
    """
    try:
        stored_folder = parse_publish_instance(node).get("folderPath", "?")
    except Exception:
        stored_folder = "?"
    label = node.knob("label")
    if label is not None and not label.value().startswith(
        FOREIGN_SHOT_LABEL_PREFIX
    ):
        label.setValue(
            f"{FOREIGN_SHOT_LABEL_PREFIX}{stored_folder}\n{label.value()}"
        )
    if node.knob("tile_color") is not None:
        node["tile_color"].setValue(FOREIGN_SHOT_TILE_COLOR)
    nuke.tprint(
        f"'{node.name()}' was pasted from another shot ({stored_folder}) -- "
        f"flagged orange in the DAG. Submitting will offer to adopt it."
    )


def _context_value_equal(key, a, b):
    """Shot-context field comparison that ignores leading/trailing slashes on
    path-like fields (hierarchy, folderPath) -- older nodes store them
    without the leading slash, newer ones with it."""
    if key in ("folderPath", "hierarchy") and isinstance(a, str) and isinstance(b, str):
        return a.strip("/") == b.strip("/")
    return a == b


def _creation_tile_color(node):
    """The tile colour create_write_node gives this kind of Hornet write:
    prerender colour, OVS pink, else the imageio Write tile_color setting
    for its creator/product (red if none is set)."""
    try:
        data = parse_publish_instance(node)
    except Exception:
        data = {}
    if data.get("productBaseType") == "prerender":
        return PRERENDER_TILE_COLOR
    if data.get("is_ovs"):
        return lib.color_gui_to_int([255, 102, 204, 255])
    rgba = [255, 0, 0, 255]
    try:
        imageio = lib.get_imageio_node_setting(
            node_class="Write",
            plugin_name=data.get("creator"),
            product_name=data.get("productName"),
        ) or {}
        rgba = next(
            (k[k["type"]] for k in imageio.get("knobs") or []
             if "tile_color" in k["name"]),
            rgba,
        )
    except Exception:
        pass
    rgba = [int(c * 255) if isinstance(c, float) else c for c in rgba]
    return lib.color_gui_to_int(rgba)


def clear_foreign_shot_flag(node):
    """Remove the foreign-shot label prefix and restore the tile colour --
    but only if the tile is still the foreign-shot orange we set. Accepting
    the context fix on a node that was never flagged used to reset it to 0
    (Nuke's default grey)."""
    label = node.knob("label")
    if label is not None and label.value().startswith(
        FOREIGN_SHOT_LABEL_PREFIX
    ):
        lines = label.value().split("\n")
        label.setValue("\n".join(lines[1:]))
    tile = node.knob("tile_color")
    if tile is not None and int(tile.value()) == FOREIGN_SHOT_TILE_COLOR:
        tile.setValue(_creation_tile_color(node))


def restore_grey_tiles():
    """Give Hornet writes left grey (tile_color 0) by the old
    clear_foreign_shot_flag their creation colour back. Returns the count."""
    fixed = 0
    for node in get_all_ayon_write_nodes():
        tile = node.knob("tile_color")
        if tile is None:
            continue
        try:
            if int(tile.value()) != 0:
                continue
            tile.setValue(_creation_tile_color(node))
            fixed += 1
        except Exception:
            continue
    return fixed


_WORK_RENDERS_MARKER = "/renders/nuke/"


def _script_work_dir():
    """Directory of the saved script (posix, no trailing slash), or "" when
    the script is unsaved.

    This -- not AYON_WORKDIR -- is what the cross-shot checks anchor on. The
    env describes the shot Nuke was *launched* for, and goes stale the moment
    a script from another shot is opened in that session; the script's own
    location is always the truth about which shot we are in.
    """
    name = nuke.root().name()
    if not name or name == "Root":
        return ""
    return os.path.dirname(name).replace("\\", "/").rstrip("/")


def _current_work_dir():
    """Saved script's directory, falling back to AYON_WORKDIR when unsaved."""
    return _script_work_dir() or os.environ.get(
        "AYON_WORKDIR", ""
    ).replace("\\", "/").rstrip("/")


def _env_matches_script():
    """True when AYON_WORKDIR agrees with where the script is saved (or the
    script is unsaved / env unset). False means the session context is stale
    for this script, so adopting a node to the env would move it to the wrong
    shot."""
    script_dir = _script_work_dir()
    env = os.environ.get("AYON_WORKDIR", "").replace("\\", "/").rstrip("/")
    if not script_dir or not env:
        return True
    s, e = os.path.normcase(script_dir), os.path.normcase(env)
    return s == e or s.startswith(e + "/")


def _dir_matches_work(prefix, work):
    """True when a render-path work prefix is the work dir itself or an
    ancestor of it (scripts are sometimes saved in a subfolder of the work
    area)."""
    if not prefix or not work:
        return False
    p, w = os.path.normcase(prefix.rstrip("/")), os.path.normcase(work)
    return p == w or w.startswith(p + "/")


def _render_path_shot_mismatch(node):
    """Return the foreign work-dir prefix when the node's render path points
    outside the current shot's work directory, else None.

    Only meaningful for standard quick-write paths
    ('{work}/renders/nuke/...'); OVS or manually-edited paths without the
    marker are skipped.
    """
    out_knob = get_file_output_knob(node)
    if out_knob is None:
        return None
    path = (out_knob.value() or "").replace("\\", "/")
    idx = path.find(_WORK_RENDERS_MARKER)
    if idx == -1:
        return None
    work = _current_work_dir()
    if not work:
        return None
    prefix = path[:idx]
    if _dir_matches_work(prefix, work):
        return None
    return prefix


def update_output_header_warning(node):
    """Show/clear a bold orange warning after the Output header when the
    node's render path targets another shot's work area."""
    header = node.knob("output_header")
    if header is None:
        return
    if _render_path_shot_mismatch(node) is not None:
        header.setValue(
            "<b>Output</b>&nbsp;&nbsp;&nbsp;<b><font color='orange'>"
            "RENDERS INTO ANOTHER SHOT</font></b>"
        )
    else:
        header.setValue("<b>Output</b>")


def _prompt_foreign_render_path(node, foreign_prefix):
    """Three-button warning when the render path targets another shot's work
    area. Returns 'proceed', 'adopt' or 'cancel'."""
    QtWidgets = None
    try:
        from PySide2 import QtWidgets
    except ImportError:
        try:
            from PySide6 import QtWidgets
        except ImportError:
            pass
    if QtWidgets is None or QtWidgets.QApplication.instance() is None:
        return "proceed"

    current = _current_work_dir() or "?"
    box = QtWidgets.QMessageBox()
    box.setWindowTitle("Render Path Warning")
    box.setIcon(QtWidgets.QMessageBox.Warning)
    box.setText(
        f"'{node.name()}' will render into another shot's work area."
    )
    box.setInformativeText(
        f"Render path work area:\n    {foreign_prefix}\n\n"
        f"This script's work area:\n    {current}"
    )
    render_btn = box.addButton(
        "Render Anyway", QtWidgets.QMessageBox.AcceptRole
    )
    adopt_btn = box.addButton(
        "Adopt Current Shot", QtWidgets.QMessageBox.ActionRole
    )
    cancel_btn = box.addButton("Cancel", QtWidgets.QMessageBox.RejectRole)
    box.setDefaultButton(cancel_btn)
    # PySide2 uses exec_(), PySide6 uses exec()
    getattr(box, "exec_", box.exec)()
    clicked = box.clickedButton()
    if clicked is render_btn:
        return "proceed"
    if clicked is adopt_btn:
        return "adopt"
    return "cancel"


def _repath_to_current_work(node, new_subset):
    """Re-anchor the node's render paths to the current AYON_WORKDIR,
    substituting the subset found in the path itself (robust regardless of
    whether the instance JSON was already patched). Anchors on the saved
    script's directory (AYON_WORKDIR only when unsaved)."""
    work = _current_work_dir()

    def _rewrite(old_path):
        """Re-anchor one path onto the current work dir, swapping the subset
        that follows the /renders/nuke/ marker for new_subset."""
        if not old_path or not work:
            return None
        p = old_path.replace("\\", "/")
        idx = p.find(_WORK_RENDERS_MARKER)
        if idx == -1:
            return None
        remainder = p[idx + len(_WORK_RENDERS_MARKER):]
        old_subset = remainder.split("/")[0]
        if old_subset:
            remainder = remainder.replace(old_subset, new_subset)
        return f"{work}{_WORK_RENDERS_MARKER}{remainder}"

    interior = _find_interior_write(node)
    if interior is not None and "file" in interior.knobs():
        new_file = _rewrite(interior["file"].value())
        if new_file is None:
            log.warning(f"Could not repath interior write on '{node.name()}'")
        else:
            interior["file"].setValue(new_file)
    out_knob = get_file_output_knob(node)
    if out_knob is not None:
        new_out = _rewrite(out_knob.value())
        if new_out is not None:
            out_knob.setValue(new_out)


def adopt_node_to_current_shot(node):
    """Fully adopt a foreign node to the current shot/task: patch instance
    JSON, rename group + interior to the new subset, and repath outputs.

    (check_shot_context's fix only patches the JSON -- this also moves the
    render path, which is what actually decides where frames land.)

    Returns (True, None) on success, (False, message) on failure.
    """
    if INSTANCE_DATA_KNOB not in node.knobs():
        return False, "Node has no publish_instance data."
    # Adopting rebuilds the context from the AYON env. If the script is saved
    # outside the env's work area the session context is stale for it, and
    # adopting would move the node to the wrong shot -- refuse instead.
    if not _env_matches_script():
        return False, (
            "This script is saved outside the session's shot work area "
            "(AYON_WORKDIR), so adopting would repoint the node at the wrong "
            "shot. Relaunch Nuke from the shot this script belongs to, then "
            "adopt."
        )
    data = json.loads(
        node.knobs()[INSTANCE_DATA_KNOB].value().replace("JSON:::", "", 1)
    )
    family = data.get("productBaseType", "render")
    variant = data.get("variant", "_Main")
    is_ovs = data.get("is_ovs", False)
    expected = quick_node_data(family, variant, is_ovs)
    new_subset = expected["subset"]

    for key in ("folderPath", "hierarchy", "folder", "task",
                "subset", "productName"):
        data[key] = expected[key]

    ok, err = _rename_group_and_interior(node, node.name(), new_subset)
    if not ok:
        return False, err

    _repath_to_current_work(node, new_subset)

    node.knobs()[INSTANCE_DATA_KNOB].setValue("JSON:::" + json.dumps(data))

    try:
        clear_foreign_shot_flag(node)
    except Exception as e:
        log.warning(f"Could not clear foreign-shot flag: {e}")

    # Red tile: makes it obvious the node was just adopted and its old
    # renders no longer match -- it needs a fresh render.
    if node.knob("tile_color") is not None:
        node["tile_color"].setValue(ADOPTED_TILE_COLOR)

    # Path now targets the current shot -- clears the orange Output warning.
    try:
        update_output_header_warning(node)
    except Exception as e:
        log.warning(f"Could not update Output header warning: {e}")

    try:
        refresh_latest_publish_display(node)
    except Exception as e:
        log.warning(f"Could not refresh publish version after adopt: {e}")

    log.info(f"Adopted '{node.name()}' to current shot (subset {new_subset})")
    return True, None


def _needs_adoption(node):
    """True when the node's stored context or render path differs from the
    current shot."""
    try:
        return (
            not _node_matches_context(node)
            or _render_path_shot_mismatch(node) is not None
        )
    except Exception:
        return False


def adopt_current_shot_selected():
    """Menu entry point: adopt Hornet write nodes to the current shot/task.

    Works on the selection; with nothing selected, offers to adopt every
    foreign node in the script. One consolidated confirm, then adopts
    without per-node dialogs.
    """
    selected = [
        n for n in nuke.selectedNodes()
        if n.Class() == "Group" and INSTANCE_DATA_KNOB in n.knobs()
    ]
    if selected:
        pool = selected
        scope = "selected"
    else:
        pool = get_all_ayon_write_nodes()
        scope = "in this script"

    needs = [n for n in pool if _needs_adoption(n)]
    if not needs:
        nuke.message(
            f"No Hornet write nodes {scope} need adopting -- all match "
            f"the current shot."
        )
        return

    target = (
        f"{os.environ.get('AYON_FOLDER_PATH', '?')} / "
        f"{os.environ.get('AYON_TASK_NAME', '?')}"
    )
    names = "\n".join(f"  - {n.name()}" for n in needs)
    if not nuke.ask(
        f"Adopt {len(needs)} node(s) to the current shot/task "
        f"({target})?\n\n{names}\n\n"
        f"Each node's metadata, name and render output path will be "
        f"updated. Frames already rendered to the previous location are "
        f"left in place, and the nodes will need a fresh render."
    ):
        return

    ok_names, fail_names = [], []
    for node in needs:
        try:
            ok, err = adopt_node_to_current_shot(node)
        except Exception as e:
            ok, err = False, str(e)
        if ok:
            ok_names.append(node.name())
        else:
            log.error(f"Failed to adopt '{node.name()}': {err}")
            fail_names.append(node.name())

    summary = f"Adopted {len(ok_names)} node(s) to the current shot."
    if fail_names:
        summary += f"\n\nFailed: {', '.join(fail_names)}"
    nuke.message(summary)


def dedup_variant_on_create():
    """onCreate(Group) handler: schedule a variant dedup for pasted nodes.

    The actual work is deferred because at onCreate time a pasted group may
    not be fully deserialized yet (interior nodes still loading), and the
    rename touches the interior write and path knobs.
    """
    if _SCRIPT_LOADING["active"]:
        return
    node = nuke.thisNode()
    if node is None:
        return
    try:
        if INSTANCE_DATA_KNOB not in node.knobs():
            return
    except Exception:
        return
    _defer(lambda n=node: _dedup_variant_now(n))


def _dedup_variant_now(node):
    """Rename `node`'s variant with an incrementing suffix if it collides
    with another Hornet write node's variant. No-op when already unique."""
    try:
        node_full = node.fullName()
        variant = parse_publish_instance(node).get("variant")
    except Exception:
        # Node deleted before the deferred ran (e.g. immediate undo), or
        # unparseable instance data -- nothing to do.
        return

    # Passive cross-shot warning, independent of the variant dedup below.
    try:
        if not _node_matches_context(node):
            flag_foreign_shot(node)
        update_output_header_warning(node)
    except Exception as e:
        log.warning(f"Foreign-shot check failed on paste: {e}")

    if not variant:
        return

    taken = set()
    for other in get_all_ayon_write_nodes():
        if other.fullName() == node_full:
            continue
        try:
            v = parse_publish_instance(other).get("variant")
        except Exception:
            continue
        if v:
            taken.add(v)
    if variant not in taken:
        return

    candidate = variant.lstrip("_")
    for _ in range(999):
        candidate = increment_name(candidate)
        normalized = _normalize_variant(candidate)
        if normalized and normalized not in taken:
            break
    else:
        log.warning(
            f"Could not find a free variant name for pasted node "
            f"'{node.name()}' -- submit will stay blocked until it is "
            f"renamed manually."
        )
        return

    ok, err = _apply_variant_change(node, candidate, interactive=False)
    if ok:
        nuke.tprint(
            f"Pasted node: variant '{variant.lstrip('_')}' was already in "
            f"use -- renamed to '{candidate}' ('{node.name()}')."
        )
    else:
        log.warning(
            f"Auto-dedup failed on pasted node '{node.name()}': {err} -- "
            f"submit will stay blocked until the variant is renamed manually."
        )
