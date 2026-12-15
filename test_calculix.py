#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""What can be checked about this package without a solver in the room.

`ccx` is a native executable and `gmsh` is a large wheel, so a contributor and a
CI runner alike may have neither. That rules out an end-to-end run, and it does
*not* rule out the parts most likely to be quietly wrong:

* the `.frd` reader, which is fixed-column ASCII parsing and the one thing here
  that a wrong column offset breaks silently rather than loudly;
* `von_mises`, which is arithmetic with a known closed form;
* `surface_triangles`, which has to find exactly the faces one element owns;
* `nodes_near`, which is what turns a port into a boundary condition;
* the deck writer's node-set wrapping, which CalculiX caps at 16 per line;
* and that a machine with no solver is told what to install rather than shown a
  traceback.

Run it with `pytest test_calculix.py`. It needs `numpy` and nothing else.
"""

import re
import os
import subprocess
import sys

import numpy as np
import pytest

import calculix_common as ccx


def _partcad_wrappers():
    """Where PartCAD's 'cae_support' and record writer are: '$PARTCAD_WRAPPERS', or the 'partcad' installed here.

    A run finds them on its path, in the sandbox; these tests of the verdicts
    and of what a run keeps need them too, and nothing else here does.
    """
    import importlib.util

    named = os.environ.get("PARTCAD_WRAPPERS")
    if named:
        return named
    spec = importlib.util.find_spec("partcad")
    for location in (spec.submodule_search_locations or []) if spec else []:
        return os.path.join(location, "wrappers")
    return None


_WRAPPERS = _partcad_wrappers()
if _WRAPPERS and os.path.isfile(os.path.join(_WRAPPERS, "cae_support.py")) and _WRAPPERS not in sys.path:
    sys.path.append(_WRAPPERS)
try:
    import cae_support

    _SHARED = hasattr(cae_support, "stress") and hasattr(cae_support, "Record")
except ImportError:
    _SHARED = False
# This package's 'partcad:' floor is the release with both; these tests need one too.
needs_partcad = pytest.mark.skipif(
    not _SHARED, reason="needs PartCAD's cae_support with its verdicts: install partcad, or set PARTCAD_WRAPPERS"
)

# --------------------------------------------------------------------------- #
# Finding the solver                                                          #
# --------------------------------------------------------------------------- #


def test_a_machine_with_no_solver_is_told_what_to_install(monkeypatch):
    monkeypatch.delenv(ccx.CCX_ENV, raising=False)
    monkeypatch.setattr(ccx.shutil, "which", lambda _name: None)
    monkeypatch.setattr(ccx, "CCX_DIRECTORIES", ())

    with pytest.raises(ccx.SolverMissing) as raised:
        ccx.find_ccx()
    message = str(raised.value)
    # Both ways to have it, because a reader with a container runtime and a
    # reader without one need different answers and the message cannot tell
    # which it is talking to. Then the three ways to install a native solver,
    # and the way out for a machine that keeps one somewhere else. A message
    # that only says "not found" sends the reader to a search engine; one that
    # names a single remedy sends half of them to the wrong one.
    assert "dockerImage:" in message
    assert "calculix-ccx" in message
    assert "conda" in message
    assert ccx.CCX_ENV in message


@pytest.mark.parametrize(
    "system, machine",
    [("Linux", "aarch64"), ("Linux", "x86_64"), ("Darwin", "arm64"), ("Windows", "AMD64")],
)
def test_a_runtime_without_gmsh_names_both_ways_to_get_one(monkeypatch, system, machine):
    """A missing mesher has two remedies, and the message cannot tell which applies.

    64-bit ARM Linux is the case that shapes it: gmsh publishes no wheel there
    and no source distribution, so pip cannot supply it however the requirements
    are written, and the image or a distribution package is the answer.
    Everywhere else pip can, which is why the message names installing it too
    rather than telling every reader to start Docker.
    """
    monkeypatch.setattr(ccx.platform, "machine", lambda: machine)
    monkeypatch.setattr(ccx.platform, "system", lambda: system)
    monkeypatch.setitem(sys.modules, "gmsh", None)  # 'import gmsh' -> ImportError

    with pytest.raises(ccx.SolverMissing) as raised:
        ccx._gmsh()
    message = str(raised.value)
    # What is missing, where, and both ways out.
    assert "gmsh" in message
    assert machine in message and system in message
    assert "dockerImage:" in message
    assert "install" in message


def test_the_environment_variable_wins(monkeypatch, tmp_path):
    solver = tmp_path / "my-ccx"
    solver.write_text("#!/bin/sh\n")
    solver.chmod(0o755)
    monkeypatch.setenv(ccx.CCX_ENV, str(solver))
    # Even with something on PATH: a machine that names one has said which.
    monkeypatch.setattr(ccx.shutil, "which", lambda _name: "/usr/bin/ccx")
    assert ccx.find_ccx() == str(solver)


def test_an_environment_variable_pointing_at_nothing_says_so(monkeypatch, tmp_path):
    monkeypatch.setenv(ccx.CCX_ENV, str(tmp_path / "absent"))
    with pytest.raises(ccx.SolverMissing, match="not an executable"):
        ccx.find_ccx()


# --------------------------------------------------------------------------- #
# The mesh                                                                    #
# --------------------------------------------------------------------------- #


def _one_tetrahedron():
    """A single first-order tetrahedron, which every face of is a surface face."""
    return ccx.Mesh(
        node_ids=np.array([1, 2, 3, 4], dtype=np.int64),
        coordinates=np.array([[0.0, 0.0, 0.0], [10.0, 0.0, 0.0], [0.0, 10.0, 0.0], [0.0, 0.0, 10.0]]),
        elements=[(1, [1, 2, 3, 4])],
        element_type="C3D4",
        extent=10.0,
    )


def _two_tetrahedra():
    """Two tetrahedra sharing one face, so that face is interior."""
    return ccx.Mesh(
        node_ids=np.array([1, 2, 3, 4, 5], dtype=np.int64),
        coordinates=np.array(
            [[0.0, 0.0, 0.0], [10.0, 0.0, 0.0], [0.0, 10.0, 0.0], [0.0, 0.0, 10.0], [0.0, 0.0, -10.0]]
        ),
        elements=[(1, [1, 2, 3, 4]), (2, [1, 2, 3, 5])],
        element_type="C3D4",
        extent=20.0,
    )


def test_every_face_of_one_element_is_a_surface_face():
    assert len(_one_tetrahedron().surface_triangles()) == 4


def test_a_shared_face_is_interior_and_is_not_drawn():
    """Two tetrahedra have eight faces and six of them are on the outside.

    This is the whole of what `surface_triangles` is for: a volume mesh has no
    surface of its own, and drawing the interior would put a sheet through the
    middle of the result.
    """
    triangles = _two_tetrahedra().surface_triangles()
    assert len(triangles) == 6


def test_surface_triangles_index_the_node_array():
    """The triangles index `coordinates`, not CalculiX's node numbers.

    They have to, because the field they are coloured by is per node in that
    same order. Node ids here start at 1, so an off-by-one would show up as an
    index of 5 in a four-node mesh.
    """
    mesh = _one_tetrahedron()
    triangles = mesh.surface_triangles()
    assert triangles.min() >= 0
    assert triangles.max() < len(mesh.node_ids)


def test_a_second_order_element_is_read_by_its_corners():
    """A C3D10's mid-side nodes are not corners of any face.

    Its first four nodes are the corners; the six after them sit on the edges.
    A face built from all ten would be a face of nothing.
    """
    mesh = ccx.Mesh(
        node_ids=np.arange(1, 11, dtype=np.int64),
        coordinates=np.zeros((10, 3)),
        elements=[(1, list(range(1, 11)))],
        element_type="C3D10",
        extent=1.0,
    )
    triangles = mesh.surface_triangles()
    assert len(triangles) == 4
    # Only the corner nodes, which are indices 0..3 of the node array.
    assert set(triangles.flatten()) == {0, 1, 2, 3}


def test_nodes_near_selects_by_distance():
    """The port-to-node-set mapping, which is how a `fix:` becomes a boundary."""
    mesh = _one_tetrahedron()
    assert mesh.nodes_near([0.0, 0.0, 0.0], 1.0) == [1]
    # A radius that reaches the three nodes 10 mm away as well as the origin.
    assert sorted(mesh.nodes_near([0.0, 0.0, 0.0], 10.0)) == [1, 2, 3, 4]
    # Exactly on the radius counts: the comparison is inclusive.
    assert 2 in mesh.nodes_near([0.0, 0.0, 0.0], 10.0)


def test_a_port_clear_of_the_material_selects_nothing():
    """Which is what `port_node_sets` reports as an empty record."""
    assert _one_tetrahedron().nodes_near([500.0, 500.0, 500.0], 5.0) == []


def test_port_node_sets_separates_what_matched_from_what_did_not():
    mesh = _one_tetrahedron()
    boundary = [
        {"port": "near", "location": [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0], 0.0], "fix": True},
        {"port": "far", "location": [[900.0, 0.0, 0.0], [0.0, 0.0, 1.0], 0.0], "fix": True},
    ]
    # radius_fraction 0.2 of a 10 mm extent is 2 mm: reaches the origin only.
    sets, empty = ccx.port_node_sets(mesh, boundary, 0.2)
    assert [name for name, _nodes, _record in sets] == ["PORT0"]
    assert [record["port"] for record in empty] == ["far"]


def test_two_calls_can_be_told_apart_by_their_prefix():
    """The bug this exists for answered `0.0000 mm` rather than failing.

    Every caller calls `port_node_sets` twice, once for what is held and once for
    what is loaded, and each call numbers from zero. Under one shared prefix both
    first sets are called `PORT0`; CalculiX merges them silently, so the encastre
    holds the loaded nodes too and the load pushes on nodes that cannot move. The
    deck is valid, `ccx` is happy, and the deflection comes back as zero -- which
    is the one wrong answer a reader might accept.
    """
    mesh = _one_tetrahedron()
    here = [{"port": "root", "location": [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0], 0.0]}]

    held, _ = ccx.port_node_sets(mesh, here, 0.2, prefix="FIX")
    loaded, _ = ccx.port_node_sets(mesh, here, 0.2, prefix="LOAD")

    assert [name for name, _n, _r in held] == ["FIX0"]
    assert [name for name, _n, _r in loaded] == ["LOAD0"]
    # The point of the whole thing: no name is claimed by both.
    assert not {name for name, _n, _r in held} & {name for name, _n, _r in loaded}


class _FakeGmsh:
    """Just enough of the gmsh module for `_tetrahedra` to read one element."""

    def __init__(self, element_type, connectivity):
        outer = self

        class _Mesh:
            def getElements(self, dim):
                assert dim == 3
                return ([element_type], [[1]], [list(connectivity)])

        class _Model:
            mesh = _Mesh()

        self.model = _Model()
        del outer


def test_a_first_order_tetrahedron_is_passed_through_as_gmsh_wrote_it():
    """C3D4 and gmsh's TET4 agree on all four corners, so nothing is reordered."""
    keyword, elements = ccx._tetrahedra(_FakeGmsh(4, [11, 12, 13, 14]), 1)
    assert keyword == "C3D4"
    assert elements == [(1, [11, 12, 13, 14])]


