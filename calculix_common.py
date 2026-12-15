#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""The pipeline both CalculiX analyses share: mesh, deck, solve, read, draw.

`fea_calculix.py` and `cfd_calculix.py` differ in the deck they write and the
field they read back out of the results. Everything around that is the same and
lives here:

    the shape  -->  gmsh  -->  nodes and elements
    a port     -->  the nodes within a radius of it  -->  a CalculiX node set
    a deck     -->  ccx   -->  a .frd file
    a field    -->  a colour per node  -->  a binary glTF

Runs inside a PartCAD sandbox, so it may import gmsh, numpy and trimesh, and it
is handed the shape as a live OCCT object (PartCAD decodes the envelope before
the implementation sees it). It may **not** import `partcad`: a sandbox has none.

`ccx` is not a Python package and pip cannot install it. It is looked up on the
PATH, then in the places the common distributions put it; a machine without one
is told so as a sentence naming what to install, because that is a finding about
the machine rather than about the part.
"""

import json
import math
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile

# Where to look for the solver, after PATH. The names the distributions use:
# Ubuntu ships `ccx` in `calculix-ccx` and Debian did until 13 dropped the
# package, Homebrew and the CalculiX binaries from calculix.de use
# `ccx_<version>`, and conda-forge -- which is where this package's image gets
# its solver -- uses `ccx`.
CCX_NAMES = ("ccx", "ccx_2.23", "ccx_2.22", "ccx_2.21", "ccx_2.20", "ccx_static")
CCX_DIRECTORIES = ("/usr/bin", "/usr/local/bin", "/opt/homebrew/bin", "/opt/CalculiX/bin")

# The environment variable that overrides all of that, for a machine where the
# solver lives somewhere nobody would guess.
CCX_ENV = "PARTCAD_CCX"

# Where PartCAD looks, under the `extras` of a result's first primitive, for
# what it needs to cut a section of the result (`cae_support` in PartCAD): the
# scale the colours are drawn on, and the volume the surface is the outside of.
EXTRAS_KEY = "partcad"

# Millimetres per metre. PartCAD carries geometry in millimetres; CalculiX has no
# units of its own, so a deck is only consistent if everything in it agrees, and
# SI is what the material constants are written in.
MM_PER_M = 1000.0


class SolverMissing(Exception):
    """Something this analysis needs is not where it is running.

    There are two ways to have it, so the sentence names both. `partcad.yaml`
    declares an image carrying the solver and the mesher, which is what a
    machine with a container runtime gets; a machine without one runs these
    scripts in a conda or venv sandbox, where the Python half is installed from
    `pythonRequirements` and the native half has to be on the host already.

    PartCAD reports whatever this says verbatim as the reason the analysis
    failed, so it is the whole of what a user gets. "Not installed" without a
    remedy sends them to a search engine; a remedy that names only one of the
    two sends half of them to the wrong one.

    It is a failure. Not running is not excused any more -- a part that declares
    `fea:` has asked a question, and this package answering nothing has failed
    whatever the reason.
    """


class SolverFailed(Exception):
    """CalculiX ran and did not produce a result, with what it said."""


class Misconfigured(Exception):
    """A parameter of this analysis is not what it has to be, said before anything is meshed or solved."""


def numbers(request, required=(), optional=(), positive=()):
    """``request`` with the limits it names as numbers: converted once, up front, or refused naming the one that is not.

    ``required`` are ``(key, default)`` pairs: a number, or the default where the
    key is absent -- not null, which used to judge nothing silently once
    PartCAD's verdicts were handed it. ``optional`` are keys whose null means no
    such limit. Anything else that is not a number is refused here, rather than
    after minutes of meshing and solving, as a traceback from the comparison --
    NaN among them ('.nan', "nan"), which every comparison answers no to and
    so judges nothing, and an infinity, which is no limit either. ``positive``
    are keys whose number has to be above nought: a safety factor of 0 or less
    is no factor a stress can be held to.
    """
    converted = dict(request)
    for key, default in required:
        value = request.get(key, default)
        converted[key] = _number(
            key, value, "give a number, or leave '%s' out for %s" % (key, default), key in positive
        )
    for key in optional:
        value = request.get(key)
        if value is not None:
            converted[key] = _number(
                key, value, "give a number, or leave '%s' out for no such limit" % key, key in positive
            )
    return converted


def _number(key, value, remedy, positive=False):
    if isinstance(value, bool):
        raise Misconfigured("'%s' is %r, which is not a number: %s" % (key, value, remedy))
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise Misconfigured("'%s' is %r, which is not a number: %s" % (key, value, remedy)) from None
    if math.isnan(number):
        raise Misconfigured("'%s' is %r, which is not a number: %s" % (key, value, remedy))
    if math.isinf(number):
        raise Misconfigured("'%s' is %r, which is not a finite number: %s" % (key, value, remedy))
    if positive and number <= 0:
        raise Misconfigured("'%s' is %r, which is not a number above 0: %s" % (key, value, remedy))
    return number


def _gmsh():
    """The gmsh module, or raise saying both ways to get one.

    There is a platform gap underneath this. gmsh publishes four wheels per
    release -- macOS x86_64, macOS arm64, manylinux x86_64 and win_amd64 -- and
    no linux aarch64 wheel and no source distribution, in every release from
    4.12 to 4.15, so pip cannot supply it on 64-bit ARM Linux however carefully
    the requirements are written. That is what `dockerImage:` closes: Debian
    builds gmsh for arm64, and the image takes it from there.

    It closes it only for a machine that can run a container, though, which is
    why the marker on `gmsh` in `pythonRequirements` is not a contradiction:
    everywhere pip *can* supply it, it does, and on the one platform where it
    cannot the image or a distribution package is the answer.
    """
    try:
        import gmsh
    except ImportError as e:
        raise SolverMissing(
            "gmsh is not importable on this %s-%s machine. Two ways to have it: run with a "
            "container runtime available, which gets the image named by `dockerImage:` in "
            "partcad.yaml and carries gmsh for every architecture -- or install it here, which pip "
            "can do everywhere except 64-bit ARM Linux, where gmsh publishes no wheel and no source "
            "distribution, so it has to come from somewhere that is not pip -- `python3-gmsh` or "
            "conda-forge, both of which build it for arm64. A distribution package installs into the "
            "system interpreter rather than into the sandbox this is running in, so it also has to be "
            "reachable from here: point PYTHONPATH at the directory holding the `gmsh.py` it installs, "
            "or build the sandbox with the system site-packages visible. "
            "Underlying error: %s" % (platform.system(), platform.machine(), e)
        ) from e
    return gmsh


def find_ccx():
    """The CalculiX executable, or raise saying how to get one."""
    named = os.environ.get(CCX_ENV)
    if named:
        if os.path.isfile(named) and os.access(named, os.X_OK):
            return named
        raise SolverMissing("%s points at something that is not an executable: %s" % (CCX_ENV, named))

    for name in CCX_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for directory in CCX_DIRECTORIES:
        for name in CCX_NAMES:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate

    raise SolverMissing(
        "the CalculiX solver (ccx) is not available on this %s machine. Two ways to have it: run "
        "with a container runtime available, which gets the image named by `dockerImage:` in "
        "partcad.yaml and carries the solver -- or install it here, which pip cannot do because it "
        "is a native executable: 'conda install -c conda-forge calculix' anywhere conda is, "
        "'apt install calculix-ccx' on Ubuntu -- Debian 13 has no such package -- "
        "'brew install brewsci/science/calculix-ccx' on macOS, or point %s at the executable. "
        "Searched: %s on PATH, then %s"
        % (
            platform.system(),
            CCX_ENV,
            ", ".join(CCX_NAMES),
            ", ".join(CCX_DIRECTORIES) if CCX_DIRECTORIES else "nowhere else",
        )
    )


# --------------------------------------------------------------------------- #
# The mesh                                                                    #
# --------------------------------------------------------------------------- #


class Mesh:
    """A volume mesh of one shape, in millimetres.

    Attributes:
        node_ids: the CalculiX node numbers, in the order `coordinates` holds.
        coordinates: an (n, 3) array of node positions, in millimetres.
        elements: a list of (element id, [node ids]).
        element_type: the CalculiX element keyword the elements are written as.
        extent: the largest dimension of the shape, in millimetres.
    """

    def __init__(self, node_ids, coordinates, elements, element_type, extent):
        self.node_ids = node_ids
        self.coordinates = coordinates
        self.elements = elements
        self.element_type = element_type
        self.extent = extent

    def nodes_near(self, point, radius):
        """The node ids within `radius` millimetres of a point.

        This is how a port becomes a boundary condition. A PartCAD port is a
        coordinate frame rather than a face -- it says where a bolt goes, not
        which surface it clamps -- so what a solver can be told about it is "the
        material around here", and the radius is what "around here" means. It is
        a parameter of the file type (`port_radius`) precisely because the right
        answer depends on the part: a hole pattern in a 200 mm plate and one in a
        10 mm bracket are not the same neighbourhood.
        """
        import numpy as np

        offsets = self.coordinates - np.asarray(point, dtype=float)
        within = np.einsum("ij,ij->i", offsets, offsets) <= float(radius) ** 2
        return [int(self.node_ids[index]) for index in np.flatnonzero(within)]

    def surface_shares(self, point, radius):
        """How a force on the surface within `radius` of `point` divides between the nodes: `{node id: fraction}`.

        Each outward triangle whose centroid is that near stands for its area,
        and the area goes where a uniform traction over the triangle puts it:
        on a first-order mesh a third to each corner; on a second-order one a
        third to each mid-side node and nothing to the corners, which is what a
        six-node triangle's consistent load is. So the load is where the surface
        is and as dense as it is -- not a share per node, which loads a node
        inside the material like one on the surface, and a row of nodes the
        mesher packed along a curve as hard as a whole patch; and not on a
        quadratic element's corners, where it stands on a few nodes as a point
        load would. Empty when no such triangle exists: a neighbourhood with no
        surface in it.
        """
        import numpy as np

        middles = {}
        for _element_id, nodes in self.elements:
            # CalculiX's C3D10: the corners, then the middles of 1-2, 2-3, 3-1,
            # 1-4, 2-4 and 3-4.
            if len(nodes) == 10:
                for (a, b), middle in zip(((0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3)), nodes[4:]):
                    middles[frozenset((int(nodes[a]), int(nodes[b])))] = int(middle)
        centre = np.asarray(point, dtype=float)
        areas = {}
        for corners in self.surface_triangles():
            a, b, c = self.coordinates[corners]
            if np.linalg.norm((a + b + c) / 3.0 - centre) > float(radius):
                continue
            area = 0.5 * float(np.linalg.norm(np.cross(b - a, c - a)))
            ids = [int(self.node_ids[index]) for index in corners]
            if middles:
                ids = [middles[frozenset((ids[k], ids[(k + 1) % 3]))] for k in range(3)]
            for node in ids:
                areas[node] = areas.get(node, 0.0) + area / 3.0
        total = sum(areas.values())
        return {node: area / total for node, area in areas.items()} if total > 0 else {}

    def surface_triangles(self):
        """The outward faces of the mesh, as triangles of node indices.

        A tetrahedral volume mesh has no surface of its own: what is drawn is the
        set of faces that exactly one element owns. Built here rather than asked
        of gmsh a second time so that the triangles index the same node array the
        result field does -- a surface meshed separately would have nodes the
        field says nothing about.
        """
        import numpy as np

        index_of = {node: index for index, node in enumerate(self.node_ids)}
        counts = {}
        for _element_id, nodes in self.elements:
            # The four corner nodes of a tetrahedron, whichever order it is
            # written in: a second-order element carries its mid-side nodes after
            # them, and a mid-side node is not a corner of any face.
            corners = nodes[:4]
            for face in (
                (corners[0], corners[2], corners[1]),
                (corners[0], corners[1], corners[3]),
                (corners[1], corners[2], corners[3]),
                (corners[0], corners[3], corners[2]),
            ):
                key = tuple(sorted(face))
                if key in counts:
                    counts[key] = None  # shared, so interior
                else:
                    counts[key] = face

        triangles = [face for face in counts.values() if face is not None]
        return np.array([[index_of[node] for node in face] for face in triangles], dtype=np.int64)

    def corner_cells(self):
        """Every element as the indices of its four corners in `coordinates`: the volume a result keeps.

        What PartCAD cuts a section of the result from, so that a cut shows the
        field inside the part rather than a hollow shell. A second-order
        element's mid-side nodes are left out, as `surface_triangles` leaves
        them out: the field is cut along the edges between the corners.
        """
        import numpy as np

        index_of = {node: index for index, node in enumerate(self.node_ids)}
        return np.array(
            [[index_of[node] for node in nodes[:4]] for _element_id, nodes in self.elements], dtype=np.int64
        )


def mesh_shape(shape, size_fraction, order):
    """Mesh a live OCCT shape with gmsh, in millimetres.

    The shape is written to a STEP file and read back rather than handed to gmsh
    in memory: gmsh's OCC kernel is its own build of OpenCASCADE, and two
    OpenCASCADE libraries in one process is how a segfault happens.
    """
    import numpy as np

    gmsh = _gmsh()

    with tempfile.TemporaryDirectory() as work:
        step = os.path.join(work, "shape.step")
        _write_step(shape, step)

        gmsh.initialize()
        try:
            # gmsh prints a great deal, and a sandbox's stdout is the wrapper's
            # channel back to PartCAD: anything written to it is noise in the
            # middle of a serialized response.
            gmsh.option.setNumber("General.Terminal", 0)
            gmsh.option.setNumber("General.Verbosity", 1)
            gmsh.model.add("partcad")
            gmsh.model.occ.importShapes(step)
            gmsh.model.occ.synchronize()

            extent = _extent(gmsh)
            target = max(extent * float(size_fraction), extent / 500.0)
            gmsh.option.setNumber("Mesh.MeshSizeMin", target / 3.0)
            gmsh.option.setNumber("Mesh.MeshSizeMax", target)
            gmsh.option.setNumber("Mesh.ElementOrder", int(order))
            # Second-order tetrahedra with straight edges: each mid-side node at
            # the middle of its edge rather than moved out onto the curved
            # surface the edge spans. Moved out, the mid-side nodes of the small
            # elements on a tight curve -- the flank of a gear's tooth, a fillet
            # -- fold an element inside out, and CalculiX refuses the whole mesh
            # with "nonpositive jacobian" and writes no stresses at all. A
            # straight-sided quadratic element is still quadratic in what it
            # interpolates, which is what makes it bend as it should; what it
            # gives up is following a curve between two nodes, which a mesh fine
            # enough to resolve the curve's stresses follows anyway.
            gmsh.option.setNumber("Mesh.SecondOrderLinear", 1)
            gmsh.model.mesh.generate(3)

            raw_ids, raw_coords, _ = gmsh.model.mesh.getNodes()
            node_ids = np.array(raw_ids, dtype=np.int64)
            coordinates = np.array(raw_coords, dtype=float).reshape(-1, 3)

            element_type, elements = _tetrahedra(gmsh, int(order))
        finally:
            gmsh.finalize()

    if len(elements) == 0:
        raise SolverFailed("gmsh produced no volume elements: the shape may not be a closed solid")
    return Mesh(node_ids, coordinates, elements, element_type, extent)


def _write_step(shape, path):
    """The shape as a STEP file, whichever CAD object PartCAD handed over."""
    # PartCAD decodes an envelope into whatever the sandbox has. Try the
    # libraries in the order of how specific their exporter is; the last is
    # OCP itself, which is always there because the decode used it.
    exporters = (
        lambda: __import__("build123d").export_step(shape, path),
        lambda: __import__("cadquery").exporters.export(shape, path, "STEP"),
    )
    for export in exporters:
        try:
            export()
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                return
        except Exception:
            continue

    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    native = getattr(shape, "wrapped", shape)
    writer.Transfer(native, STEPControl_AsIs)
    if writer.Write(path) != IFSelect_RetDone:
        raise SolverFailed("Failed to write the shape out as STEP for meshing")


def _extent(gmsh):
    """The largest dimension of what gmsh has loaded, in millimetres."""
    xmin, ymin, zmin, xmax, ymax, zmax = gmsh.model.getBoundingBox(-1, -1)
    extent = max(xmax - xmin, ymax - ymin, zmax - zmin)
    if not math.isfinite(extent) or extent <= 0:
        raise SolverFailed("The shape has no extent to mesh")
    return extent


def _tetrahedra(gmsh, order):
    """The volume elements, as (CalculiX keyword, [(id, [nodes])])."""
    # gmsh element type 4 is the 4-node tetrahedron, 11 the 10-node one.
    gmsh_type, per_element, keyword = (11, 10, "C3D10") if order >= 2 else (4, 4, "C3D4")
    types, tags, node_tags = gmsh.model.mesh.getElements(3)
    elements = []
    for kind, ids, nodes in zip(types, tags, node_tags):
        if kind != gmsh_type:
            continue
        for index, element_id in enumerate(ids):
            start = index * per_element
            connectivity = [int(n) for n in nodes[start : start + per_element]]
            if per_element == 10:
                # gmsh's TET10 and CalculiX's C3D10 agree on the four corners and
                # on the first four mid-side nodes, and disagree on the last two:
                # gmsh's 9th sits on edge 3-4 where CalculiX wants edge 2-4, and
                # its 10th the other way round. Left unswapped, `ccx` rejects
                # every element with `*ERROR in e_c3d: nonpositive jacobian
                # determinant`, the step never runs, and the `.frd` comes back
                # holding the mesh and no fields -- which reads exactly like a
                # solver that did not converge. `mesh_order: 2` is the default,
                # so this is the whole of FEA and not a corner of it.
                connectivity[8], connectivity[9] = connectivity[9], connectivity[8]
            elements.append((int(element_id), connectivity))
    return keyword, elements


# --------------------------------------------------------------------------- #
# The deck                                                                    #
# --------------------------------------------------------------------------- #


def deck_mesh(mesh):
    """The `*NODE` and `*ELEMENT` blocks, which every deck begins with.

    Written in metres, because the material constants are in SI and CalculiX has
    no units of its own: a deck is only consistent if everything in it agrees.
    """
    lines = ["*NODE, NSET=NALL"]
    for node_id, (x, y, z) in zip(mesh.node_ids, mesh.coordinates):
        lines.append("%d, %.9g, %.9g, %.9g" % (int(node_id), x / MM_PER_M, y / MM_PER_M, z / MM_PER_M))
    lines.append("*ELEMENT, TYPE=%s, ELSET=EALL" % mesh.element_type)
    for element_id, nodes in mesh.elements:
        lines.append("%d, %s" % (element_id, ", ".join(str(node) for node in nodes)))
    return lines


def deck_nset(name, node_ids):
    """One `*NSET`, wrapped at CalculiX's 16-entries-per-line limit."""
    lines = ["*NSET, NSET=%s" % name]
    for start in range(0, len(node_ids), 16):
        lines.append(", ".join(str(node) for node in node_ids[start : start + 16]))
    return lines


