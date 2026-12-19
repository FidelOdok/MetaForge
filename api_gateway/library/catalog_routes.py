"""``/v1/library/processes`` and ``/v1/library/materials`` (FORGE-451, FORGE-446).

Manufacturing techniques and materials as library data, in the same store
file as the machine library. Over MCP the writes are held for approval like
any other write; here the caller is a person or a service acting for one.
"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from api_gateway.library.routes import history_with_authority
from api_gateway.library.tenancy import library_tenant, with_ownership
from observability.tracing import get_tracer
from twin_core.library.catalog import (
    CatalogError,
    CatalogNotFoundError,
    CatalogPermissionError,
    SqliteCatalog,
)

logger = structlog.get_logger(__name__)
tracer = get_tracer("api_gateway.library.catalog_routes")

router = APIRouter(prefix="/v1/library", tags=["library"])

AGENT_HEADER = "X-MetaForge-Agent"

_catalog: SqliteCatalog | None = None


def get_catalog() -> SqliteCatalog:
    """The process's catalog; an in-memory one until the lifespan installs the file."""
    global _catalog  # noqa: PLW0603
    if _catalog is None:
        _catalog = SqliteCatalog()
    return _catalog


def init_catalog(catalog: SqliteCatalog | None) -> None:
    """Install ``catalog`` (the lifespan), or ``None`` to start over (tests)."""
    global _catalog  # noqa: PLW0603
    _catalog = catalog


class UpdateEntryRequest(BaseModel):
    changes: dict[str, Any] = Field(default_factory=dict)
    by: str = ""


class EstimateDecisionRequest(BaseModel):
    """A person's decision on a component's proposed estimates (R8)."""

    decision: str = Field(description="accept or reject")
    decided_by: str = Field(description="The person deciding.")
    reason: str = ""


def _by(request: Request, named: str) -> str:
    return (named or request.headers.get(AGENT_HEADER) or "").strip()[:100] or "unknown"


def _shown(entry: Any) -> dict[str, Any]:
    return with_ownership(entry.as_dict(), get_catalog().owner_of(entry.id))


def _list(kind: str, family: str | None, request: Request) -> dict[str, Any]:
    entries = get_catalog().list(kind, family=family or None, viewer=library_tenant(request))
    return {"entries": [_shown(e) for e in entries]}


def _get(kind: str, ref: str, request: Request) -> dict[str, Any]:
    catalog = get_catalog()
    try:
        entry = catalog.get(ref, kind, viewer=library_tenant(request))
    except CatalogNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"no {kind} '{ref}'") from exc
    return {"entry": _shown(entry), "history": history_with_authority(catalog.history(entry.id))}


def _register(kind: str, body: dict[str, Any], request: Request) -> dict[str, Any]:
    by = _by(request, str(body.pop("by", "") or ""))
    # FORGE-876: on a shared gateway the entry is the caller's account's own.
    owner = library_tenant(request)
    with tracer.start_as_current_span(f"library.register_{kind}") as span:
        span.set_attribute("entry.shared", owner is None)
        try:
            entry = get_catalog().register(kind, body, by=by, owner=owner)
        except CatalogError as exc:
            span.record_exception(exc)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        span.set_attribute("entry.id", entry.id)
    logger.info(
        "catalog_entry_registered",
        kind=kind,
        entry_id=entry.id,
        name=entry.name,
        by=by,
        shared=owner is None,
    )
    return {"entry": _shown(entry)}


def _update(kind: str, ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    by = _by(request, body.by)
    catalog = get_catalog()
    editor = library_tenant(request)
    try:
        current = catalog.get(ref, kind, viewer=editor)
        entry = catalog.update(current.id, body.changes, by=by, editor=editor)
    except CatalogNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"no {kind} '{ref}'") from exc
    except CatalogPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"entry": _shown(entry)}