def test_a_second_order_tetrahedron_is_reordered_for_calculix():
    """The bug this exists for rejected every element in every mesh.

    gmsh's TET10 and CalculiX's C3D10 agree on the four corners and on the first
    four mid-side nodes, and swap the last two: gmsh's 9th sits on edge 3-4 where
    CalculiX wants edge 2-4. Handed over unswapped, `ccx` answers `*ERROR in
    e_c3d: nonpositive jacobian determinant` for every element, the step never
    runs, and the `.frd` holds a mesh and no fields -- indistinguishable, from
    the outside, from an analysis that did not converge. `mesh_order: 2` is the
    default, so this was all of FEA.
    """
    gmsh_order = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    keyword, elements = ccx._tetrahedra(_FakeGmsh(11, gmsh_order), 2)
    assert keyword == "C3D10"
    _id, connectivity = elements[0]
    assert connectivity == [1, 2, 3, 4, 5, 6, 7, 8, 10, 9]
    # The corners and the first four mid-side nodes are untouched; only the last
    # two move, and they move by swapping rather than by rotating.
    assert connectivity[:8] == gmsh_order[:8]
    assert sorted(connectivity) == gmsh_order


def test_an_element_of_another_type_is_not_collected():
    """A mesh can hold more than tetrahedra; only the asked-for type is read."""
    _keyword, elements = ccx._tetrahedra(_FakeGmsh(4, [1, 2, 3, 4]), 2)
    assert elements == []


def test_the_fluid_increment_cap_follows_the_run_that_was_asked_for():
    """`INCF` used to be a literal million, and `*NODE FILE` writes one block per
    increment: an observed run reached 5 GB of `.frd` in minutes and was still
    growing. The cap is now what the requested duration and time step imply.
    """
    import cfd_calculix

    cap = cfd_calculix._increment_cap
    # Twice the steps the request implies, so a solver taking smaller steps than
    # it was asked for still gets to the end.
    assert cap({"duration": 2.0, "time_step": 0.005}) == 800
    assert cap({}) == 200


@pytest.mark.parametrize(
    "request_",
    [
        {"duration": 1.0, "time_step": 0},
        {"duration": 0, "time_step": 0.01},
        {"duration": "soon", "time_step": "a bit"},
    ],
)
def test_a_nonsensical_run_still_produces_a_deck(request_):
    """A bad number is a finding for the solver to report, not a divide by zero
    in the code that writes the deck."""
    import cfd_calculix

    assert cfd_calculix._increment_cap(request_) == 10000


def test_the_cap_is_bounded_at_both_ends():
    import cfd_calculix

    cap = cfd_calculix._increment_cap
    assert cap({"duration": 0.001, "time_step": 0.01}) == 100
    assert cap({"duration": 1e9, "time_step": 1e-6}) == 1000000


# --------------------------------------------------------------------------- #
# The deck                                                                    #
# --------------------------------------------------------------------------- #


def test_the_deck_is_written_in_metres():
    """CalculiX has no units, so a deck is only consistent if it agrees with the
    material constants -- which are SI. PartCAD's geometry is in millimetres."""
    lines = ccx.deck_mesh(_one_tetrahedron())
    assert lines[0] == "*NODE, NSET=NALL"
    # The node at x = 10 mm is written as 0.01 m.
    assert "0.01" in lines[2]
    assert "*ELEMENT, TYPE=C3D4, ELSET=EALL" in lines


def test_a_port_cannot_be_both_an_inlet_and_an_outlet():
    """The same node written twice carries two degree-8 pressures in one step.

    Which one CalculiX keeps is not something the deck says, so the deck is not
    written at all: two ports selecting the same nodes is a model to fix, and
    the message names which two.
    """
    import cfd_calculix

    mesh = _one_tetrahedron()
    driven = [("INLET", [1, 2, 3], {"load": 1.0})]
    outlet = [("OUTLET", [3, 4], {})]

    with pytest.raises(ccx.SolverFailed, match="INLET.*OUTLET"):
        cfd_calculix._deck(mesh, [], driven, outlet, {}, 0.2)


def test_two_driven_ports_cannot_share_nodes_either():
    """Two inlets overlapping is the same fault as an inlet over an outlet.

    Both write a degree-8 pressure of their own, so a shared node carries two
    of them and CalculiX keeps whichever came last -- which makes the answer a
    function of the order the ports were listed in.
    """
    import cfd_calculix

    mesh = _one_tetrahedron()
    driven = [("INLET_A", [1, 2], {"load": 1.0}), ("INLET_B", [2, 3], {"load": 5.0})]
    outlet = [("OUTLET", [4], {})]

    with pytest.raises(ccx.SolverFailed, match="INLET_A.*INLET_B"):
        cfd_calculix._deck(mesh, [], driven, outlet, {}, 0.2)


def test_two_outlets_may_share_nodes():
    """Because both of them write the reference pressure, and nothing else.

    The check is about a node the deck constrains twice to two *different*
    values; two outlets constrain it twice to the same one, which the deck says
    unambiguously however CalculiX resolves it.
    """
    import cfd_calculix

    mesh = _one_tetrahedron()
    driven = [("INLET", [1], {"load": 1.0})]
    outlet = [("OUT_A", [2, 3], {}), ("OUT_B", [3, 4], {})]

    lines = cfd_calculix._deck(mesh, [], driven, outlet, {}, 0.2)
    assert any(line.startswith("OUT_A, 8, 8,") for line in lines)
    assert any(line.startswith("OUT_B, 8, 8,") for line in lines)


def test_ports_that_share_no_nodes_still_write_a_deck():
    """The check is about overlap, not about having two ports."""
    import cfd_calculix

    mesh = _one_tetrahedron()
    driven = [("INLET", [1, 2], {"load": 1.0})]
    outlet = [("OUTLET", [3, 4], {})]

    lines = cfd_calculix._deck(mesh, [], driven, outlet, {}, 0.2)
    assert any(line.startswith("INLET, 8, 8,") for line in lines)
    assert any(line.startswith("OUTLET, 8, 8,") for line in lines)


def test_a_node_set_wraps_at_sixteen_entries():
    """CalculiX's own limit. A 17th entry on one line is a parse error there."""
    lines = ccx.deck_nset("PORT0", list(range(1, 40)))
    assert lines[0] == "*NSET, NSET=PORT0"
    for line in lines[1:]:
        assert len(line.split(",")) <= 16
    # And nothing is lost in the wrapping.
    written = [int(value) for line in lines[1:] for value in line.split(",")]
    assert written == list(range(1, 40))


# --------------------------------------------------------------------------- #
# The results                                                                 #
# --------------------------------------------------------------------------- #


def test_von_mises_of_a_hydrostatic_stress_is_zero():
    """Equal pressure in all three directions distorts nothing."""
    assert ccx.von_mises([100.0, 100.0, 100.0, 0.0, 0.0, 0.0]) == pytest.approx(0.0)


def test_von_mises_of_uniaxial_tension_is_the_stress():
    assert ccx.von_mises([250.0, 0.0, 0.0, 0.0, 0.0, 0.0]) == pytest.approx(250.0)