def port_node_sets(mesh, boundary, radius_fraction, prefix="PORT"):
    """A node set per boundary condition, and the ones that reached no material.

    `boundary` is what PartCAD resolved: one record per port a `fix:` or a
    `load:` named, carrying where the port is and what was asked of it. Returns
    `(sets, empty)`, where `sets` is a list of
    `(name, node ids, record)` and `empty` names the records whose neighbourhood
    held no mesh node -- a port floating clear of the material, which is a
    finding about the part rather than a failure of the solver.

    `prefix` is not decoration. Every caller calls this twice -- once for what is
    held and once for what is loaded -- and each call numbers from zero, so one
    shared prefix names two different node sets `PORT0`. CalculiX does not
    complain about that; it merges them, and then the encastre holds the loaded
    nodes still and the load is applied to nodes that cannot move. The answer
    that comes back is `0.0000 mm`, which is wrong in the one way a reader might
    believe. So each call passes a prefix of its own.
    """
    radius = mesh.extent * float(radius_fraction)
    sets = []
    empty = []
    for index, record in enumerate(boundary):
        location = record.get("location") or [[0, 0, 0], [0, 0, 1], 0]
        point = location[0]
        nodes = mesh.nodes_near(point, radius)
        if not nodes:
            empty.append(record)
            continue
        sets.append(("%s%d" % (prefix, index), nodes, record))
    return sets, empty


