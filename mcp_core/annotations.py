"""MCP tool annotations — the hints a client uses to decide what to ask about.

The MCP spec lets a server tag each tool with ``readOnlyHint``,
``destructiveHint``, ``idempotentHint`` and ``openWorldHint``. Clients use
them to decide whether a call needs a human in the loop: a tool marked
read-only is one a harness may run without asking.

That makes a wrong annotation a safety problem rather than a cosmetic one,
and it fails silently — the tool runs, the write lands, nobody was asked. So
two rules hold here:

**Nothing is inferred from a tool's name.** ``twin.record_claim`` and
``twin.reject_engineering_change`` both read like queries and neither is one.
A tool is annotated read-only only by appearing in ``READ_ONLY`` below, which
means someone looked at its handler.

**The conservative value is the default.** The MCP defaults —
``readOnlyHint: false``, ``destructiveHint: true`` — are already the safe
ones, so a tool nobody has classified is treated as a destructive write. A
new adapter that forgets to update this module is over-guarded, not
under-guarded.

Layer-1 module: stdlib only, like ``mcp_core.errors``.
"""

from __future__ import annotations

from typing import Any

# Tools that change nothing: no twin write, no file written anywhere the
# caller can observe, no external side effect.
READ_ONLY: frozenset[str] = frozenset(
    {
        # FORGE-409: the connection diagnostic. A tool with no entry here
        # inherits the destructive default -- so the first version of
        # `health.check` was held for approval, which is the FORGE-407 shape
        # again: a read refused because nothing had classified it.
        "health.check",
        # FORGE-400: the flow catalogue and a run's status. Reading a run
        # cannot change it -- and an agent following a run will call
        # flow.status repeatedly, so classifying it as a write would hold
        # every poll for a human.
        "flow.list",
        "flow.status",
        # FORGE-722: what is waiting for a person; reading it decides nothing.
        "approvals.list",
        # FORGE-730: open gate reviews.
        "review.list_tasks",
        # FORGE-539: the lifecycle readers. Compiling an intent stores nothing,
        # and coverage, lifecycle and the completion verdict only read.
        "flow.compile_intent",
        "flow.capabilities",
        "flow.lifecycle",
        "flow.verify_completion",
        # FORGE-581: the phase tasks waiting for a client; listing them reads.
        "phase.list_tasks",
        # Geometry and model inspection
        "cadquery.get_properties",
        # Design for assembly: reads the placed parts' STEP files and returns
        # overlaps, gaps and swept poses. Writes nothing anywhere.
        "cadquery.check_interference",
        "cadquery.validate_physics_stability",
        # CDE slice 6: both take STEP bytes and return results; the only file
        # they write is a temporary one in the adapter's own work directory,
        # removed before they return.
        "cadquery.validate_shape",
        "cadquery.export_step",
        # CDE slice 9: reads a STEP and lists its planar faces.
        "cadquery.describe_faces",
        # C3D slice 6: reads a STEP and returns exact FDM measures.
        "cadquery.dfm_measure",
        "freecad.describe_step_file",
        "freecad.get_properties",
        "freecad.list_named_faces",
        # FORGE-492: the read side of the stateful session tools. Each only
        # inspects a session object or the session's own object list.
        "freecad.describe_session",
        "freecad.describe_model",
        "freecad.list_joints",
        "freecad.measure",
        "omniverse_usd.describe_stage",
        "omniverse_usd.validate_usd_minimum",
        # FORGE-711: inspect downloads to a scratch folder it deletes again;
        # nothing it writes outlives the call.
        "simready.search",
        "kicad.search_library",
        "kicad.describe_library_component",
        "simready.inspect",
        "simready.attribution",
        # Analysis that reads an existing result rather than producing one
        "calculix.check_mesh_convergence",
        "calculix.compute_joint_loads",
        "calculix.cross_check_cantilever_beam",
        "calculix.cross_check_cantilever_frequency",
        "calculix.cross_check_thermal_steady_state",
        "calculix.extract_results",
        "calculix.validate_mesh",
        "gazebo.extract_results",
        "gazebo.validate_world",
        # Electronics checks — they report on the design, they do not edit it
        "kicad.get_pin_mapping",
        "kicad.run_drc",
        "kicad.run_erc",
        # Catalogue and knowledge reads
        "component.search_intent",
        "component.search_parametric",
        "distributors.resolve_offers",
        # FORGE-343 follow-up: the per-distributor lookups. These are
        # catalog reads against an external API -- they change nothing
        # here. They were unclassified, not judged: the coverage guard
        # scans for `tool_id="..."` literals and this adapter builds its
        # ids with an f-string, so all twelve sat on the destructive
        # default. Harmless while nothing enforced it; the moment
        # FORGE-387 made the write gate real over HTTP, a price check
        # started asking a human for approval.
        "digikey.search",
        "digikey.get_product",
        "digikey.get_pricing",
        "digikey.get_availability",
        "mouser.search",
        "mouser.get_product",
        "mouser.get_pricing",
        "mouser.get_availability",
        "farnell.search",
        "farnell.get_product",
        "farnell.get_pricing",
        "farnell.get_availability",
        "arrow.search",
        "arrow.get_product",
        "arrow.get_pricing",
        "arrow.get_availability",
        "nexar.search",
        "nexar.get_product",
        "nexar.get_pricing",
        "nexar.get_availability",
        "knowledge.search",
        "memory.list_insights",
        "memory.retrieve_similar_experience",
        "image.fetch",
        "files.fetch_url",
        "web.extract",
        "web.fetch",
        "web.search",
        # FORGE-972: reads one seller page; nothing written.
        "market.read_offer",
        # Status of a Meshy job: a GET against Meshy, nothing spent or written.
        "meshy.get_task",
        # Measures an uploaded copy on Zoo's servers; nothing stored or written.
        "zoo.mass_properties",
        # Status of a Tripo job and the account's credits: GETs against Tripo.
        "tripo.get_task",
        "tripo.get_balance",
        # Slant 3D quoting: prices and reads; places no order, spends nothing.
        "slant3d.quote",
        "slant3d.get_part",
        "slant3d.list_filaments",
        # FORGE-544: arithmetic over the arguments; reads and writes nothing.
        "power.check_budget",
        # FORGE-926: arithmetic over a photo reading; reads and writes nothing.
        "scale.resolve",
        "photo.rectify",
        # FORGE-925: measures a stored image; writes nothing.
        "photo.measure",
        # FORGE-681: the same, for battery runtime.
        "power.runtime",
        # FORGE-628: renders and a staged .blend are returned inline and the
        # scratch directory removed; nothing is left behind.
        "blender.render",
        "blender.export_blend",
        # Model views of a GLB in a headless browser, returned inline; the
        # adapter keeps nothing.
        "render.model_views",
        # FORGE-615: arithmetic over the caller's figures.
        "cost.estimate_manufacturing",
        # Composable flows: search arithmetic over the caller's evaluations.
        "optimize.suggest",
        # The built-in slicer presets, from constants; nothing read or written.
        "slicer.list_profiles",
        # Files out: a file's content, its names, an upload's state, and a
        # signed link (a token computed from the secret; nothing is stored).
        "files.list",
        "files.read",
        "files.upload_status",
        "files.link",
        # FORGE-671: drive arithmetic over the caller's figures.
        "robot.size_drive",
        "robot.diff_drive_kinematics",
        # FORGE-672: carton arithmetic over the caller's figures.
        "packaging.box_compression",
        "packaging.rsc_dieline",
        # FORGE-670: aircraft arithmetic over the caller's figures.
        "aircraft.wing_sizing",
        "aircraft.cruise_performance",
        "aircraft.trim_stability",
        "aircraft.electric_endurance",
        # FORGE-451: machine library reads.
        "library.list_machines",
        "library.get_machine",
        "library.machine_limits",
        # FORGE-451 / FORGE-446: process and material reads.
        "library.list_processes",
        "library.get_process",
        "library.process_limits",
        "library.list_materials",
        "library.get_material",
        # FORGE-449: mechanical component reads, and building a standard part
        # from its table (stores nothing).
        "library.list_components",
        "library.get_component",
        "library.standard_part",
        # FORGE-631: appearance (colour, material, finish) reads.
        "library.list_appearances",
        "library.get_appearance",
        # FORGE-635: ergonomic limit reads.
        "library.list_ergonomic_limits",
        "library.get_ergonomic_limit",
        # FORGE-934: protocol reads.
        "library.list_protocols",
        "library.get_protocol",
        # FORGE-445: stock, standard, software and tool reads.
        "library.list_stock",
        "library.get_stock",
        "library.list_standards",
        "library.get_standard",
        "library.list_software",
        "library.get_software",
        "library.list_tools",
        "library.get_tool",
        "library.list_consumables",
        "library.get_consumable",
        # FORGE-936: values worked out from a part's printed figures; a read.
        "library.derived_properties",
        # FORGE-895: one search across every library kind.
        "library.search",
        "library.check_buyability",
        # FORGE-899: the library first, then the distributors; reads only.
        "component.find_similar",
        "component.find",
        # FORGE-450: organisation reads (any recorded spelling finds one).
        "library.list_organisations",
        "library.get_organisation",
        # FORGE-451 step 3: reads the printer's controller; registers nothing.
        "library.discover_machine",
        # FORGE-451 step 4: asks the machine about a job; writes nothing.
        "library.job_status",
        # FORGE-427: which vendors exist and where an order is.
        "vendor.list_connectors",
        "vendor.order_status",
        # FORGE-614: catalogue lookup over the twin; calls no vendor.
        "vendor.handoffs",
        # Twin reads
        "constraint.validate",
        "project.get",
        "project.list",
        # FORGE-335. Deliberate, and the reasoning matters because the
        # instinct is to call it a write: it persists nothing, changes only
        # this session's own view of which project it is in, is undone by
        # calling it again, and cannot touch another session. Classifying it
        # as a write would put project *selection* behind a human approval —
        # so the guardrail's cost would fall on the one action that makes
        # every later call more correctly scoped, and the pressure would be
        # to switch gating off. What it does change is which project a later
        # write lands in, so the approval prompt names the effective project
        # (see mcp_core.elicitation.approval_request).
        "project.open",
        "run.get_status",
        "twin.analyze_engineering_change",
        "twin.compute_hierarchy_rollup",
        "twin.constraint_violations",
        "twin.evaluate_metric",
        "twin.evaluate_thermal_metric",
        "twin.evaluate_overhang_metric",
        "twin.find_by_property",
        "twin.get_design_loop",
        # FORGE-275: pure computation over a work product's existing
        # assembly.joints metadata -- reads only, writes nothing.
        "twin.get_harness_estimate",
        "twin.get_node",
        # C3D slice 4: the current DFM findings; reading them decides nothing.
        "twin.get_dfm_findings",
        # The manufacturing context, the latest stored DFM report (or an
        # unstored preview when none was generated) and the release checklist.
        # Each reads the twin and writes nothing.
        "twin.get_manufacturing_context",
        "twin.get_dfm_report",
        "twin.get_release_checklist",
        # FORGE-783: a slow tool's job record. Reading it changes nothing (a
        # client polls it, so holding it would hold every poll for a human).
        "twin.job_status",
        # FORGE-821: the Imagine studio and its handover checklist; the
        # handover itself is a person's decision on the REST route only.
        "twin.imagine_get_studio",
        "twin.component_thread",
        "twin.form_thread",
        "twin.imagine_handover_status",
        # A dry run of the Imagine gates: reads, writes nothing, so a human
        # is never asked to approve it.
        "twin.imagine_validate",
        # A look at an authored form in a headless browser: it renders the stored
        # studio's page and returns what it drew and a picture. Nothing is written.
        "twin.imagine_look",
        # A part's 3D body and how trustworthy it is: reads libraries, writes nothing.
        "twin.imagine_resolve_part",
        # FORGE-523: an item's revision history, read from REVISION_OF edges.
        "twin.item_history",
        "twin.rank_sensitivity",
        "twin.thread_for",
        # FORGE-357: named thread questions. Both walk the graph and write
        # nothing.
        "twin.what_verifies",
        "twin.where_used",
    }
)

