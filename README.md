# partcad-cae-calculix

The [CalculiX](https://www.calculix.de/) implementations of two of PartCAD's engineering analyses: `fea`,
what `pc cae fea` runs by default, and `cfd`, which `pc cae cfd` runs when it is asked for - the default for
that is OpenFOAM's (`//pub/feature/cae/openfoam:cfd`).

This is a [PartCAD](https://partcad.org/) package, not a Python distribution. Nothing here is installed by
hand: PartCAD fetches the package as a dependency and runs both analyses in the best sandbox this machine can
give them — a container carrying the solver where there is a container runtime, and a conda or venv sandbox
otherwise. It is reached from the public index as `//pub/feature/cae/calculix`, and the `caeFeaImplementation`
user configuration option points at `//pub/feature/cae/calculix:fea` out of the box; `caeCfdImplementation`
points at OpenFOAM's, so `:cfd` is asked for with `pc cae cfd -i //pub/feature/cae/calculix:cfd` or by setting
that option. See [What it needs](#what-it-needs) for what each of those asks of you.

## Status: `fea` works, `cfd` does not yet

Say this before anything else, because the two are not in the same state.

**`fea` is validated against a case with a known answer.** PartCAD's
[`examples/feature_cae`](https://github.com/partcad/partcad/tree/devel/examples/feature_cae) cantilever — 100 x
10 x 10 mm of steel, clamped at one end, 100 N at the other — comes back at **0.1655 mm**, inside the
0.16-0.18 mm the port-neighbourhood model predicts, and stable from 434 to 6468 elements. Peak von Mises
58.3 MPa against a bending figure of 60.0 MPa. Run with CalculiX 2.23 on macOS arm64 — a native solver, which
is what was to hand at the time; the image these analyses now declare carries conda-forge's build of that same
version, and nobody has re-run the cantilever through it to confirm the numbers land in the same place.

**`cfd` does not produce a usable answer, and it is now clear why.** Three things were wrong with it. Two are
fixed:

* **No outlet.** An incompressible flow is posed by *differences* in pressure, and `cfd:` could name only walls
  (`fix:`) and an inlet (`load:`). With nothing saying where the flow goes there is no downstream reference, and
  CalculiX answers with a field that never moves — peak speed of order 1e-16 m/s. `cfd:` now takes an `outlet:`,
  and a `cfd:` without one is refused with a sentence saying so rather than solved into a dead field.
* **No temperature anywhere.** An isothermal run still solves the energy equation, and nothing pinned it: the
  field drifted off its initial value and the run ended in `*ERROR in initialcfd: absolute temperature is
  nearly zero`, which reads as a mistake on the `*PHYSICAL CONSTANTS` card and is not one. The walls and the
  inlet are now held at the reference temperature.

The third is not, and it is the solver's:

```
 *ERROR in compdt; strongly decreasing time increment; the solution diverged
```

A deck built by hand for the same pipe — true end faces as inlet and outlet, the whole lateral surface as the
no-slip wall, 808 nodes rather than 178 — diverges identically, driven by pressure or by a prescribed inlet
velocity, at reference pressures from 1 Pa to 1e5 Pa. The first increment CalculiX computes for it is 8.1e-7 s,
an *acoustic* step for a flow moving at 0.02 m/s: `*CFD` demands `*SPECIFIC GAS CONSTANT` even under
`COMPRESSIBLE=NO` (leave it out and `initialcfd` refuses the deck), and the step derived from that speed of
sound collapses to 6.7e-9 s within one iteration.

That gas constant does control the increment, and it is not a way out. Lowering it buys more increments and
then breaks differently: at a tenth it ends in `con2phys: too many iterations` instead, at a hundredth it
marches far longer and still ends in `compdt`. A deck tuned that way would also be answering with
thermodynamics that were made up to move a number, which is not a result worth having.

A run that ends that way now says so in CalculiX's own words. ccx reports a stop on standard output and exits 0,
after writing a `.frd` of the increments it reached -- velocities past 1e100, which Fortran writes with no `E`
(`-0.29144+100`) -- and the reader used to fall over that with a `ValueError`. Now an `*ERROR` from a run that
never printed `Job finished` is the answer, the field it left behind is not read, and a three-digit exponent
reads as the number it is. An `*ERROR` CalculiX recovers from (`increment is recalculated`) does not end a run
that goes on to finish.

So it is solver work, not tuning. **Do not read a number out of `cfd`.** It is shipped because the machinery
around it — the section, the command, the tab — is worth having in place, not because it answers.

One more thing is worth knowing even once a solver converges: a CFD boundary condition is a **surface**, and a
PartCAD port is a coordinate frame. The ball of nodes within `port_radius` of the pipe's inlet contains exactly
one node. Whatever fixes the solver will also have to find the *face* a port lies on.

## Using it

Declare the boundary conditions on the part, in a section named after the analysis. They belong to the part
rather than to whoever analyses it — a bracket is bolted down at the same holes whichever solver is asked:

```yaml
parts:
  bracket:
    type: build123d
    path: bracket.py
    implements:
      m3-screw: {left: ..., right: ...}
      hook:
    fea:
      fix:
        - m3-screw          # every instance of this interface is held still
      load:
        hook: 5 kg          # every instance of this one carries this
```

Then:

```shell
pc cae fea :bracket                 # the model, and the findings
pc cae fea --json :bracket          # the findings as the JSON array they are
pc qual test -f fea :bracket        # the same analysis, as a check
```

`load` values are forces. Write a number and a unit — `n`, `nm`, `mn`, `kn` or `newton` for force, `mg`, `g`,
`kg`, `ton`, `tonne`, `lb` or `pound` for mass, matched case-insensitively, with or without a space and with
or without a plural `s` — or a bare number, which is a mass in kilograms. PartCAD weighs a mass into a force
before this package sees it, so everything here is newtons.

A force written that way is applied **straight down**, along the part's -Z, which is where a weight goes. One
written as **three**, `[x, y, z]` in the part's own frame, is applied **along that direction** — what a
simulation measured pushing on a part is seldom straight down. And the part is weighed at 9.81 m/s² along -Z
(`self_weight`), unless its `fea:` states **`gravity:`**, the acceleration of free fall it is analysed in, in
its own frame: a part a simulation found upside down, or accelerating, is weighed by `g - a`, and a gravity of
nought weighs nothing:

```yaml
    fea:
      fix:
        //pub/robotics/parts/gobilda:4xM4-16mm-pattern-threaded-thru-4mm: [outer]
      load:
        "//pub/robotics/parts/gobilda:gear-28t;module=1.25,shift=0.2":
          "13-tooth": [0 N, -2.7 N, -155.2 N]   # the tooth the worm holds it by
      gravity: [0, -8.962, -3.990]              # the gear stands on its edge
```

`partcad.yaml` says so with `reads: [force, gravity]` on the `fea` file type: PartCAD hands either over only
to an implementation that says it reads it, and refuses rather than have one answer as if neither had been
written. `cfd` reads neither.

The result model is written to `<part>.<analysis>.glb` and shown in the PartCAD Viewer's FEA and CFD tabs,
turned and zoomed like any other 3D object. The findings are listed under it.

The file keeps the volume mesh too, beside the surface it draws: the value at every node and the corners of
every tetrahedron, as its last two accessors, named under `extras.partcad` of its primitive with the scale its
colours are drawn on -- the layout PartCAD's own `cae_support` writes. That is what the viewer's **section**
sliders cut: PartCAD cuts the result itself, without running CalculiX again, and the faces of the cut show the
stress or the speed inside the part. A PartCAD that does not read it draws the surface as before, and sends it
without the volume; a result written without it is cut as the hollow shell of its surface.

### What a run keeps

A run also keeps what CalculiX read and wrote, for the next tool - ParaView, `cgx`, CalculiX run again by
hand, a report - in PartCAD's record of the run, rather than deleting it with its working directory. Each is
handed out exactly as the solver left it:

```shell
pc cae export --fea -t inp :bracket        # bracket.fea.inp: the deck CalculiX solved
pc cae export --fea -t frd -O out :bracket # out/bracket.fea.frd: its results
```

| type | what it is |
| --- | --- |
| `inp` | the input deck: the mesh, the material, the conditions and the step |
| `frd` | the results, node by node (displacement, stress and reaction force; a flow's velocity and pressure) |
| `sta` | the status of the step, increment by increment |
| `cvg` | the convergence of the step, where it had anything to converge |
| `log` | what `ccx` printed as it ran |

Not the `.dat` CalculiX also writes: it holds what a `*NODE PRINT` or an `*EL PRINT` card asks for, which neither
deck here has, so it is always empty. Each file type declares these under `keeps:` in `partcad.yaml`, so a type it
does not keep is refused before anything runs, naming the ones it does. A record is cached with the run, so exporting a kept type of a run
that has not changed runs nothing. So does `-t vtu`, which CalculiX does not write: PartCAD writes it from the
result. It takes a PartCAD whose sandbox has the record writer, the result record and the shared verdicts: this
package's `partcad:` floor, the release PartCAD's change is merged as.

Every file is kept as CalculiX wrote it, and none of them names the machine or the directory the run was in:
`log` says which build of `ccx` ran, how many processors it used and how long it took, and `frd` the date and
time it was written (CalculiX leaves its user and host fields blank). `inp` is what this package wrote, and
names its mesh and sets by number, never by path.

### How its numbers are judged

The findings are PartCAD's own verdicts (`cae_support` in PartCAD's wrappers), which every solver package
shares: the part yields past `yield_strength`, misses its `safety_factor`, moves past `max_displacement`;
a flow passes `max_velocity` or `max_pressure_drop`; a port reached no material. Each says what this package
always said, word for word, and carries the numbers that decided it besides (`kind`, `quantity`, `peak`,
`threshold`, `unit`). One change is deliberate: a peak that is not a finite number - a solver that answered
NaN - is an error of its own, "its answer cannot be judged", where every check used to pass it.

The limits themselves are read as numbers before anything is meshed, and a run whose limit is not one is
refused with a sentence naming it: `yield_strength` and `safety_factor` have defaults, so null is not one of
their values, and a `max_*` left null means no such limit.

## What it is

Two file types in a `cae:` section, which is the same shape as an `export:` or a `render:` one — `path` names
the script, `pythonRequirements` and `dockerImage` say what it needs and where it runs best, `extension` says
what it writes, and everything else is a parameter handed to the script:

| File type | What it does | Writes |
| --- | --- | --- |
| `fea` | A linear static stress analysis of the part | its result: von Mises stress, the displacement and the stress tensor at every node |
| `cfd` | Incompressible flow through the part, read as the fluid volume | its result: the velocity and the static pressure at every node |

Neither draws anything. What a run worked out goes into PartCAD's record of it as **values** - the mesh's
outward surface and its volume, each field node by node with its name, unit and kind, and the limits it was
judged against with the peak each reached - and PartCAD colours it: the model `pc cae fea` hands back, the
IDE's Analysis tab and a qualification's picture are PartCAD's colouring of the field the result shows by
default, and `pc cae render` colours it again for whatever is asked, without running CalculiX again:

```shell
pc cae render --fea -t png :bracket                                   # von Mises, with the colour bar's numbers in MPa
pc cae render --fea -t png --range allowable :bracket                 # red at the allowable stress
pc cae render --fea -t png --field displacement --deformation 50 :bracket
pc cae export --fea -t vtu :bracket                                   # every field, for ParaView
```

| Field | Unit | Kind | What it is |
| --- | --- | --- | --- |
| `von_mises` | MPa | scalar | the von Mises stress; what a picture shows unless asked otherwise |
| `displacement` | mm | vector | how far each node moves |
| `stress` | MPa | tensor | the stress tensor, SXX SYY SZZ SXY SYZ SZX as CalculiX writes it |
| `velocity` | m/s | vector | `cfd`: the flow's velocity, a picture showing its magnitude |
| `pressure` | Pa | scalar | `cfd`: the static pressure, absolute - the deck holds the outlets at 100 kPa |

`fea`'s limits are the allowable stress - `yield_strength` over `safety_factor` - against the peak von Mises
stress, which a picture's legend says as "Material held: steel - von Mises stress peaks at 120 MPa, under its
yield strength over a safety factor of 1.5 of 167 MPa (28% to spare)", and `max_displacement` against the
peak displacement; `cfd`'s is `max_velocity`. A field with a value that is not a finite number - a run that
diverged - is left out of the result, and said. `scale_to_allowable` is no parameter any more: the range a
picture is drawn over is the picture's (`--range allowable`), and a package that still passes it is told so
once by PartCAD.

Both answer with **findings**: the JSON array of what the analysis has to say about the part. An empty one is
a pass, which is what `pc qual test`'s `fea` and `cfd` checks require of a part that states no `validation:`.

### What `fea` measures

`fea` also answers with **measurements**: the numbers it arrived at, under the names PartCAD gives them and in
PartCAD's units, so that a part can state its own limits beside its load instead of leaving them to this
package's thresholds:

| Name | Unit | What it is |
| --- | --- | --- |
| `peak_von_mises` | MPa | the highest von Mises stress anywhere in the part |
| `peak_displacement` | mm | the furthest any point of the part moves |
| `reaction` | N | the magnitude of the force the fixtures hold the part with |

```yaml
    fea:
      loaded:
        fix: [m3-screw]
        load: {hook: 5 kg}
        validation: peak_von_mises <= 120 and peak_displacement <= 0.5 and reaction >= 45
```

`reaction` is CalculiX's own reaction force (`RF`), summed over the nodes of every fixed port, each node once.
By equilibrium it balances what the part carries -- its loads, and its weight unless it is weightless -- so a
lower bound on it is how a validation proves the load landed on the part rather than on nothing.

A part that states a `validation:` is judged by it in place of the thresholds below: each finding they make
names the parameter that decided it, as `limit` (`yield_strength`, `safety_factor`, `max_displacement`), and
PartCAD does not fail a validated part over one. A finding that names none -- a port that is not near any
material -- says the numbers cannot be trusted, and fails it all the same.

`cfd` measures nothing yet: its numbers are not to be read (see [Status](#status-fea-works-cfd-does-not-yet)), and a
validation that passed on them would be worse than none. Its threshold findings name their `limit` too.

Every parameter is documented in `partcad.yaml` beside its default — the mesh density, the material, the
thresholds that decide what counts as a finding. A package re-tunes any of them in a `cae:` section of its
own, and one object overrides them again in its own:

```yaml
cae:
  fea:
    # The implementation stays this package's; only the parameters change.
    package: //pub/feature/cae/calculix
    path: fea_calculix.py
    youngs_modulus: 6.9e+10        # aluminium
    yield_strength: 2.4e+8
    mesh_size: 0.02
```

`dockerImage:` is not repeated there and must not be: where the implementation runs is read from the package
that ships it, which `package:` names, so a re-tuned copy inherits the image along with the script.

### The pipeline

    the part  ->  gmsh  ->  a tetrahedral mesh
    a port    ->  the nodes within `port_radius` of it  ->  a CalculiX node set
    a deck    ->  ccx  ->  a .frd
    a field   ->  PartCAD's result record, node by node  ->  coloured by PartCAD

`calculix_common.py` is all of that except the deck and the field, which are the only two things the two
analyses actually differ in.

The stress analysis meshes with second-order tetrahedra (C3D10) whose edges are **straight**: gmsh puts each
mid-side node at the middle of its edge rather than out on the curved surface the edge spans. Out on the
surface, the small elements on a tight curve -- a gear's tooth flank, a fillet -- fold inside out, and CalculiX
refuses the whole mesh ("nonpositive jacobian") and writes no stresses at all. A straight-sided quadratic
element still bends as a quadratic one does; what it gives up is following a curve between two of its nodes.

### A port is a neighbourhood, not a face

This is the one modelling decision worth arguing with. A PartCAD port is a coordinate frame: it says where a
bolt goes, not which surface it clamps. So a fixed port becomes the mesh nodes within `port_radius` (a
fraction of the part's largest dimension) of where the port is, and a loaded port spreads its force over the
surface of the same neighbourhood, each node's share the surface it stands for -- as a traction would be, so
that where the mesher happened to put its nodes does not move the load. Get that radius wrong and the answer is wrong in a way that looks plausible — too small
and the load is a point load with an artificial stress concentration under it, too large and a bolt hole
clamps half the bracket. It is a parameter of the file type for exactly that reason, and a port that reaches
no material at all is reported as a finding rather than passed over.

`pc render --with-ports` draws the ports on a projection of the part, which is the quickest way to see what
the solver was actually told.

### What `cfd:` reads the part as

The **fluid volume** — the space the fluid is in, not the wall around it. A duct is analysed by declaring the
bore as a part, not the casting. `fix:` names the walls (no slip), `load:` names where the flow is driven, and
`outlet:` names where it leaves:

```yaml
    cfd:
      fix:
        - pipe-wall     # no slip
      load:
        pipe-inlet: 5 mN
      outlet:
        - pipe-outlet   # held at the reference pressure
```

A force on a boundary divided by the area of that boundary is a pressure, and pressure is what an
incompressible solver is driven by. That is why `cfd:` takes a force rather than a velocity — it is the same
declaration the part already makes for FEA, in the same units, meaning the same physical thing. The inlet is
written as a *rise* above the reference and the outlet as the reference itself, because a difference is the
whole of what drives the flow: an absolute few hundred pascals under a field initialised at one atmosphere
says the fluid is being sucked backwards, and answers with a dead field.

`outlet:` is required. A part that names an inlet and no outlet is not asking a harder question, it is asking
one that has no answer.

## What it needs

**Either a container runtime, or the solver and the mesher installed here.** Both work, and which one you use
is your machine's business rather than this package's.

With a container runtime, PartCAD builds the sandbox from the image these analyses name:

    ghcr.io/partcad/partcad-cae-calculix

It carries `ccx` and gmsh on top of PartCAD's own Python base image, so nothing has to be installed and no
version of anything has to be matched. Built here — see `Dockerfile` and `.github/workflows/image.yml` — for
`amd64` and `arm64` alike, and it proves itself at build time: `verify_image.py` meshes a box and runs the
solver, and a build where either fails publishes no image.

Without one, the analyses run in a conda or venv sandbox like any other package. PartCAD installs the
`pythonRequirements` from `partcad.yaml`, and the native half has to be on the host:

```shell
apt install calculix-ccx                     # Ubuntu (Debian 13 has no such package)
brew install brewsci/science/calculix-ccx    # macOS (the formula is in the BrewSci tap)
conda install -c conda-forge calculix        # anywhere conda is, and what the image uses
```

`ccx` is looked up on `PATH` and then in the usual places; `PARTCAD_CCX` names it outright on a machine where
it lives somewhere else.

### Why both, rather than just the image

Because an image says where a package runs *best*, not where it runs at all. A workstation with the
distribution packages already installed, a CI runner whose job installed them, a machine where Docker is not
permitted — all of those are perfectly good places to run a stress analysis, and a package that insisted on a
container would be refusing them for its own convenience.

The reverse is why the image exists. A Python sandbox cannot hold this pipeline unaided, twice over:

* **`ccx` is a native executable.** pip has never heard of it, and PartCAD does not ship solvers.
* **gmsh publishes no wheel for 64-bit ARM Linux, and no source distribution** — four wheels per release
  (macOS x86_64, macOS arm64, manylinux x86_64, win_amd64), in every release from 4.12 through 4.15. On an ARM
  Linux machine pip has nothing to install and nothing to build from, which is why `pythonRequirements` carries
  `; platform_machine != "aarch64"` on gmsh. The marker is false there, so pip leaves gmsh alone instead of
  failing the whole install over a wheel that does not exist. A distribution package fills that gap but installs
  into the system interpreter rather than into the sandbox, so outside the image it has to be pointed at —
  `PYTHONPATH` at the directory holding that `gmsh.py`, since a path entry is a directory and not a file, or a
  sandbox built with the system site-packages visible. Inside the image that is what the `cp` into
  `/opt/pc-site` is for.

Debian builds gmsh for amd64 and arm64 alike, and that is where the image gets its mesher. So on 64-bit ARM
Linux the image, or `apt install python3-gmsh`, is the answer — and everywhere else pip is.

The solver the image takes from conda-forge, which builds `ccx` for both architectures, into a prefix of its
own. It used to come from Debian as well, until Debian 13 dropped `calculix-ccx`: apt there offers no
installation candidate for it, and the only name left matching `calculix` is the documentation package.

### What is missing is said with both remedies

When the solver or the mesher is not there, the sentence names both ways to get it, because the message cannot
tell which kind of machine it is talking to and naming one would send half its readers to the wrong one. That
sentence is what `pc cae` prints and what `pc qual test` fails with; PartCAD adds which implementation was
asked and which machine it did not work on.

Not running is **not** a skip. A part that declares `fea:` has asked a question, and this package answering
nothing has failed — which is the point of declaring the section at all.

### The pin

`dockerImage:` is declared on each of the two file types, pinned to a tag that is a hash of what the image is
built from rather than a version. The pin is immutable, so it keeps working when the image is next edited and
the image cannot drift away from the code expecting it. `./image-tag.sh` says what to pin after changing the
`Dockerfile`, and the workflow refuses to build when `partcad.yaml` and the script disagree. Immutable is
enforced rather than asserted: a build whose tag is already published leaves it alone and moves only
`latest-<arch>`, so neither the nightly rebuild nor a push that leaves the `Dockerfile` alone can replace an
image somebody has pinned.

The architecture is not written into the pin: PartCAD appends it before pulling and falls back to the bare
name, so one line covers both.

## Tests

```shell
pytest test_calculix.py          # needs numpy and pyyaml; no solver, no gmsh - and CI runs it with both (.github/workflows/test.yml)
```

The tests of the verdicts, of the summary (its numbers written by PartCAD's `figures`) and of what a run keeps
need PartCAD's `cae_support` too, found in the `partcad` installed beside them or in `$PARTCAD_WRAPPERS` (a
checkout's `src/partcad/wrappers`), and skip, saying so, without it.

One test runs end to end, where it finds `ccx`, `gmsh` and `build123d`, and skips otherwise: a bar held at one
end and pulled with 100 N at the other, whose `reaction` has to come back as 100 N whatever the mesh, by
equilibrium. In CI, which runs it in this package's image with `PC_REQUIRE_SOLVER=1`, it fails rather than
skips: an image without them is what that run is there to catch. Beyond that one, an end-to-end run needs the image, so this suite deliberately does not attempt one — which does *not* rule out
the parts most likely to be quietly wrong. What is covered is the `.frd` reader (fixed-column parsing,
including the case where two negative values fill their fields and touch, which is what rules out splitting the
line on whitespace), `von_mises` against its closed form, `surface_triangles` finding exactly the faces one
element owns, the port-to-node-set mapping, the deck writer's 16-per-line node sets, a load applied straight down or
along the direction the part stated and the part weighed under its own gravity, the measurements in PartCAD's
units and the reaction summed over the held nodes alone (against what CalculiX 2.21 writes for a bar), every
threshold's finding naming its `limit`, that a runtime without the
solver or the mesher says which one and what would explain it, that both file types declare the image and
pin it to something immutable, and the result each analysis hands over - built from a canned `.frd`, written
with PartCAD's own record writer and read back with PartCAD's reader: every field in its unit, the tensor in
CalculiX's order, the limits with their peaks, the volume, and a field that is not finite left out and said.

That suite has already earned itself: the `.frd` reader's column offsets were wrong on the first draft — every
field came back empty, which looks exactly like a solver that did not converge — and the offsets are now
written down in `calculix_common.py` beside the Fortran formats they come from.