def run_ccx(lines, work, name="job"):
    """Write a deck, run CalculiX on it, and hand back the path of the `.frd`.

    CalculiX is run with the job name and no extension, which is what it expects,
    and from the working directory, because it writes its output beside the
    input whatever it was given.
    """
    ccx = find_ccx()
    deck = os.path.join(work, name + ".inp")
    with open(deck, "w") as f:
        f.write("\n".join(lines) + "\n")

    try:
        completed = subprocess.run(
            [ccx, name],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=3600,
        )
    except subprocess.TimeoutExpired as e:
        # What it printed before it was stopped, written first: a run that
        # failed is the one whose log a person wants to read.
        _write_log(work, name, e.stdout, e.stderr)
        raise SolverFailed("CalculiX did not finish within an hour") from e
    # What it printed, beside what it wrote: the solver's log, which a run
    # keeps for an export with the rest (see 'keep').
    _write_log(work, name, completed.stdout, completed.stderr)

    # ccx says it stopped on standard output and exits 0 all the same, and by
    # then it may have written a `.frd` of the increments before it gave up -- a
    # CFD run that diverged leaves one whose velocities are past 1e100. That is
    # not an answer, so CalculiX's own words are what goes back, ahead of any
    # attempt to read what it left behind.
    stopped = stopped_with(completed.stdout)
    if stopped:
        raise SolverFailed("CalculiX stopped with an error:\n%s" % stopped)

    results = os.path.join(work, name + ".frd")
    if not os.path.isfile(results) or os.path.getsize(results) == 0:
        # ccx reports a diverged or ill-posed problem on stdout and exits 0, so
        # the exit status is not what says whether there is an answer.
        detail = (completed.stdout or "").strip().splitlines()
        tail = "\n".join(detail[-12:]) if detail else (completed.stderr or "").strip()
        raise SolverFailed("CalculiX produced no results:\n%s" % (tail or "it said nothing"))
    return results