# Tools whose read-only-ness is a runtime setting, not a property of the
# tool. Annotating these statically is how a client ends up told that a
# mutating call is safe.
#
# ``twin.query_cypher`` is the whole reason this category exists: it rejects
# mutating Cypher *by default*, but the adapter takes a ``twin_allow_mutations``
# flag (``--allow-twin-mutations``) that lets writes through, and that flag is
# on in the dev deployment.
CONDITIONALLY_READ_ONLY: frozenset[str] = frozenset({"twin.query_cypher"})

# Writes that only ever add. They need approval like any write, but a client
# can tell a reviewer "this appends a decision" rather than "this may destroy
# data", which is the difference ``destructiveHint`` exists to carry.
ADDITIVE: frozenset[str] = frozenset(
    {
        # FORGE-492: the stateful FreeCAD session authoring tools. Every one
        # works on the session's own scratch document, held in memory by the
        # adapter (or its per-session worker subprocess) and gone when the
        # session closes. Nothing here writes to the twin, MinIO or a path
        # the caller names; persistence is a separate, explicit step
        # (`twin.commit_geometry`, which is classified above). A few edit an
        # object already in that scratch document (transform_object,
        # set_expression, the dress-up and pattern tools); that is still the
        # session's own throwaway state, not persisted data, so none carries
        # destructiveHint. `import_step` only reads the staged file it is
        # pointed at. `close_session` discards the scratch document itself,
        # which holds nothing that was not already disposable. Left on the
        # destructive default these were all refused for the design-flow
        # service caller, so no phase could author CAD at all.
        "freecad.open_session",
        "freecad.close_session",
        "freecad.create_primitive",
        "freecad.create_body",
        "freecad.import_step",
        "freecad.create_sketch",
        "freecad.pad_sketch",
        "freecad.pocket_sketch",
        "freecad.revolve_sketch",
        "freecad.loft_sketches",
        "freecad.sweep_sketch",
        "freecad.shell_solid",
        "freecad.transform_object",
        "freecad.fillet",
        "freecad.fillet_edges",
        "freecad.chamfer",
        "freecad.chamfer_edges",
        "freecad.boolean",
        "freecad.linear_pattern",
        "freecad.polar_pattern",
        "freecad.mirror_feature",
        "freecad.create_assembly",
        "freecad.add_part_to_assembly",
        "freecad.add_assembly_joint",
        "freecad.create_variable_set",
        "freecad.set_expression",
        "freecad.generate_enclosure",
        "freecad.generate_gear",
        "freecad.generate_ic_package",
        "freecad.generate_profile_part",
        "freecad.fastener_hole",
        "freecad.thread_insert",
        "freecad.lattice_perforation",
        # FORGE-400. `flow.propose` writes a flow version and an approval
        # entry; `flow.start_run` starts real work. Both write, so neither is
        # read-only. Neither is held at the call either (FORGE-471): the
        # approval is on the flow version, see `guardrails.DOWNSTREAM_APPROVED`.
        #
        # Additive rather than destructive: neither overwrites anything, and
        # marking them destructive would tell a reviewer this might remove
        # data, which is the kind of inaccurate warning that gets ignored.
        "flow.propose",
        "flow.start_run",
        # FORGE-539: proposing a patch writes a version and an approval;
        # applying one needs that approval. Same shape as the two above.
        "flow.patch",
        # FORGE-582: records the gate decision a person gives in the client's
        # own prompt. Adds a decision; overwrites nothing.
        "flow.await_gate",
        # FORGE-722: records the decision a person gives on any pending item.
        "approvals.decide",
        # FORGE-730: a client reviewer takes and answers a gate review.
        "review.claim",
        "review.submit",
        # FORGE-739: starts, reads or stops the run supervisor; its restarts are
        # new runs, and it never decides a gate itself.
        "flow.supervise",
        # FORGE-581: taking a phase task and handing it back record the
        # client's own work on the task; neither touches design state.
        "phase.claim",
        "phase.submit",
        "knowledge.extract",
        "knowledge.ingest",
        "knowledge.populate_bom",
        "project.create",
        "run.start_design_flow",
        "session.complete",
        "session.log_event",
        "session.start",
        "twin.commit_compliance_checklist",
        "twin.commit_design_sketch",
        # FORGE-762: stores an image and a *proposed* reading of it. Re-reading
        # an uploaded image replaces only an unconfirmed reading, in a new
        # revision, so nothing a person decided is lost.
        "twin.interpret_sketch",
        # FORGE-760: draws a sketch and adds it as a new design_sketch node.
        "twin.render_concept_sketch",
        # C3D slice 2: draws the layout as simple 3D parts (L1), a new render
        # node; an unchanged layout reuses the existing one.
        "twin.render_structured_mesh",
        # C3D slice 4: appends a dfm_finding_set record per component (the same
        # inputs reuse the current one) and tags the outputs it read with their
        # status. Never changes geometry or the manufacturing context.
        "twin.evaluate_dfm",
        # The same exact record twin.evaluate_dfm's measuring step appends, for
        # one CAD revision named by reference: the gateway reads its STEP and
        # appends a dfm_finding_set. Never changes geometry or the context.
        "twin.measure_dfm",
        # A design decision about one concept component (realised by CAD
        # items, retired, or restored), appended to the decision log; the
        # newest wins and an earlier one is never overwritten or deleted, so
        # a retire is undone by recording `restored`. It is the agent's
        # engineering decision, recorded as such, not a person's approval:
        # no approver is its content, so it is not a human-authority tool.
        "twin.resolve_concept_component",
        # Appends one assembly_check record pinned to the assembly and part
        # revisions it read; the parts and the assembly are only read, the
        # solids measured by cadquery.check_interference (read only).
        "twin.check_assembly",
        # The manufacturing context's next revision. An agent's values are
        # assumptions that never override a stated value or a decision; a
        # person's statement needs a named approver (guardrails.APPROVER_RECORDED).
        # A refused write is kept on the record, so nothing is lost.
        "twin.state_manufacturing_context",
        "twin.commit_engineering_change",
        "twin.commit_geometry",
        # FORGE-647: a live-view placement, see guardrails.BOOKKEEPING.
        "twin.place_part",
        "twin.commit_hazard_analysis",
        "twin.commit_procurement_record",
        "twin.commit_system_architecture",
        # FORGE-347: an imported URDF is recorded through the same
        # architecture recorder, so it is the same kind of write -- it
        # only ever adds a new reference-design node.
        "twin.import_urdf",
        "twin.commit_technical_drawing",
        # FORGE-299: a pure-append snapshot (release_package
        # EngineeringEntity) -- never overwrites an existing node, only
        # reads the project's current state and the gate check it calls
        # (evaluate_g8_release) is itself read-only.
        "twin.create_release_package",
        # FORGE-298: for each matching requirement, records one new
        # verification_case entity -- a pure append, never overwrites an
        # existing Constraint or entity.
        "twin.generate_test_plan",
        # FORGE-295: records one new bringup_checklist entity derived from
        # a work product's existing assembly.joints metadata -- a pure
        # append, never overwrites the source work product or its joints.
        "twin.create_bringup_checklist",
        # FORGE-276: records a new PINMAP + FIRMWARE_SOURCE work product
        # pair derived from a work product's existing assembly.joints
        # metadata -- a pure append, never overwrites the source work
        # product or its joints.
        "twin.create_firmware_scaffold",
        # FORGE-630: adds a render node linked to the model it shows; the
        # model itself is never touched. With store=false it records nothing.
        "twin.render_work_product",
        # FORGE-761: adds an illustrative render node linked to its layout
        # sketch; the sketch is never touched.
        "twin.render_concept_image",
        # FORGE-924: adds a component photo record; nothing existing is touched.
        "twin.record_component_photo",
        # FORGE-772: stores a vision model's advisory check of a concept image
        # on it, in a new revision; nothing a person decided is touched.
        "twin.critique_concept_image",
        # FORGE-778: adds an illustrative GLB render node linked to its concept
        # image; the image is never touched.
        "twin.generate_concept_mesh",
        # Concept parts: each adds a new illustrative revision of the 3D concept,
        # proposed beside the accepted one; nothing existing is replaced.
        "twin.segment_concept_mesh",
        "twin.regenerate_concept_part",
        "twin.complete_concept_part",
        # FORGE-794: adds an illustrative generated_sketch proposal; the sketch,
        # its references and the accepted concept are never touched.
        "twin.generate_sketch",
        # CAD design loop: adds one cad_design_loop record with its iterations and
        # a proposed version; the CAD item is never touched (a person accepts it).
        "twin.design_cad_loop",
        # CDE slice 6: a validated exact revision is the item's next revision
        # (the older ones stay); a failed attempt is recorded beside it. A STEP
        # export is kept on its revision as a status tag; nothing is removed.
        "twin.build_exact_cad",
        "twin.export_cad_step",
        # FORGE-821: the next IMG-STUDIO revision; earlier ones are kept.
        "twin.imagine_put_studio",
        # MetaForge: the same next revision, from a list of changes.
        "twin.imagine_patch_studio",
        "twin.imagine_adopt",
        "twin.imagine_accept_form",
        # MetaForge: the same next revision, with a twin model as a mesh reference.
        "twin.imagine_add_mesh_reference",
        # FORGE-687: a new design-files node (or the next revision of its
        # item); the files it reads on the workspace are not touched.
        "twin.record_design_files",
        "twin.optimize_parameter",
        "twin.propose_change",
        "twin.propose_engineering_change",
        "twin.record_claim",
        "twin.record_component_selection",
        "twin.record_constraint_set",
        "twin.record_decision",
        "twin.record_document",
        "twin.record_engineering_entity",
        "twin.record_evidence",
        "twin.record_hierarchy_node",
        "twin.record_measurement",
        "twin.register_device_instance",
        "twin.stage_work_product_file",
        # FORGE-287: composes twin.optimize_parameter (already ADDITIVE
        # above) unchanged, then persists every candidate it evaluates as a
        # new DesignLoopIteration node + edges -- pure append, nothing
        # existing is overwritten.
        "twin.start_design_loop",
        # FORGE-288: same family as twin.start_design_loop -- a second real
        # parameter (height_mm) over the same append-only persistence.
        "twin.start_tube_height_design_loop",
        # FORGE-262: records a Decision (a twin.record_decision call,
        # already ADDITIVE above) plus one GENERATED_FROM edge to the
        # selected concept_option -- pure append, nothing existing is
        # overwritten or removed.
        "twin.select_concept",
        # FORGE-265: records a Decision (a twin.record_decision call,
        # already ADDITIVE above) plus the selected candidate as a new
        # BOMItem (twin.record_component_selection, already ADDITIVE
        # above) plus one GENERATED_FROM edge -- pure append, nothing
        # existing is overwritten or removed.
        "twin.select_component",
        # FORGE-451: a machine is added, or changed with its old version
        # kept in its history. Held like any write.
        "library.register_machine",
        "library.update_machine",
        "library.register_process",
        "library.update_process",
        "library.register_material",
        "library.update_material",
        "library.register_component",
        "library.update_component",
        "library.register_appearance",
        "library.update_appearance",
        "library.register_ergonomic_limit",
        "library.update_ergonomic_limit",
        "library.register_protocol",
        "library.update_protocol",
        "library.register_stock",
        "library.update_stock",
        "library.register_standard",
        "library.update_standard",
        "library.register_software",
        "library.update_software",
        "library.register_tool",
        "library.update_tool",
        "library.register_consumable",
        "library.update_consumable",
        "library.register_organisation",
        "library.update_organisation",
        # FORGE-899: a distributor part registered in the library. Held.
        "component.adopt",
        # Records one evidence entity from the machine's own report.
        "library.record_job_result",
        # FORGE-427: a quote is recorded in the twin; nothing is bought.
        "vendor.quote",
    }
)