def test_von_mises_of_pure_shear():
    """sqrt(3) times the shear stress, which is the textbook value."""
    assert ccx.von_mises([0.0, 0.0, 0.0, 100.0, 0.0, 0.0]) == pytest.approx(100.0 * 3**0.5)


def test_von_mises_tolerates_a_short_tensor():
    """A block that came back with fewer components than expected."""
    assert ccx.von_mises([250.0]) == pytest.approx(250.0)


def _frd_value(number):
    """One E12.5 field, the way CalculiX's Fortran writes it.

    Twelve columns exactly: a sign or a space, then `0.` and five digits, then
    the exponent. This is what makes the fixed-column read necessary -- a
    negative value fills the field, so two of them in a row touch.
    """
    if number == 0.0:
        return " 0.00000E+00"
    import math

    exponent = math.floor(math.log10(abs(number))) + 1
    digits = round(abs(number) / (10.0**exponent) * 1e5)
    if digits >= 100000:
        # The rounding carried: 0.99999995 rounds to 1.00000, which is not a
        # normalized mantissa. Fortran renormalizes rather than widening the
        # field, and so must this -- a 13-column field is not what CalculiX
        # writes, and a fixture that produced one would be testing the parser
        # against a format nothing emits.
        digits //= 10
        exponent += 1
    return "%s0.%05dE%+03d" % ("-" if number < 0 else " ", digits, exponent)


def _frd_node(node, values):
    """One `-1` record: (1X,'-1',I10,6E12.5)."""
    return " -1%10d%s\n" % (node, "".join(_frd_value(value) for value in values))


def _frd_block(name, components, rows):
    """One result block, header and all."""
    text = " -4  %-8s%5d%5d\n" % (name, components, 1)
    for index in range(components):
        text += " -5  %-8s%5d%5d%5d%5d\n" % ("C%d" % (index + 1), 1, 2, index + 1, 0)
    for node, values in rows:
        text += _frd_node(node, values)
    return text + " -3\n"


# One step of a `.frd` file, in the fixed columns CalculiX writes. The format is
# documented in the CalculiX manual: `-4` opens a block and names it, `-5` names
# its components, `-1` carries one node's values, `-3` closes it.
FRD = _frd_block("DISP", 3, [(1, [1e-4, 2e-4, 3e-4]), (2, [4e-4, 5e-4, 6e-4])]) + _frd_block(
    "STRESS", 6, [(1, [1e8, 0, 0, 0, 0, 0]), (2, [2e8, 0, 0, 0, 0, 0])]
)


@pytest.mark.parametrize(
    "number",
    [0.0, 1.0, -1.0, 1e-4, -1e-4, 2e8, -2e8, 9.99999e-9, 1e-99, -1.23456e77],
)
def test_the_fixture_writes_exactly_twelve_columns(number):
    """The fixture is only worth testing against if it is the real format.

    E12.5 is twelve columns whatever the value, and it is the *width* that the
    parser depends on -- so a fixture that quietly wrote thirteen would prove
    nothing about a real `.frd`.
    """
    field = _frd_value(number)
    assert len(field) == 12, repr(field)
    assert float(field) == pytest.approx(number, rel=1e-4, abs=1e-100)


def test_read_frd_reads_the_blocks_it_was_asked_for(tmp_path):
    path = tmp_path / "job.frd"
    path.write_text(FRD)
    fields = ccx.read_frd(str(path), {"DISP": 3, "STRESS": 6})

    assert fields["DISP"][1] == pytest.approx([1e-4, 2e-4, 3e-4])
    assert fields["DISP"][2] == pytest.approx([4e-4, 5e-4, 6e-4])
    assert fields["STRESS"][2][0] == pytest.approx(2e8)
    assert ccx.von_mises(fields["STRESS"][2]) == pytest.approx(2e8)


def test_read_frd_ignores_a_block_nobody_asked_about(tmp_path):
    path = tmp_path / "job.frd"
    path.write_text(FRD)
    fields = ccx.read_frd(str(path), {"DISP": 3})
    assert set(fields) == {"DISP"}


def test_read_frd_reads_values_that_run_together(tmp_path):
    """Two negative components fill their fields and touch, with no space.

    This is the case that rules out splitting the line on whitespace, and the
    reason the offsets in `calculix_common` are written down rather than
    guessed. `-0.10000E-03-0.20000E-03` is two numbers.
    """
    path = tmp_path / "job.frd"
    path.write_text(_frd_block("DISP", 3, [(7, [-1e-4, -2e-4, -3e-4])]))
    line = [row for row in path.read_text().splitlines() if row.startswith(" -1")][0]
    assert "E-03-0." in line, line  # they really do touch

    fields = ccx.read_frd(str(path), {"DISP": 3})
    assert fields["DISP"][7] == pytest.approx([-1e-4, -2e-4, -3e-4])


def test_read_frd_reads_a_node_number_that_fills_its_field(tmp_path):
    """I10 with no space in front of it, which a big model reaches."""
    path = tmp_path / "job.frd"
    path.write_text(_frd_block("DISP", 3, [(1234567890, [1.0, 2.0, 3.0])]))
    fields = ccx.read_frd(str(path), {"DISP": 3})
    assert fields["DISP"][1234567890] == pytest.approx([1.0, 2.0, 3.0])


def test_read_frd_keeps_the_last_step(tmp_path):
    """A transient run writes the block once per increment.

    What is wanted is the state it was marched to, so a later block replaces an
    earlier one rather than merging into it -- otherwise a node that stopped
    being reported would keep the value it had ten increments ago.
    """
    path = tmp_path / "job.frd"
    second = _frd_block("DISP", 3, [(1, [9e-4, 9e-4, 9e-4]), (2, [9e-4, 9e-4, 9e-4])])
    path.write_text(FRD + second)
    fields = ccx.read_frd(str(path), {"DISP": 3})
    assert fields["DISP"][1] == pytest.approx([9e-4, 9e-4, 9e-4])


def test_read_frd_reads_a_value_whose_exponent_took_the_e(tmp_path):
    """Fortran drops the 'E' of a three-digit exponent, and a diverged run writes exactly that."""
    path = tmp_path / "job.frd"
    path.write_text(
        "    1PSTEP                         1           1           1\n"
        "  100CL  101 0.100000000         3                     0    1           1\n"
        " -4  V3DF        4    1\n"
        " -1         1-0.29144+100 0.10000E+01 0.12345-120\n"
        " -3\n"
    )
    velocity = ccx.read_frd(str(path), {"V3DF": 3})["V3DF"][1]
    assert velocity == [pytest.approx(-0.29144e100), pytest.approx(1.0), pytest.approx(0.12345e-120)]


def test_a_field_that_is_not_a_number_is_still_refused():
    with pytest.raises(ValueError):
        ccx.frd_float("nonsense")


def test_what_calculix_said_when_it_stopped_is_its_error_and_the_lines_under_it():
    stdout = (
        " iteration 1\n"
        "\n"
        " *WARNING in e_c3d: nonpositive jacobian\n"
        " *ERROR in initialcfd: absolute temperature \n"
        "        is nearly zero; maybe absolute zero \n"
        "        was wrongly defined\n"
        "\n"
    )
    assert ccx.stopped_with(stdout) == (
        "*ERROR in initialcfd: absolute temperature\nis nearly zero; maybe absolute zero\nwas wrongly defined"
    )
    assert ccx.stopped_with(" *WARNING in e_c3d: nonpositive jacobian\n") == ""
    assert ccx.stopped_with(None) == ""


def test_an_error_calculix_recovered_from_is_not_a_run_that_stopped():
    """'increment is recalculated' is an '*ERROR' followed by more increments; a run that then finished answered."""
    stdout = (
        " *ERROR in con2phys: too many iterations\n"
        "        for node          75\n"
        "        increment is recalculated\n"
        "\n"
        " increment 4 attempt 2\n"
        "\n"
        " Job finished\n"
    )
    assert ccx.stopped_with(stdout) == ""


def test_a_run_that_stopped_with_an_error_is_a_failure_whatever_it_left_behind(monkeypatch, tmp_path):
    """ccx exits 0 after an '*ERROR', and a diverged run leaves a '.frd' of what it reached; neither is an answer."""

    def run(arguments, cwd, **_kwargs):
        (tmp_path / "job.frd").write_text(" -4  V3DF        4    1\n -1         1-0.29144+100\n -3\n")
        return subprocess.CompletedProcess(
            arguments, 0, stdout=" *ERROR in compdt; strongly decreasing time increment;\n", stderr=""
        )

    monkeypatch.setattr(ccx, "find_ccx", lambda: "ccx")
    monkeypatch.setattr(ccx.subprocess, "run", run)
    with pytest.raises(ccx.SolverFailed, match="strongly decreasing time increment"):
        ccx.run_ccx(["*NODE"], str(tmp_path))


def test_read_frd_of_a_file_with_nothing_in_it(tmp_path):
    """A run that produced a file and no results: reported as empty, not raised."""
    path = tmp_path / "job.frd"
    path.write_text("    1C\n 9999\n")
    assert ccx.read_frd(str(path), {"DISP": 3}) == {"DISP": {}}


# --------------------------------------------------------------------------- #
# The picture                                                                 #
# --------------------------------------------------------------------------- #