# What ccx writes once the whole input has been worked through, and only then.
FINISHED = "Job finished"

# The solver's log, as 'run_ccx' writes it beside the deck.
LOG = ".log"


def _write_log(work, name, stdout, stderr):
    """What ccx printed, as '<name>.log' beside the deck: standard output, then standard error.

    Text, or the bytes a 'TimeoutExpired' carries whatever 'text=True' said.
    """
    with open(os.path.join(work, name + LOG), "w", encoding="utf-8") as f:
        for part in (stdout, stderr):
            if isinstance(part, bytes):
                part = part.decode("utf-8", errors="replace")
            if part:
                f.write(part)


# What a run leaves that it keeps, for 'pc cae export': each type, as the file
# type's 'keeps:' in 'partcad.yaml' declares it, and the extension of the file of
# it CalculiX writes beside the deck - the deck itself, the results, the step
# status, the convergence and what ccx said as it ran. One a run does not write
# (a '.cvg' of a step with nothing to converge) is not kept, which PartCAD says
# when it is asked for. Not the '.dat': ccx writes one for every run, and it
# holds what a '*NODE PRINT' or an '*EL PRINT' asks for -- which neither deck
# here does, so it is always empty, and a type no run ever fills is not one to
# declare.
KEPT = (
    ("inp", ".inp"),
    ("frd", ".frd"),
    ("sta", ".sta"),
    ("cvg", ".cvg"),
    ("log", LOG),
)