# Writes that produce a new artefact or result without altering anything
# that already exists. Same approval requirement as any write; the hint only
# tells a reviewer which kind of write they are being asked about.
PRODUCING: frozenset[str] = frozenset(
    {
        "cadquery.create_assembly",
        "cadquery.create_parametric",
        "cadquery.generate_enclosure",
        "cadquery.generate_ros2_launch",
        # FORGE-829: writes only its result, inside the adapter work folder,
        # never over an existing file (unnamed: a new folder of its own); the
        # two inputs are only read. An auto policy may approve it.
        "cadquery.boolean_operation",
        # FORGE-830: the script runs in a fresh child the OS isolates (its own
        # uid, rlimits, Landlock: writes only its private tmpfs folder and
        # cannot read /workspace; seccomp: no network sockets, no new process,
        # no execve). Its one write is the result, which the adapter places
        # inside the work folder, never over an existing file. An auto policy
        # may approve it, up to METAFORGE_AUTO_APPROVE_SCRIPT_PER_HOUR.
        # freecad.execute_code below has no such runner and stays destructive.
        "geometry.build_from_estimate",
        "cadquery.execute_script",
        "freecad.create_parametric",
        # FORGE-492: returns the STEP bytes in the response and writes
        # nothing (its own docstring: "NOT persisted anywhere").
        "freecad.export_model",
        "freecad.generate_mesh",
        "calculix.run_fea",
        # The two calls above chained on a committed CAD revision: it stages
        # the revision's STEP into its own folder on the adapter workspace and
        # writes the mesh and solver files there. No twin write.
        "twin.run_item_fea",
        # Stages the parts' STEPs, writes the assembly STEP into a new folder
        # of its own on the adapter workspace (cadquery.create_assembly) and
        # commits it as the next revision of the assembly item. The parts are
        # only read; an earlier assembly revision stays as it was.
        "twin.build_assembly",
        "calculix.run_thermal",
        # FORGE-542: writes its deck and rawfile to the adapter workspace only.
        "spice.run_simulation",
        # FORGE-557: writes its case directory to the adapter workspace only.
        "openfoam.run_internal_flow",
        # FORGE-683: a new project folder each, on the adapter workspace; the
        # caller's files are read or copied, never modified.
        "kicad.generate_schematic",
        "kicad.generate_pcb",
        "kicad.autoroute_pcb",
        # Copies the board and its project to a new folder, edits and re-routes
        # the copy; the board it was given is never changed.
        "kicad.edit_pcb",
        # FORGE-684: a new file each (3D model, render, schematic revision).
        "kicad.export_3d",
        "kicad.render_pcb",
        # FORGE-687: SVG files on the adapter workspace only.
        "kicad.export_svg",
        # FORGE-692: never overwrite. Unnamed, each writes a new folder of its
        # own; a named folder must be new or empty and a named file must not
        # exist, or the call is refused. As destructive they were refused to
        # every phase task, so no flow could produce its fabrication files.
        "kicad.export_bom",
        "kicad.export_gerber",
        "kicad.export_drill",
        "kicad.export_pos",
        "kicad.export_netlist",
        "kicad.update_components",
        # FORGE-674/677: build output and run logs go to the adapter workspace
        # only; the caller's project is copied, never modified.
        "firmware.build",
        "firmware.run_emulated",
        # FORGE-711: a new folder under simready/ on the adapter workspace; an
        # import of the same package replaces only its own folder.
        "simready.import",
        "library.resolve_component_model",
        "firmware.static_check",
        "gazebo.run_simulation",
        "isaac_sim.render_scene",
        "isaac_sim.run_physics",
        # Cloud mesh jobs. Each create spends the account's Meshy credits, so
        # it is a write held for approval; it adds a remote job and changes
        # nothing that exists. The download writes a new file per task id
        # under output/meshy/ on the adapter workspace.
        "meshy.text_to_3d",
        "meshy.image_to_3d",
        "meshy.refine_texture",
        "meshy.download",
        # Cloud CAD conversion: writes the converted file(s) under
        # output/zoo/<operation_id>/ on the adapter workspace.
        "zoo.convert",
        "zoo.get_conversion",
        # Cloud mesh jobs on Tripo, held for approval like Meshy's. The
        # download writes a new file per task id under output/tripo/.
        "tripo.text_to_3d",
        "tripo.image_to_3d",
        "tripo.convert",
        "tripo.download",
        # Creates a file on the Slant 3D account (and its slicing analysis);
        # replaces nothing and costs nothing.
        "slant3d.analyze_part",
        # Files in: staged under the gateway's staging folder, never the twin;
        # the upload is approved by a person (guardrails.DOWNSTREAM_APPROVED).
        "files.import",
        "files.request_upload",
        "files.import_local",
        # A new file in the local project folder; an existing one is refused
        # unless the caller says overwrite (local plugin only).
        "files.save_local",
        # A new run folder of its own under output/slicer/ (G-code and the
        # config used); the model and any config_path are only read.
        "slicer.slice",
    }
)