def test_colours_run_from_one_end_of_the_ramp_to_the_other():
    colours = ccx.colours_for([0.0, 0.5, 1.0])
    assert colours.shape == (3, 4)
    # Blue at the bottom, red at the top: the blue channel falls and the red
    # channel rises, which is what makes the picture readable at a glance.
    assert colours[0][2] > colours[-1][2]
    assert colours[-1][0] > colours[0][0]
    # Opaque throughout.
    assert list(colours[:, 3]) == [255, 255, 255]


def test_a_uniform_field_is_one_colour_rather_than_a_divide_by_zero():
    """An unloaded part, which is a legitimate answer and not a failure."""
    colours = ccx.colours_for([5.0, 5.0, 5.0])
    assert len({tuple(colour) for colour in colours}) == 1


def test_colours_are_clamped_to_the_range_they_were_given():
    """`low=0` is passed for stress and speed, neither of which goes negative.

    A value outside the range must land on the end of the ramp rather than
    indexing off it.
    """
    colours = ccx.colours_for([-10.0, 0.0, 100.0, 500.0], low=0.0, high=100.0)
    assert tuple(colours[0]) == tuple(colours[1])
    assert tuple(colours[2]) == tuple(colours[3])


def test_field_per_node_follows_the_node_order():
    mesh = _one_tetrahedron()
    field = ccx.field_per_node(mesh, {1: 10.0, 3: 30.0})
    # Node 2 and node 4 said nothing, so they take the default.
    assert list(field) == [10.0, 0.0, 30.0, 0.0]


def test_failed_is_the_shape_partcads_wrapper_expects():
    result = ccx.failed(ccx.SolverMissing("no ccx here"))
    assert result["success"] is False
    assert "no ccx here" in result["exception"]


# --------------------------------------------------------------------------- #
# The two entry points                                                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("module_name", ["fea_calculix", "cfd_calculix"])
def test_each_analysis_defines_the_entry_point_partcad_calls(module_name):
    """`process(path, request)` is the contract with `wrapper_export.py`."""
    import importlib

    module = importlib.import_module(module_name)
    assert callable(module.process)
    assert module.process.__code__.co_varnames[:2] == ("path", "request")


@pytest.mark.parametrize("module_name", ["fea_calculix", "cfd_calculix"])
def test_a_missing_shape_is_reported_rather_than_raised(module_name, tmp_path):
    """PartCAD's wrapper wants a dict back, not an exception."""
    import importlib

    module = importlib.import_module(module_name)
    result = module.process(str(tmp_path / "out.glb"), {})
    assert result["success"] is False
    assert "shape" in result["exception"].lower()


@pytest.mark.parametrize("module_name", ["fea_calculix", "cfd_calculix"])
def test_the_declared_parameters_are_all_numbers(module_name):
    """YAML 1.1 reads `2.5e8` as a string; `2.5e+8` as a number.

    Every parameter is coerced on the way in, so a string still works -- but a
    configuration should mean what it looks like it means, and this is what
    catches an exponent that lost its sign in an edit.
    """
    import yaml

    config = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "partcad.yaml")))
    analysis = module_name.split("_")[0]
    for name, value in config["cae"][analysis].items():
        # PartCAD's own keys, which describe the file type rather than parametrise
        # the analysis: they never reach the script (see `IMPLEMENTATION_KEYS` in
        # `partcad/output.py`) and none of them is a number.
        if name in (
            "desc",
            "path",
            "extension",
            "package",
            "dockerImage",
            "container",
            "pythonRequirements",
            "pythonVersion",
            "decode",
            # What the implementation reads of a part's section (see
            # `ANALYSIS_KEYS` in `partcad/output.py`), checked below.
            "reads",
            # What a run keeps for an export, by type (see `KEEPS_KEY` in
            # `partcad/output.py`), checked against `calculix_common.KEPT`.
            "keeps",
        ):
            continue
        assert isinstance(value, (int, float)), "%s: %r is not a number" % (name, value)


# What both scripts import beyond the standard library. Declared in
# `partcad.yaml` as `pythonRequirements` *and* carried by the image, which is
# the contract rather than a duplication: the image says where these run best,
# the requirements say how they run at all.
IMPORTS = ("gmsh", "numpy", "trimesh")


def test_every_file_type_names_the_image_it_runs_best_in():
    """`dockerImage` is a preference, and the pin has to be one that cannot move.

    `ccx` is a native executable and gmsh publishes no wheel for 64-bit ARM
    Linux, so the image is what lets this package work on a machine with
    nothing installed. It is not what lets it work at all -- that is the
    requirements below -- which is why a machine using conda or venv ignores
    this line entirely.
    """
    import yaml

    config = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "partcad.yaml")))
    for name, file_type in config["cae"].items():
        image = file_type.get("dockerImage")
        assert image, "%s names no image" % name
        # An immutable tag. A moving one would let the image and the code
        # expecting it drift apart with nothing to point at afterwards.
        assert ":" in image.rsplit("/", 1)[-1], "%s pins no tag: %s" % (name, image)
        assert not image.endswith((":latest", ":main", ":devel")), "%s pins a moving tag: %s" % (name, image)
        # No architecture. PartCAD appends one and falls back to the bare name,
        # so writing it here would pin the package to one machine.
        assert not image.endswith(("-amd64", "-arm64")), "%s pins one architecture: %s" % (name, image)


def test_the_pin_is_the_tag_this_repository_builds():
    """Two files name it, and a pin nobody published fails at the first analysis."""
    import subprocess

    import yaml

    here = os.path.dirname(__file__)
    built = subprocess.run([os.path.join(here, "image-tag.sh")], capture_output=True, text=True, check=True)
    config = yaml.safe_load(open(os.path.join(here, "partcad.yaml")))
    for name, file_type in config["cae"].items():
        assert file_type["dockerImage"].rsplit(":", 1)[1] == built.stdout.strip(), (
            "%s pins a tag this repository does not build; run ./image-tag.sh" % name
        )


def test_the_workflow_and_the_dockerfile_name_one_base_image():
    """The build reads the base image as a control, so it has to be the same one.

    Before it decides a content tag is unpublished, the workflow inspects the
    base image to prove the registry answered at all -- which only distinguishes
    "absent" from "unreachable" if that is the image this actually builds
    `FROM`. Two files naming it is two chances for one to move; the Dockerfile
    is the one that decides.
    """
    import re

    here = os.path.dirname(__file__)
    dockerfile = open(os.path.join(here, "Dockerfile")).read()
    workflow = open(os.path.join(here, ".github", "workflows", "image.yml")).read()

    built_from = re.search(r"^FROM\s+(\S+?):", dockerfile, re.MULTILINE)
    assert built_from, "the Dockerfile names no base image"
    inspected = re.search(r"^\s*BASE_IMAGE:\s*(\S+)\s*$", workflow, re.MULTILINE)
    assert inspected, "the workflow names no BASE_IMAGE"

    assert built_from.group(1) == inspected.group(1), "the Dockerfile builds FROM %s but the workflow probes %s" % (
        built_from.group(1),
        inspected.group(1),
    )


def test_the_scripts_declare_everything_they_import():
    """An import nothing installs is one that only works inside the image.

    Which is the failure this contract exists to prevent: a package that runs
    for whoever has Docker and fails for everyone else, without saying so.
    """
    here = os.path.dirname(__file__)
    import yaml

    config = yaml.safe_load(open(os.path.join(here, "partcad.yaml")))
    declared = " ".join(config["pythonRequirements"])

    source = "".join(
        open(os.path.join(here, name)).read() for name in ("calculix_common.py", "fea_calculix.py", "cfd_calculix.py")
    )
    imported = set(re.findall(r"^\s*import (\w+)", source, re.MULTILINE))
    imported |= set(re.findall(r"^\s*from (\w+) import", source, re.MULTILINE))
    # PartCAD's own, in its wrappers, which every sandbox it runs a script in
    # has on its path: the release the 'partcad:' floor names, not pip's.
    stdlib = set(sys.stdlib_module_names) | {"calculix_common", "cae_support"}

    for module in sorted(imported - stdlib):
        assert module in IMPORTS, "%s is imported but is not one of this package's dependencies" % module
        assert module in declared, "%s is imported but not declared in pythonRequirements" % module


def test_every_declared_file_type_has_its_script_on_disk():
    import yaml

    here = os.path.dirname(__file__)
    config = yaml.safe_load(open(os.path.join(here, "partcad.yaml")))
    for name, file_type in config["cae"].items():
        assert os.path.isfile(os.path.join(here, file_type["path"])), name
        # PartCAD has no default extension for a `cae:` type and will refuse one
        # that does not state it.
        assert file_type.get("extension"), name


# --------------------------------------------------------------------------- #
# A load with a direction, and the part's own gravity                         #
# --------------------------------------------------------------------------- #


def _step(loaded_record, request):
    """The step of a deck holding one fixed port and one loaded port of two nodes each."""
    import fea_calculix

    lines = fea_calculix._deck(
        _two_tetrahedra(), [("FIX0", [1, 2], {"fix": True})], [("LOAD0", [3, 4], loaded_record)], request
    )
    return lines[lines.index("*STEP") :]