def shared():
    """PartCAD's own half of a run (its 'cae_support', in its wrappers): the verdicts, and the record writer.

    Imported when it is used rather than with this module, so that this
    package's own tests of everything else need no PartCAD. The sandbox a run
    is in has it: this package's 'partcad:' floor is the release that has both.
    """
    import cae_support

    return cae_support


def nothing_near(record):
    """The finding for a port whose neighbourhood holds no node: the condition on it did nothing ('cae_support')."""
    return shared().nothing_covered(
        record, "Check where the port is placed, or raise 'port_radius'.", reached="is not near any material"
    )


def keep(request, work, name="job"):
    """Keep what this run of CalculiX wrote in PartCAD's record of it, rather than delete it with 'work'.

    'pc cae export -t inp' then hands the deck out byte for byte, '-t frd' the
    results, and so on through 'KEPT': what the solver read and wrote, for
    ParaView, for CalculiX run again by hand, for a report. Copied out of
    'work', which goes when the run ends. The types kept, sorted; none where
    PartCAD asked for no record - run outside it, or asked to keep nothing.
    """
    kept = shared().Record(request)
    if not kept:
        return []
    for kind, extension in KEPT:
        source = os.path.join(work, name + extension)
        if os.path.isfile(source):
            kept.keep(kind, source)
    kept.write()
    return sorted(kept.kept)


