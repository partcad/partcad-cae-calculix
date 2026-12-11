#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""`pc cae fea`, by CalculiX: a linear static stress analysis of one part.

What PartCAD hands over is in the request:

    wrapped        the part, as a live CAD object
    analysis       "fea"
    fix            what is held still, by interface type
    load           what is pulled on, in newtons -- always newtons, whatever
                   unit the package wrote and whether it wrote a mass or a force
    boundary       one record per port those two named, carrying where it is
                   and which of the two named it
    <parameters>   everything declared on the `fea:` file type in partcad.yaml

and what goes back is a coloured glTF at `path`, plus `findings`: what the
analysis has to say about the part, and `measurements`: the numbers it arrived
at, under PartCAD's names and in its units --

    peak_von_mises      MPa   the highest von Mises stress anywhere in the part
    peak_displacement   mm    the furthest any point of the part moves
    reaction            N     the magnitude of the force the fixtures hold it with

A part that states a `validation:` is judged by those, against limits of its
own (`peak_von_mises <= 120 and reaction >= 45`), and these findings are only
reported beside it. A part that states none passes when `findings` is empty,
which is what `pc qual test`'s `fea` check requires of it.

Two decisions are worth stating because they are the ones that make an answer
mean something:

* **The loads are what the part declared, and gravity.** A `load:` written as a
  mass is a thing being carried, so it arrives here already weighed
  (`partcad.cae` does that, at 9.8 N/kg). Whether the part's own weight is added
  is `self_weight`, on by default: a shelf that carries 5 kg is also a shelf.
  A load is applied straight down, along -Z, where a weight goes -- unless the
  part stated its direction, `[x, y, z]` in its own frame, which arrives on the
  port's record as `force` and is applied as it is: what a simulation measured
  pushing on a gear's tooth is not straight down. And the part is weighed along
  -Z at 9.81 m/s^2 -- unless it stated `gravity:`, the acceleration of free fall
  it is analysed in, in its own frame, which replaces that and `self_weight`
  both: a part a simulation found upside down hangs by its weight the other way.
  Both are listed in `reads:` in `partcad.yaml`, which is how PartCAD knows to
  hand them here rather than refuse.

* **A port is a neighbourhood, not a face.** A PartCAD port is a coordinate
  frame -- it says where a bolt goes, not which surface it clamps -- so a fixed
  port becomes the mesh nodes within `port_radius` of it, and a loaded port
  spreads its force over the surface of the same neighbourhood, by area. A port that
  reaches no material at all is reported as a finding, because a solver told to
  hold nothing still answers with nonsense rather than with an error.