@router.post("/{kind_path}/{ref}/publish")
async def publish_entry(kind_path: str, ref: str, request: Request) -> dict[str, Any]:
    """Move an account's entry into the shared library (the deployment only).

    Accounts are refused twice: the auth middleware blocks writes under
    ``/v1/library/`` that are not their own entries, and this route refuses a
    service call that carries an account's library view (the MCP sidecar), so
    an account cannot publish through a tool either.
    """
    kind = _PUBLISHABLE.get(kind_path)
    if kind is None:
        raise HTTPException(status_code=404, detail=f"no library kind '{kind_path}'")
    if library_tenant(request) is not None:
        raise HTTPException(
            status_code=403, detail="Only the deployment can publish to the shared library."
        )
    catalog = get_catalog()
    by = _by(request, "")
    with tracer.start_as_current_span("library.publish") as span:
        span.set_attribute("entry.kind", kind)
        try:
            current = catalog.get(ref, kind, viewer=None)
            entry = catalog.publish(current.id, by=by, editor=None)
        except CatalogNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"no {kind} '{ref}'") from exc
        except CatalogPermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except CatalogError as exc:
            span.record_exception(exc)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"entry": with_ownership(entry.as_dict(), None)}


#: URL segment -> catalog kind, for the kinds an entry can be published from.
_PUBLISHABLE = {
    "processes": "process",
    "materials": "material",
    "components": "component",
    "appearances": "appearance",
    "ergonomic-limits": "ergonomic_limit",
    "protocols": "protocol",
    "organisations": "organisation",
    "stock": "stock",
    "standards": "standard",
    "software": "software",
    "tools": "tool",
    "consumables": "consumable",
}


@router.get("/processes")
async def list_processes(family: str | None = None, *, request: Request) -> dict[str, Any]:
    return _list("process", family, request)


@router.get("/processes/{ref}")
async def get_process(ref: str, request: Request) -> dict[str, Any]:
    return _get("process", ref, request)