def stopped_with(stdout, most=12):
    """What CalculiX said when it stopped short, or "" if it finished.

    Each `*ERROR` and the lines continuing it -- but only of a run that never
    said `Job finished`, because not every `*ERROR` ends one. Some are what ccx
    says as it recovers: `*ERROR in con2phys: too many iterations ... increment
    is recalculated with a higher shock smoothing` is followed by more
    increments, and a run that recovered that way and finished has an answer.
    An error is written as a first line starting `*ERROR` and continuation lines
    indented under it:

         *ERROR in initialcfd: absolute temperature
                is nearly zero; maybe absolute zero

    so a block runs from an `*ERROR` line to the first line that is not indented.
    """
    if FINISHED in (stdout or ""):
        return ""
    lines = []
    inside = False
    for line in (stdout or "").splitlines():
        if line.strip().startswith("*ERROR"):
            inside = True
            lines.append(line.strip())
        elif inside and line.startswith("   ") and line.strip():
            lines.append(line.strip())
        else:
            inside = False
    return "\n".join(lines[:most])


# --------------------------------------------------------------------------- #
# The results                                                                 #
# --------------------------------------------------------------------------- #


# The columns of a `.frd` record, from the Fortran formats the CalculiX manual
# gives for them. A block header is `(1X,'-4',2X,A8,2I5)` and a nodal value line
# is `(1X,'-1',I10,6E12.5)`, so:
#
#   the record key `-1`/`-3`/`-4`/`-5`   1X + 2 chars   = columns 0..2
#   a block's name (on a `-4` line)      2X + A8        = columns 5..12
#   the node number (on a `-1` line)     I10            = columns 3..12
#   each value after it                  E12.5          = 12 columns each
#
# Written down rather than inlined because getting one of them wrong is silent:
# the parser reads no blocks at all and every field comes back empty, which
# looks exactly like a solver that did not converge.
RECORD_KEY_WIDTH = 3
BLOCK_NAME_AT = 5
BLOCK_NAME_WIDTH = 8
NODE_WIDTH = 10
VALUES_AT = 13
VALUE_WIDTH = 12


def read_frd(path, blocks):
    """Read named result blocks out of a CalculiX `.frd` file.

    `blocks` maps the block name CalculiX writes (`DISP`, `STRESS`, `VELO`, ...)
    to how many components of it to keep. Returns `{block: {node id: [values]}}`,
    holding the **last** step in the file, which for a transient run is the one
    the solution was marched to.

    The `.frd` format is fixed-column ASCII, and the columns are the ones the
    CalculiX manual gives as Fortran formats. Only what is needed is parsed: a
    `-4` line opens a block and names it, `-5` lines name its components, `-1`
    lines carry one node's values, and `-3` closes it.

    The widths below are not cosmetic and the fields must **not** be split on
    whitespace instead. E12.5 fills its 12 columns whenever the value is
    negative, so two adjacent negative components run together with no space
    between them -- `-0.10000E-03-0.20000E-03` is two numbers, and a whitespace
    split reads it as one unparseable one. That is the case
    `test_read_frd_reads_values_that_run_together` holds.
    """
    wanted = {name.upper(): count for name, count in blocks.items()}
    results = {name: {} for name in wanted}
    current = None
    components = 0

    with open(path, "r", errors="replace") as f:
        for line in f:
            key = line[:RECORD_KEY_WIDTH].strip()
            if key == "-4":
                name = line[BLOCK_NAME_AT : BLOCK_NAME_AT + BLOCK_NAME_WIDTH].strip().upper()
                if name in wanted:
                    current = name
                    components = wanted[name]
                    # A block repeated for a later step replaces the earlier one.
                    results[current] = {}
                else:
                    current = None
                continue
            if key == "-3":
                current = None
                continue
            if key != "-1" or current is None:
                continue

            node_text = line[RECORD_KEY_WIDTH : RECORD_KEY_WIDTH + NODE_WIDTH].strip()
            if not node_text:
                continue
            node = int(node_text)
            values = []
            for index in range(components):
                start = VALUES_AT + index * VALUE_WIDTH
                text = line[start : start + VALUE_WIDTH].strip()
                if not text:
                    break
                values.append(frd_float(text))
            if values:
                results[current][node] = values
    return results


def frd_float(text):
    """One E12.5 field as a number, including one whose exponent took the `E`'s column.

    Fortran writes an exponent of three digits by dropping the `E`: 1e100 in
    E12.5 is ` 0.10000+101`, and a run that diverged writes exactly that. Read
    with `float()` alone, it raised `ValueError` from deep inside the reader, and
    what the user saw was a traceback rather than a solver that had blown up.
    """
    try:
        return float(text)
    except ValueError:
        match = re.match(r"^([+-]?[0-9]*\.?[0-9]*)([+-][0-9]{3})$", text)
        if not match:
            raise
        return float("%se%s" % match.groups())


def von_mises(components):
    """The von Mises equivalent of one CalculiX stress tensor.

    CalculiX writes the six independent components in the order
    SXX, SYY, SZZ, SXY, SYZ, SZX.
    """
    sxx, syy, szz, sxy, syz, szx = (list(components) + [0.0] * 6)[:6]
    return math.sqrt(0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2) + 3.0 * (sxy**2 + syz**2 + szx**2))