def test_a_load_stated_as_a_magnitude_is_applied_straight_down():
    """What every part that states no direction has always been analysed under."""
    step = _step({"load": 10.0}, {"self_weight": False})
    assert step[step.index("*CLOAD") + 1 :][:1] == ["LOAD0, 3, -5"]
    assert "*DLOAD" not in step


def test_a_load_with_a_direction_is_applied_along_it_in_the_parts_frame():
    """Each component spread over the port's nodes, as the magnitude always was; a component of nought is left out."""
    step = _step({"load": 5.0, "force": [3.0, 0.0, -4.0]}, {"self_weight": False})
    cload = step.index("*CLOAD")
    assert step[cload + 1 : cload + 3] == ["LOAD0, 1, 1.5", "LOAD0, 3, -2"]
    assert not any(line.startswith("LOAD0, 2,") for line in step)


def test_a_load_is_shared_by_the_surface_each_node_stands_for():
    """A third of every surface triangle near the port, to each of its corners.

    Not a share per node: that loads a node inside the material like one on
    the surface, and a row of nodes a mesher packed along a curve as hard as a
    whole patch -- which on a worm gear's tooth read as a third more peak stress
    from nothing but where the nodes fell.
    """
    tetrahedron = _one_tetrahedron()
    # Three faces of 50 mm^2 meet at node 1; each other node has two of them and
    # the slanted face, 50 sqrt(3).
    slanted = 50.0 * 3**0.5
    total = 150.0 + slanted
    shares = tetrahedron.surface_shares([2.5, 2.5, 2.5], 100.0)
    assert shares[1] == pytest.approx(50.0 / total)
    for node in (2, 3, 4):
        assert shares[node] == pytest.approx((100.0 + slanted) / 3.0 / total)
    # Within a millimetre of the bottom face's centroid, that face alone.
    bottom = [10.0 / 3, 10.0 / 3, 0.0]
    assert tetrahedron.surface_shares(bottom, 1.0) == pytest.approx({1: 1 / 3, 2: 1 / 3, 3: 1 / 3})
    # And nowhere near the surface, nothing.
    assert tetrahedron.surface_shares([50.0, 50.0, 50.0], 1.0) == {}

    import fea_calculix

    lines = fea_calculix._deck(
        tetrahedron,
        [("FIX0", [4], {"fix": True})],
        [("LOAD0", [1, 2, 3], {"load": 9.0, "location": [bottom, [0, 0, 1], 0]})],
        {"self_weight": False, "port_radius": 0.1},
    )
    cload = lines.index("*CLOAD")
    assert lines[cload + 1 : cload + 4] == ["1, 3, -3", "2, 3, -3", "3, 3, -3"]


def test_on_second_order_elements_a_load_is_on_the_mid_side_nodes():
    """A six-node triangle's consistent load under a uniform traction: a third to each middle, none to a corner.

    On the corners it would stand on a few nodes, as a point load does, and the
    stress under each would be the mesh's rather than the part's.
    """
    corners = np.array([[0.0, 0.0, 0.0], [10.0, 0.0, 0.0], [0.0, 10.0, 0.0], [0.0, 0.0, 10.0]])
    # CalculiX's C3D10 order: the middles of 1-2, 2-3, 3-1, 1-4, 2-4, 3-4.
    edges = [(0, 1), (1, 2), (2, 0), (0, 3), (1, 3), (2, 3)]
    middles = np.array([(corners[a] + corners[b]) / 2 for a, b in edges])
    tetrahedron = ccx.Mesh(
        node_ids=np.arange(1, 11, dtype=np.int64),
        coordinates=np.vstack([corners, middles]),
        elements=[(1, list(range(1, 11)))],
        element_type="C3D10",
        extent=10.0,
    )
    shares = tetrahedron.surface_shares([10.0 / 3, 10.0 / 3, 0.0], 1.0)
    assert shares == pytest.approx({5: 1 / 3, 6: 1 / 3, 7: 1 / 3})


def test_the_part_is_weighed_along_minus_z_unless_it_states_its_own_gravity():
    assert "EALL, GRAV, 9.81, 0, 0, -1" in _step({"load": 1.0}, {})
    # Upside down, and accelerating a little sideways: weighed along what it said.
    step = _step({"load": 1.0}, {"gravity": [3.0, 0.0, 4.0]})
    assert "EALL, GRAV, 5, 0.6, 0, 0.8" in step
    # Which replaces 'self_weight' either way: stated weightless, it weighs nothing.
    assert "*DLOAD" not in _step({"load": 1.0}, {"gravity": [0.0, 0.0, 0.0], "self_weight": True})
    assert "EALL, GRAV, 9.81, 0, 1, 0" in _step({"load": 1.0}, {"gravity": [0, 9.81, 0], "self_weight": False})


def test_the_fea_file_type_says_it_reads_a_direction_and_a_gravity():
    """What PartCAD checks before handing either over (`partcad.cae.READS`)."""
    import yaml

    config = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "partcad.yaml")))
    assert sorted(config["cae"]["fea"]["reads"]) == ["force", "gravity"]
    # The flow solver reads neither, and says nothing, so a direction is refused for it.
    assert "reads" not in config["cae"]["cfd"]


def test_second_order_elements_are_meshed_with_straight_edges(monkeypatch):
    """Mid-side nodes moved out onto a tight curve fold an element inside out, and CalculiX writes no stresses.

    Which is what a worm gear's teeth did: "nonpositive jacobian" in a few
    dozen elements, and no answer at all. The mesher is stood in for, so this
    needs no gmsh: what is checked is what it is asked for.
    """
    asked = {}

    class Gmsh:
        class option:
            @staticmethod
            def setNumber(name, value):
                asked[name] = value

        class model:
            @staticmethod
            def add(name):
                pass

            class occ:
                @staticmethod
                def importShapes(path):
                    pass

                @staticmethod
                def synchronize():
                    pass

            class mesh:
                @staticmethod
                def generate(dimension):
                    asked["generated"] = dimension

                @staticmethod
                def getNodes():
                    return [1, 2, 3, 4], [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1], None

        @staticmethod
        def initialize():
            pass

        @staticmethod
        def finalize():
            pass

    monkeypatch.setattr(ccx, "_gmsh", lambda: Gmsh)
    monkeypatch.setattr(ccx, "_write_step", lambda shape, path: None)
    monkeypatch.setattr(ccx, "_extent", lambda gmsh: 10.0)
    monkeypatch.setattr(ccx, "_tetrahedra", lambda gmsh, order: ("C3D10", [(1, [1, 2, 3, 4])]))

    ccx.mesh_shape(object(), 0.05, 2)

    assert asked["Mesh.ElementOrder"] == 2
    assert asked["Mesh.SecondOrderLinear"] == 1
    assert asked["generated"] == 3


# --------------------------------------------------------------------------- #
# What the colours stand for                                                  #
# --------------------------------------------------------------------------- #


def test_the_allowable_is_the_yield_strength_over_the_safety_factor():
    import fea_calculix

    assert fea_calculix._allowable({"yield_strength": 3.0e8, "safety_factor": 2.0}) == pytest.approx(1.5e8)
    # The defaults: steel's 250 MPa at 1.5.
    assert fea_calculix._allowable({}) == pytest.approx(2.5e8 / 1.5)


def test_by_default_the_colours_run_to_the_runs_own_peak():
    """The picture this implementation has always drawn."""
    import fea_calculix

    assert fea_calculix._top({"yield_strength": 5.0e7}) is None
    assert fea_calculix._top({"yield_strength": 5.0e7, "scale_to_allowable": False}) is None
    assert fea_calculix._top({"yield_strength": 5.0e7, "scale_to_allowable": "false"}) is None


@pytest.mark.parametrize("flag", [True, "true", "yes", 1])
def test_scaled_to_the_allowable_the_top_of_the_ramp_is_the_allowable(flag):
    import fea_calculix

    request = {"yield_strength": 5.0e7, "safety_factor": 1.25, "scale_to_allowable": flag}
    assert fea_calculix._top(request) == pytest.approx(4.0e7)


def test_scaled_to_the_allowable_a_stronger_material_looks_cooler():
    """The same stresses, one part of PLA and one of steel: no longer one picture."""
    import fea_calculix

    field = [0.0, 1.0e7, 2.0e7]
    pla = ccx.colours_for(field, low=0.0, high=fea_calculix._top({"yield_strength": 5.0e7, "scale_to_allowable": True}))
    steel = ccx.colours_for(
        field, low=0.0, high=fea_calculix._top({"yield_strength": 2.5e8, "scale_to_allowable": True})
    )
    # The most stressed node is redder in PLA than in steel ...
    assert pla[-1][0] > steel[-1][0]
    # ... and against its own peak, both would have been the same red.
    assert tuple(ccx.colours_for(field, low=0.0)[-1]) == tuple(ccx.colours_for([0.0, 5.0, 10.0], low=0.0)[-1])


def test_the_scale_is_declared_off_so_the_picture_does_not_change_under_anyone():
    import yaml

    config = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "partcad.yaml")))
    assert config["cae"]["fea"]["scale_to_allowable"] is False


def test_the_summary_gives_the_peak_as_a_share_of_the_allowable():
    import fea_calculix

    line = fea_calculix._summary(1.0e8, 0.5, 1234, {"yield_strength": 3.0e8, "safety_factor": 1.5})
    assert "50% of the allowable 200 MPa" in line
    assert "1234 elements" in line