# Tools that can overwrite or remove something. Listed explicitly even
# though it matches the default, so that ``unclassified()`` can tell
# "nobody has looked at this" apart from "someone looked and it is
# dangerous" — the two have the same behaviour and very different meanings.
#
# Every ``export_*`` here writes to a caller-supplied path and will happily
# overwrite what is already there (the KiCad exports refuse to, FORGE-692, and
# are classified as producing). A harness asking before it
# does that is the correct amount of friction.
DESTRUCTIVE: frozenset[str] = frozenset(
    {
        # FORGE-451 step 4: starts a print on a real machine. Physical and
        # not undoable from here; held for the person on every call.
        "library.dispatch_job",
        # FORGE-427: an order can spend money. Held on every call.
        "vendor.place_order",
        "cadquery.export_geometry",
        "cadquery.export_sdf",
        "cadquery.export_sdf_assembly",
        "cadquery.export_urdf",
        "cadquery.export_urdf_assembly",
        "cadquery.export_usd",
        "cadquery.export_usd_assembly",
        "freecad.boolean_operation",
        # FORGE-492: deliberately NOT classified with the session tools above.
        # The sandbox is source-level only (blocked names `open`, `os`, ...),
        # and the namespace still hands the script `Import` and `Part`, whose
        # `Import.export(objs, path)` and `Shape.exportStep(path)` write to any
        # path the script names. The handler's own docstring says the real
        # isolation boundary is the container. A script that can overwrite a
        # file outside the session is destructive, so the service caller
        # keeps being refused it and the model is told so as an observation.
        "freecad.execute_code",
        "freecad.export_geometry",
        "omniverse_usd.convert_glb_to_usd",
        "project.delete",
        "project.update",
        # Removes a node, its stored files and its project links; not undoable.
        "twin.delete_work_product",
        "twin.approve_engineering_change",
        "twin.approve_engineering_entity",
        # Same human-authority-approval family as the two lines above: it
        # records a person's approval of the design loop's converged
        # winner, moving project state forward.
        "twin.approve_design_loop",
        # A maturity-gate promotion is the same family as the approvals
        # above: a human-authority decision that moves project state
        # forward (concept -> sim_validated -> ... -> released). It refuses
        # rather than warns, and it persists the attempt either way.
        "twin.attempt_promotion",
        # FORGE-405: revises every existing Constraint/EngineeringEntity
        # currently recorded for the project, advancing authority to
        # 'baselined' -- the same "mutates existing nodes' state" family as
        # twin.approve_engineering_entity above, not a pure append (it also
        # creates one new Baseline node, but that's incidental to the real
        # effect: every member entity's authority moves forward).
        "twin.create_baseline",
        # FORGE-834: a delegated agent approving the manufacturing release
        # moves the release_approval's authority forward, the same family as
        # twin.approve_engineering_entity above. Never policy-approved.
        "twin.approve_release",
        # Accepting a failing ERC/DRC or an assembly finding for the release
        # is a person's decision (or a delegated agent's for the person) that
        # moves the release forward, the same family. Never policy-approved.
        "twin.accept_release_finding",
        # An agent deciding its own staged upload for a person, under the
        # owner's human-authority delegation only (guardrails.
        # UPLOAD_DECISION_TOOLS): approving imports the files into the twin,
        # rejecting discards them. Never policy-approved.
        "files.decide_upload",
        "twin.execute_revalidation_plan",
        "twin.mark_engineering_change_rolled_back",
        "twin.reject_engineering_change",
        # FORGE-266: unlike twin.record_hierarchy_node (ADDITIVE above, sets
        # REALIZED_BY/INSTANCE_OF only once at creation), this REPLACES a
        # node's existing REALIZED_BY/INSTANCE_OF edge -- the prior target is
        # removed, not just added alongside. "Replace placeholder with part"
        # is exactly the kind of state-forward, prior-state-losing decision
        # this category exists for.
        "twin.realize_hierarchy_node",
        # FORGE-762: a person's confirm or reject of a sketch reading moves it
        # forward into concept input, the same family as the approvals above.
        "twin.confirm_sketch_reading",
        # R8: accepting estimates moves a part past proposed, the same family.
        "twin.confirm_estimate",
        # FORGE-824: the Imagine handover freezes the studio and seeds the
        # twin; the rework reopens it and marks dependent evidence stale. Both
        # are a person's decisions an agent may make only under delegation.
        "twin.imagine_handover",
        "twin.imagine_rework",
        # FORGE-827: an agent accepting assumptions and confirming scenarios
        # for a person moves the studio forward towards the handover, under
        # the same delegation.
        "twin.imagine_accept",
    }
)