@router.get("/processes/{ref}/limits")
async def process_limits(ref: str, request: Request, material: str | None = None) -> dict[str, Any]:
    """The process's rules as DFM limits and a ranking candidate, optionally for a material."""
    try:
        return get_catalog().process_limits(ref, material or None, viewer=library_tenant(request))
    except CatalogNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"no entry '{exc.args[0]}'") from exc
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/processes", status_code=201)
async def register_process(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("process", body, request)


@router.patch("/processes/{ref}")
async def update_process(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("process", ref, body, request)


@router.get("/materials")
async def list_materials(family: str | None = None, *, request: Request) -> dict[str, Any]:
    return _list("material", family, request)


@router.get("/materials/resolve")
async def resolve_material(name: str, request: Request) -> dict[str, Any]:
    """The figures a tool call carries for ``name`` (FORGE-446); 422 with candidates."""
    from twin_core.library.material_resolver import MaterialResolutionError, block, match

    try:
        materials = get_catalog().list("material", viewer=library_tenant(request))
        return block(match(materials, name))
    except MaterialResolutionError as exc:
        raise HTTPException(
            status_code=422, detail={"message": str(exc), "candidates": exc.candidates}
        ) from exc


@router.get("/materials/{ref}")
async def get_material(ref: str, request: Request) -> dict[str, Any]:
    return _get("material", ref, request)


@router.post("/materials", status_code=201)
async def register_material(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("material", body, request)


@router.patch("/materials/{ref}")
async def update_material(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("material", ref, body, request)


@router.get("/components")
async def list_components(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Mechanical components (FORGE-449): standard and purchased parts."""
    return _list("component", family, request)


@router.get("/components/standard")
async def standard_part(family: str, size: str, length_mm: float | None = None) -> dict[str, Any]:
    """A standard part built from its standard's table; stores nothing."""
    from twin_core.library.standard_parts import StandardPartError, build_standard_part

    try:
        return {"entry": build_standard_part(family, size, length_mm)}
    except StandardPartError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/components/{ref}")
async def get_component(ref: str, request: Request) -> dict[str, Any]:
    return _get("component", ref, request)


@router.get("/components/{ref}/derived")
async def component_derived(ref: str, request: Request) -> dict[str, Any]:
    """Values worked out from the part's printed specs and performance tables (FORGE-936).

    Recomputed on every read and never stored, so a derived figure cannot pass for a
    printed one: each says its formula, its inputs and, for a fit, its R squared.
    """
    from twin_core.library.derived import derived_properties

    return derived_properties(_get("component", ref, request)["entry"])


@router.get("/components/{ref}/mesh")
async def component_mesh(ref: str, request: Request) -> dict[str, Any]:
    """The entry's attached maker model as a coloured, Y-up, centred mesh (2026-11-12).

    For drawing in the studio and the library viewer only. A model whose licence MetaForge
    does not accept is shown for internal work, never handed to an engineering tool.
    """
    import asyncio

    from api_gateway.library import model_mesh

    try:
        entry = get_catalog().get(ref, "component", viewer=library_tenant(request)).as_dict()
    except CatalogNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        return await asyncio.to_thread(
            model_mesh.make_mesh,
            entry,
            fetch=model_mesh.http_fetch,
            convert=model_mesh.occt_faces,
            cache_dir=model_mesh.cache_root(),
        )
    except model_mesh.MeshError as exc:
        logger.info("library_model_mesh_refused", ref=ref, reason=str(exc))
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/components", status_code=201)
async def register_component(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("component", body, request)


@router.patch("/components/{ref}")
async def update_component(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("component", ref, body, request)


@router.post("/components/{ref}/estimate-review")
async def decide_component_estimate(
    ref: str, body: EstimateDecisionRequest, request: Request
) -> dict[str, Any]:
    """Accept or reject a component's proposed estimates (R8).

    Over MCP this is ``twin.confirm_estimate``, a human-authority tool: the
    decider is the person who answered its approval, never a name the model
    typed.
    """
    catalog = get_catalog()
    editor = library_tenant(request)
    try:
        current = catalog.get(ref, "component", viewer=editor)
        entry = catalog.decide_estimate(
            current.id,
            body.decision,
            decided_by=body.decided_by,
            reason=body.reason,
            editor=editor,
        )
    except CatalogNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"no component '{ref}'") from exc
    except CatalogPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except CatalogError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"entry": _shown(entry)}


@router.get("/appearances")
async def list_appearances(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Appearances (FORGE-631): colour, material and finish; family is the finish."""
    return _list("appearance", family, request)


@router.get("/appearances/{ref}")
async def get_appearance(ref: str, request: Request) -> dict[str, Any]:
    return _get("appearance", ref, request)


@router.post("/appearances", status_code=201)
async def register_appearance(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("appearance", body, request)


@router.patch("/appearances/{ref}")
async def update_appearance(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("appearance", ref, body, request)


@router.get("/ergonomic-limits")
async def list_ergonomic_limits(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Ergonomic design limits (FORGE-635); family is the feature kind they bound."""
    return _list("ergonomic_limit", family, request)


@router.get("/ergonomic-limits/{ref}")
async def get_ergonomic_limit(ref: str, request: Request) -> dict[str, Any]:
    return _get("ergonomic_limit", ref, request)


@router.post("/ergonomic-limits", status_code=201)
async def register_ergonomic_limit(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("ergonomic_limit", body, request)


@router.patch("/ergonomic-limits/{ref}")
async def update_ergonomic_limit(
    ref: str, body: UpdateEntryRequest, request: Request
) -> dict[str, Any]:
    return _update("ergonomic_limit", ref, body, request)


@router.get("/protocols")
async def list_protocols(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Wire and message protocols (FORGE-934); family is the layer they work at."""
    return _list("protocol", family, request)


@router.get("/protocols/{ref}")
async def get_protocol(ref: str, request: Request) -> dict[str, Any]:
    return _get("protocol", ref, request)


@router.post("/protocols", status_code=201)
async def register_protocol(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("protocol", body, request)


@router.patch("/protocols/{ref}")
async def update_protocol(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("protocol", ref, body, request)


@router.get("/stock")
async def list_stock(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Raw material forms in buyable sizes; family is the form (sheet, tube, ...)."""
    return _list("stock", family, request)


@router.get("/stock/{ref}")
async def get_stock(ref: str, request: Request) -> dict[str, Any]:
    return _get("stock", ref, request)


@router.post("/stock", status_code=201)
async def register_stock(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("stock", body, request)


@router.patch("/stock/{ref}")
async def update_stock(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("stock", ref, body, request)


@router.get("/standards")
async def list_standards(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Standards and regulations with clause summaries; family is the domain."""
    return _list("standard", family, request)


@router.get("/standards/{ref}")
async def get_standard(ref: str, request: Request) -> dict[str, Any]:
    return _get("standard", ref, request)


@router.post("/standards", status_code=201)
async def register_standard(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("standard", body, request)


@router.patch("/standards/{ref}")
async def update_standard(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("standard", ref, body, request)


@router.get("/software")
async def list_software_packages(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Software and firmware with its SPDX licence; family is the category."""
    return _list("software", family, request)


@router.get("/software/{ref}")
async def get_software_package(ref: str, request: Request) -> dict[str, Any]:
    return _get("software", ref, request)


@router.post("/software", status_code=201)
async def register_software_package(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("software", body, request)


@router.patch("/software/{ref}")
async def update_software_package(
    ref: str, body: UpdateEntryRequest, request: Request
) -> dict[str, Any]:
    return _update("software", ref, body, request)


@router.get("/tools")
async def list_tools(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """Tools and fixtures with what they work with; family is the category."""
    return _list("tool", family, request)


@router.get("/tools/{ref}")
async def get_tool(ref: str, request: Request) -> dict[str, Any]:
    return _get("tool", ref, request)


@router.post("/tools", status_code=201)
async def register_tool(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("tool", body, request)


@router.patch("/tools/{ref}")
async def update_tool(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("tool", ref, body, request)


@router.get("/consumables")
async def list_consumables(family: str | None = None, *, request: Request) -> dict[str, Any]:
    """What an assembly uses up: solder, flux, adhesives, coatings, tapes; family filters."""
    return _list("consumable", family, request)


@router.get("/consumables/{ref}")
async def get_consumable(ref: str, request: Request) -> dict[str, Any]:
    return _get("consumable", ref, request)


@router.post("/consumables", status_code=201)
async def register_consumable(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("consumable", body, request)


@router.patch("/consumables/{ref}")
async def update_consumable(ref: str, body: UpdateEntryRequest, request: Request) -> dict[str, Any]:
    return _update("consumable", ref, body, request)


# -- the whole library as one file (2026-11-12) ------------------------------------------


@router.get("/search")
async def search_library(
    request: Request,
    q: str = "",
    kind: list[str] | None = Query(default=None),  # noqa: B008
    role: str | None = None,
    region: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Every library entry matching every word of ``q``, best first (FORGE-895).

    Searches components (name, MPN, title, maker and its aliases, suppliers, SKUs),
    organisations, materials, processes, machines (and their operators), appearances,
    ergonomic limits, protocols (name, aliases, what they carry, who uses them), stock,
    standards (designation, clauses), software (licence, supported hardware), tools and
    consumables.
    ``kind`` (repeatable) narrows the kinds; ``role``, ``region`` and ``status`` filter
    organisations and the components and machines linked to one. Each
    result names the fields that matched; a component made or sold only by a blocked
    organisation carries ``blocked``.
    """
    from api_gateway.library.routes import get_machine_library
    from twin_core.library.search import SEARCH_KINDS
    from twin_core.library.search import search_library as search

    unknown = [k for k in kind or [] if k not in SEARCH_KINDS]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"kind must be among {', '.join(SEARCH_KINDS)}; got {', '.join(unknown)}",
        )
    return search(
        get_catalog(),
        get_machine_library(),
        q,
        kinds=kind or None,
        role=role or None,
        region=region or None,
        status=status or None,
        limit=limit,
        viewer=library_tenant(request),
    )


@router.get("/organisations")
async def list_organisations(role: str | None = None, *, request: Request) -> dict[str, Any]:
    """Manufacturers, distributors, fabricators and test labs (FORGE-450), by role."""
    return _list("organisation", role, request)


@router.get("/organisations/resolve")
async def resolve_organisation(name: str, request: Request) -> dict[str, Any]:
    """The organisation a written name refers to, through its aliases; 404 when none."""
    org = get_catalog().resolve_organisation(name, viewer=library_tenant(request))
    if org is None:
        raise HTTPException(status_code=404, detail=f"no organisation answers to '{name}'")
    return {"entry": _shown(org)}


@router.post("/organisations/migrate")
async def migrate_organisations(request: Request, apply: bool = False) -> dict[str, Any]:
    """Organisations from the names the library already holds (FORGE-450).

    Without ``apply`` it only reports: the organisations it would create (merged
    spellings as aliases, roles from where each name appears), and related names left
    for a person to merge or keep apart. With ``apply=true`` it creates them as
    ``unreviewed`` and links components, offers and service-bureau machines. Shared
    library data, so an account on a shared gateway may not run it.
    """
    from api_gateway.library.routes import get_machine_library
    from twin_core.library.organisation_migration import apply_plan, plan_organisations

    if library_tenant(request) is not None:
        raise HTTPException(status_code=403, detail="organisations are shared library data")
    by = _by(request, "")
    with tracer.start_as_current_span("library.migrate_organisations") as span:
        catalog, machines = get_catalog(), get_machine_library()
        plan = plan_organisations(catalog, machines)
        span.set_attribute("organisations.proposed", len(plan["proposed"]))
        if not apply:
            return {"applied": False, **plan}
        result = apply_plan(plan, catalog, machines, by=f"organisation migration by {by}")
        span.set_attribute("organisations.created", result["created"])
    logger.info(
        "organisations_migration_applied",
        by=by,
        **{k: v for k, v in result.items() if k != "failed"},
    )
    return {"applied": True, **result, "review": plan["review"]}


@router.get("/organisations/{ref}")
async def get_organisation(ref: str, request: Request) -> dict[str, Any]:
    return _get("organisation", ref, request)


@router.post("/organisations", status_code=201)
async def register_organisation(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return _register("organisation", body, request)


@router.patch("/organisations/{ref}")
async def update_organisation(
    ref: str, body: UpdateEntryRequest, request: Request
) -> dict[str, Any]:
    return _update("organisation", ref, body, request)


@router.get("/export")
async def export_library(history: bool = False) -> dict[str, Any]:
    """Every current catalog entry and machine as one JSON document, to keep or move.

    ``history=true`` adds each entry's versions. Nothing secret is in it: a machine's
    connection names only the environment variable that holds its credential.
    """
    from api_gateway.library.routes import get_machine_library
    from twin_core.library.transfer import export_library as export

    with tracer.start_as_current_span("library.export") as span:
        doc = export(get_catalog(), get_machine_library(), history=history)
        span.set_attribute("library.entries", sum(doc["counts"].values()))
    return doc


@router.post("/import")
async def import_library(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """Add what an export holds and this library lacks; an entry already here is skipped."""
    from api_gateway.library.routes import get_machine_library
    from twin_core.library.transfer import import_library as load

    by = _by(request, str(body.pop("by", "") or "")) if isinstance(body, dict) else "unknown"
    with tracer.start_as_current_span("library.import") as span:
        try:
            report = load(body, get_catalog(), get_machine_library(), by=f"import by {by}")
        except ValueError as exc:
            span.record_exception(exc)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return report


@router.get(
    "/engine/{name}",
    response_class=Response,
    responses={200: {"content": {"text/javascript": {}, "text/css": {}}}},
)
async def get_engine_asset(name: str) -> Response:
    """The drawing engine (``authored.js``) and its assets, for drawing an entry's form code.

    The same files the Imagine studio loads; served here so a page that shows the library
    needs no project.
    """
    from api_gateway.imagine import engine_page

    if name not in engine_page.ASSETS:
        raise HTTPException(status_code=404, detail="No such engine asset")
    return Response(
        engine_page.asset_bytes(name),
        media_type=engine_page.asset_media_type(name),
        headers=engine_page.asset_headers(),
    )