def test_a_yield_strength_of_nought_is_said_rather_than_divided_by():
    """The summary is said after the solve: a ZeroDivisionError there would lose the run."""
    import fea_calculix

    line = fea_calculix._summary(1.0e8, 0.5, 1234, {"yield_strength": 0})
    assert "not positive" in line
    # Nothing to scale the colours against: the run's own peak, not one colour.
    assert fea_calculix._top({"yield_strength": 0, "scale_to_allowable": True}) is None


# --------------------------------------------------------------------------- #
# What a part's 'validation:' reads                                           #
# --------------------------------------------------------------------------- #


def test_the_measurements_are_partcads_names_in_partcads_units():
    """N, mm and MPa: the stress leaves the Pa the deck works in, and the reaction is a magnitude."""
    import fea_calculix

    measured = fea_calculix._measurements(5.83e7, 0.1655, [3.0, 0.0, -4.0])
    assert measured == {
        "peak_von_mises": pytest.approx(58.3),
        "peak_displacement": pytest.approx(0.1655),
        "reaction": pytest.approx(5.0),
    }


def test_the_deck_asks_for_the_reactions_beside_the_displacements():
    """'RF', which CalculiX writes out as the 'FORC' block that '_reaction' reads."""
    step = _step({"load": 10.0}, {"self_weight": False})
    assert step[step.index("*NODE FILE") + 1] == "U, RF"


# What CalculiX 2.21 writes for a bar of two bricks, held at nodes 1 to 4 and
# pulled at nodes 9 to 12 by (1, 0, -2.5) N each: the force *at* every node, so
# the loaded ones carry their load, the free ones nothing, and the held ones
# what holds the bar -- which balances the (4, 0, -10) N it carries.
FORC = _frd_block(
    "FORC",
    3,
    [
        (1, [-0.214660, 0.0266088, -1.5]),
        (2, [-1.78534, 1.54407, 6.5]),
        (3, [-1.78534, -1.54407, 6.5]),
        (4, [-0.214660, -0.0266088, -1.5]),
        (5, [4.7e-15, 1.0e-15, -3.4e-15]),
        (9, [1.0, 0.0, -2.5]),
        (10, [1.0, 0.0, -2.5]),
        (11, [1.0, 0.0, -2.5]),
        (12, [1.0, 0.0, -2.5]),
    ],
)


def test_the_reaction_is_what_the_held_nodes_carry_and_balances_the_load(tmp_path):
    import fea_calculix

    path = tmp_path / "job.frd"
    path.write_text(FORC)
    forces = ccx.read_frd(str(path), {"FORC": 3})["FORC"]
    held = [("FIX0", [1, 2], {"fix": True}), ("FIX1", [3, 4], {"fix": True})]
    assert fea_calculix._reaction(forces, held) == pytest.approx([-4.0, 0.0, 10.0], abs=1e-4)


def test_a_node_two_fixtures_share_is_counted_once(tmp_path):
    """Two ports close together reach some of the same nodes; the force at one is not held twice."""
    import fea_calculix

    path = tmp_path / "job.frd"
    path.write_text(FORC)
    forces = ccx.read_frd(str(path), {"FORC": 3})["FORC"]
    overlapping = [("FIX0", [1, 2, 3], {"fix": True}), ("FIX1", [2, 3, 4], {"fix": True})]
    assert fea_calculix._reaction(forces, overlapping) == pytest.approx([-4.0, 0.0, 10.0], abs=1e-4)
    # A node CalculiX wrote nothing for -- a run that did not get that far -- adds nothing.
    assert fea_calculix._reaction({}, overlapping) == [0.0, 0.0, 0.0]


@pytest.mark.parametrize(
    "request_, peak_stress, peak_displacement, limit",
    [
        ({"yield_strength": 2.5e8}, 3.0e8, 0.1, "yield_strength"),
        ({"yield_strength": 2.5e8, "safety_factor": 1.5}, 2.0e8, 0.1, "safety_factor"),
        ({"max_displacement": 0.5}, 1.0e6, 0.6, "max_displacement"),
    ],
)
@needs_partcad
def test_every_finding_of_a_threshold_names_it(request_, peak_stress, peak_displacement, limit):
    """What lets a part's own 'validation:' replace it: PartCAD does not fail a validated part over a 'limit'."""
    import fea_calculix

    findings = fea_calculix._verdict(peak_stress, peak_displacement, request_)
    assert [finding["limit"] for finding in findings] == [limit]


@needs_partcad
def test_a_flow_threshold_s_finding_names_it_too():
    import cfd_calculix

    findings = cfd_calculix._verdict(80.0, 9000.0, {"max_velocity": 50, "max_pressure_drop": 5000})
    assert [finding["limit"] for finding in findings] == ["max_velocity", "max_pressure_drop"]


def test_a_bar_pulled_at_one_end_is_held_with_what_it_carries(tmp_path):
    """End to end, where there is a solver and a mesher: the reaction balances the load, by equilibrium.

    The one measurement with an answer known in closed form whatever the mesh
    is: weightless, the fixture holds the bar with exactly the 100 N it carries.
    """
    pytest.importorskip("gmsh")
    bd = pytest.importorskip("build123d")
    try:
        ccx.find_ccx()
    except ccx.SolverMissing:
        pytest.skip("no CalculiX here")
    import fea_calculix

    result = fea_calculix.process(
        str(tmp_path / "bar.fea.glb"),
        {
            "analysis": "fea",
            "wrapped": bd.Box(40, 10, 10).moved(bd.Location((20, 0, 0))),
            "mesh_size": 0.1,
            "mesh_order": 2,
            "port_radius": 0.05,
            "self_weight": False,
            "boundary": [
                {"fix": True, "port": "held", "location": [[0, 0, 0], [-1, 0, 0], 0]},
                {"load": 100.0, "port": "pulled", "location": [[40, 0, 5], [0, 0, 1], 0]},
            ],
        },
    )
    assert result["success"], result.get("exception")
    measured = result["measurements"]
    assert measured["reaction"] == pytest.approx(100.0, rel=1e-3)
    assert measured["peak_von_mises"] > 0
    assert measured["peak_displacement"] > 0
    # The summary says the same numbers.
    assert "%.3g MPa" % measured["peak_von_mises"] in result["notes"][0]


# --------------------------------------------------------------------------- #
# Colours a viewer blends correctly                                           #
# --------------------------------------------------------------------------- #


def test_split_at_levels_leaves_every_piece_inside_one_stretch_of_the_ramp():
    """What makes blending the corners' colours the colour of the blended value."""
    points = [(0, 0, 0), (2, 0, 0), (0, 2, 0)]
    values = [0.0, 8.0, 3.0]
    levels = [0, 1, 2, 3, 4]
    out_points, out_triangles, out_values = ccx.split_at_levels(points, [(0, 1, 2)], values, levels)
    assert out_points[:3] == [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 2.0, 0.0)]
    area = 0.0
    for triangle in out_triangles:
        corner = [out_values[k] for k in triangle]
        assert max(corner) - min(corner) <= 1 + 1e-9 or min(corner) >= levels[-1] - 1e-9, corner
        (ax, ay, _), (bx, by, _), (cx, cy, _) = (out_points[k] for k in triangle)
        signed = (bx - ax) * (cy - ay) - (cx - ax) * (by - ay)
        # The winding is the original's: the PartCAD Viewer draws a result front-side only.
        assert signed >= -1e-12
        area += signed / 2
    assert area == pytest.approx(2.0)
    for point, value in zip(out_points[3:], out_values[3:]):
        assert value in levels
        assert 4.0 * point[0] + 1.5 * point[1] == pytest.approx(value)


def test_two_triangles_sharing_an_edge_share_the_points_cut_on_it():
    """Otherwise the surface opens a crack along every cut."""
    points = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0)]
    values = [0.0, 2.0, 0.0, 2.0]
    _, triangles, out_values = ccx.split_at_levels(points, [(0, 1, 2), (1, 3, 2)], values, [1.0])
    assert len(out_values) == 4 + 3
    assert len(triangles) > 2


def _written(tmp_path, coordinates, triangles, values, **scale):
    """What `write_glb` wrote, read back: points (mm, Z-up again) and the colour of each."""
    trimesh = pytest.importorskip("trimesh")
    path = tmp_path / "result.glb"
    ccx.write_glb(str(path), coordinates, triangles, values, **scale)
    mesh = trimesh.load(str(path), force="mesh", process=False)
    vertices = np.asarray(mesh.vertices) * ccx.MM_PER_M
    # Y-up back to Z-up: (x, y, z) -> (x, -z, y).
    points = np.column_stack((vertices[:, 0], -vertices[:, 2], vertices[:, 1]))
    return points, np.asarray(mesh.faces), np.asarray(mesh.visual.vertex_colors)[:, :3]