# Tools that reach outside the twin — the network, a distributor API, the
# open web. ``openWorldHint`` defaults to true in the spec, so this set marks
# the tools for which it stays true; everything else is closed-world.
OPEN_WORLD: frozenset[str] = frozenset(
    {
        # FORGE-451: reach a machine controller on the person's network.
        "library.discover_machine",
        "library.dispatch_job",
        "library.job_status",
        "library.record_job_result",
        # FORGE-427: every vendor call leaves the building.
        "vendor.list_connectors",
        "vendor.quote",
        "vendor.place_order",
        "vendor.order_status",
        # FORGE-761: the brief and layout image go to the configured image API.
        "twin.render_concept_image",
        # FORGE-762: the image goes to the configured vision model's API.
        "twin.interpret_sketch",
        # FORGE-772: so does a concept image being checked.
        "twin.critique_concept_image",
        # FORGE-778: the concept image (or prompt) goes to the mesh provider's API.
        "twin.generate_concept_mesh",
        # Concept parts: the model (or its task id), a prompt or an image goes to
        # the mesh provider's API.
        "twin.segment_concept_mesh",
        "twin.regenerate_concept_part",
        "twin.complete_concept_part",
        # FORGE-794: the prompt, the drawn sketch and active reference images go to
        # the configured image API.
        "twin.generate_sketch",
        # CAD design loop: the intent, context and scripts go to the configured
        # model, and the rendered views to the vision model.
        "twin.design_cad_loop",
        "component.search_intent",
        "component.search_parametric",
        "distributors.resolve_offers",
        # FORGE-899: the need, or the order code, goes to each distributor's API.
        "component.find_similar",
        "component.find",
        "component.adopt",
        # Same tools, also open-world: they reach a third-party API whose
        # answer changes without us.
        "digikey.search",
        "digikey.get_product",
        "digikey.get_pricing",
        "digikey.get_availability",
        "mouser.search",
        "mouser.get_product",
        "mouser.get_pricing",
        "mouser.get_availability",
        "farnell.search",
        "farnell.get_product",
        "farnell.get_pricing",
        "farnell.get_availability",
        "arrow.search",
        "arrow.get_product",
        "arrow.get_pricing",
        "arrow.get_availability",
        "nexar.search",
        "nexar.get_product",
        "nexar.get_pricing",
        "nexar.get_availability",
        "knowledge.ingest",
        "image.fetch",
        "files.fetch_url",
        "web.extract",
        "web.fetch",
        "web.search",
        # FORGE-972: a seller's live page.
        "market.read_offer",
        # FORGE-711: the SimReady catalogue and packages live on GitHub and
        # Hugging Face, and change without us.
        "simready.search",
        "simready.inspect",
        "simready.import",
        # Every Meshy call reaches Meshy's API or its file host.
        "meshy.text_to_3d",
        "meshy.image_to_3d",
        "meshy.refine_texture",
        "meshy.get_task",
        "meshy.download",
        # Every Zoo call uploads the file to Zoo's API.
        "zoo.convert",
        "zoo.get_conversion",
        "zoo.mass_properties",
        # Every Tripo call reaches Tripo's API or its file host.
        "tripo.text_to_3d",
        "tripo.image_to_3d",
        "tripo.convert",
        "tripo.get_task",
        "tripo.download",
        "tripo.get_balance",
        # Every Slant 3D call reaches Slant's API or its file storage.
        "slant3d.analyze_part",
        "slant3d.quote",
        "slant3d.get_part",
        "slant3d.list_filaments",
    }
)