# The colour ramp the result model is painted with: blue where the field is
# lowest through to red where it is highest. Written out rather than taken from a
# plotting library because a sandbox that has to install matplotlib to colour a
# hundred triangles is a sandbox nobody waits for.
_RAMP = (
    (0.23, 0.30, 0.75),
    (0.30, 0.65, 0.90),
    (0.45, 0.85, 0.55),
    (0.98, 0.85, 0.25),
    (0.90, 0.35, 0.15),
)


def colours_for(values, low=None, high=None):
    """A colour per value, low to high, as an (n, 4) array of bytes."""
    import numpy as np

    values = np.asarray(values, dtype=float)
    low = float(np.nanmin(values)) if low is None else float(low)
    high = float(np.nanmax(values)) if high is None else float(high)
    if not math.isfinite(low) or not math.isfinite(high) or high <= low:
        # A uniform field: every point the same colour rather than a divide by
        # zero. This is what an unloaded part looks like, and it is a legitimate
        # answer.
        fractions = np.zeros_like(values)
    else:
        fractions = np.clip((values - low) / (high - low), 0.0, 1.0)

    ramp = np.array(_RAMP, dtype=float)
    positions = fractions * (len(ramp) - 1)
    lower = np.floor(positions).astype(int)
    upper = np.clip(lower + 1, 0, len(ramp) - 1)
    weight = (positions - lower)[:, None]
    rgb = ramp[lower] * (1.0 - weight) + ramp[upper] * weight

    colours = np.ones((len(values), 4), dtype=np.uint8) * 255
    colours[:, :3] = np.clip(rgb * 255.0, 0, 255).astype(np.uint8)
    return colours


def split_at_levels(points, triangles, values, levels):
    """The same surface, its triangles cut wherever the field crosses one of 'levels'.

    A viewer blends the colours of a triangle's corners across it, which is the
    colour of the blended value only while the ramp is a straight line between
    the corners' values. It is not where the corners straddle a stop of the ramp,
    nor where they straddle 'low' or 'high', past which the colour stops changing:
    an edge from nothing to twice the top of the scale is red only at its far
    end, where the value it stands for is past the top for half its length. Cut
    at every level a triangle spans, each piece is inside one straight stretch of
    the ramp (or past one end of it, one colour), and the blend is exact.

    The field is linear across a triangle, so each cut is a straight line and
    each piece a convex polygon, fanned into triangles. A point on an edge is
    made once, for that edge and that level, so the two triangles sharing an
    edge share its points and the surface stays closed; the winding is kept.
    Returns new 'points', 'triangles' and 'values'; the points given are kept,
    in order, at the front.

    The same cut PartCAD's `cae_support.write_glb` makes, for the other
    implementations; this package draws with a writer of its own.
    """
    points = [tuple(float(c) for c in point) for point in points]
    values = [float(value) for value in values]
    levels = sorted({float(level) for level in levels})
    made = {}

    def cut(i, j, level):
        key = (min(i, j), max(i, j), level)
        if key not in made:
            a, b = key[0], key[1]
            t = (level - values[a]) / (values[b] - values[a])
            points.append(tuple(pa + (pb - pa) * t for pa, pb in zip(points[a], points[b])))
            values.append(level)
            made[key] = len(points) - 1
        return made[key]

    def side(polygon, level, below):
        """The part of a convex polygon on one side of a level, as point indices."""
        kept = []
        for k, i in enumerate(polygon):
            j = polygon[(k + 1) % len(polygon)]
            inside_i = values[i] <= level if below else values[i] >= level
            inside_j = values[j] <= level if below else values[j] >= level
            if inside_i:
                kept.append(i)
            if inside_i != inside_j and values[i] != level and values[j] != level:
                kept.append(cut(i, j, level))
        return kept

    result = []
    for triangle in triangles:
        polygon = [int(k) for k in triangle]
        corner = [values[k] for k in polygon]
        spanned = [level for level in levels if min(corner) < level < max(corner)]
        pieces = []
        for level in spanned:
            below = side(polygon, level, below=True)
            if len(below) >= 3:
                pieces.append(below)
            polygon = side(polygon, level, below=False)
        pieces.append(polygon)
        for piece in pieces:
            # Cutting on an edge's own end can repeat a point; a piece is drawn
            # by its distinct corners.
            distinct = [k for n, k in enumerate(piece) if k != piece[n - 1]]
            for n in range(1, len(distinct) - 1):
                result.append((distinct[0], distinct[n], distinct[n + 1]))
    return points, result, values