def test_an_overloaded_region_is_drawn_red_out_to_where_it_is_overloaded(tmp_path):
    """The case a straight blend got wrong: an edge from nothing to twice the top of the scale.

    Halfway along, the field is at the top of the scale. Blended between a blue
    corner and a red one, that point was the middle of the ramp; drawn now, the
    edge is cut there, and everything past it is red.
    """
    points, faces, colours = _written(
        tmp_path, [(0, 0, 0), (1, 0, 0), (0, 1, 0)], [(0, 1, 2)], [0.0, 2.0, 0.0], low=0.0, high=1.0
    )
    red = tuple(ccx.colours_for([1.0], low=0.0, high=1.0)[0][:3])
    halfway = [k for k, (x, y, _) in enumerate(points) if abs(x - 0.5) < 1e-6 and abs(y) < 1e-6]
    assert halfway and all(tuple(colours[k]) == red for k in halfway)
    beyond = [face for face in faces if min(points[k][0] for k in face) >= 0.5 - 1e-6]
    assert beyond and all(tuple(colours[k]) == red for face in beyond for k in face)
    # Every triangle is inside one stretch of the ramp, or wholly past its top.
    stretch = 1.0 / (len(ccx._RAMP) - 1)
    for face in faces:
        corner = [2 * points[k][0] for k in face]
        assert max(corner) - min(corner) <= stretch + 1e-6 or min(corner) >= 1.0 - 1e-6, corner


def test_a_uniform_field_is_drawn_uncut(tmp_path):
    points, faces, colours = _written(tmp_path, [(0, 0, 0), (1, 0, 0), (0, 1, 0)], [(0, 1, 2)], [5.0, 5.0, 5.0])
    assert len(points) == 3 and len(faces) == 1 and len({tuple(c) for c in colours}) == 1


# --------------------------------------------------------------------------- #
# What a section is cut from                                                  #
# --------------------------------------------------------------------------- #


def _glb(path):
    """A binary glTF's JSON document and binary chunk."""
    import json
    import struct

    data = path.read_bytes()
    assert data[:4] == b"glTF"
    chunks, offset = {}, 12
    while offset + 8 <= len(data):
        length, kind = struct.unpack_from("<I4s", data, offset)
        chunks[kind] = data[offset + 8 : offset + 8 + length]
        offset += 8 + length
    return json.loads(chunks[b"JSON"]), chunks[b"BIN\0"]


def _array(document, binary, index, dtype):
    """One accessor's array, an element a row."""
    accessor = document["accessors"][index]
    view = document["bufferViews"][accessor["bufferView"]]
    width = {"SCALAR": 1, "VEC3": 3, "VEC4": 4}[accessor["type"]]
    assert view.get("byteStride", np.dtype(dtype).itemsize * width) == np.dtype(dtype).itemsize * width
    offset = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    return np.frombuffer(binary, dtype=dtype, count=accessor["count"] * width, offset=offset).reshape(-1, width)


def _stack(tmp_path, cells=None):
    """Two tetrahedra stacked along Z, written with a field linear in Z - and their volume, or 'cells'."""
    mesh = _two_tetrahedra()
    values = 100.0 * mesh.coordinates[:, 2]
    # Not where '_written' writes: a test compares the two.
    path = tmp_path / "with-volume.glb"
    ccx.write_glb(
        str(path),
        mesh.coordinates,
        mesh.surface_triangles(),
        values,
        low=0.0,
        high=500.0,
        cells=mesh.corner_cells() if cells is None else cells,
    )
    return mesh, values, path


def test_corner_cells_are_each_element_s_corners_in_the_order_of_the_coordinates():
    assert _two_tetrahedra().corner_cells().tolist() == [[0, 1, 2, 3], [0, 1, 2, 4]]
    # A second-order element's mid-side nodes are not corners of a cell.
    quadratic = ccx.Mesh(
        node_ids=np.arange(11, 21, dtype=np.int64),
        coordinates=np.zeros((10, 3)),
        elements=[(1, list(range(11, 21)))],
        element_type="C3D10",
        extent=10.0,
    )
    assert quadratic.corner_cells().tolist() == [[0, 1, 2, 3]]


def test_a_result_keeps_the_volume_its_surface_is_the_outside_of(tmp_path):
    """Where PartCAD's `cae_section` looks for it, laid out as its `cae_support` writes it."""
    pytest.importorskip("trimesh")
    mesh, values, path = _stack(tmp_path)
    document, binary = _glb(path)

    primitive = document["meshes"][0]["primitives"][0]
    said = primitive["extras"][ccx.EXTRAS_KEY]
    assert said["field"] == {"low": 0.0, "high": 500.0}
    volume = said["volume"]
    assert volume["corners"] == 4 and volume["points"] == 5
    # Last among the accessors and last in the file: PartCAD takes them off the
    # end to send the surface alone.
    accessors, views = len(document["accessors"]), len(document["bufferViews"])
    assert (volume["values"], volume["cells"]) == (accessors - 2, accessors - 1)
    assert [document["accessors"][k]["bufferView"] for k in (accessors - 2, accessors - 1)] == [views - 2, views - 1]
    assert document["buffers"][0]["byteLength"] <= len(binary)

    # A value for every point drawn: the mesh's own first, in order, then the
    # ones cutting the surface at the ramp's levels added.
    positions = _array(document, binary, primitive["attributes"]["POSITION"], "<f4")
    kept = _array(document, binary, volume["values"], "<f4")[:, 0]
    assert len(kept) == len(positions) > 5
    expected = np.column_stack((mesh.coordinates[:, 0], mesh.coordinates[:, 2], -mesh.coordinates[:, 1]))
    np.testing.assert_allclose(positions[:5] * ccx.MM_PER_M, expected, atol=1e-4)
    # The field is linear in Z, which a drawn point's Y is.
    np.testing.assert_allclose(kept, 100.0 * positions[:, 1] * ccx.MM_PER_M, atol=1e-3)
    assert _array(document, binary, volume["cells"], "<u4").ravel().tolist() == [0, 1, 2, 3, 0, 1, 2, 4]


def test_the_volume_leaves_the_surface_as_it_was_drawn(tmp_path):
    trimesh = pytest.importorskip("trimesh")
    mesh, values, path = _stack(tmp_path)
    points, faces, colours = _written(tmp_path, mesh.coordinates, mesh.surface_triangles(), values, low=0.0, high=500.0)
    # The file that keeps the volume, beside the one written without it.
    assert path.name != "result.glb" and path.read_bytes() != (tmp_path / "result.glb").read_bytes()
    drawn = trimesh.load(str(path), force="mesh", process=False)
    # Y-up again, as both were written.
    np.testing.assert_allclose(
        np.asarray(drawn.vertices) * ccx.MM_PER_M,
        np.column_stack((points[:, 0], points[:, 2], -points[:, 1])),
        atol=1e-4,
    )
    assert np.asarray(drawn.faces).tolist() == faces.tolist()
    assert np.asarray(drawn.visual.vertex_colors)[:, :3].tolist() == colours.tolist()


def test_a_volume_that_does_not_fit_is_left_out_rather_than_failing_the_analysis(tmp_path, capsys):
    pytest.importorskip("trimesh")
    _, _, path = _stack(tmp_path, cells=np.array([[0, 1, 2, 99]]))
    document, _ = _glb(path)
    assert "volume" not in document["meshes"][0]["primitives"][0].get("extras", {}).get(ccx.EXTRAS_KEY, {})
    assert "without its volume" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# PartCAD's verdicts, which are this package's (stage 3 part B)               #
# --------------------------------------------------------------------------- #

# What this package wrote before it moved onto PartCAD's verdicts: each finding's
# severity, sentence, 'where' and 'limit', which PartCAD's have to say as they were.
_AS_IT_WROTE = [
    (
        "fea",
        (3.0e8, 0.1, {"yield_strength": 2.5e8, "safety_factor": 1.5}),
        [
            (
                "error",
                "The part yields under this load: peak stress 300 MPa against a yield strength of 250 MPa.",
                "peak von Mises stress",
                "yield_strength",
            )
        ],
    ),
    (
        "fea",
        (2.0e8, 0.1, {"yield_strength": 2.5e8, "safety_factor": 1.5}),
        [
            (
                "warning",
                "The part does not reach the safety factor of 1.50: peak stress 200 MPa against an allowable 167 MPa.",
                "peak von Mises stress",
                "safety_factor",
            )
        ],
    ),
    (
        "fea",
        (1.0e6, 0.6, {"max_displacement": 0.5}),
        [
            (
                "warning",
                "The part moves 0.6 mm under this load, past the 0.5 mm it is allowed.",
                "peak displacement",
                "max_displacement",
            )
        ],
    ),
    ("fea", (1.0e8, 0.4, {"yield_strength": 2.5e8, "safety_factor": 1.5, "max_displacement": 0.5}), []),
    (
        "cfd",
        (80.0, 9000.0, {"max_velocity": 50, "max_pressure_drop": 5000}),
        [
            (
                "warning",
                "The flow reaches 80 m/s, past the 50 m/s this geometry is meant to hold.",
                "peak velocity",
                "max_velocity",
            ),
            (
                "warning",
                "The pressure drop across the part is 9e+03 Pa, past the 5e+03 Pa allowed.",
                "pressure drop",
                "max_pressure_drop",
            ),
        ],
    ),
    ("cfd", (10.0, 100.0, {"max_velocity": 50, "max_pressure_drop": 5000}), []),
]