# Repeating the call with the same arguments has no additional effect.
# Only claimed where the handler is genuinely idempotent.
IDEMPOTENT: frozenset[str] = frozenset(
    {
        "project.delete",
        "twin.mark_engineering_change_rolled_back",
    }
)


def annotations_for(
    tool_id: str,
    *,
    title: str | None = None,
    twin_mutations_enabled: bool = False,
) -> dict[str, Any]:
    """Build the ``annotations`` object for one tool.

    ``twin_mutations_enabled`` mirrors the adapter's ``twin_allow_mutations``
    setting. With it on, the conditionally-read-only tools lose the hint —
    the same server, the same tool id, a different honest answer.
    """
    read_only = tool_id in READ_ONLY or (
        tool_id in CONDITIONALLY_READ_ONLY and not twin_mutations_enabled
    )

    annotations: dict[str, Any] = {
        "readOnlyHint": read_only,
        # A read-only tool cannot be destructive. Past that, only an
        # explicitly additive tool gets the benefit of the doubt.
        "destructiveHint": not (read_only or tool_id in ADDITIVE or tool_id in PRODUCING),
        "idempotentHint": read_only or tool_id in IDEMPOTENT,
        "openWorldHint": tool_id in OPEN_WORLD,
    }
    if title:
        annotations["title"] = title
    return annotations


def unclassified(tool_ids: list[str]) -> list[str]:
    """Tool ids no set in this module mentions.

    Used by the test that keeps this module honest as adapters are added.
    An unclassified tool still behaves safely — it inherits the destructive
    default — but nobody has looked at it, and that is worth surfacing
    rather than letting the set quietly fall behind the registry.
    """
    known = READ_ONLY | CONDITIONALLY_READ_ONLY | ADDITIVE | PRODUCING | DESTRUCTIVE
    return sorted(t for t in tool_ids if t not in known)