"""

import os
import sys
import tempfile

# `runpy.run_path()` is what the sandbox runs this with, and it does not put
# the script's own directory on `sys.path` -- so the sibling module below is
# not importable without saying where it is. PartCAD's own sibling-importing
# script does exactly this; see `partcad/builtin/render/render_dxf.py`.
sys.path.append(os.path.dirname(__file__))
import calculix_common as ccx  # noqa: E402

# The severities a finding carries. PartCAD does not interpret them -- any
# finding at all fails `pc qual test` -- but they order the list `pc cae`
# prints and colour the one the IDE shows.
ERROR = "error"
WARNING = "warning"
INFO = "info"


def process(path, request):
    try:
        return _analyse(path, request)
    except (ccx.SolverMissing, ccx.SolverFailed) as e:
        # Not a verdict on the part: the machine has no solver, or the solver
        # could not answer. Reported as the sentence it carries, which is what
        # `pc cae` prints and the IDE's FEA tab shows.
        return ccx.failed(e)


def _analyse(path, request):
    import numpy as np

    findings = []
    shape = request.get("wrapped")
    if shape is None:
        raise ccx.SolverFailed("No shape was handed to the analysis")

    mesh = ccx.mesh_shape(shape, request.get("mesh_size", 0.05), request.get("mesh_order", 2))

    boundary = request.get("boundary") or []
    fixed = [record for record in boundary if record.get("fix")]
    loaded = [record for record in boundary if record.get("load")]

    if not fixed:
        # Nothing to react against: every node would move together and the
        # stiffness matrix is singular. Said here rather than left to CalculiX,
        # which reports it as a numbering error about a node.
        raise ccx.SolverFailed(
            "'fea:' fixes nothing, so the part is free to float: name at least one interface under 'fix:'"
        )

    fixed_sets, fixed_empty = ccx.port_node_sets(mesh, fixed, request.get("port_radius", 0.05), prefix="FIX")
    loaded_sets, loaded_empty = ccx.port_node_sets(mesh, loaded, request.get("port_radius", 0.05), prefix="LOAD")
    for record in fixed_empty + loaded_empty:
        findings.append(
            {
                "severity": WARNING,
                "message": (
                    "The port is not near any material, so the condition on it did nothing. "
                    "Check where the port is placed, or raise 'port_radius'."
                ),
                "where": record.get("port") or record.get("interface_label") or "a port",
            }
        )
    if not fixed_sets:
        raise ccx.SolverFailed(
            "None of the fixed ports is near any material: the part is free to float. "
            "Check where 'implements:' places them, or raise 'port_radius'."
        )

    with tempfile.TemporaryDirectory() as work:
        deck = _deck(mesh, fixed_sets, loaded_sets, request)
        results = ccx.run_ccx(deck, work)
        # 'FORC' is what '*NODE FILE' calls 'RF' once it is written out.
        fields = ccx.read_frd(results, {"DISP": 3, "STRESS": 6, "FORC": 3})

        stress = {node: ccx.von_mises(values) for node, values in fields["STRESS"].items()}
        displacement = {
            node: (values[0] ** 2 + values[1] ** 2 + values[2] ** 2) ** 0.5 for node, values in fields["DISP"].items()
        }
        if not stress:
            raise ccx.SolverFailed("CalculiX produced no stresses: the analysis did not converge")

        stress_field = ccx.field_per_node(mesh, stress)
        ccx.write_glb(
            path,
            mesh.coordinates,
            mesh.surface_triangles(),
            stress_field,
            low=0.0,
            high=_top(request),
            cells=mesh.corner_cells(),
        )

    peak_stress = float(np.max(stress_field))
    # Displacement comes back in metres, like everything else in the deck; a
    # reader thinks in millimetres.
    peak_displacement = max(displacement.values(), default=0.0) * ccx.MM_PER_M

    reaction = _reaction(fields["FORC"], fixed_sets)

    findings.extend(_verdict(peak_stress, peak_displacement, request))
    return {
        "success": True,
        "findings": findings,
        # What a part's 'validation:' reads, in PartCAD's units: the stress in
        # MPa, as the summary says it, rather than the Pa the deck works in. A
        # PartCAD older than the one that reads it leaves it unread.
        "measurements": _measurements(peak_stress, peak_displacement, reaction),
        # Reported whether or not there is a finding: "it passed, at 62% of
        # yield" and "it passed, at 3%" are different answers. A note rather
        # than a warning, which PartCAD logs as INFO: a run that found nothing
        # asks nothing of its reader, and whatever is wrong is a finding above.
        # A PartCAD older than the one that reads 'notes' leaves it unsaid.
        "notes": [_summary(peak_stress, peak_displacement, len(mesh.elements), request)],
    }


def _measurements(peak_stress, peak_displacement, reaction):
    """The numbers of a run, by the names PartCAD reads them under ('partcad.cae.MEASUREMENTS').

    `peak_stress` in Pa, `peak_displacement` in mm, `reaction` the force the
    fixtures hold the part with as a vector in newtons. PartCAD's units are N,
    mm and MPa, one consistent set: a newton per square millimetre is a
    megapascal.
    """
    return {
        "peak_von_mises": peak_stress / 1e6,
        "peak_displacement": peak_displacement,
        "reaction": sum(component * component for component in reaction) ** 0.5,
    }


def _reaction(forces, fixed_sets):
    """The force the fixtures hold the part with, as `[x, y, z]` newtons in the part's frame.

    `forces` is CalculiX's `RF` output, node by node. It is the force *at* every
    node -- the reaction where a node is held, and the load where one is loaded
    -- so it is summed over the held nodes alone, and each of those once, since
    the neighbourhoods of two fixed ports can share a node. What comes out
    balances what the part carries: its loads and its weight, which is what
    makes `reaction` worth stating a floor for -- a load that landed on nothing
    is a reaction that comes back short.
    """
    held = set()
    for _name, nodes, _record in fixed_sets:
        held.update(int(node) for node in nodes)
    total = [0.0, 0.0, 0.0]
    for node in held:
        for axis, value in enumerate((forces.get(node) or [])[:3]):
            total[axis] += value
    return total


def _summary(peak_stress, peak_displacement, elements, request):
    """The one line said of every run: its peaks, and the peak stress as a share of what the part is held to."""
    allowable = _allowable(request)
    if allowable > 0:
        share = "%.0f%% of the allowable %.3g MPa" % (100.0 * peak_stress / allowable, allowable / 1e6)
    else:
        # A yield strength of nought is a configuration nobody meant, and
        # '_verdict' says so; the summary still has to be said.
        share = "no allowable stress: 'yield_strength' is not positive"
    return "Peak von Mises stress %.3g MPa (%s), peak displacement %.3g mm, over %d elements" % (
        peak_stress / 1e6,
        share,
        peak_displacement,
        elements,
    )


def _allowable(request):
    """The stress a part is held to: its yield strength over the safety factor, in Pa."""
    yield_strength = float(request.get("yield_strength", 2.5e8))
    safety_factor = float(request.get("safety_factor", 1.5))
    return yield_strength / max(safety_factor, 1e-9)


def _flag(value):
    """A yes or a no, however a configuration wrote it."""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _top(request):
    """The stress the top of the colour ramp stands for: the allowable one, or None for this run's own peak.

    Against its own peak, every run's hottest node is the same red, which is the
    picture that shows *where* a part is loaded -- and the one in which a part
    of steel and the same part of PLA look identical. Against the allowable
    stress, red means "at what this part is held to" and anything past it stays
    red: the same part looks cooler for being stronger, and two runs read on one
    scale. The allowable is the `yield_strength` and `safety_factor` this run is
    handed, whoever stated them: the package, the part, the run, this
    implementation's default, or -- where PartCAD fills it -- the part's material.
    """
    if not _flag(request.get("scale_to_allowable", False)):
        return None
    allowable = _allowable(request)
    # Nothing to scale against: the run's own peak, rather than one colour.
    return allowable if allowable > 0 else None


def _verdict(peak_stress, peak_displacement, request):
    """What the numbers mean, as findings.

    The thresholds are parameters of the file type, so a package that knows its
    own material and its own tolerance for movement says so once in its `cae:`
    section instead of arguing with a default on every part. Each finding names
    the one that decided it, as `limit`: a part that states a `validation:` has
    replaced these with limits of its own, and PartCAD does not fail it over
    one of them. A finding that names none -- a port that reached no material --
    says the numbers cannot be trusted, and fails it all the same.
    """
    findings = []
    yield_strength = float(request.get("yield_strength", 2.5e8))
    safety_factor = float(request.get("safety_factor", 1.5))
    allowable = _allowable(request)

    if peak_stress > yield_strength:
        findings.append(
            {
                "severity": ERROR,
                "message": (
                    "The part yields under this load: peak stress %.3g MPa against a yield strength "
                    "of %.3g MPa." % (peak_stress / 1e6, yield_strength / 1e6)
                ),
                "where": "peak von Mises stress",
                "limit": "yield_strength",
            }
        )
    elif peak_stress > allowable:
        findings.append(
            {
                "severity": WARNING,
                "message": (
                    "The part does not reach the safety factor of %.2f: peak stress %.3g MPa against "
                    "an allowable %.3g MPa." % (safety_factor, peak_stress / 1e6, allowable / 1e6)
                ),
                "where": "peak von Mises stress",
                "limit": "safety_factor",
            }
        )

    limit = request.get("max_displacement")
    if limit is not None and peak_displacement > float(limit):
        findings.append(
            {
                "severity": WARNING,
                "message": (
                    "The part moves %.3g mm under this load, past the %.3g mm it is allowed."
                    % (peak_displacement, float(limit))
                ),
                "where": "peak displacement",
                "limit": "max_displacement",
            }
        )
    return findings


def _deck(mesh, fixed_sets, loaded_sets, request):
    """The CalculiX input deck: the mesh, the material, the conditions, the step."""
    lines = ccx.deck_mesh(mesh)

    for name, nodes, _record in fixed_sets + loaded_sets:
        lines.extend(ccx.deck_nset(name, nodes))

    lines.extend(
        [
            "*MATERIAL, NAME=PART",
            "*ELASTIC",
            "%.9g, %.9g" % (float(request.get("youngs_modulus", 2.1e11)), float(request.get("poissons_ratio", 0.30))),
            "*DENSITY",
            "%.9g" % float(request.get("density", 7850)),
            "*SOLID SECTION, ELSET=EALL, MATERIAL=PART",
            "*STEP",
            "*STATIC",
        ]
    )

    # Every degree of freedom of every node of a fixed port. A PartCAD 'fix:' is
    # "held", with no way to say "held in one direction only" -- and a fixture
    # that is described more loosely than it is built is the one that flatters
    # the part, so the encastre is the honest reading.
    for name, _nodes, _record in fixed_sets:
        lines.append("*BOUNDARY")
        lines.append("%s, 1, 3, 0.0" % name)

    for name, nodes, record in loaded_sets:
        # The force is spread over the surface of the neighbourhood as a traction
        # would be, each node's share the surface it stands for -- and it is a
        # force on the port rather than per node: a finer mesh must not load the
        # part harder, and one that packs its nodes along an edge must not load
        # that edge harder. Evenly over the nodes where the neighbourhood holds
        # no whole surface triangle. In the direction the part stated, in its own
        # frame, which is the frame the mesh is in; along -Z, which is where a
        # weight goes, where it stated a magnitude alone.
        location = record.get("location") or [[0, 0, 0], [0, 0, 1], 0]
        shares = mesh.surface_shares(location[0], mesh.extent * float(request.get("port_radius", 0.05)))
        lines.append("*CLOAD")
        for degree, component in enumerate(_force_of(record), start=1):
            if not component:
                continue
            if shares:
                lines.extend(
                    "%d, %d, %.9g" % (node, degree, component * share) for node, share in sorted(shares.items())
                )
            else:
                lines.append("%s, %d, %.9g" % (name, degree, component / len(nodes)))

    gravity = _gravity_of(request)
    if gravity is not None:
        magnitude, direction = gravity
        lines.append("*DLOAD")
        lines.append("EALL, GRAV, %.9g, %.9g, %.9g, %.9g" % ((magnitude,) + direction))

    lines.extend(
        [
            "*NODE FILE",
            # The reactions too, which the fixtures' share of the answer is
            # read from (see '_reaction').
            "U, RF",
            "*EL FILE",
            "S",
            "*END STEP",
        ]
    )
    return lines


def _force_of(record):
    """The force on one loaded port, newtons in the part's frame: as stated, or its magnitude straight down."""
    force = record.get("force")
    if isinstance(force, (list, tuple)) and len(force) == 3:
        return [float(component) for component in force]
    return [0.0, 0.0, -float(record["load"])]


def _gravity_of(request):
    """The gravity the part is weighed under, '(m/s^2, unit direction)', or None to weigh it not at all.

    The part's own `gravity:`, in its frame, where it stated one -- a gravity of
    nought weighs nothing; otherwise 9.81 m/s^2 along -Z when `self_weight` is
    on. That is the solver's gravity and not `partcad.cae.GRAVITY`, which is the
    number a *declaration* of a mass is weighed by; they are the same quantity
    to two figures and neither should be derived from the other.
    """
    stated = request.get("gravity")
    if isinstance(stated, (list, tuple)) and len(stated) == 3:
        vector = [float(component) for component in stated]
        magnitude = sum(component * component for component in vector) ** 0.5
        if magnitude == 0.0:
            return None
        return magnitude, tuple(component / magnitude for component in vector)
    if request.get("self_weight", True):
        return 9.81, (0.0, 0.0, -1.0)
    return None


# Importable as a module by its sibling, and executed by PartCAD's meta-wrapper
# under the run name below -- so nothing here runs on import.
if __name__ == "__partcad_export__":
    pass