@needs_partcad
@pytest.mark.parametrize("analysis, numbers, written", _AS_IT_WROTE)
def test_partcad_s_verdicts_say_what_this_package_did(analysis, numbers, written):
    import cfd_calculix
    import fea_calculix

    findings = (fea_calculix if analysis == "fea" else cfd_calculix)._verdict(*numbers)
    assert [(f["severity"], f["message"], f["where"], f["limit"]) for f in findings] == written
    # With the numbers that decided each, which this package did not write.
    for finding in findings:
        assert finding["kind"] and "threshold" in finding


@needs_partcad
def test_a_port_near_no_material_is_said_as_this_package_said_it():
    found = ccx.nothing_near({"port": "hook"})
    assert (found["severity"], found["message"], found["where"]) == (
        "warning",
        "The port is not near any material, so the condition on it did nothing. "
        "Check where the port is placed, or raise 'port_radius'.",
        "hook",
    )


@needs_partcad
@pytest.mark.parametrize("analysis", ["fea", "cfd"])
def test_a_peak_that_is_not_a_number_cannot_be_judged(analysis):
    """A deliberate change of verdict, made in every package as it moves onto PartCAD's: NaN passed every check."""
    import cfd_calculix
    import fea_calculix

    if analysis == "fea":
        findings = fea_calculix._verdict(float("nan"), 0.1, {"yield_strength": 2.5e8, "safety_factor": 1.5})
    else:
        findings = cfd_calculix._verdict(float("nan"), 1.0, {"max_velocity": 50, "max_pressure_drop": 5000})
    assert [f["severity"] for f in findings] == ["error"]
    assert "cannot be judged" in findings[0]["message"]


# --------------------------------------------------------------------------- #
# What a run keeps (stage 3 part B)                                           #
# --------------------------------------------------------------------------- #


def _a_run(work, name="job", written=(".inp", ".frd", ".dat", ".sta", ".log")):
    for extension in written:
        with open(os.path.join(work, name + extension), "w") as f:
            f.write("what ccx wrote as %s\n" % extension)


@needs_partcad
def test_a_run_keeps_what_calculix_read_and_wrote_by_type(tmp_path):
    work, record = tmp_path / "work", tmp_path / "record"
    work.mkdir()
    _a_run(str(work))

    kept = ccx.keep({"record": str(record)}, str(work))

    assert kept == ["frd", "inp", "log", "sta"]
    import json

    manifest = json.loads((record / "record.json").read_text())
    assert manifest["kept"] == {
        "inp": ["job.inp"],
        "frd": ["job.frd"],
        "sta": ["job.sta"],
        "log": ["job.log"],
    }
    for extension in (".inp", ".frd", ".sta", ".log"):
        assert (record / ("job" + extension)).read_bytes() == (work / ("job" + extension)).read_bytes()
    # ccx writes a '.dat' for every run, and it holds only what a print card
    # asks for, which neither deck has: always empty, so not a type kept.
    assert not (record / "job.dat").exists()


@needs_partcad
def test_without_a_record_nothing_is_kept(tmp_path):
    """Run outside PartCAD, or by one that asked for no record: the run is as it was."""
    _a_run(str(tmp_path))
    assert ccx.keep({}, str(tmp_path)) == []


def test_what_a_run_keeps_is_what_partcad_yaml_declares():
    """The types an export can ask for are known before anything runs: declared, and the very ones kept."""
    import yaml

    declared = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "partcad.yaml")))
    for analysis in ("fea", "cfd"):
        assert sorted(declared["cae"][analysis]["keeps"]) == sorted(kind for kind, _ in ccx.KEPT), analysis


def test_the_solver_s_log_is_written_beside_the_deck(tmp_path, monkeypatch):
    """What ccx printed, kept as 'log': a run that finished and one that stopped alike."""
    monkeypatch.setattr(ccx, "find_ccx", lambda: "ccx")

    class Finished:
        returncode = 0
        stdout = " Job finished\n"
        stderr = ""

    def run(command, cwd, **kwargs):
        with open(os.path.join(cwd, "job.frd"), "w") as f:
            f.write("results")
        return Finished()

    monkeypatch.setattr(ccx.subprocess, "run", run)
    ccx.run_ccx(["*NODE"], str(tmp_path))

    assert (tmp_path / "job.log").read_text() == " Job finished\n"


def test_partcad_floor_is_the_release_with_records_and_shared_verdicts():
    import yaml

    declared = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "partcad.yaml")))
    assert declared["partcad"] == ">=0.10.86"


# --------------------------------------------------------------------------- #
# Limits refused before anything is meshed (the review of part B)             #
# --------------------------------------------------------------------------- #


def _never_meshed(monkeypatch):
    def mesh_shape(*args, **kwargs):
        raise AssertionError("meshed a part whose limits were refused")

    monkeypatch.setattr(ccx, "mesh_shape", mesh_shape)


@pytest.mark.parametrize(
    "limits, named",
    [
        ({"yield_strength": None}, "'yield_strength' is None"),
        ({"safety_factor": "high"}, "'safety_factor' is 'high'"),
        ({"safety_factor": True}, "'safety_factor' is True"),
        ({"max_displacement": "a little"}, "'max_displacement' is 'a little'"),
        # S5 of the review: NaN passed, and every comparison with it says no - nothing was judged.
        ({"yield_strength": float("nan")}, "'yield_strength' is nan"),
        ({"yield_strength": "nan"}, "'yield_strength' is 'nan'"),
        ({"max_displacement": "NaN"}, "'max_displacement' is 'NaN'"),
    ],
)
def test_fea_refuses_a_limit_that_is_not_a_number_before_it_meshes(monkeypatch, tmp_path, limits, named):
    """PartCAD's verdicts take a null limit to mean none: 'yield_strength: null' judged nothing, silently.

    The package converted both itself before it moved onto them, and refused;
    it does again, once, up front -- a sentence naming the key, not a traceback
    after minutes of meshing and solving.
    """
    import fea_calculix

    _never_meshed(monkeypatch)
    result = fea_calculix.process(str(tmp_path / "part.fea.glb"), dict({"wrapped": object()}, **limits))

    assert result["success"] is False
    assert result["exception"].startswith(named + ", which is not a number: give a number, or leave ")


@pytest.mark.parametrize(
    "limits, said",
    [
        ({"safety_factor": 0}, "'safety_factor' is 0, which is not a number above 0: give a number, or leave "),
        ({"safety_factor": -1.5}, "'safety_factor' is -1.5, which is not a number above 0: give a number, or leave "),
        ({"safety_factor": "0"}, "'safety_factor' is '0', which is not a number above 0: give a number, or leave "),
        ({"yield_strength": "inf"}, "'yield_strength' is 'inf', which is not a finite number: give a number, or "),
    ],
)
def test_fea_refuses_a_safety_factor_of_nought_or_less_and_an_infinite_limit_before_it_meshes(
    monkeypatch, tmp_path, limits, said
):
    """S5: a safety factor of 0 or below is no factor a stress can be held to; it was divided by max(f, 1e-9)."""
    import fea_calculix

    _never_meshed(monkeypatch)
    result = fea_calculix.process(str(tmp_path / "part.fea.glb"), dict({"wrapped": object()}, **limits))

    assert result["success"] is False
    assert result["exception"].startswith(said)


def test_cfd_refuses_a_nan_limit_before_it_meshes(monkeypatch, tmp_path):
    import cfd_calculix

    _never_meshed(monkeypatch)
    result = cfd_calculix.process(str(tmp_path / "duct.cfd.glb"), {"wrapped": object(), "max_velocity": ".nan"})

    assert result["success"] is False
    assert result["exception"].startswith("'max_velocity' is '.nan', which is not a number")


def test_fea_reads_a_limit_written_as_text_or_left_out(monkeypatch):
    """YAML hands '3e8' over as text where it is quoted; a missing key is its default; an optional null is no limit."""
    import fea_calculix

    request = fea_calculix._limits({"yield_strength": "3e8", "max_displacement": None})

    assert request["yield_strength"] == 3e8
    assert request["safety_factor"] == 1.5
    assert request["max_displacement"] is None


def test_cfd_refuses_a_limit_that_is_not_a_number_before_it_meshes(monkeypatch, tmp_path):
    import cfd_calculix

    _never_meshed(monkeypatch)
    result = cfd_calculix.process(
        str(tmp_path / "duct.cfd.glb"), {"wrapped": object(), "max_velocity": "fast", "max_pressure_drop": None}
    )

    assert result["success"] is False
    assert result["exception"].startswith("'max_velocity' is 'fast', which is not a number")


def test_a_run_stopped_by_the_hour_writes_what_ccx_had_printed(tmp_path, monkeypatch):
    """A run that failed is the one whose log a person wants, and the timeout raised before writing it."""
    monkeypatch.setattr(ccx, "find_ccx", lambda: "ccx")

    def run(command, cwd, **kwargs):
        # Bytes, whatever 'text=True' said: what 'TimeoutExpired' carries.
        raise ccx.subprocess.TimeoutExpired(command, 3600, output=b" STEP 1\n increment 7\n", stderr=b"slow\n")

    monkeypatch.setattr(ccx.subprocess, "run", run)

    with pytest.raises(ccx.SolverFailed, match="within an hour"):
        ccx.run_ccx(["*NODE"], str(tmp_path))

    assert (tmp_path / "job.log").read_text() == " STEP 1\n increment 7\nslow\n"