def write_glb(path, coordinates, triangles, values, low=None, high=None, cells=None):
    """The result surface as a binary glTF, coloured by the field.

    Metres and Y-up, which is what glTF is and what the PartCAD Viewer expects of
    anything it draws: the conversion from PartCAD's millimetre, Z-up geometry
    happens here because this is the last place that knows which it is.

    Coloured per point, which every viewer draws -- the Digital Thread's painter
    has no textures -- with the triangles cut at each stop of the ramp first
    (`split_at_levels`), so that the colour blended across a triangle is the
    colour of the value there: a region past `high` is drawn wholly in the top
    colour, out to where the field crosses it.

    `cells` is the volume the surface is the outside of, as the indices of each
    tetrahedron's corners in `coordinates` (`Mesh.corner_cells`). With it the
    file keeps the field inside the part as well (`keep_volume`), which is what
    PartCAD cuts a section of; without it a section shows the surface alone.
    """
    import numpy as np
    import trimesh

    values = np.asarray(values, dtype=float)
    count = len(coordinates)
    finite = values[np.isfinite(values)]
    low = (float(finite.min()) if finite.size else 0.0) if low is None else float(low)
    high = (float(finite.max()) if finite.size else 0.0) if high is None else float(high)
    # What a value that cannot be placed is drawn as: the bottom colour.
    values = np.where(np.isfinite(values), values, low)
    if high > low:
        stops = len(_RAMP) - 1
        levels = [low + (high - low) * k / stops for k in range(stops + 1)]
        coordinates, triangles, values = split_at_levels(coordinates, triangles, values, levels)

    vertices = np.asarray(coordinates, dtype=float) / MM_PER_M
    # Z-up to Y-up: (x, y, z) -> (x, z, -y). The same rotation build123d's glTF
    # exporter bakes into the node transform of everything else PartCAD shows.
    vertices = np.column_stack((vertices[:, 0], vertices[:, 2], -vertices[:, 1]))

    mesh = trimesh.Trimesh(
        vertices=vertices,
        faces=np.asarray(triangles, dtype=np.int64),
        vertex_colors=colours_for(values, low, high),
        process=False,
    )
    data = trimesh.exchange.gltf.export_glb(trimesh.Scene(mesh))
    if cells is not None:
        try:
            data = keep_volume(data, values, cells, count, low, high)
        except Exception as e:  # The surface is the result; what a section is cut from is a view of it.
            print("The result is written without its volume, so a section of it is hollow: %s" % e, file=sys.stderr)
    with open(path, "wb") as f:
        f.write(data)


def keep_volume(glb, values, cells, points, low, high):
    """A binary glTF with the volume its surface is the outside of kept beside it: what PartCAD cuts a section of.

    The layout PartCAD's `cae_support` writes and its `cae_section` reads: the
    value at every point the file draws (`values`, one per position, in their
    order) and the corners of every cell (`cells`, indices of the first
    `points` positions), as the file's last two accessors and buffer views, so
    that PartCAD can send the surface without them; and under the first
    primitive's `extras`, the scale the colours are drawn on and where the
    volume is. Appended after what trimesh wrote, which is left as it was.
    """
    import numpy as np

    magic, version, _ = struct.unpack_from("<4sII", glb, 0)
    if magic != b"glTF" or version != 2:
        raise ValueError("not a binary glTF 2.0")
    chunks, offset = {}, 12
    while offset + 8 <= len(glb):
        length, kind = struct.unpack_from("<I4s", glb, offset)
        chunks[kind] = glb[offset + 8 : offset + 8 + length]
        offset += 8 + length
    document = json.loads(chunks[b"JSON"])
    binary = bytearray(chunks.get(b"BIN\0", b""))[: document["buffers"][0]["byteLength"]]

    values = np.asarray(values, dtype="<f4")
    cells = np.asarray(cells, dtype="<u4")
    primitive = document["meshes"][0]["primitives"][0]
    drawn = document["accessors"][primitive["attributes"]["POSITION"]]["count"]
    if values.size != drawn or points > drawn:
        raise ValueError("%d values for %d points drawn" % (values.size, drawn))
    if cells.ndim != 2 or cells.shape[1] != 4 or (cells.size and int(cells.max()) >= points):
        raise ValueError("the cells are not tetrahedra of the points")

    views = document.setdefault("bufferViews", [])
    accessors = document.setdefault("accessors", [])
    for blob, component in ((values.tobytes(), 5126), (cells.tobytes(), 5125)):
        binary.extend(b"\0" * (-len(binary) % 4))
        views.append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(blob)})
        binary.extend(blob)
        accessors.append(
            {"bufferView": len(views) - 1, "componentType": component, "count": len(blob) // 4, "type": "SCALAR"}
        )
    said = primitive.setdefault("extras", {}).setdefault(EXTRAS_KEY, {})
    said["field"] = {"low": float(low), "high": float(high)}
    said["volume"] = {"values": len(accessors) - 2, "cells": len(accessors) - 1, "corners": 4, "points": int(points)}
    document["buffers"][0]["byteLength"] = len(binary)

    header = json.dumps(document, separators=(",", ":")).encode()
    header += b" " * (-len(header) % 4)
    binary.extend(b"\0" * (-len(binary) % 4))
    total = 12 + 8 + len(header) + 8 + len(binary)
    return b"".join(
        (
            struct.pack("<4sII", b"glTF", 2, total),
            struct.pack("<I4s", len(header), b"JSON"),
            header,
            struct.pack("<I4s", len(binary), b"BIN\0"),
            bytes(binary),
        )
    )


def field_per_node(mesh, per_node, default=0.0):
    """One value per node of the mesh, in the order the coordinates are in."""
    import numpy as np

    return np.array([per_node.get(int(node), default) for node in mesh.node_ids], dtype=float)


def failed(exception):
    """The answer PartCAD's meta-wrapper expects when nothing was produced."""
    return {"success": False, "exception": str(exception)}
